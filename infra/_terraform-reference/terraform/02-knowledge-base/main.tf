data "aws_caller_identity" "current" {}

locals {
  account_id   = data.aws_caller_identity.current.account_id
  docs_bucket  = data.terraform_remote_state.foundation.outputs.docs_bucket
  kms_key_arn  = data.terraform_remote_state.foundation.outputs.kms_key_arn
  docs_arn     = "arn:aws:s3:::${local.docs_bucket}"
  embed_arn    = "arn:aws:bedrock:${var.region}::foundation-model/${var.embedding_model_id}"
}

# ---------------------------------------------------------------------------
# Vector store. S3 Vectors has no idle floor — see
# wiki/decisions/0001-vector-store.md for the $350/month alternative we avoided.
# ---------------------------------------------------------------------------

resource "aws_s3vectors_vector_bucket" "main" {
  vector_bucket_name = "${var.name_prefix}-vectors-${local.account_id}"
}

resource "aws_s3vectors_index" "filings" {
  vector_bucket_name = aws_s3vectors_vector_bucket.main.vector_bucket_name
  index_name         = "filings"

  data_type       = "float32"
  dimension       = var.vector_dimension
  distance_metric = "cosine"

  metadata_configuration {
    # Filterable metadata is what makes tenant isolation enforceable at the
    # store, not just in the prompt. Everything we filter on must be listed
    # as NON-filterable's complement — i.e. omitted from this list.
    #
    # The chunk text itself is large and never filtered on, so mark it
    # non-filterable to keep it out of the filter index.
    non_filterable_metadata_keys = ["AMAZON_BEDROCK_TEXT"]
  }
}

# ---------------------------------------------------------------------------
# Role the Knowledge Base assumes to read S3 and write vectors.
# ---------------------------------------------------------------------------

data "aws_iam_policy_document" "kb_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["bedrock.amazonaws.com"]
    }

    # Both conditions together are the documented confused-deputy guard for
    # Bedrock service roles: right account, and a knowledge base in it.
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }

    condition {
      test     = "ArnLike"
      variable = "aws:SourceArn"
      values   = ["arn:aws:bedrock:${var.region}:${local.account_id}:knowledge-base/*"]
    }
  }
}

resource "aws_iam_role" "kb" {
  # Bedrock requires the role name to start with this prefix for console
  # visibility; keeping it also avoids a surprise when managing the KB by hand.
  name               = "AmazonBedrockExecutionRoleForKnowledgeBase_${var.name_prefix}"
  assume_role_policy = data.aws_iam_policy_document.kb_assume.json
}

data "aws_iam_policy_document" "kb" {
  statement {
    sid     = "ReadFilings"
    effect  = "Allow"
    actions = ["s3:GetObject", "s3:ListBucket"]

    resources = [local.docs_arn, "${local.docs_arn}/*"]

    # Belt and braces: even if the bucket is shared later, this role can only
    # read objects it was pointed at from an identity in this account.
    condition {
      test     = "StringEquals"
      variable = "aws:ResourceAccount"
      values   = [local.account_id]
    }
  }

  statement {
    sid     = "DecryptFilings"
    effect  = "Allow"
    actions = ["kms:Decrypt"]

    resources = [local.kms_key_arn]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${var.region}.amazonaws.com"]
    }
  }

  statement {
    sid     = "Embed"
    effect  = "Allow"
    actions = ["bedrock:InvokeModel"]

    # Scoped to the embedding model only. This role must never be able to call
    # a chat model — that is the orchestrator's job, with its own role.
    resources = [local.embed_arn]
  }

  statement {
    sid    = "WriteVectors"
    effect = "Allow"

    actions = [
      "s3vectors:GetIndex",
      "s3vectors:PutVectors",
      "s3vectors:GetVectors",
      "s3vectors:QueryVectors",
      "s3vectors:ListVectors",
      "s3vectors:DeleteVectors",
    ]

    resources = [aws_s3vectors_index.filings.arn]
  }
}

resource "aws_iam_role_policy" "kb" {
  name   = "kb-access"
  role   = aws_iam_role.kb.id
  policy = data.aws_iam_policy_document.kb.json
}

# ---------------------------------------------------------------------------
# Knowledge Base + its S3 data source.
# ---------------------------------------------------------------------------

resource "aws_bedrockagent_knowledge_base" "filings" {
  name     = "${var.name_prefix}-filings"
  role_arn = aws_iam_role.kb.arn

  knowledge_base_configuration {
    type = "VECTOR"

    vector_knowledge_base_configuration {
      embedding_model_arn = local.embed_arn
    }
  }

  storage_configuration {
    type = "S3_VECTORS"

    s3_vectors_configuration {
      index_arn = aws_s3vectors_index.filings.arn
    }
  }

  # The role policy must exist before the KB validates it, and Terraform does
  # not infer that ordering from the role ARN reference alone.
  depends_on = [aws_iam_role_policy.kb]
}

resource "aws_bedrockagent_data_source" "filings" {
  knowledge_base_id = aws_bedrockagent_knowledge_base.filings.id
  name              = "s3-filings"

  # Deleting the data source should not silently orphan the vectors.
  data_deletion_policy = "DELETE"

  data_source_configuration {
    type = "S3"

    s3_configuration {
      bucket_arn         = local.docs_arn
      inclusion_prefixes = ["filings/"]
    }
  }

  vector_ingestion_configuration {
    chunking_configuration {
      # scripts/ingest.py already split on Item boundaries, so this chunker
      # only subdivides within a section and can never merge two of them.
      chunking_strategy = "FIXED_SIZE"

      fixed_size_chunking_configuration {
        max_tokens         = var.chunk_max_tokens
        overlap_percentage = var.chunk_overlap_pct
      }
    }
  }
}
