# SpendSweep: project specification

SpendSweep finds cloud resources that cost money and do nothing, shows what each one costs per month, and removes it safely after a person approves.

This file is the single source of truth. The project is built from it, one phase at a time. Written on 29 December 2026.

**What has been tested so far.** A rough sketch of the checks, the money maths, the safety guards and the undo path was run against a mock AWS (moto 5.2.7). It found 8 of 8 planted problems and flagged 0 of 7 look-alikes. The IAM policies and the CronJob at the end were run through linters. A review later the same day changed parts of sections 4 to 8 and 10 and Appendices C and E; those changes have not been through the sketch or the linters. Nothing here has run on a real cluster or real AWS yet; Phases 4 and 6 do that.

**Contents:** 1 Start here · 2 What it does · 3 How it works · 4 The eight checks · 5 Money · 6 Data · 7 Fixing safely · 8 Commands and settings · 9 Code layout · 10 Phases · 11 Facts to trust over memory · 12 Mock AWS quirks · 13 Upgrades after version 1 · 14 Showing it · Appendices C to E (files to copy)

---

## 1. Start here

### 1.1 Set up once (Windows)

In PowerShell, then restart if it asks:

```powershell
wsl --install -d Ubuntu-24.04
```

Install Docker Desktop and turn on Settings → Resources → WSL integration → Ubuntu-24.04. Everything after this happens in the Ubuntu terminal:

```bash
sudo apt update && sudo apt install -y make git curl unzip jq sqlite3
curl -LsSf https://astral.sh/uv/install.sh | sh     # Python and packages
```

The project lives in `D:\spendsweep`, which Ubuntu sees as `/mnt/d/spendsweep`. File access there is slower than inside Linux, and `chmod` has no effect on it, so try `chmod -x` on a file in your Linux home folder instead. Install `kind`, `kubectl`, Terraform and the AWS CLI when the phase that needs them starts.

### 1.2 How to work

Do one phase at a time, and stop when every "Done when" check passes. Then answer the "Explain" questions without notes before starting the next phase.

### 1.3 The phases at a glance

| Phase | What exists when it ends | Needs an AWS account |
|---|---|---|
| 0 | Repo and `make check` | No |
| 1 | Two checks with correct prices | No |
| 2 | All eight checks, history in SQLite | No |
| 3 | Safe fixes, backup and undo | No |
| | **Stop point A: full demo on a mock account, cost ₹0** | |
| 4 | Docker image, nightly job on Kubernetes | No |
| 5 | CI/CD on GitHub Actions | No |
| | **Stop point B: Python, Linux, SQL, Docker, Kubernetes and CI/CD all visible, cost ₹0** | |
| 6 | Terraform lab on real AWS, measured accuracy | Yes, about ₹13 for three hours |
| 7 | Nightly scan of real AWS, Slack or email alert | Yes, almost free |
| 8 | Local dashboard with a Fix button | No |
| 9 | README, runbook, version 1.0 | No |

If time is short, stop at A or B. Each one is a finished thing that can be shown.

---

## 2. What it does

Cloud accounts collect leftovers: a disk whose server was deleted, an address nothing points to, a test server nobody turned off. Each one is small, and each one bills every hour. (AWS calls a disk an EBS volume and a server an EC2 instance.)

**Version 1 does this:**

1. Scans one AWS account, in the regions you list, using read-only access.
2. Runs eight checks and prices each problem per month.
3. Shows the result as a table, as JSON, and on a local web page.
4. Remembers every scan, so it can say what is new, what is gone and how long a problem has been open.
5. Fixes four kinds of problem after a person approves, with a backup where one is possible.
6. Undoes a fix. The one exception is a released Elastic IP, which may be gone for good.
7. Runs every night and sends one short message.

**Not in version 1:** several accounts, Azure or Google Cloud, choosing smaller instance sizes, discount plans, fixing without a person, a hosted web app. Section 13 has the order for adding them.

**Why not just use AWS Compute Optimizer?** It is good, and it can already back up and delete disks that have been unattached for 32 days. Its list of idle resources has no Elastic IPs, old snapshots or empty load balancers. The other reason is learning: building one shows how such a tool works. Say this openly in the README.

---

## 3. How it works

```mermaid
flowchart LR
  AWS[("AWS account or mock")] -->|read-only role| C[Collect]
  C --> R["8 checks"]
  P["Price book"] --> R
  R --> S[("SQLite")]
  S --> O["Table, JSON, dashboard"]
  S --> N["Slack or email"]
  O --> H{"Person approves?"}
  H -->|yes| G[Guards]
  G --> B["Back up"]
  B --> F[Fix]
  F -->|"fixer role, tagged resources only"| AWS
  F --> V["Check again"]
  V --> S
```

Five rules shape every decision:

1. **Unknown is not clean.** A check that failed is reported as failed. It never looks like "no waste found".
2. **Never overstate a saving.** When only an upper limit is known, say "up to". When a price is missing, say so; never use 0.
3. **Reading and changing are separate.** Different modules, different IAM roles.
4. **A person approves every change.** Dry run is the default everywhere.
5. **Mock and real AWS run the same code.** Only the environment variable `AWS_ENDPOINT_URL` changes.

---

## 4. The eight checks

| ID | Problem | Flag it when | Saving | Fix in v1 |
|---|---|---|---|---|
| EBS-001 | Unattached disk | Status `available`, 7+ days old, no I/O metrics for 7 days | Whole disk | Back up, then delete |
| EBS-002 | Old disk type (gp2) | gp3 at the same speed costs less | Price difference | Change to gp3 |
| EBS-003 | Leftover snapshot | 90+ days old, source disk gone, no image uses it | Up to size × price | Report only |
| EC2-001 | Stopped server still paying for disks | Stopped 30+ days | All its disks and Elastic IPs | Report only |
| EC2-002 | Idle server | Peak CPU under 5% and under 5 MB a day for 14 days | Compute only | Stop |
| NET-001 | Elastic IP not in use | No `AssociationId` | $0.005 an hour | Release |
| NET-002 | NAT gateway with no traffic | No connections and no packets for 14 days | Hourly charge | Report only |
| NET-003 | Load balancer with nothing behind it | 7+ days old, no targets, no redirect | Hourly charge | Report only |

A resource tagged `spendsweep-ignore=true` is skipped by every check.

**The trap in each check.** Each trap needs its own test.

- **EBS-001.** `DescribeVolumes` does not say how long a disk has been unattached. EBS sends I/O metrics such as `VolumeReadOps` only while a disk is attached, so any data point in the last 7 days means it was in use recently. The metric window is `unattached_days` but never shorter than one hour: with the lab value 0 only the age test is off, and CloudWatch refuses a window of zero length.
- **EBS-002.** "gp3 is 20% cheaper" is not always true. A gp2 disk above 170 GB can reach 250 MiB/s, and gp3 includes only 125, so matching it costs extra. Between 171 and 250 GB there is no saving at all. Target settings: IOPS = 3 × size, at least 3,000 and at most 16,000; throughput = 125 up to 170 GB, otherwise 250.
- **EBS-003.** AWS reports the full size of a snapshot, not the changed blocks it bills for, so the saving is always "up to". A copied snapshot carries a made-up volume ID (often `vol-ffffffff`), so "source disk not found" proves nothing. Copies have a `TransferType` field, which other snapshots lack: report them with low confidence. Skip snapshots tagged `aws:dlm:lifecycle-policy-id` or `aws:backup:source-resource`; a backup policy owns them. Skip SpendSweep's own backups (tag `spendsweep-backup-of`) until their `spendsweep-expires` date has passed; `spendsweep backups list` shows them and their cost.
- **EC2-001.** The stop time is text inside `StateTransitionReason`, for example `User initiated (2026-12-01 10:00:00 GMT)`. It can be empty. Then report it with low confidence and say the stop date is unknown. An Elastic IP on a stopped server has an `AssociationId`, so NET-001 stays quiet about it; count it here, as its own billable unit. This check therefore needs `DescribeAddresses` too.
- **EC2-002.** Too few data points is not the same as idle. Require at least 90% of the points expected for the window; otherwise list the server as unknown ("not enough data"). After a stop, the disks and any Elastic IP keep billing, so count compute only. Offer no fix when the server is in an Auto Scaling group (tag `aws:autoscaling:groupName`, it would be replaced), is a Spot instance, or has any instance store. A server that boots from EBS can still have instance-store data disks (`c5d`, `m5d`, `i3`), and a stop wipes them for good. `DescribeInstances` does not show them; read `InstanceStorageSupported` from `DescribeInstanceTypes`. If that is unknown, offer no fix.
- **NET-001.** AWS does not say when an address was allocated. Show the date SpendSweep first saw it unused.
- **NET-002.** Here missing metrics mean unknown, not "no traffic". Only real zeros count. This is the opposite of EBS-001, where AWS documents that metrics stop on purpose.
- **NET-003.** A load balancer can be useful with no targets: it may only redirect HTTP to HTTPS. Read its listener rules and skip it if any action is `redirect` or `fixed-response`.

**How a check is written.** Each check is a small class that receives an `Inventory`, never boto3. `Inventory` loads each list once, on first use, and keeps it. Tests pass a fake one. If a list cannot be loaded, every check that needs it is marked failed.

```python
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class RuleResult:
    examined: int                   # how many resources it looked at
    findings: Sequence["Finding"]
    unknown: Mapping[str, str]      # resource ID -> why it could not be judged


class Rule(Protocol):
    id: str

    def run(self, inv: "Inventory", cfg: "Thresholds", prices: "PriceBook", now: datetime) -> RuleResult: ...
```

---

## 5. Money

### 5.1 Rules

- Use `Decimal`, never `float`. Store money as whole micro-dollars (`INTEGER`), so SQL can add it exactly.
- One month is 730 hours. Prices are on-demand list prices in USD, before tax, credits and discounts.
- Round only when showing a number. A total can differ by one cent from the sum of the rounded rows, and that is correct.
- Each billable unit counts **once**. A stopped server (EC2-001) and its gp2 disk (EBS-002) both claim the same disk. For each unit, keep only the largest saving. This is why `savings` in section 6.1 is a map from unit to dollars.
- Low-confidence findings are listed but not added to the total.
- A backup is not free. A 100 GB gp3 disk costs $9.12 a month and its snapshot up to $5.00. The dry run of a fix shows both numbers.

### 5.2 Price book

Look up in this order: the local cache if it is under 7 days old, the AWS Price List API (free), then a built-in list with its date. Print which one was used. If a price is in none of them, the finding stays and its price is "unknown".

The cache is the `prices` table in the SQLite file (section 6.2), so it needs no other writable folder. When `AWS_ENDPOINT_URL` is set, skip the cache and the API and use the built-in list: the mock has no Price List API, and the demo total must not change with real prices.

Built-in list for Mumbai (`ap-south-1`), collected 29 December 2026:

| Key | USD | Service code | Filter that should return exactly one product |
|---|---|---|---|
| `ebs:gp2:gb` | 0.114 | AmazonEC2 | `volumeApiName=gp2`, `productFamily=Storage` |
| `ebs:gp3:gb` | 0.0912 | AmazonEC2 | usage type ends `EBS:VolumeUsage.gp3` (not `VolumeUsage.MULTI_AZ_1.gp3`) |
| `ebs:gp3:iops` | 0.0057 | AmazonEC2 | usage type ends `EBS:VolumeP-IOPS.gp3` |
| `ebs:gp3:mibps` | 0.0456 | AmazonEC2 | usage type ends `EBS:VolumeP-Throughput.gp3` |
| `snapshot:gb` | 0.05 | AmazonEC2 | usage type ends `EBS:SnapshotUsage` |
| `ec2:t3.micro:hour` | 0.0112 | AmazonEC2 | `instanceType`, Linux, Shared, `preInstalledSw=NA`, `capacitystatus=Used` |
| `ipv4:hour` | 0.005 | AmazonVPC | usage type ends `PublicIPv4:IdleAddress` |
| `nat:hour` | 0.056 | AmazonEC2 | usage type ends `NatGateway-Hours` (not `RegionalNatGateway`) |
| `alb:hour` | 0.0239 | AWSELB | usage type ends `LoadBalancerUsage`, application type |

Add `regionCode=ap-south-1` to every filter. Mumbai usage types start with `APS3-`. The API itself answers only in `us-east-1`, `eu-central-1` and `ap-south-1`, whichever region is being priced. The filters are a starting point, not tested against the live API. If one returns zero products or more than one, stop with a clear error; do not guess. Each item in `PriceList` is a JSON **string**: parse it, then read `terms.OnDemand → priceDimensions → pricePerUnit.USD`. Always check `unit`: gp3 throughput comes back per **GiBps**-month, so divide by 1,024.

### 5.3 Numbers the tests must reproduce

| Case (Mumbai) | Expected per month |
|---|---|
| 100 GB gp3, unattached | $9.12 |
| 100 GB gp2 → gp3 | saves $2.28 (20%) |
| 171 GB gp2 → gp3 at 250 MiB/s | costs $1.80 more, so no finding |
| 250 GB gp2 → gp3 | saves $0.00, so no finding |
| 500 GB gp2 → gp3 | saves $5.70 (10%), not $11.40 |
| 2,000 GB gp2 → gp3 at 6,000 IOPS | saves $22.80 (10%) |
| Elastic IP not in use | $3.65 |
| `t3.micro` running idle | $8.18 |
| NAT gateway, before data | $40.88 |
| Application Load Balancer, before traffic | $17.45 |
| 100 GB snapshot | up to $5.00 |
| Stopped server with an 8 GB gp3 disk and an Elastic IP | $4.38 |
| Stopped server with an 8 GB gp3 and a 10 GB gp2 disk, where EBS-002 flags the gp2 disk too | total $1.87, not $2.10 |

Also test with random data (Hypothesis): the total does not depend on order, is never above the plain sum, and never drops when a finding is added.

---

## 6. Data

### 6.1 A finding

```python
import hashlib
import json
from collections.abc import Mapping
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict


class Fix(StrEnum):
    DELETE_VOLUME = "delete_volume"
    TO_GP3 = "to_gp3"
    RELEASE_EIP = "release_eip"
    STOP_INSTANCE = "stop_instance"


class Finding(BaseModel):
    model_config = ConfigDict(frozen=True)

    rule_id: str                                   # "EBS-001"
    region: str
    resource_id: str                               # "vol-0abc..."
    title: str
    facts: Mapping[str, str | int | bool | None]   # stable; must still be true when a fix runs
    measurements: Mapping[str, str] = {}           # shown to people; may change between scans
    savings: Mapping[str, Decimal | None]          # billable unit -> USD per month; None = price unknown
    basis: Literal["exact", "upper_bound"] = "exact"
    confidence: Literal["high", "medium", "low"] = "high"
    fix: Fix | None = None                         # None = report only

    @property
    def monthly_usd(self) -> Decimal | None:
        if any(v is None for v in self.savings.values()):
            return None
        return sum((v for v in self.savings.values() if v is not None), Decimal(0))

    @property
    def fingerprint(self) -> str:
        raw = json.dumps([self.rule_id, self.region, self.resource_id, dict(self.facts)], sort_keys=True)
        return hashlib.sha256(raw.encode()).hexdigest()
```

The fingerprint is how a fix knows the resource has not changed since the scan. Put disk size, type and state in `facts`. Put CPU percentages in `measurements`; if they were in `facts`, every fix would be refused.

### 6.2 Tables

```sql
PRAGMA foreign_keys = ON;

CREATE TABLE scans (
  id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL CHECK (status IN ('running', 'complete', 'partial', 'failed')),
  config_json TEXT NOT NULL,
  total_microusd INTEGER,
  unpriced INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE checks (                 -- did each check actually run?
  scan_id TEXT NOT NULL REFERENCES scans(id),
  rule_id TEXT NOT NULL,
  region TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('ok', 'failed')),
  examined INTEGER,                   -- how many resources it looked at
  unknown_json TEXT,                  -- resources it could not judge, and why
  error TEXT,
  PRIMARY KEY (scan_id, rule_id, region)
);

CREATE TABLE findings (
  scan_id TEXT NOT NULL REFERENCES scans(id),
  rule_id TEXT NOT NULL,
  region TEXT NOT NULL,
  resource_id TEXT NOT NULL,
  monthly_microusd INTEGER,           -- NULL = price unknown
  basis TEXT NOT NULL,
  confidence TEXT NOT NULL,
  evidence_json TEXT NOT NULL,        -- facts and measurements
  savings_json TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  PRIMARY KEY (scan_id, rule_id, region, resource_id)
);

CREATE TABLE lifecycle (              -- one row per problem, across scans
  account_id TEXT NOT NULL,
  rule_id TEXT NOT NULL,
  region TEXT NOT NULL,
  resource_id TEXT NOT NULL,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  resolved_at TEXT,
  PRIMARY KEY (account_id, rule_id, region, resource_id)
);

CREATE TABLE actions (                -- every attempt to change something, including refused ones
  id TEXT PRIMARY KEY,
  scan_id TEXT NOT NULL REFERENCES scans(id),
  rule_id TEXT NOT NULL,
  region TEXT NOT NULL,
  resource_id TEXT NOT NULL,
  fix TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN
    ('planned', 'backed_up', 'applied', 'verified', 'blocked', 'failed', 'undone')),
  actor TEXT NOT NULL,
  undo_json TEXT,
  reason TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE prices (                 -- cache of Price List API answers
  region TEXT NOT NULL,
  key TEXT NOT NULL,                  -- "ebs:gp3:gb"
  usd TEXT NOT NULL,                  -- exact decimal, as text
  fetched_at TEXT NOT NULL,
  PRIMARY KEY (region, key)
);
```

Two rules that are easy to get wrong:

- A problem is marked resolved only if its own check ran in that scan and could judge that resource. After `AccessDenied` or "not enough data" it stays open.
- Compare two scans only over checks that ran in **both**. Otherwise a failed check looks like a saving.

---

## 7. Fixing safely

### 7.1 Guards, in this order

The first guard that fails stops the fix, and the reason is written to `actions`.

1. The check has a fix. Report-only checks never act. If two checks offer a fix for the same resource (an unattached gp2 disk matches EBS-001 and EBS-002), `--rule` must name one; without it, print both choices and exit 2.
2. The account ID is on `allowed_account_ids` in the settings. The list starts empty.
3. The scan is under 24 hours old.
4. Fewer than 5 fixes have been applied in this account in the last 24 hours, counted from `actions`. Refused attempts and undos do not count.
5. The resource is read again, the check runs again on it, and the fingerprint still matches.
6. The resource carries the tag `spendsweep-fix=allow`, read live. SpendSweep never adds this tag to an existing resource.
7. AWS's own `DryRun=True` call answers `DryRunOperation`. Anything else means AWS would refuse.
8. *A dry run ends here and prints what would happen.*
9. The person types the full resource ID.
10. The plan is saved in `actions` before the first change.
11. For a disk delete, the backup snapshot is `completed` and has the right size. If it is not finished in time, stop. Never delete first.
12. For a disk delete, guard 5 runs once more, because the backup can take a long time and the disk may have been used since.

Then make the change, read the resource again, and record `verified` or `failed`. If the program stopped halfway last time, the next run finishes or reports that action before it starts a new one.

### 7.2 Backup and undo

| Fix | Backup | Undo | Limits |
|---|---|---|---|
| Delete disk | Tagged snapshot | New disk from the snapshot: same zone, type, size, IOPS, throughput and tags, all saved in `undo_json` before the delete | New volume ID. The backup costs money until it is pruned. Encrypted disks are refused: the fixer has no permission to use a customer key, so a restore could fail. Look at this again in Phase 6. |
| gp2 → gp3 | Not needed | Change back to gp2 | At most 4 changes per disk in 24 hours, one at a time. It is done when AWS shows `optimizing` or `completed`. |
| Stop server | Not needed | Start it | An automatic public IP will be different. Never offered when the type has instance store, because a stop erases it. |
| Release Elastic IP | The address is written down | **Not guaranteed** | `aws ec2 allocate-address --domain vpc --address <ip>` works only if nobody else has taken it |

Tag each backup `spendsweep-backup-of=<volume id>` and `spendsweep-expires=<date, 14 days ahead>`. `spendsweep backups prune` deletes only expired snapshots that carry both tags.

### 7.3 Two IAM roles

Appendix C has both policies. The scanner can only read. The fixer can change only resources that already have the opt-in tag, so even a bug in the code cannot delete an untagged disk. The fixer can add tags only while creating a backup or a restored disk, so it cannot opt a resource in by itself.

Run as an IAM user or role, never as root. Root cannot switch into these roles.

---

## 8. Commands and settings

```text
spendsweep scan [--region R ...] [--format table|json] [--output FILE]
                [--fail-over USD] [--redact] [--notify]
spendsweep show [SCAN_ID]                 last scan by default
spendsweep fix RESOURCE_ID [--rule ID] [--apply]
                                          dry run unless --apply; --rule is
                                          required if two fixes are possible
spendsweep undo ACTION_ID [--apply]
spendsweep backups list | prune [--apply]
spendsweep prices show | refresh
spendsweep serve [--port 8787]            dashboard on 127.0.0.1 only
```

`--config FILE` works with every command. Without it, the file named in `SPENDSWEEP_CONFIG` is used, then `spendsweep.toml` in the current folder.

| Exit code | Meaning |
|---|---|
| 0 | Finished |
| 1 | Waste is above `--fail-over` |
| 2 | Wrong command or settings |
| 3 | Some checks failed (this wins over 1) |
| 4 | AWS sign-in failed |
| 5 | A guard refused the fix |

Resources listed as unknown do not change the exit code.

What `scan` prints:

```text
SpendSweep   account ••••9012   ap-south-1   29 Dec 2026 12:05

CHECK     RESOURCE            PROBLEM                                USD/MONTH   FIX
NET-002   nat-39bf…d39fd      NAT gateway with no traffic                40.88   report only
NET-003   empty-lb            Load balancer with nothing behind it       17.45   report only
EC2-002   i-eaa3…c73150       Idle server (peak CPU 1.2%)                 8.18   stop
NET-001   eipalloc-73c9…f601  Elastic IP not in use                       3.65   release
EBS-003   snap-5fb0…b4ac      Leftover snapshot                     up to 1.00   report only
EBS-001   vol-7155…8935       Unattached disk                             0.73   back up, delete
EC2-001   i-1245…83fe         Stopped server still paying for disks       0.73   report only
EBS-002   vol-db83…b847       gp2 disk, cheaper as gp3                    0.23   change type

8 problems, up to $72.84 a month. 8 of 8 checks ran. Prices: built-in list, December 2026.
1 resource could not be judged: nat-7c1e…90ab (no traffic data).
```

`--redact` hides account and resource IDs. Use it wherever the output can be seen by others, such as public CI logs.

`spendsweep.toml`:

```toml
regions = ["ap-south-1"]
allowed_account_ids = []        # fixes are refused until you add yours
scanner_role_arn = ""           # empty: use the current sign-in
fixer_role_arn = ""

[thresholds]
unattached_days = 7
stopped_days = 30
snapshot_days = 90
idle_hours = 336                # 14 days
idle_cpu_percent = 5
idle_network_mb_per_day = 5
nat_hours = 336
lb_days = 7

[fix]
max_fixes_per_day = 5           # any 24 hours, per account
max_scan_age_hours = 24
keep_backups_days = 14
```

`spendsweep.lab.toml` is for the mock and the lab, where everything is only hours old. It sets every `_days` threshold to 0 (which turns that age test off; EBS-001 still looks at the last hour of metrics) and `idle_hours` and `nat_hours` to 1, and allows account `123456789012`, the mock's ID. The report must print "lab thresholds" when it is used.

Environment variables: `AWS_ENDPOINT_URL` (points to the mock), `SPENDSWEEP_CONFIG` (settings file), `SPENDSWEEP_DB` (database file), `SPENDSWEEP_SLACK_WEBHOOK`, `SPENDSWEEP_SMTP_URL` and `SPENDSWEEP_EMAIL_TO`. Secrets come only from the environment, never from the settings file.

Metric windows: use 5-minute points up to 72 hours and 1-hour points beyond, so one `GetMetricStatistics` call stays under its limit of 1,440 points. For a window shorter than a day, scale network traffic up to a full day.

---

## 9. Code layout

```text
spendsweep/
├── src/spendsweep/
│   ├── cli.py          commands and exit codes, nothing else
│   ├── config.py       spendsweep.toml into typed settings
│   ├── aws.py          sessions, roles, retries, paging
│   ├── inventory.py    read-only AWS calls into plain records
│   ├── rules/          one file per check; no boto3
│   ├── prices.py       price book, cache, built-in list
│   ├── engine.py       runs checks, removes overlaps, totals
│   ├── store.py        SQLite
│   ├── report.py       table and JSON
│   ├── notify.py       Slack and email
│   ├── fix/            guard.py, actions.py, undo.py: the only code that changes AWS
│   └── web/            the dashboard's API
├── dashboard/          its pages, in React and TypeScript
├── tests/
├── scripts/            doctor.sh, lab.sh, seed_mock.py, without.py
├── deploy/             Dockerfile, k8s/
├── infra/              roles/, lab/, oidc/ (Terraform)
├── docs/               decisions/, runbook.md, accuracy.md, queries.sql
└── .github/workflows/
```

**Tools:** Python 3.13 with uv · boto3 with the `crt` extra · Pydantic · Typer · SQLite from the standard library · FastAPI for the dashboard's API, React and TypeScript for its pages · pytest, moto, Hypothesis · Ruff and mypy (strict) · Docker · kind and kubectl · Terraform · GitHub Actions. Pin versions in lock files. Add another dependency only with a reason in `docs/decisions/`.

---

## 10. Phases

Each phase lists what to build, how to know it is done, what Sumit does by hand, and what he must be able to explain without notes.

### Phase 0: repo and guardrails

**Build**
- `pyproject.toml`, `uv.lock`, `Makefile`, `.gitignore` (including `.env`), `example.env`, the package skeleton and one smoke test.
- `make check`: Ruff, mypy, pytest, and ShellCheck (the `shellcheck-py` package) on `scripts/`. No network.
- `scripts/doctor.sh`: checks each tool and its version, prints OK or MISSING, exits 1 if something needed now is missing.

**Done when**
- `make check` passes and `./scripts/doctor.sh; echo $?` prints 0.
- `git log -1 --format=%B` shows no co-author line.

**By hand:** break `doctor.sh` on purpose and read the exit code. Try `chmod -x`, `which`, `env | sort`, `ps aux`, `top`, `df -h`.

**Explain:** What does `set -euo pipefail` do? What is an exit code? What does a lock file protect you from?

### Phase 1: two checks with correct prices

**Build:** `Finding`, `Inventory`, the price book with the built-in list (the cache comes with SQLite in Phase 2), EBS-001, EBS-002, the total without overlaps, `scan` as table and JSON, `scripts/seed_mock.py`, `make demo` (starts the mock, plants resources, scans, stops the mock), and `make mock-up` / `make mock-down` to keep the mock running while you try commands by hand. `mock-up` prints the `export` lines that point SpendSweep at the mock, the lab settings and a separate database.

**Done when**
- Every number in 5.3 that these two checks cover is a passing test.
- Each threshold has tests one step below, at, and one step above.
- `make demo` prints both planted disks, and not the one tagged `spendsweep-ignore=true`.

**By hand:** in a Python shell, call `describe_volumes` on the mock and read the raw JSON. Change one threshold and watch a test fail.

**Explain:** Why `Decimal`? What is paging in an API? Why does a 200 GB gp2 disk save nothing?

### Phase 2: all eight checks and history

**Build:** the other six checks, SQLite, resolved and reopened problems, partial scans, exit codes, the Price List client tested against saved sample responses, the price cache, and `scripts/without.py`, a small wrapper that runs any SpendSweep command while botocore refuses one named AWS call.

**Done when**
- `make demo` finds 8 of 8 planted problems and the total is $72.84. Planted: an unattached 8 GB gp3 disk, a 10 GB gp2 disk in use, a snapshot of a deleted 20 GB disk, a stopped `t3.micro` with 8 GB gp3, an idle `t3.micro`, an unused Elastic IP, a NAT gateway with zero traffic, an empty load balancer.
- It flags none of these 7 look-alikes: an ignored disk, a snapshot an image needs, a busy server, an address in use, a 200 GB gp2 disk, a redirect-only load balancer, a NAT gateway with no metrics (listed as unknown).
- A test proves that every AWS call made by `scan` has a name starting with `Describe` or `Get` (or is `AssumeRole`).
- With one call refused (`uv run scripts/without.py DescribeAddresses scan`), the scan says `partial`, exits 3, and the open problems of both checks that need it (NET-001 and EC2-001) stay open.

**By hand:** open the database with `sqlite3` and write five queries into `docs/queries.sql`: waste per scan; which check finds the most money; change since the scan before, over checks that ran in both; how many days each problem has been open; checks that failed.

**Explain:** Why must a failed check not close a problem? What is a primary key? Which look-alike would a simple tool get wrong, and why?

### Phase 3: safe fixes and undo

**Build:** everything in section 7, `fix`, `undo`, `backups`, and `scripts/seed_mock.py --attach <disk>` and `--detach <disk>`, so you can change a disk between a scan and a fix by hand.

**Done when**
- Each guard has a test that also proves no changing AWS call was sent. Record calls with a botocore event hook.
- A disk attached between scan and fix is not deleted, and neither is one that changed while its backup was running.
- `fix` on an unattached gp2 disk without `--rule` changes nothing and exits 2.
- A server whose type has instance store is never offered a stop.
- Undo brings back a disk with the same size, type, zone, IOPS, throughput and tags. Test a gp3 disk above 3,000 IOPS and an `io2` disk, which cannot be created without an IOPS value.
- Running the same fix twice makes one change.
- A separate reviewer agrees: they compare the code with sections 5, 6 and 7 of SPEC.md and report only gaps that affect correctness or safety.

**By hand:** delete guard 5 from the code, run the tests, see which one catches it, then restore it.

**Explain:** What can go wrong between checking and changing? What does "running it twice is safe" mean, and how do you get it? Why two roles instead of one?

### Phase 4: Docker and Kubernetes

**Build**
- A multi-stage Dockerfile: small final image, user 10001, works with a read-only file system.
- `deploy/k8s/` with Kustomize: namespace, service account, ConfigMap, a Secret example with no real values, a storage claim, the CronJob from Appendix E with the lab settings, and a mock AWS (Deployment, Service, and a Job that plants resources).
- `make kind-up`, `make kind-demo`, `make kind-down`.

**Done when**
- `docker run --read-only --user 10001` works, with a volume only for the database. Write the image size in the README.
- `kubectl create job --from=cronjob/spendsweep-nightly try-1 -n spendsweep` completes and its log shows the 8 problems.
- A second run adds a second scan to the same database.
- A partial scan (exit 3) marks the Job failed without a retry, so it leaves one scan, not two.

**By hand**
- Follow one run with `kubectl get pods -w`, `describe`, `logs`.
- From a temporary busybox pod: `nslookup mock-aws.spendsweep.svc.cluster.local`, `wget -qO- http://mock-aws:5000/moto-api/`.
- Break it three ways and find each cause: wrong image name, memory limit of 8Mi, missing Secret.

**Explain:** Image or container? Pod, Job, CronJob or Deployment? How does one pod find another by name? What happens at 02:00 if the laptop is asleep? Why is only one job allowed at a time?

The cluster scans the mock. To try real AWS for one evening after Phase 6, pass temporary credentials with `aws configure export-credentials --format env-no-export` into the Secret. They stop working within 12 hours, which is why the real nightly scan lives in Phase 7.

### Phase 5: CI/CD

**Build**
- `ci.yml` on pull requests and `main`: `make check`, image build, image scan, manifest check, and a smoke test on a kind cluster.
- `release.yml` on a `v*` tag: build, push to GitHub Container Registry, attach a list of what is inside the image (SBOM).
- Every action pinned to a full commit SHA. Default permission `contents: read`. No AWS keys in GitHub, ever.

**Done when:** a pull request with a broken test cannot be merged, `main` is green, and the released image runs on the laptop. Sumit pushes.

**By hand:** add a rule on `main` that requires the CI checks to pass (free for public repos). Open one failed run, find the failing line, fix it.

**Explain:** CI or CD? Why pin an action to a SHA and not a tag? (In March 2026 attackers [moved 75 of the 76 version tags](https://thehackernews.com/2026/03/trivy-security-scanner-github-actions.html) of `trivy-action` to code that stole secrets.) What is the difference between a cache and an artifact?

### Phase 6: real AWS lab

**Before starting, by hand:** create an IAM user with MFA and stop using root. Attach `SignInLocalDevelopmentAccess` so `aws login` works. Create a $5 budget with an email alert. Install AWS CLI 2.32 or newer, run `aws login`, then `aws sts get-caller-identity`.

**Build**
- `infra/roles`: the scanner and fixer roles from Appendix C.
- `infra/lab`: a small VPC and the resources below, all tagged `project=spendsweep-lab`.
- `scripts/lab.sh up | status | down`. `up` shows the plan and the cost first. `status` lists everything with the lab tag. `down` also removes snapshots and backups, then proves nothing is left.
- `make lab-report`: compares what was planted with what was found and writes `docs/accuracy.md`.

| Planted | Expected | Look-alike | Must stay quiet because |
|---|---|---|---|
| 8 GB gp3, unattached, opted in | EBS-001, $0.73 | 1 GB gp3, unattached | Tagged `spendsweep-ignore=true` |
| 10 GB gp2 on the busy server | EBS-002, $0.23 | gp3 root disk of the busy server | Attached |
| Snapshot of a deleted 1 GB disk (made by `lab.sh`) | EBS-003, up to $0.05 | Snapshot behind an AMI | The image needs it |
| Stopped `t3.micro`, 8 GB disk | EC2-001, $0.73 | | |
| Idle `t3.micro`, no public IP | EC2-002, $8.18 | Busy `t3.micro` | CPU is above 5% |
| Elastic IP, not attached | NET-001, $3.65 | Elastic IP on the busy server | In use |

A NAT gateway and a load balancer are behind `enable_costly = false`. They add about ₹10 an hour.

**Cost** at Mumbai prices, ₹93 to the dollar, with 18% GST: about ₹4 an hour, ₹13 for three hours, ₹100 a day, **₹3,100 if you forget it for a month**. Run `lab.sh down` the same day.

**Details that bite**
- Set `cpu_credits = "standard"` on the busy server. T3 defaults to unlimited, which can bill extra for constant load.
- EC2-002 needs an hour of quiet data. Wait 75 minutes after `up`, because start-up work counts as activity. Scan before you sign in to the idle server; an SSH session is traffic too.
- `aws_ec2_instance_state` keeps the stopped server stopped.
- Use Amazon Linux 2023. Reach the idle server through an EC2 Instance Connect Endpoint in the same zone: no extra charge, no public IP.
- Keep the Terraform state file out of Git. Commit `.terraform.lock.hcl`.

**Done when**
- 6 of 6 planted problems are found and 0 of 5 look-alikes are flagged, on real AWS.
- Three prices match the AWS pricing page, checked by hand.
- One disk is deleted and restored, one server stopped and started, one gp2 disk changed.
- The fixer role fails to delete an untagged disk, using plain AWS CLI.
- `lab.sh status` prints nothing after `down`.

**By hand:** sign in to the idle server with `aws ec2-instance-connect ssh --instance-id <id> --connection-type eice` and collect proof that it is idle: `uptime`, `top`, `free -h`, `df -hT`, `lsblk`, `ss -tulpn`, `ip route`, `systemctl list-units --type=service --state=running`, `journalctl --since "1 hour ago"`. Compare with CloudWatch.

**Explain:** What path does a packet take from the busy server to the internet? What is in the state file, and why is it secret? Plan or apply? What exactly stops the fixer from deleting the wrong disk?

### Phase 7: nightly scan of real AWS, with an alert

**Build**
- `infra/oidc`: lets one branch of one GitHub repo use the scanner role with no stored keys (Appendix D). The fixer role is never available to GitHub.
- `nightly-scan.yml`: runs on a schedule and by hand, with `id-token: write`, `--redact` and `--notify`.
- `notify.py`: Slack webhook, or SMTP email, whichever is configured. One message: total, number of problems, top three, and any check that failed. If neither is configured, `--notify` prints one line saying so and the scan carries on.
- Add `--notify` to the CronJob from Phase 4.

**Done when:** a manual run posts the message, the public log shows no account or resource ID, and a run from another branch is refused by AWS.

**By hand:** read the `sub` value of the repo with `gh api repos/<owner>/<repo>/actions/oidc/customization/sub` and compare it with the trust policy.

**Explain:** How does GitHub prove to AWS who it is without a password? What would a stolen webhook URL allow?

### Phase 8: local dashboard with a Fix button

**Build:** `spendsweep serve`: total, trend over comparable scans, the problem list, one page per problem with its evidence, and a Fix button that shows the dry run first and then asks for the resource ID. It calls the same guard code as the command line.

A page that can delete cloud resources needs its own protection: listen on 127.0.0.1 only, accept only `127.0.0.1` and `localhost` as the Host header, require a CSRF token on every POST, and load no scripts from other sites. The pages are React and TypeScript, bundled into one local file. The repository holds no HTML, CSS or JavaScript files.

**Done when:** a POST without a token gets 403, a wrong Host header gets 400, a wrong typed ID is refused with its reason, and the page works at phone width.

**Explain:** What is CSRF? Why is "it only runs on my laptop" not enough?

### Phase 9: finish

**Build:** the README (section 14.1), `docs/runbook.md` (scan failed, job did not run, undo a fix, remove everything), three decision notes (why SQLite, why two roles, why matching gp2 speed), a changelog, and tag `v1.0.0`.

**Done when:** a friend with a clean laptop runs the mock demo using only the README.

---

## 11. Facts to trust over memory

These changed recently or are often wrong in older articles. Checked in December 2026.

| Fact | Source |
|---|---|
| New AWS accounts get $100 in credit and can earn $100 more. The free plan ends after 6 months or when the credit is used, and the account then closes unless you upgrade. People who have had an AWS account before may not qualify. | [Free plan](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html), [sign-up FAQ](https://aws.amazon.com/start-here/) |
| `aws login` gives temporary keys for up to 12 hours. It needs AWS CLI 2.32+, boto3 1.41+ with the `crt` extra, and the `SignInLocalDevelopmentAccess` policy for an IAM user. | [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html), [boto3](https://docs.aws.amazon.com/boto3/latest/guide/credentials.html) |
| EBS I/O metrics arrive only while a disk is attached. `VolumeConsumedBytes` (data written) arrives hourly for every disk type, attached or not. | [EBS metrics](https://docs.aws.amazon.com/ebs/latest/userguide/using_cloudwatch_ebs.html) |
| New disk types `gp3a` and `io2a` (30 November 2026) bill for data stored, not disk size. Never price them by size. | [Announcement](https://aws.amazon.com/about-aws/whats-new/2026/11/ebs-adaptive-volumes/), [pricing](https://aws.amazon.com/ebs/pricing/) |
| gp2 can reach 250 MiB/s above 170 GB. gp3 includes 3,000 IOPS and 125 MiB/s. | [General Purpose volumes](https://docs.aws.amazon.com/ebs/latest/userguide/general-purpose.html) |
| A disk can be changed 4 times in any 24 hours, each after the last one completes. The old six-hour wait is gone. | [ModifyVolume](https://docs.aws.amazon.com/goto/cli2/ec2-2016-11-15/ModifyVolume) |
| `fullSnapshotSizeInBytes` is the full size, not the billed changes. The volume ID on a copied snapshot means nothing. | [Snapshot](https://docs.aws.amazon.com/AWSEC2/latest/APIReference/API_Snapshot.html) |
| Recycle Bin now covers EBS volumes, for 1 to 7 days, at the normal price. | [Retention rules](https://docs.aws.amazon.com/ebs/latest/userguide/recycle-bin-create-rule.html) |
| `GetMetricStatistics` is in the CloudWatch free tier. `GetMetricData` is always billed. | [CloudWatch pricing](https://aws.amazon.com/cloudwatch/pricing/) |
| A public IPv4 address costs $0.005 an hour, in use or not. | [VPC pricing](https://aws.amazon.com/vpc/pricing/) |
| The Price List API returns gp3 throughput per GiBps-month. | [AWS re:Post](https://repost.aws/questions/QUcQ2CJR9dQveSwtJy-SsDDQ/bug-with-provisioned-throughput-in-pricing-api-for-amazonec2) |
| Creating a disk from a snapshot needs permission on the snapshot as well as the new disk. | [AWS Storage Blog](https://aws.amazon.com/blogs/storage/enhancing-resource-level-permission-for-creating-an-amazon-ebs-volume-from-a-snapshot) |
| GitHub repos created after 15 July 2026 put numeric IDs in the OIDC `sub` value: `repo:owner@123/repo@456:ref:refs/heads/main`. Older examples fail. | [GitHub changelog](https://github.blog/changelog/2026-04-23-immutable-subject-claims-for-github-actions-oidc-tokens/) |
| In a public repo, scheduled workflows are switched off after 60 days without activity. | [GitHub docs](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows) |
| CronJob `timeZone` is stable since Kubernetes 1.27. | [Kubernetes docs](https://kubernetes.io/docs/concepts/workloads/controllers/cron-jobs/) |

The Mumbai prices in section 5.2 come from other sites, not from AWS directly: [ZenoCloud](https://zenocloud.io/blog/aws-cost-india/) (gp3, snapshot, NAT, load balancer, IPv4), [ArthaOps](https://arthaops.com/detectors/gp2-to-gp3-volume-arbitrage) (gp2), [TruCost](https://trucost.cloud/instances/ec2/ap-south-1/t3.micro) (`t3.micro`) and [eCorpIT](https://ecorpit.com/ebs-adaptive-volumes-gp3a-io2a-vs-gp3-database-cost-2026/) (IOPS, throughput, `gp3a`). Check them against the Price List API in Phase 6.

---

## 12. Mock AWS quirks (moto 5.2.7)

- Set `MOTO_EC2_LOAD_DEFAULT_AMIS=false` before moto is imported or its server starts. Otherwise about 1,350 built-in snapshots look like yours and EBS-003 reports nearly all of them.
- It has no Price List or Recycle Bin API. Test prices with saved sample responses.
- `run_instances` creates gp2 root disks unless `BlockDeviceMappings` says gp3.
- `register_image` ignores the snapshot you pass. Use `create_image` to get an image with a real snapshot behind it.
- `describe_target_groups` raises `TargetGroupNotFound` when a load balancer has none. Treat that as an empty list.
- `StateTransitionReason` ends in `UTC`; AWS documentation shows `GMT`. Accept both.
- Copied snapshots get a normal-looking volume ID, so test that trap with a fake `Inventory`.
- You cannot set an old creation date. Test ages with a fake `Inventory` and a fixed `now`.
- `put_metric_data` accepts `AWS/EC2` and `AWS/NATGateway` with past times, so idle servers can be faked. Real AWS refuses `AWS/` names.
- It does not check permissions. Switching that on (`/moto-api/reset-auth`) does not test Appendix C either: it ignores tag conditions and refuses EC2 statements limited to a resource ARN. Only real AWS proves the two roles.
- When a permission is missing, real EC2 answers `UnauthorizedOperation`; other services answer `AccessDenied` or `AccessDeniedException`. Treat all three the same way.

---

## 13. Upgrades after version 1

Do them in this order. Each is a small release with its own tests.

| # | Upgrade | What it adds | Size |
|---|---|---|---|
| 1 | **gp3a advisor** | Finds big, mostly empty gp3 disks that would be cheaper as the new `gp3a` type | Small |
| 2 | **Off-hours schedule** | Stops tagged test servers at night and on weekends. Running 12 hours on 5 days is 60 of 168 hours, so compute falls by 64%. | Small |
| 3 | **Azure** | A second cloud behind the same interface: unattached disks, unused public IPs, VMs that are stopped but not deallocated (those still bill). [Azure for Students](https://azure.microsoft.com/en-us/free/students) gives $100 with no card. | Large |
| 4 | **Smaller sizes** | Suggests a smaller server from CPU and memory history, and measures how often it agrees with Compute Optimizer | Medium |
| 5 | **Kubernetes waste** | Compares CPU and memory requested with what pods use, per namespace | Medium |
| 6 | **MCP server** | Lets an AI assistant ask "what am I wasting?" with read-only tools. Fixes stay in the command line. | Small |
| 7 | **Stop waste before it ships** | A CI check that reads a Terraform plan and fails on gp2 disks, untagged resources or a cost jump | Medium |
| 8 | **Many accounts and trends** | One scanner role per account through AWS Organizations, PostgreSQL, Grafana charts, and savings checked against the real bill | Large |

**Notes for upgrade 1.** `gp3a` bills for data stored, but it includes no free IOPS or throughput. In Mumbai the speed gp3 includes for free costs $22.80 a month on `gp3a`, the same as 250 GB of gp3 storage. So `gp3a` wins only when more than about 250 GB is empty, or the disk is very large. Read stored data from `VolumeConsumedBytes`. Mumbai rates: $0.0912 per GB for the first 500 GB stored, then $0.0684. Test values: 1,000 GB holding 350 GB, $91.20 → $54.72; 200 GB holding 90 GB, $18.24 → $31.01, so no finding; 500 GB holding 250 GB, equal, so no finding. Report only.

---

## 14. Showing it

### 14.1 README order

One sentence on what it does. A screenshot. The mock demo in three commands. The accuracy table from Phase 6. A picture of the architecture. How a fix is kept safe. What it does not do. What the lab costs.

### 14.2 Three-minute demo

1. `make demo`: eight problems, one total.
2. Point at the 200 GB gp2 disk that is **not** in the list and explain why.
3. With `make mock-up` running, `spendsweep fix <disk>`: dry run. Then attach the disk (`scripts/seed_mock.py --attach <disk>`) and try `--apply`: refused, because it changed.
4. Detach it, apply, undo.
5. `uv run scripts/without.py DescribeAddresses scan`: two checks (NET-001 and EC2-001) cannot run, so the result is `partial`, not clean.

### 14.3 Resume lines

Fill the blanks only with numbers you measured. Use the first line after Phase 6, the second after Phases 4, 5 and 7, and the third after Phase 3.

- Built SpendSweep, a Python tool that finds and safely removes idle AWS resources: __ of __ planted problems found, __ false alarms, in a Terraform test lab on real AWS.
- Ran it nightly as a Kubernetes CronJob and shipped it with GitHub Actions, using keyless AWS access (OIDC), pinned actions and an image scan.
- Made every fix a dry run first, re-checked, backed up and reversible, with __ tests on __ safety guards.

If someone asks how it was built, say it plainly: you wrote and checked the spec, an AI assistant wrote much of the code, and you can explain and change every part. The "By hand" and "Explain" items are what make that true.

---

## Appendix C: IAM policies

Scanner:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ReadInventoryAndPrices",
      "Effect": "Allow",
      "Action": [
        "ec2:DescribeAddresses",
        "ec2:DescribeImages",
        "ec2:DescribeInstances",
        "ec2:DescribeInstanceTypes",
        "ec2:DescribeNatGateways",
        "ec2:DescribeRegions",
        "ec2:DescribeSnapshots",
        "ec2:DescribeVolumes",
        "ec2:DescribeVolumesModifications",
        "elasticloadbalancing:DescribeListeners",
        "elasticloadbalancing:DescribeLoadBalancers",
        "elasticloadbalancing:DescribeRules",
        "elasticloadbalancing:DescribeTags",
        "elasticloadbalancing:DescribeTargetGroups",
        "elasticloadbalancing:DescribeTargetHealth",
        "cloudwatch:GetMetricStatistics",
        "pricing:GetProducts"
      ],
      "Resource": "*"
    }
  ]
}
```

Fixer (attach the scanner policy as well, because the guards read before they act):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ChangeOnlyOptedInResources",
      "Effect": "Allow",
      "Action": [
        "ec2:DeleteVolume",
        "ec2:ModifyVolume",
        "ec2:ReleaseAddress",
        "ec2:StartInstances",
        "ec2:StopInstances"
      ],
      "Resource": [
        "arn:aws:ec2:*:*:volume/*",
        "arn:aws:ec2:*:*:instance/*",
        "arn:aws:ec2:*:*:elastic-ip/*"
      ],
      "Condition": { "StringEquals": { "aws:ResourceTag/spendsweep-fix": "allow" } }
    },
    {
      "Sid": "BackUpOptedInVolumes",
      "Effect": "Allow",
      "Action": "ec2:CreateSnapshot",
      "Resource": "arn:aws:ec2:*:*:volume/*",
      "Condition": { "StringEquals": { "aws:ResourceTag/spendsweep-fix": "allow" } }
    },
    {
      "Sid": "BackupsMustCarryTheBackupTag",
      "Effect": "Allow",
      "Action": "ec2:CreateSnapshot",
      "Resource": "arn:aws:ec2:*:*:snapshot/*",
      "Condition": { "Null": { "aws:RequestTag/spendsweep-backup-of": "false" } }
    },
    {
      "Sid": "RestoreOnlyFromOwnBackups",
      "Effect": "Allow",
      "Action": "ec2:CreateVolume",
      "Resource": "arn:aws:ec2:*:*:snapshot/*",
      "Condition": { "Null": { "aws:ResourceTag/spendsweep-backup-of": "false" } }
    },
    {
      "Sid": "RestoredVolumesStayOptedIn",
      "Effect": "Allow",
      "Action": "ec2:CreateVolume",
      "Resource": "arn:aws:ec2:*:*:volume/*",
      "Condition": { "StringEquals": { "aws:RequestTag/spendsweep-fix": "allow" } }
    },
    {
      "Sid": "DeleteOnlyOwnBackups",
      "Effect": "Allow",
      "Action": "ec2:DeleteSnapshot",
      "Resource": "arn:aws:ec2:*:*:snapshot/*",
      "Condition": { "Null": { "aws:ResourceTag/spendsweep-backup-of": "false" } }
    },
    {
      "Sid": "TagOnlyWhileCreating",
      "Effect": "Allow",
      "Action": "ec2:CreateTags",
      "Resource": ["arn:aws:ec2:*:*:snapshot/*", "arn:aws:ec2:*:*:volume/*"],
      "Condition": { "StringEquals": { "ec2:CreateAction": ["CreateSnapshot", "CreateVolume"] } }
    }
  ]
}
```

A linter may warn that `CreateSnapshot` and `CreateVolume` need both a volume and a snapshot resource. They have both, in separate statements, which is the pattern AWS documents.

## Appendix D: trust policy for GitHub Actions

Replace the three placeholders. `gh api repos/<owner>/<repo> --jq '[.owner.id, .id]'` prints the two IDs.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {
        "Federated": "arn:aws:iam::ACCOUNT_ID:oidc-provider/token.actions.githubusercontent.com"
      },
      "Action": "sts:AssumeRoleWithWebIdentity",
      "Condition": {
        "StringEquals": {
          "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
          "token.actions.githubusercontent.com:sub": "repo:sumitdeolia27@OWNER_ID/spendsweep@REPO_ID:ref:refs/heads/main"
        }
      }
    }
  ]
}
```

## Appendix E: nightly CronJob

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: spendsweep-nightly
  namespace: spendsweep
spec:
  schedule: "0 2 * * *"
  timeZone: Asia/Kolkata
  concurrencyPolicy: Forbid          # one writer for the SQLite file
  startingDeadlineSeconds: 21600     # laptop asleep at 02:00: still run if it wakes by 08:00
  successfulJobsHistoryLimit: 3
  failedJobsHistoryLimit: 3
  jobTemplate:
    spec:
      backoffLimit: 1                  # one retry after a crash
      podFailurePolicy:                # no retry when SpendSweep itself reported the problem
        rules:
          - action: FailJob
            onExitCodes: { containerName: scan, operator: In, values: [2, 3, 4] }
      activeDeadlineSeconds: 900
      template:
        spec:
          restartPolicy: Never
          serviceAccountName: spendsweep
          automountServiceAccountToken: false   # the job never talks to the Kubernetes API
          securityContext:
            runAsNonRoot: true
            runAsUser: 10001
            runAsGroup: 10001
            fsGroup: 10001
            seccompProfile: { type: RuntimeDefault }
          containers:
            - name: scan
              image: spendsweep:dev
              imagePullPolicy: IfNotPresent     # kind loads the image locally
              args: ["scan", "--config", "/etc/spendsweep/spendsweep.toml", "--notify"]
              envFrom:
                - secretRef: { name: spendsweep-env }
              env:
                - { name: AWS_ENDPOINT_URL, value: "http://mock-aws:5000" }
                - { name: SPENDSWEEP_DB, value: /data/spendsweep.db }
              resources:
                requests: { cpu: 50m, memory: 128Mi }
                limits: { memory: 256Mi }
              securityContext:
                allowPrivilegeEscalation: false
                readOnlyRootFilesystem: true
                capabilities: { drop: [ALL] }
              volumeMounts:
                - { name: data, mountPath: /data }
                - { name: config, mountPath: /etc/spendsweep, readOnly: true }
                - { name: tmp, mountPath: /tmp }
          volumes:
            - name: data
              persistentVolumeClaim: { claimName: spendsweep-data }
            - name: config
              configMap: { name: spendsweep-config }
            - name: tmp
              emptyDir: {}
```
