from .config import settings


def orders_table_name() -> str:
    return f"{settings.aws_region}/{settings.orders_table}"
