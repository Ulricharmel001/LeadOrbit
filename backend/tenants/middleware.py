import logging
import re
import threading

from django.apps import apps
from django.conf import settings
from django.db import connection, models
from django.utils.deprecation import MiddlewareMixin

_thread_locals = threading.local()
logger = logging.getLogger(__name__)

# Match the primary table in SELECT/DELETE (FROM "table") and UPDATE ("table").
_PRIMARY_TABLE_RE = re.compile(r'(?:\bFROM\b|\bUPDATE\b)\s+"?([A-Za-z0-9_]+)"?', re.IGNORECASE)
_TENANT_TABLES = None


def get_current_tenant():
    return getattr(_thread_locals, 'tenant', None)


def _get_tenant_table_names():
    """
    Return DB table names for concrete TenantModel subclasses.
    Cached after the app registry is ready.
    """
    global _TENANT_TABLES
    if _TENANT_TABLES is not None:
        return _TENANT_TABLES

    from tenants.models import TenantModel

    tables = set()
    for model in apps.get_models():
        try:
            is_tenant_model = issubclass(model, TenantModel) and not model._meta.abstract
        except Exception:
            continue
        if is_tenant_model:
            tables.add(model._meta.db_table)
    _TENANT_TABLES = frozenset(tables)
    return _TENANT_TABLES


def _is_validation_enabled():
    return bool(getattr(settings, 'TENANT_QUERY_VALIDATION_ENABLED', settings.DEBUG))


def _get_exempt_tables():
    exempt = getattr(settings, 'TENANT_QUERY_VALIDATOR_EXEMPT_TABLES', ())
    if isinstance(exempt, str):
        exempt = [item.strip() for item in exempt.split(',') if item.strip()]
    return {str(item).strip() for item in exempt if str(item).strip()}


def _has_organization_filter(sql):
    upper_sql = sql.upper()
    where_index = upper_sql.find(' WHERE ')
    if where_index == -1:
        # Also match queries where WHERE is at start of a clause boundary.
        where_match = re.search(r'\bWHERE\b', upper_sql)
        if not where_match:
            return False
        where_index = where_match.start()
    where_clause = upper_sql[where_index:]
    # Organization scoping may appear as organization_id or "organization_id".
    return bool(re.search(r'\bORGANIZATION_ID\b', where_clause))


def _extract_primary_table(sql):
    match = _PRIMARY_TABLE_RE.search(sql)
    if not match:
        return None
    return match.group(1)


def _make_tenant_query_validator(request_path):
    tenant_tables = _get_tenant_table_names()
    exempt_tables = _get_exempt_tables()

    def validator(execute, sql, params, many, context):
        statement = sql.lstrip().upper()
        if statement.startswith(('SELECT', 'UPDATE', 'DELETE')):
            table = _extract_primary_table(sql)
            if table and table in tenant_tables and table not in exempt_tables:
                if not _has_organization_filter(sql):
                    logger.warning(
                        "[TenantIsolation] Unscoped tenant query detected "
                        "(missing organization_id filter). path=%s table=%s sql=%s",
                        request_path,
                        table,
                        sql,
                    )
        return execute(sql, params, many, context)

    return validator


class TenantMiddleware(MiddlewareMixin):
    """
    Middleware that reads the preferred organization from the User's session/token
    and sets it globally for the request thread so TenantModels can auto-filter.

    In DEBUG mode (or when explicitly enabled), it also installs a per-request
    query validator that warns when tenant-scoped tables are queried without an
    organization_id filter in the WHERE clause.
    """
    def process_request(self, request):
        _thread_locals.tenant = None
        if hasattr(request, 'user') and request.user.is_authenticated:
            _thread_locals.tenant = request.user.organization

        if _is_validation_enabled():
            validator = _make_tenant_query_validator(getattr(request, 'path', ''))
            _thread_locals.tenant_query_validator = validator
            connection.execute_wrappers.append(validator)

    def process_response(self, request, response):
        validator = getattr(_thread_locals, 'tenant_query_validator', None)
        if validator is not None:
            try:
                connection.execute_wrappers.remove(validator)
            except ValueError:
                pass
            del _thread_locals.tenant_query_validator

        if hasattr(_thread_locals, 'tenant'):
            del _thread_locals.tenant
        return response

    def process_exception(self, request, exception):
        validator = getattr(_thread_locals, 'tenant_query_validator', None)
        if validator is not None:
            try:
                connection.execute_wrappers.remove(validator)
            except ValueError:
                pass
            del _thread_locals.tenant_query_validator

        if hasattr(_thread_locals, 'tenant'):
            del _thread_locals.tenant
        return None


class TenantManagerMixin(models.Manager):
    """
    Custom manager that automatically filters all queries by the active tenant.
    """
    def get_queryset(self):
        tenant = get_current_tenant()
        if tenant:
            return super().get_queryset().filter(organization=tenant)
        return super().get_queryset()
