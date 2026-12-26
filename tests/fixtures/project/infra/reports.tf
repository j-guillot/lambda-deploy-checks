resource "aws_lambda_function" "reports" {
  function_name    = "${local.name_prefix}-reports-${var.environment}"
  role             = aws_iam_role.lambda_exec.arn
  handler          = "src.reports.handler.handler"
  runtime          = "python3.12"
  filename         = "${path.module}/../build/lambda.zip"
  source_code_hash = filebase64sha256("${path.module}/../build/lambda.zip")

  environment {
    variables = {
      REPORT_BUCKET = aws_s3_bucket.reports.bucket
      # AUDIT_TABLE = aws_dynamodb_table.audit.name   <- forgotten
    }
  }
}
