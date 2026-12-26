from ..shared import audit, db


def handler(event, context):
    audit.record("order")
    return {"table": db.orders_table_name()}
