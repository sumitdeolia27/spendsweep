# The nightly scan

Every night at about 02:07 in India, GitHub scans the real AWS account and sends one short message.
It is free, it only reads, and no AWS key is stored: GitHub signs a proof of which repo and branch is
running, and AWS accepts it only from `main` of this repo.

The log is public, so it shows no account or resource IDs, and neither does the message. To see the
IDs, run `uv run spendsweep scan` on your own computer.

## Set it up

1. Let AWS trust this repo. It shows the plan and asks first:

   ```bash
   aws login
   make nightly-on
   ```

2. Tell GitHub which role to use, without showing it:

   ```bash
   bash scripts/nightly.sh arn | gh secret set SCANNER_ROLE_ARN
   ```

3. Choose where the message goes.

   Gmail: make an [app password](https://support.google.com/accounts/answer/185833). Then this asks
   for it, sends you a test message, and saves it on GitHub only if the test worked:

   ```bash
   make nightly-email
   ```

   Or Slack: make an [incoming webhook](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/).

   ```bash
   gh secret set SPENDSWEEP_SLACK_WEBHOOK
   ```

   For another email provider, set the secrets `SPENDSWEEP_SMTP_URL`
   (`smtps://user:password@host`) and `SPENDSWEEP_EMAIL_TO` the same way.

4. Push, then try it: `gh workflow run nightly-scan.yml`

## Good to know

- A red run means that a check failed, the sign-in failed or the message was not sent.
- Each run starts with an empty database, so the message cannot say what is new since last night.
- GitHub switches the schedule off after 60 days without activity in the repo.
- Anyone who has the webhook URL can post in that Slack channel, but cannot read it. If it leaks,
  delete it in Slack and make a new one.
- `make nightly-off` stops AWS from trusting GitHub.
