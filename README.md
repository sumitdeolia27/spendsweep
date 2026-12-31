# SpendSweep

SpendSweep finds AWS resources that cost money and do nothing, shows what each one costs a month,
and removes it safely after you approve.

![The dashboard: 8 problems waste up to $72.84 a month](docs/dashboard.png)

## Try it

It runs on a mock AWS on your own computer. It costs nothing and needs no AWS account.

You need Ubuntu on an Intel or AMD computer. On Windows, run `wsl --install -d Ubuntu-24.04` in
PowerShell first, and do the rest in the Ubuntu window. Once, install the tools:

```bash
sudo apt update && sudo apt install -y make git curl xz-utils
curl -LsSf https://astral.sh/uv/install.sh | sh
```

Then:

```bash
git clone https://github.com/sumitdeolia27/spendsweep && cd spendsweep
make setup
make demo
```

`make setup` downloads Python, Node and the locked packages into your home folder. `make demo`
plants waste in the mock, scans it, and ends like this:

```text
8 problems, up to $72.84 a month. 8 of 8 checks ran. Prices: built-in list, December 2026.
```

`make dashboard` shows the same in the browser, at http://127.0.0.1:8787.

## What it finds

| Problem | Fix |
|---|---|
| Disk that no server uses | back up, then delete |
| Old gp2 disk that would be cheaper as gp3 | change the type |
| Idle server | stop |
| Elastic IP not in use | release |
| Leftover snapshot | report only |
| Stopped server that still pays for disks | report only |
| NAT gateway with no traffic | report only |
| Load balancer with nothing behind it | report only |

## Stop waste before it is built

`spendsweep plan` reads a Terraform plan and says what it would waste, before anything exists. It
needs no AWS sign-in. This is the wasteful version of [a small example](examples/terraform/main.tf):

```text
CHECK     RESOURCE             PROBLEM
PLAN-001  aws_ebs_volume.data  gp2 disk: $1.14 less a month as gp3
PLAN-001  aws_instance.web     gp2 first disk: $0.46 less a month as gp3
PLAN-002  aws_ebs_volume.data  no tags
PLAN-002  aws_eip.web          no tags
PLAN-002  aws_instance.web     no tags

CHANGE    RESOURCE              USD/MONTH
create    aws_instance.web        +149.74
create    aws_ebs_volume.data       +5.70
create    aws_eip.web               +3.65

5 problems. This plan: $159.09 a month more. Prices: built-in list, December 2026.
```

[Put it on your pull requests](docs/plan-check.md), where it turns the check red.

## How accurate it is

A Terraform lab planted waste, and things that only look like waste, in a real AWS account in
Mumbai. SpendSweep found **6 of 6** planted problems and flagged **0 of 5** look-alikes.

| Planted | Expected a month | Found |
|---|---|---|
| 8 GB gp3 disk, unattached | $0.73 | $0.73 |
| 10 GB gp2 disk on the busy server | $0.23 | $0.23 |
| Snapshot of a deleted 1 GB disk | $0.05 | $0.05 |
| Stopped t3.micro with an 8 GB disk | $0.73 | $0.73 |
| Idle t3.micro | $8.18 | $8.18 |
| Elastic IP, not attached | $3.65 | $3.65 |

[The full table](docs/accuracy.md) has the look-alikes too. The NAT gateway and load balancer checks
were tested on the mock only, because those two cost more to plant.

## How it works

![AWS is read, checked, remembered and shown. A fix passes the guards, your approval and a backup.](docs/architecture.svg)

| Part | Where |
|---|---|
| Reads AWS | [`aws.py`](src/spendsweep/aws.py), [`inventory.py`](src/spendsweep/inventory.py) |
| The eight checks | [`rules/`](src/spendsweep/rules), one file each. They never talk to AWS |
| Prices | [`prices.py`](src/spendsweep/prices.py) |
| History, in SQLite | [`store.py`](src/spendsweep/store.py) |
| Guards, fixes and undo | [`fix/`](src/spendsweep/fix), the only code that changes AWS |
| Dashboard | [`dashboard/`](dashboard/src) in React and TypeScript, [`web/`](src/spendsweep/web) for its data |

Why it is built this way: [SQLite](docs/decisions/0003-sqlite.md) ·
[two roles](docs/decisions/0004-two-roles.md) ·
[matching gp2 speed](docs/decisions/0005-gp2-speed.md) ·
[React](docs/decisions/0002-react.md). [SPEC.md](SPEC.md) describes everything in detail.

## How a fix is kept safe

- Every fix is a dry run until you add `--apply` and type the full resource ID.
- It works only in accounts you list and on resources you tagged `spendsweep-fix=allow`.
- It reads the resource again first. If anything changed since the scan, it refuses.
- Disk deletion requires an encrypted source, a completed encrypted backup and a successful test
  restore with the original KMS key. The temporary disk incurs storage charges.
- `spendsweep undo` brings it back. The exception is a released Elastic IP: somebody else may
  already have it.
- Set `scanner_role_arn` for read-only scans. For fixes, undo and pruning, set a separate
  `fixer_role_arn` and list its account in `allowed_account_ids`. SpendSweep verifies the STS
  identity. Apply the updated [fixer policy](infra/roles/fixer.json) before using real resources.
- A check that could not run is shown as failed, never as "no waste".

## Use it on your own AWS account

Install the AWS command with `bash scripts/install-aws.sh`. Then `aws login` and
`uv run spendsweep scan`. A scan only reads.

It looks at Mumbai (`ap-south-1`). For another region add `--region`, or make a `spendsweep.toml`;
[SPEC.md](SPEC.md#8-commands-and-settings) lists every setting, and the account list that fixes need.

- [A scan every night on GitHub, with an email or Slack message](docs/nightly.md), without a stored
  AWS key
- [Something failed, or you want to undo a fix or remove everything](docs/runbook.md)

## What it does not do

- Several accounts at once, Azure or Google Cloud.
- Suggest smaller servers or discount plans.
- Fix anything without a person.
- See your real bill. It uses list prices, before tax, credits and discounts.

AWS has its own tool for this, Compute Optimizer. It is good, and it can also back up and delete
unattached disks. Its list of idle resources has no Elastic IPs, old snapshots or empty load
balancers. The other reason for SpendSweep is learning how such a tool works.

## What the lab costs

[The lab](docs/lab.md) costs about ₹4 an hour, or ₹13 for three hours. **Forgotten for a month it
costs ₹3,100**, so `make lab-down` deletes it and proves that nothing is left.

## Docker and Kubernetes

```bash
make image        # build the image
make image-test   # scan the mock with it, on a read-only file system
make kind-up      # a small cluster on this computer, with a scan of the mock every night
make kind-demo    # plant fresh waste and scan it now
make kind-down    # delete the cluster and its data
```

These need Docker. The cluster also needs [kind](https://kind.sigs.k8s.io/), kubectl and jq, which
`bash scripts/install-kind.sh` installs on Ubuntu. The image is 309 MB on disk (79 MB compressed).
It runs as user 10001 and writes only to `/data`, where the database lives.

## Working on it

`make check` runs everything that must pass, without the network, and `make help` lists the other
commands. GitHub runs the same checks on every push, scans the image for known security holes, and
tests it in a fresh cluster. A version tag also publishes the image to the GitHub Container
Registry, with a list of everything inside it.
