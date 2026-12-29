# Accuracy on real AWS

6 of 6 planted problems found, 0 of 5 look-alikes flagged. Measured on 29 December 2026 in a Terraform lab in `ap-south-1`, with lab thresholds.

| Planted | Check | Expected a month | Found |
|---|---|---|---|
| 8 GB gp3 disk, unattached | EBS-001 | $0.73 | $0.73 |
| 10 GB gp2 disk on the busy server | EBS-002 | $0.23 | $0.23 |
| Snapshot of a deleted 1 GB disk | EBS-003 | $0.05 | $0.05 |
| Stopped t3.micro with an 8 GB disk | EC2-001 | $0.73 | $0.73 |
| Idle t3.micro | EC2-002 | $8.18 | $8.18 |
| Elastic IP, not attached | NET-001 | $3.65 | $3.65 |

| Look-alike | Must stay quiet because | Result |
|---|---|---|
| Unattached 1 GB gp3 disk | tagged `spendsweep-ignore=true` | quiet |
| gp3 root disk of the busy server | attached | quiet |
| Snapshot behind an image | the image needs it | quiet |
| Busy t3.micro | CPU is above 5% | quiet |
| Elastic IP on the busy server | in use | quiet |

Prices: AWS price list and built-in list, December 2026. Snapshots are priced at their full size, so that amount is an upper limit.

`make lab-report` writes this file.
