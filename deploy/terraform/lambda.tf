# ---- The gateway: one container-image Lambda function (FastAPI behind the Lambda Web Adapter) -----------------
# A function URL, not API Gateway: API Gateway REST APIs cap integrations at 29 s by default and buffer responses,
# while a function URL streams server-sent events and allows up to 15 minutes. The gateway does its own key auth,
# rate limiting and budgets, so the URL itself is public (authorization_type = NONE).

resource "aws_cloudwatch_log_group" "gateway" {
  name              = "/aws/lambda/${local.name}"
  retention_in_days = var.log_retention_days
}

data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "gateway" {
  name_prefix        = "${local.name}-"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "gateway" {
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.gateway.arn}:*"]
  }

  statement {
    sid       = "RateLimitAndBudgetState"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.state.arn]
  }

  statement {
    sid       = "Secrets"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.keys.arn, aws_secretsmanager_secret.provider_env.arn]
  }

  dynamic "statement" {
    for_each = var.enable_bedrock ? [1] : []
    content {
      sid       = "ClaudeOnBedrock" # Anthropic SDK's Bedrock client (bedrock-mantle endpoint)
      actions   = ["bedrock-mantle:CreateInference"]
      resources = ["*"]
    }
  }

  dynamic "statement" {
    for_each = var.enable_bedrock ? [1] : []
    content {
      sid     = "BedrockConverse" # Converse and ConverseStream are authorized as InvokeModel*
      actions = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"]
      resources = [
        "arn:${local.partition}:bedrock:*::foundation-model/*",
        "arn:${local.partition}:bedrock:*:*:inference-profile/*",
      ]
    }
  }
}

resource "aws_iam_role_policy" "gateway" {
  role   = aws_iam_role.gateway.id
  policy = data.aws_iam_policy_document.gateway.json
}

resource "aws_lambda_function" "gateway" {
  count                          = var.create_function ? 1 : 0
  function_name                  = local.name
  role                           = aws_iam_role.gateway.arn
  package_type                   = "Image"
  image_uri                      = "${aws_ecr_repository.gateway.repository_url}:${var.image_tag}"
  architectures                  = ["x86_64"]
  memory_size                    = var.lambda_memory_mb
  timeout                        = var.lambda_timeout_s
  reserved_concurrent_executions = var.max_concurrency

  environment {
    variables = {
      STORE_URL               = "dynamodb://${aws_dynamodb_table.state.name}?region=${var.region}"
      GATEWAY_KEYS_SECRET_ARN = aws_secretsmanager_secret.keys.arn
      GATEWAY_ENV_SECRET_ARN  = aws_secretsmanager_secret.provider_env.arn
      BEDROCK_ENABLED         = tostring(var.enable_bedrock)
      # Lambda Web Adapter: stream responses, and wait for the app's own health check before taking traffic.
      AWS_LWA_INVOKE_MODE          = "response_stream"
      AWS_LWA_PORT                 = "8080"
      AWS_LWA_READINESS_CHECK_PATH = "/healthz"
    }
  }

  logging_config {
    log_format = "Text"
    log_group  = aws_cloudwatch_log_group.gateway.name
  }

  depends_on = [aws_iam_role_policy.gateway, aws_secretsmanager_secret_version.keys,
  aws_secretsmanager_secret_version.provider_env]
}

resource "aws_lambda_function_url" "gateway" {
  count              = var.create_function ? 1 : 0
  function_name      = aws_lambda_function.gateway[0].function_name
  authorization_type = "NONE"
  invoke_mode        = "RESPONSE_STREAM"

  dynamic "cors" {
    for_each = length(var.cors_allowed_origins) > 0 ? [1] : []
    content {
      allow_origins = var.cors_allowed_origins
      allow_methods = ["GET", "POST"]
      allow_headers = ["authorization", "content-type"]
      max_age       = 3600
    }
  }
}

# A public function URL needs both permissions: InvokeFunctionUrl, and InvokeFunction limited to calls made
# through a function URL.
resource "aws_lambda_permission" "url_public" {
  count                  = var.create_function ? 1 : 0
  statement_id           = "FunctionUrlPublic"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.gateway[0].function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "url_invoke" {
  count                    = var.create_function ? 1 : 0
  statement_id             = "FunctionUrlInvoke"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.gateway[0].function_name
  principal                = "*"
  invoked_via_function_url = true
}
