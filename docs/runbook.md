# Runbook

What to do when something goes wrong. Run the commands in the project folder.

## A scan failed

`spendsweep` says why, and `echo $?` right after it shows the exit code:

| Code | Meaning | What to do |
|---|---|---|
| 1 | More waste than `--fail-over` allows | Nothing is broken. Look at the list |
| 2 | Wrong command or settings, or the alert was not sent | Read the message; it names the setting |
| 3 | Some checks failed | Read the lines that start with `FAILED` |
| 4 | AWS did not accept the sign-in | `aws login`, then try again |
| 5 | A guard refused the fix | Nothing was changed. See below |

`uv run spendsweep show` prints the last scan again, with its `FAILED` lines:

- `AccessDenied` or `UnauthorizedOperation`: the role lacks a permission. Compare it with
  [scanner.json](../infra/roles/scanner.json).
- `Throttling`, or a network error: run the scan again.

The other checks are still right. Only the failed ones say nothing about your account. "Could not be
judged" is not an error: AWS has too little data about that resource yet.

If it fails in the mock too (`make demo`), the problem is in SpendSweep, not in your account.

## The nightly job did not run

It is planned for 02:07 in India. GitHub can be late, sometimes by an hour or more.

```bash
gh run list --workflow nightly-scan.yml --limit 5
gh run view --log-failed        # choose the red one
```

| What you see | Why | What to do |
|---|---|---|
| No run at all | GitHub stops the schedule after 60 quiet days | `gh workflow enable nightly-scan.yml` |
| `Not authorized to perform sts:AssumeRoleWithWebIdentity` | AWS does not trust this branch | Run it from `main`. If it was `main`: `make nightly-on` |
| `the alert was not sent` | The password or webhook no longer works | `make nightly-email`, or a new Slack webhook |
| Green, but no message | It was sent | Look in the spam folder |

To run it now: `gh workflow run nightly-scan.yml`

In the practice cluster, Docker must be running at 02:00, or wake up before 08:00:

```bash
kubectl --context kind-spendsweep -n spendsweep get cronjobs,jobs
kubectl --context kind-spendsweep -n spendsweep logs job/NAME
make kind-demo                  # plant fresh waste and scan now
```

## Preparing for fixes

Set `fixer_role_arn` to the dedicated IAM role and add the account to `allowed_account_ids`.
The role must be distinct from the scanner. Update the deployed fixer policy from
[the repository](../infra/roles/fixer.json). Restrict edits to opt-in and backup tags to trusted
operators. Preserve the original database securely, since backup ownership depends on its records.

Disk deletion requires an encrypted source. Retain access to its KMS key for the entire backup
lifetime. A dry run cannot prove KMS access. Applying a fix creates a billable temporary disk,
checks its snapshot, size, zone, type, encryption and key, then removes it before deleting the
source. This checks EBS recovery, without reading application data. If recovery fails, inspect
the recorded trial disk and snapshot. The original stays in place. Review old backups without
encryption or expiry records manually before any deletion or recovery.

## A fix was refused

Nothing was changed, and the message says which guard said no.

| Message | What to do |
|---|---|
| `is not in allowed_account_ids` | Add your account to `spendsweep.toml` |
| `does not have the tag spendsweep-fix=allow` | Add that tag in AWS, if you are sure |
| `the resource changed since the scan` or `the problem is gone` | Look at the resource, then scan again |
| `the last scan is more than 24 hours old` | Scan again |
| `an earlier fix is not finished yet` | Wait a few minutes and run the same command again |

If the program stopped in the middle, run `fix ... --apply` again. It first finishes or reports what
was left, before it starts anything new.

## Undo a fix

Every fix ends by printing its undo command. The Fixes page of `uv run spendsweep serve` lists them
all.

```bash
uv run spendsweep undo ACTION_ID            # only shows the plan
uv run spendsweep undo ACTION_ID --apply    # asks for the resource ID, then does it
```

| Fix | What you get back |
|---|---|
| Deleted disk | A new disk from the backup, with a **new ID**. Attach it yourself. Works while the backup exists: 14 days, and after that until it is pruned |
| gp2 changed to gp3 | gp2 again. AWS allows only 4 changes per disk in 24 hours |
| Stopped server | It runs again. Its automatic public IP is different |
| Released Elastic IP | Perhaps nothing. The message shows the AWS command that asks for the same address |

`uv run spendsweep backups list` shows the backups and what they cost.
`uv run spendsweep backups prune --apply` deletes only expired backups matching a unique local action and the live AWS metadata.

## Remove everything

First look for backups with `uv run spendsweep backups list`. They cost money and stay, so delete
the ones you do not need in the AWS console, under **EC2 > Snapshots**.

In AWS, in this order:

```bash
aws login
make nightly-off     # GitHub can no longer sign in
make lab-down        # only if you built the lab
make roles-down      # delete the two roles; it shows them and asks
```

On GitHub:

```bash
gh workflow disable nightly-scan.yml
gh secret delete SCANNER_ROLE_ARN
gh secret delete SPENDSWEEP_SMTP_URL
gh secret delete SPENDSWEEP_EMAIL_TO
```

Also delete the [app password](https://myaccount.google.com/apppasswords) in Google, or the webhook
in Slack.

On this computer:

```bash
make kind-down       # the practice cluster and its data
docker image rm spendsweep:dev spendsweep-mock:dev
```

Then delete the project folder. It holds the history (`spendsweep.db`), and with it the list of
fixes that can be undone.
