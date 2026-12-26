from ..shared.config import settings


def handler(event, context):
    # Lazy import: still part of what this function can run.
    from ..shared.audit import record

    record("report")
    settings.describe()
    return {"bucket": settings.report_bucket}
