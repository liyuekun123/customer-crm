"""S1 candidate engine selector. No connection, secret or configuration writes."""
import os


def selected_engine():
    value=os.environ.get("CRM_DB_ENGINE","sqlite")
    if value not in ("sqlite","postgresql"):
        raise RuntimeError("Invalid CRM_DB_ENGINE; expected sqlite or postgresql")
    return value


def require_legacy_sqlite():
    """Never silently open SQLite when the configured engine is PostgreSQL."""
    if selected_engine()!="sqlite":
        raise RuntimeError("PostgreSQL runtime not yet enabled for this entrypoint")
