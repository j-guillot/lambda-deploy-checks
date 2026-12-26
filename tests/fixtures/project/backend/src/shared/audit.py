from . import config


def record(event: str) -> dict:
    # Falls back to the default table name "audit" when AUDIT_TABLE is unset.
    return {"table": config.settings.audit_table, "event": event}
