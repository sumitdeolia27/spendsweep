# The lab on real AWS

It plants six problems and five look-alikes in your own AWS account, to measure what SpendSweep
finds. It costs about ₹4 an hour. **Forgotten for a month it costs ₹3,100**, so delete it the same
day.

## Once, by hand

AWS has two kinds of accounts. If **IAM > Users > Create user** offers no console access, you have
the [new kind](https://docs.aws.amazon.com/accounts/latest/reference/sign-in-new.html).

New kind:

1. There is no root user, and an IAM user is not needed: `aws login` uses your own sign-in.
2. In [AWS Settings](https://settings.aws.com), turn on MFA and check that the project's region is
   `ap-south-1`.
3. The free plan does not bill you. On the paid plan, set a spend limit there.

Older kind:

1. Sign in to the [AWS console](https://console.aws.amazon.com/) and open **IAM > Users > Create
   user**. Allow console access. Attach the policies `AdministratorAccess` and
   `SignInLocalDevelopmentAccess`.
2. In that user, open **Security credentials** and add MFA. From now on use this user, not root.
3. Open **Billing > Budgets** and make a monthly budget of $5 with an email alert.

Then, for both, install the tools and sign in:

```bash
bash scripts/install-aws.sh
aws login
aws sts get-caller-identity
```

The region is `ap-south-1`. The last command must not end in `:root`.

## Run it

```bash
make lab-up        # shows the plan and the cost, then asks
# wait 75 minutes: start-up work must not count as activity
make lab-report    # scans, and writes docs/accuracy.md
make lab-down      # review and confirm the saved plan and remaining lab resources
```

`make lab-status` lists what still exists. It prints nothing when all is gone.

To try fixes, point `spendsweep` at the lab, and then use it as usual:

```bash
eval "$(bash scripts/lab.sh env)"
uv run spendsweep fix <id>            # only shows the plan
uv run spendsweep fix <id> --apply    # asks for the ID, then does it
```

## Good to know

- `.lab/` and the Terraform state hold your account number. Git ignores both.
- Keep the private `.lab` directory and Terraform state together. Creation saves the expected
  account, a random lab ID and the resource inventory. Teardown checks all three, shows the
  Terraform plan and asks for the account and lab ID. Confirm remaining recorded resources
  separately. A different account, foreign resource or missing inventory stops cleanup.
  For older labs or partial builds without the manifest, review state and resource IDs manually
  in the original account. Unremoved resources can still incur charges.
- `lab-down` also deletes recorded backups of lab disks. It leaves the two IAM roles,
  which are free. `make roles-down` deletes them.
- A deleted server stays visible in the console for about an hour. It costs nothing.
