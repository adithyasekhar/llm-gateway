variable "region" {
  description = "AWS region for every resource."
  type        = string
  default     = "us-east-2"
}

variable "aws_profile" {
  description = "AWS CLI profile to deploy with (null = the default credential chain)."
  type        = string
  default     = null
}

variable "project" {
  description = "Name prefix for every resource."
  type        = string
  default     = "llm-gateway"
}

variable "create_function" {
  description = "Create the Lambda function and its URL. Leave false on the first apply, push an image to the ECR repository, then apply again with true (scripts/deploy.ps1 does both steps)."
  type        = bool
  default     = false
}

variable "image_tag" {
  description = "Tag of the image in the ECR repository to run."
  type        = string
  default     = "latest"
}

variable "lambda_memory_mb" {
  description = "Lambda memory. The gateway is I/O-bound; 1024 MB also gives a faster CPU for cold starts."
  type        = number
  default     = 1024
}

variable "lambda_timeout_s" {
  description = "Longest request, in seconds. Must cover the slowest route's targets, retries and backoff."
  type        = number
  default     = 180
  validation {
    condition     = var.lambda_timeout_s >= 30 && var.lambda_timeout_s <= 900
    error_message = "lambda_timeout_s must be between 30 and 900."
  }
}

variable "max_concurrency" {
  description = "Reserved concurrency: a hard cap on simultaneous requests. -1 = no cap. New AWS accounts often have a total limit of 10, of which 10 must stay unreserved, so a cap only works after a quota increase."
  type        = number
  default     = -1
}

variable "enable_bedrock" {
  description = "Grant the function access to Amazon Bedrock (Claude via bedrock-mantle, other models via Converse)."
  type        = bool
  default     = true
}

variable "cors_allowed_origins" {
  description = "Browser origins allowed to call the function URL. Empty = no CORS (server-to-server clients only)."
  type        = list(string)
  default     = []
}

variable "log_retention_days" {
  description = "CloudWatch log retention."
  type        = number
  default     = 14
}
