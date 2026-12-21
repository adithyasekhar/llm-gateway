# ---- Container registry --------------------------------------------------------------------------------------
resource "aws_ecr_repository" "gateway" {
  name                 = local.name
  image_tag_mutability = "MUTABLE"
  force_delete         = true
  image_scanning_configuration {
    scan_on_push = true
  }
}

resource "aws_ecr_lifecycle_policy" "gateway" {
  repository = aws_ecr_repository.gateway.name
  policy = jsonencode({
    rules = [{
      rulePriority = 1
      description  = "Keep the 10 most recent images"
      selection    = { tagStatus = "any", countType = "imageCountMoreThan", countNumber = 10 }
      action       = { type = "expire" }
    }]
  })
}

# ---- Rate-limit and budget state ------------------------------------------------------------------------------
# On demand: nothing is billed while idle. Each request does about 2 reads and 3 writes.
resource "aws_dynamodb_table" "state" {
  name         = "${local.name}-state"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"

  attribute {
    name = "pk"
    type = "S"
  }

  ttl {
    attribute_name = "expires_at" # idle buckets and past months delete themselves
    enabled        = true
  }

  server_side_encryption {
    enabled = true
  }
}

# ---- Secrets ---------------------------------------------------------------------------------------------------
# Team API keys, as SHA-256 hashes: {"research": ["<sha256>"], ...}. It starts empty, so a fresh deployment accepts
# no key at all (the public demo keys in config/gateway.yaml never work here). Add keys with scripts/new_key.py.
resource "aws_secretsmanager_secret" "keys" {
  name_prefix             = "${local.name}-keys-"
  description             = "llm-gateway team API keys (SHA-256 hashes only)"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "keys" {
  secret_id     = aws_secretsmanager_secret.keys.id
  secret_string = jsonencode({})
  lifecycle {
    ignore_changes = [secret_string] # keys are issued and revoked outside Terraform
  }
}

# Provider credentials copied into the environment at startup, e.g.
# {"ANTHROPIC_API_KEY": "...", "ANTHROPIC_ENABLED": "true", "DATABRICKS_HOST": "...", "DATABRICKS_TOKEN": "..."}
resource "aws_secretsmanager_secret" "provider_env" {
  name_prefix             = "${local.name}-provider-env-"
  description             = "llm-gateway provider credentials"
  recovery_window_in_days = 7
}

resource "aws_secretsmanager_secret_version" "provider_env" {
  secret_id     = aws_secretsmanager_secret.provider_env.id
  secret_string = jsonencode({})
  lifecycle {
    ignore_changes = [secret_string]
  }
}
