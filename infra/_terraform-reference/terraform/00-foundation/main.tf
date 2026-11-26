data "aws_caller_identity" "current" {}

# ---------------------------------------------------------------------------
# Budgets first. Nothing else gets created until spend is observable.
#
# The non-obvious part: AWS Budgets defaults `IncludeCredit` to true, which
# means credits are netted off and a fully credit-covered project reports ~$0
# spend. A budget left on that default stays silent right up until the credits
# are gone and real charges start. Both budgets here set include_credit = false
# so they track GROSS spend — the number that actually eats the grant.
# ---------------------------------------------------------------------------

# Rate limit: how fast the grant is allowed to burn.
resource "aws_budgets_budget" "monthly" {
  name         = "${var.name_prefix}-monthly-burn"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_types {
    # Only these two differ from AWS's defaults.
    include_credit = false
    include_refund = false
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 50
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 80
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_alert_email]
  }

  # Forecast warning is the one that gives you time to react.
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.budget_alert_email]
  }
}

# Hard constraint: the whole grant. ANNUALLY is the longest period Budgets
# offers, so this is a 12-month proxy for "lifetime" — fine for a project
# measured in weeks, and it resets in January if the lab outlives that.
resource "aws_budgets_budget" "credit_grant" {
  name         = "${var.name_prefix}-credit-grant"
  budget_type  = "COST"
  limit_amount = tostring(var.credit_grant_usd)
  limit_unit   = "USD"
  time_unit    = "ANNUALLY"

  cost_types {
    # Only these two differ from AWS's defaults.
    include_credit = false
    include_refund = false
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 50
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_alert_email]
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = var.kill_switch_threshold_pct
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.budget_alert_email]
  }
}

# ---------------------------------------------------------------------------
# Kill switch: at kill_switch_threshold_pct of the grant, AWS Budgets attaches
# a deny policy to the named roles. Email alerts do not stop a runaway loop at
# 2am; this does. Opt in by setting kill_switch_role_names.
# ---------------------------------------------------------------------------

locals {
  kill_switch_enabled = length(var.kill_switch_role_names) > 0
}

data "aws_iam_policy_document" "budget_deny" {
  statement {
    sid    = "DenyExpensiveActions"
    effect = "Deny"

    # Inference and vector search are the only things here that scale with use.
    # S3/CloudWatch reads stay allowed so the lab is still inspectable after
    # the switch trips.
    actions = [
      "bedrock:InvokeModel",
      "bedrock:InvokeModelWithResponseStream",
      "bedrock:Converse",
      "bedrock:ConverseStream",
      "bedrock:Retrieve",
      "bedrock:RetrieveAndGenerate",
      "bedrock:StartIngestionJob",
      "textract:*",
      "s3vectors:QueryVectors",
      "s3vectors:PutVectors",
    ]

    resources = ["*"]
  }
}

resource "aws_iam_policy" "budget_deny" {
  count = local.kill_switch_enabled ? 1 : 0

  name        = "${var.name_prefix}-budget-kill-switch"
  description = "Attached by AWS Budgets when project spend nears the credit grant."
  policy      = data.aws_iam_policy_document.budget_deny.json
}

data "aws_iam_policy_document" "budgets_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["budgets.amazonaws.com"]
    }

    # Confused-deputy guard: only this account's budgets may assume the role.
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_iam_role" "budget_action" {
  count = local.kill_switch_enabled ? 1 : 0

  name               = "${var.name_prefix}-budget-action"
  assume_role_policy = data.aws_iam_policy_document.budgets_assume.json
}

data "aws_iam_policy_document" "budget_action" {
  statement {
    effect = "Allow"

    actions = [
      "iam:AttachRolePolicy",
      "iam:DetachRolePolicy",
    ]

    resources = [
      for name in var.kill_switch_role_names :
      "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/${name}"
    ]
  }
}

resource "aws_iam_role_policy" "budget_action" {
  count = local.kill_switch_enabled ? 1 : 0

  name   = "attach-kill-switch"
  role   = aws_iam_role.budget_action[0].id
  policy = data.aws_iam_policy_document.budget_action.json
}

resource "aws_budgets_budget_action" "kill_switch" {
  count = local.kill_switch_enabled ? 1 : 0

  budget_name        = aws_budgets_budget.credit_grant.name
  action_type        = "APPLY_IAM_POLICY"
  approval_model     = "AUTOMATIC"
  notification_type  = "ACTUAL"
  execution_role_arn = aws_iam_role.budget_action[0].arn

  action_threshold {
    action_threshold_type  = "PERCENTAGE"
    action_threshold_value = var.kill_switch_threshold_pct
  }

  definition {
    iam_action_definition {
      policy_arn = aws_iam_policy.budget_deny[0].arn
      roles      = var.kill_switch_role_names
    }
  }

  subscriber {
    address           = var.budget_alert_email
    subscription_type = "EMAIL"
  }
}

# ---------------------------------------------------------------------------
# Customer-managed KMS key. Everything in the project encrypts with this one
# key so a single key policy is the audit surface.
# ---------------------------------------------------------------------------

resource "aws_kms_key" "main" {
  description             = "${var.name_prefix} project data encryption"
  enable_key_rotation     = true
  deletion_window_in_days = 7
}

resource "aws_kms_alias" "main" {
  name          = "alias/${var.name_prefix}"
  target_key_id = aws_kms_key.main.key_id
}

# A CMEK on a CloudWatch log group only works if the Logs service principal is
# allowed to use the key. Without this statement the log group creation fails.
data "aws_iam_policy_document" "kms" {
  statement {
    sid    = "AccountRoot"
    effect = "Allow"

    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }

    actions   = ["kms:*"]
    resources = ["*"]
  }

  statement {
    sid    = "CloudWatchLogs"
    effect = "Allow"

    principals {
      type        = "Service"
      identifiers = ["logs.${var.region}.amazonaws.com"]
    }

    actions = [
      "kms:Encrypt*",
      "kms:Decrypt*",
      "kms:ReEncrypt*",
      "kms:GenerateDataKey*",
      "kms:Describe*",
    ]

    resources = ["*"]

    # Scope the grant to this account's log groups only, so the key cannot be
    # used by Logs on behalf of any other resource.
    condition {
      test     = "ArnLike"
      variable = "kms:EncryptionContext:aws:logs:arn"
      values   = ["arn:aws:logs:${var.region}:${data.aws_caller_identity.current.account_id}:log-group:*"]
    }
  }
}

resource "aws_kms_key_policy" "main" {
  key_id = aws_kms_key.main.id
  policy = data.aws_iam_policy_document.kms.json
}

# ---------------------------------------------------------------------------
# Raw document bucket: SEC filings land here, the Knowledge Base reads from here.
# ---------------------------------------------------------------------------

resource "aws_s3_bucket" "docs" {
  bucket = "${var.name_prefix}-docs-${data.aws_caller_identity.current.account_id}"
}

resource "aws_s3_bucket_public_access_block" "docs" {
  bucket                  = aws_s3_bucket.docs.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "docs" {
  bucket = aws_s3_bucket.docs.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "docs" {
  bucket = aws_s3_bucket.docs.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm     = "aws:kms"
      kms_master_key_id = aws_kms_key.main.arn
    }
    # Cuts KMS API calls (and cost) by reusing one data key per prefix.
    bucket_key_enabled = true
  }
}

# Encryption-at-rest defaults do not stop a caller from writing with a different
# key or over plain HTTP. These two statements do.
data "aws_iam_policy_document" "docs" {
  statement {
    sid    = "DenyInsecureTransport"
    effect = "Deny"

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    actions   = ["s3:*"]
    resources = [aws_s3_bucket.docs.arn, "${aws_s3_bucket.docs.arn}/*"]

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }

  statement {
    sid    = "DenyWrongKmsKey"
    effect = "Deny"

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.docs.arn}/*"]

    condition {
      test     = "StringNotEquals"
      variable = "s3:x-amz-server-side-encryption-aws-kms-key-id"
      values   = [aws_kms_key.main.arn]
    }
  }
}

resource "aws_s3_bucket_policy" "docs" {
  bucket = aws_s3_bucket.docs.id
  policy = data.aws_iam_policy_document.docs.json

  depends_on = [aws_s3_bucket_public_access_block.docs]
}

# ---------------------------------------------------------------------------
# Bedrock model invocation logging. Turned on before the first inference call,
# so there is an audit trail of every prompt and completion from the start.
# ---------------------------------------------------------------------------

resource "aws_cloudwatch_log_group" "bedrock" {
  name              = "/aws/bedrock/${var.name_prefix}/invocations"
  retention_in_days = 30
  kms_key_id        = aws_kms_key.main.arn
}
