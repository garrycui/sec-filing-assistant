variable "region" {
  # us-east-2 is not a preference: the sandbox's service control policy only
  # permits s3vectors, Bedrock Knowledge Bases and Textract in this region.
  # The same calls are explicitly denied in us-east-1.
  description = "AWS region. Fixed to us-east-2 by the account's SCP."
  type        = string
  default     = "us-east-2"
}

variable "name_prefix" {
  description = "Prefix for all resource names."
  type        = string
  default     = "aichat"
}

variable "budget_alert_email" {
  description = "Email that receives budget alerts. No default on purpose."
  type        = string
}

# ---------------------------------------------------------------------------
# This project is funded by a fixed $100 AWS credit grant, not by a monthly
# allowance. That makes the lifetime number the real constraint and the
# monthly number just a rate limit on burning through it.
# ---------------------------------------------------------------------------

variable "credit_grant_usd" {
  description = "Total AWS credit available for the whole project. Never exceed this."
  type        = number
  default     = 100
}

variable "monthly_budget_usd" {
  description = "Monthly burn rate ceiling. credit_grant_usd / this = months of runway."
  type        = number
  default     = 20
}

variable "kill_switch_role_names" {
  description = <<-EOT
    IAM role names that get a deny-expensive-actions policy attached automatically
    when lifetime spend crosses the kill-switch threshold. Leave empty to skip the
    kill switch entirely. Use the role you actually call AWS with.
  EOT
  type        = list(string)
  default     = []
}

variable "kill_switch_threshold_pct" {
  description = "Percent of credit_grant_usd at which the deny policy is attached."
  type        = number
  default     = 85
}
