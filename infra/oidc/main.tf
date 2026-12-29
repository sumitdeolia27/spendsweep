# Lets AWS trust GitHub's sign-in, for one branch of one repo. No key is stored anywhere.
# infra/roles reads the outputs and adds the trust to the scanner role, never to the fixer role.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
  }
}

provider "aws" {
  region = "ap-south-1"
  default_tags {
    tags = { project = "spendsweep" }
  }
}

variable "subject" {
  description = "The only repo and branch that may sign in, with GitHub's numeric IDs"
  type        = string

  validation {
    condition     = can(regex("^repo:[\\w.-]+@\\d+/[\\w.-]+@\\d+:ref:refs/heads/[\\w./-]+$", var.subject))
    error_message = "Must look like repo:owner@1/name@2:ref:refs/heads/main, without wildcards."
  }
}

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

output "provider_arn" {
  value = aws_iam_openid_connect_provider.github.arn
}

output "subject" {
  value = var.subject
}
