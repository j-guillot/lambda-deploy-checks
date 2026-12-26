"""Settings with defaults: the shape that makes a missing variable silent."""
import os


class Settings:
    def __init__(self) -> None:
        self.aws_region = os.environ.get("AWS_REGION", "us-east-1")
        self.orders_table = os.environ.get("ORDERS_TABLE", "orders")
        self.audit_table = os.environ.get("AUDIT_TABLE", "audit")
        self.report_bucket = os.environ.get("REPORT_BUCKET", "")

    def describe(self) -> str:
        return f"settings for {self.aws_region}"


settings = Settings()
