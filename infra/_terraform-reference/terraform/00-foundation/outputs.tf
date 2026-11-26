output "docs_bucket" {
  description = "S3 bucket the Knowledge Base will read filings from."
  value       = aws_s3_bucket.docs.id
}

output "kms_key_arn" {
  description = "Project CMK, reused by every later phase."
  value       = aws_kms_key.main.arn
}

output "bedrock_log_group" {
  description = "Attach this to Bedrock model invocation logging in the console or Phase 7 IaC."
  value       = aws_cloudwatch_log_group.bedrock.name
}
