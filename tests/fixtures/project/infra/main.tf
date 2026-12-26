# Fixture: one function whose environment is complete, one that misses a
# variable its code reads through a shared module.

locals {
  name_prefix = "shop"
}

resource "aws_lambda_function" "orders" {
  function_name    = "${local.name_prefix}-orders-${var.environment}"
  role             = aws_iam_role.lambda_exec.arn
  handler          = "src.orders.handler.handler"
  runtime          = "python3.12"
  filename         = "${path.module}/../build/lambda.zip"
  source_code_hash = filebase64sha256("${path.module}/../build/lambda.zip")

  environment {
    variables = {
      ORDERS_TABLE = aws_dynamodb_table.orders.name
      AUDIT_TABLE  = aws_dynamodb_table.audit.name
    }
  }
}

resource "aws_dynamodb_table" "orders" {
  name         = "${local.name_prefix}-orders-${var.environment}"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "id"

  attribute {
    name = "id"
    type = "S"
  }
}
