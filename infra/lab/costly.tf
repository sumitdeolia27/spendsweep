# Only with enable_costly = true

resource "aws_eip" "nat" {
  count  = var.enable_costly ? 1 : 0
  domain = "vpc"
  tags   = { Name = "nat-ip" }
}

resource "aws_nat_gateway" "quiet" {
  count         = var.enable_costly ? 1 : 0
  allocation_id = aws_eip.nat[0].allocation_id
  subnet_id     = aws_subnet.public.id
  tags          = { Name = "quiet-nat" }
  depends_on    = [aws_internet_gateway.lab]
}

# An application load balancer needs two zones.
resource "aws_subnet" "second_zone" {
  count             = var.enable_costly ? 1 : 0
  vpc_id            = aws_vpc.lab.id
  cidr_block        = "10.20.0.128/26"
  availability_zone = "ap-south-1b"
  tags              = { Name = "second-zone" }
}

resource "aws_lb" "empty" {
  count              = var.enable_costly ? 1 : 0
  name               = "spendsweep-lab-empty"
  internal           = true # no public addresses to pay for
  load_balancer_type = "application"
  subnets            = [aws_subnet.private.id, aws_subnet.second_zone[0].id]
}
