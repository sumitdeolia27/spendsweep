# A small web server, for the plan check on GitHub (SPEC.md section 13.1). It is never built.
# The keys are fake and the plan does not contact AWS.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
  }
}

variable "wasteful" {
  description = "Plan the version that the check must refuse"
  type        = bool
  default     = false
}

locals {
  disk = var.wasteful ? "gp2" : "gp3"
  tags = var.wasteful ? null : { project = "example" }
}

provider "aws" {
  region                      = "ap-south-1"
  access_key                  = "fake"
  secret_key                  = "fake"
  skip_credentials_validation = true
  skip_metadata_api_check     = true
  skip_requesting_account_id  = true
}

resource "aws_instance" "web" {
  ami           = "ami-00000000000000000"
  instance_type = var.wasteful ? "m5.xlarge" : "t3.small"
  tags          = local.tags

  root_block_device {
    volume_type = local.disk
    volume_size = 20
  }
}

resource "aws_ebs_volume" "data" {
  availability_zone = "ap-south-1a"
  type              = local.disk
  size              = 50
  tags              = local.tags
}

resource "aws_eip" "web" {
  domain   = "vpc"
  instance = aws_instance.web.id
  tags     = local.tags
}
