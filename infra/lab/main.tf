# Waste and look-alikes on real AWS (SPEC.md, Phase 6). About ₹4 an hour: destroy it the same day.
# Use scripts/lab.sh. It also makes the snapshots, and removes what Terraform does not know about.

terraform {
  required_version = ">= 1.10"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.75"
    }
  }
}

variable "enable_costly" {
  description = "Also make a NAT gateway and a load balancer, for about ₹10 more an hour"
  type        = bool
  default     = false
}

variable "lab_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9a-f]{32}$", var.lab_id))
    error_message = "Use the saved lab identifier."
  }
}

variable "expected_account" {
  type = string
}

locals {
  region = "ap-south-1"
  zone   = "ap-south-1a"
  lab    = { project = "spendsweep-lab", spendsweep-lab-id = var.lab_id }
  fix_ok = { spendsweep-fix = "allow" }
}

provider "aws" {
  region              = local.region
  allowed_account_ids = [var.expected_account]
  default_tags {
    tags = local.lab
  }
}

# Network: the busy server can reach the internet, the others cannot

resource "aws_vpc" "lab" {
  cidr_block = "10.20.0.0/24"
  tags       = { Name = "lab" }
}

resource "aws_subnet" "public" {
  vpc_id            = aws_vpc.lab.id
  cidr_block        = "10.20.0.0/26"
  availability_zone = local.zone
  tags              = { Name = "public" }
}

resource "aws_subnet" "private" {
  vpc_id            = aws_vpc.lab.id
  cidr_block        = "10.20.0.64/26"
  availability_zone = local.zone
  tags              = { Name = "private" }
}

resource "aws_internet_gateway" "lab" {
  vpc_id = aws_vpc.lab.id
  tags   = { Name = "lab" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.lab.id
  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.lab.id
  }
  tags = { Name = "public" }
}

resource "aws_route_table_association" "public" {
  subnet_id      = aws_subnet.public.id
  route_table_id = aws_route_table.public.id
}

# Nobody can connect to the busy server.
resource "aws_security_group" "busy" {
  name        = "busy"
  description = "Out only"
  vpc_id      = aws_vpc.lab.id
}

resource "aws_vpc_security_group_egress_rule" "busy_out" {
  security_group_id = aws_security_group.busy.id
  ip_protocol       = "-1"
  cidr_ipv4         = "0.0.0.0/0"
}

# SSH to the idle server goes through this endpoint, so it needs no public address.
resource "aws_security_group" "door" {
  name        = "door"
  description = "The Instance Connect Endpoint"
  vpc_id      = aws_vpc.lab.id
}

resource "aws_security_group" "quiet" {
  name        = "quiet"
  description = "SSH from the endpoint only"
  vpc_id      = aws_vpc.lab.id
}

resource "aws_vpc_security_group_egress_rule" "door_to_quiet" {
  security_group_id            = aws_security_group.door.id
  referenced_security_group_id = aws_security_group.quiet.id
  ip_protocol                  = "tcp"
  from_port                    = 22
  to_port                      = 22
}

resource "aws_vpc_security_group_ingress_rule" "quiet_from_door" {
  security_group_id            = aws_security_group.quiet.id
  referenced_security_group_id = aws_security_group.door.id
  ip_protocol                  = "tcp"
  from_port                    = 22
  to_port                      = 22
}

resource "aws_ec2_instance_connect_endpoint" "door" {
  subnet_id          = aws_subnet.private.id
  security_group_ids = [aws_security_group.door.id]
  preserve_client_ip = false
  tags               = { Name = "door" }
}

# Servers

data "aws_ssm_parameter" "amazon_linux" {
  name = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
}

locals {
  servers = {
    idle    = { subnet = aws_subnet.private.id, group = aws_security_group.quiet.id, tags = local.fix_ok }
    stopped = { subnet = aws_subnet.private.id, group = aws_security_group.quiet.id, tags = {} }
    busy    = { subnet = aws_subnet.public.id, group = aws_security_group.busy.id, tags = {} }
  }
}

resource "aws_instance" "server" {
  for_each = local.servers

  ami                    = data.aws_ssm_parameter.amazon_linux.insecure_value
  instance_type          = "t3.micro"
  subnet_id              = each.value.subnet
  vpc_security_group_ids = [each.value.group]
  user_data              = each.key == "busy" ? file("${path.module}/busy.sh") : null

  # T3 defaults to unlimited, which can bill extra for constant load.
  credit_specification {
    cpu_credits = "standard"
  }

  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    encrypted   = true
    volume_type = "gp3"
    volume_size = 8
    tags        = merge(local.lab, { Name = "${each.key}-root" })
  }

  tags = merge({ Name = each.key }, each.value.tags)
}

resource "aws_ec2_instance_state" "stopped" {
  instance_id = aws_instance.server["stopped"].id
  state       = "stopped"
}

# Disks

resource "aws_ebs_volume" "unattached" {
  encrypted         = true
  availability_zone = local.zone
  type              = "gp3"
  size              = 8
  tags              = merge({ Name = "unattached" }, local.fix_ok)
}

resource "aws_ebs_volume" "ignored" {
  encrypted         = true
  availability_zone = local.zone
  type              = "gp3"
  size              = 1
  tags              = { Name = "ignored", spendsweep-ignore = "true" }
}

resource "aws_ebs_volume" "old_type" {
  encrypted         = true
  availability_zone = local.zone
  type              = "gp2"
  size              = 10
  tags              = merge({ Name = "old-type" }, local.fix_ok)
}

resource "aws_volume_attachment" "old_type" {
  device_name = "/dev/sdf"
  volume_id   = aws_ebs_volume.old_type.id
  instance_id = aws_instance.server["busy"].id
}

# Addresses

resource "aws_eip" "unused" {
  domain = "vpc"
  tags   = merge({ Name = "unused-ip" }, local.fix_ok)
}

resource "aws_eip" "used" {
  domain     = "vpc"
  instance   = aws_instance.server["busy"].id
  tags       = { Name = "used-ip" }
  depends_on = [aws_internet_gateway.lab]
}

# What the report compares with a scan. scripts/lab.py adds the two snapshots.
output "planted" {
  value = merge(
    {
      unattached = aws_ebs_volume.unattached.id
      ignored    = aws_ebs_volume.ignored.id
      old-type   = aws_ebs_volume.old_type.id
      busy-root  = aws_instance.server["busy"].root_block_device[0].volume_id
      idle       = aws_instance.server["idle"].id
      stopped    = aws_instance.server["stopped"].id
      busy       = aws_instance.server["busy"].id
      unused-ip  = aws_eip.unused.allocation_id
      used-ip    = aws_eip.used.allocation_id
    },
    var.enable_costly ? {
      quiet-nat = aws_nat_gateway.quiet[0].id
      empty-lb  = aws_lb.empty[0].name
    } : {}
  )
}
