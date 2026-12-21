output "ecr_repository_url" {
  description = "Push the gateway image here."
  value       = aws_ecr_repository.gateway.repository_url
}

output "function_url" {
  description = "The gateway's public HTTPS endpoint (OpenAI-compatible: <url>v1/chat/completions)."
  value       = var.create_function ? aws_lambda_function_url.gateway[0].function_url : null
}

output "state_table" {
  description = "DynamoDB table holding rate-limit buckets and monthly spend."
  value       = aws_dynamodb_table.state.name
}

output "keys_secret_arn" {
  description = "Secret holding team API key hashes. Add a key: python scripts/new_key.py --team <name> --secret-arn <this>."
  value       = aws_secretsmanager_secret.keys.arn
}

output "provider_env_secret_arn" {
  description = "Secret holding provider credentials (ANTHROPIC_API_KEY, DATABRICKS_HOST, DATABRICKS_TOKEN, ...)."
  value       = aws_secretsmanager_secret.provider_env.arn
}
