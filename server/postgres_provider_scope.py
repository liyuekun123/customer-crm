"""Driver-free context marker; legacy SQLite need not import psycopg."""
from contextvars import ContextVar
_SCOPE=ContextVar("isolated_recovery_provider",default=None)

def current():
    return _SCOPE.get()
