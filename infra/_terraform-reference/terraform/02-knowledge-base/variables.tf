variable "region" {
  type    = string
  default = "us-east-2"
}

variable "name_prefix" {
  type    = string
  default = "aichat"
}

variable "embedding_model_id" {
  description = <<-EOT
    Embedding model for the Knowledge Base. Titan Text Embeddings V2 is the cheap
    default. Its output dimension MUST equal var.vector_dimension — a mismatch is
    accepted at create time and fails at ingestion.
  EOT
  type        = string
  default     = "amazon.titan-embed-text-v2:0"
}

variable "vector_dimension" {
  description = "Must match the embedding model's output dimension (Titan v2 = 1024)."
  type        = number
  default     = 1024
}

variable "chunk_max_tokens" {
  description = "Knowledge Base fixed-size chunk ceiling. Phase 6 sweeps this."
  type        = number
  default     = 512
}

variable "chunk_overlap_pct" {
  type    = number
  default = 20
}
