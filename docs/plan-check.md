# Check a Terraform plan

`spendsweep plan` looks at a plan before `terraform apply`. It never contacts AWS and needs no
sign-in.

## On your computer

```bash
terraform plan -out=tfplan
terraform show -json tfplan > plan.json
uv run spendsweep plan plan.json --fail-over 50 --require-tag project
```

A plan can hold passwords. Do not commit `tfplan` or `plan.json`.

| Exit code | Meaning |
|---|---|
| 0 | Nothing to complain about |
| 1 | A gp2 disk that would be cheaper as gp3, missing tags, or a cost above `--fail-over` |
| 2 | The file is not a finished plan |
| 3 | The limit could not be checked, because something new has an unknown price |

- Without `--require-tag`, a resource needs at least one tag, whichever it is.
- Without `--fail-over`, the cost is shown and never fails the check.
- After exit code 3, either write down what is missing (the report says what, for example
  `volume_type`), or add `--allow-unpriced`.
- Prices are for Mumbai (`ap-south-1`), Linux servers. In other regions a price is unknown.
- Priced: servers, disks, Elastic IPs, zonal NAT gateways and application load balancers. Everything
  else that can cost money is named in the report as not priced.
- Only what the plan adds counts. An old gp2 disk that stays as it is, is a job for
  `spendsweep scan`.

## On GitHub

Add these steps after the ones that already make your plan:

```yaml
      - run: terraform show -json tfplan > "$RUNNER_TEMP/plan.json"
      - uses: sumitdeolia27/spendsweep@v1.1.0
        with:
          plan: ${{ runner.temp }}/plan.json
          fail-over: 50
          require-tags: project
```

The report is in the log and in the summary of the run. The pull request gets a red or a green mark.
Red alone does not block the merge button: that needs a branch rule on `main` that requires the
check.

This repository tries the action on [its own example](../examples/terraform/main.tf) on every push:
the careful version must pass, and the wasteful one must fail with exit code 1 and the expected
PLAN-001 and PLAN-002 lines. A crash also ends with a red mark, so
[a script](../scripts/plan-test.sh) looks at the reason too.
