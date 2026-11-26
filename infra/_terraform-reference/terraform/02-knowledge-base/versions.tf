terraform {
  required_version = ">= 1.9"

  required_providers {
    aws = {
      # S3 Vectors resources and the S3_VECTORS knowledge-base storage type are
      # recent additions. If `terraform plan` reports an unknown resource type or
      # argument, bump this constraint rather than falling back to OpenSearch —
      # see wiki/decisions/0001-vector-store.md for why that fallback is off limits.
      source  = "hashicorp/aws"
      version = "~> 6.27"
    }
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      Project   = "aws-ai-chatbot-lab"
      ManagedBy = "terraform"
    }
  }
}

# Phase 0 holds the bucket and the CMK. Reading its state keeps the two layers
# composed without copying ARNs between tfvars files by hand.
data "terraform_remote_state" "foundation" {
  backend = "local"

  config = {
    path = "../00-foundation/terraform.tfstate"
  }
}
