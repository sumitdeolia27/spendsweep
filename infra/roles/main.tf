# The two roles from SPEC.md section 7.3. They cost nothing, so `lab.sh down` keeps them.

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

data "aws_caller_identity" "me" {}

# The role behind a session, or the user itself
data "aws_iam_session_context" "me" {
  arn = data.aws_caller_identity.me.arn
}

data "aws_iam_policy_document" "only_me" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = [data.aws_iam_session_context.me.issuer_arn]
    }
  }

  lifecycle {
    precondition {
      condition     = !endswith(data.aws_caller_identity.me.arn, ":root")
      error_message = "Sign in as an IAM user. Root cannot switch into these roles."
    }
  }
}

# Written by `nightly.sh on`. Without it, or after `nightly.sh off`, GitHub is not trusted.
data "terraform_remote_state" "oidc" {
  count   = fileexists("${path.module}/../oidc/terraform.tfstate") ? 1 : 0
  backend = "local"
  config  = { path = "${path.module}/../oidc/terraform.tfstate" }
}

locals {
  github = [for state in data.terraform_remote_state.oidc : state.outputs if can(state.outputs.subject)]
}

data "aws_iam_policy_document" "me_and_github" {
  source_policy_documents = [data.aws_iam_policy_document.only_me.json]

  dynamic "statement" {
    for_each = local.github
    content {
      actions = ["sts:AssumeRoleWithWebIdentity"]
      principals {
        type        = "Federated"
        identifiers = [statement.value.provider_arn]
      }
      condition {
        test     = "StringEquals"
        variable = "token.actions.githubusercontent.com:aud"
        values   = ["sts.amazonaws.com"]
      }
      condition {
        test     = "StringEquals"
        variable = "token.actions.githubusercontent.com:sub"
        values   = [statement.value.subject]
      }
    }
  }
}

resource "aws_iam_policy" "scanner" {
  name   = "spendsweep-scanner"
  policy = file("${path.module}/scanner.json")
}

resource "aws_iam_policy" "fixer" {
  name   = "spendsweep-fixer"
  policy = file("${path.module}/fixer.json")
}

resource "aws_iam_role" "scanner" {
  name               = "spendsweep-scanner"
  assume_role_policy = data.aws_iam_policy_document.me_and_github.json
}

resource "aws_iam_role" "fixer" {
  name               = "spendsweep-fixer"
  assume_role_policy = data.aws_iam_policy_document.only_me.json
}

resource "aws_iam_role_policy_attachment" "scanner_reads" {
  role       = aws_iam_role.scanner.name
  policy_arn = aws_iam_policy.scanner.arn
}

# The guards read before they act.
resource "aws_iam_role_policy_attachment" "fixer_reads" {
  role       = aws_iam_role.fixer.name
  policy_arn = aws_iam_policy.scanner.arn
}

resource "aws_iam_role_policy_attachment" "fixer_changes" {
  role       = aws_iam_role.fixer.name
  policy_arn = aws_iam_policy.fixer.arn
}

output "account_id" {
  value = data.aws_caller_identity.me.account_id
}

output "scanner_role_arn" {
  value = aws_iam_role.scanner.arn
}

output "fixer_role_arn" {
  value = aws_iam_role.fixer.arn
}
