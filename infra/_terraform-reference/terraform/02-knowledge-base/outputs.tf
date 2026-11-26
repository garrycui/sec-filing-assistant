output "knowledge_base_id" {
  description = "Put this in .env as KNOWLEDGE_BASE_ID."
  value       = aws_bedrockagent_knowledge_base.filings.id
}

output "data_source_id" {
  description = "Needed to kick off an ingestion job after uploading documents."
  value       = aws_bedrockagent_data_source.filings.data_source_id
}

output "vector_index_arn" {
  value = aws_s3vectors_index.filings.arn
}

output "start_ingestion_command" {
  description = "Run after scripts/ingest.py to index the uploaded documents."
  value = join(" ", [
    "aws bedrock-agent start-ingestion-job",
    "--knowledge-base-id ${aws_bedrockagent_knowledge_base.filings.id}",
    "--data-source-id ${aws_bedrockagent_data_source.filings.data_source_id}",
    "--region ${var.region}",
  ])
}
