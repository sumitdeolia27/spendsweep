# Changelog

## 1.0.0, 30 December 2026

- The accuracy is measured on real AWS: 6 of 6 planted problems found, 0 of 5 look-alikes flagged.
- A scan of real AWS every night on GitHub, without a stored key, and a message by email or Slack.
- A local dashboard in React and TypeScript, with a fix button behind the same guards.
- `scan --redact` hides account and resource IDs, and `scan --notify` sends the message.
- The live gp3 price is the one for one zone. Before, AWS returned two prices and it was not used.
- `make setup` installs Node when it is missing.
- `make roles-down` deletes the two AWS roles.
- A runbook, an architecture picture, and notes on why it is built this way.

## 0.1.0, 29 December 2026

The first release.

- Eight checks with prices, and a history that knows what is new and what is gone.
- Four fixes, each with a dry run, guards and a record. Undo, and backups that expire.
- A Docker image, a nightly job in a local Kubernetes cluster, and checks on GitHub.
