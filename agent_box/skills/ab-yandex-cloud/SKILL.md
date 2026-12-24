---
name: ab-yandex-cloud
description: Use the Yandex Cloud CLI (yc) from agent-box with the forwarded profiles. Use for yc commands, Managed Kubernetes access, Container Registry and Yandex Cloud resource inspection or changes.
---

# ab-yandex-cloud

## Know whose cloud it is

- `yc config profile list` shows the forwarded profiles. Pass `--profile NAME` in every command instead of `yc config profile activate`: other sessions of the project share the active profile.
- Before the first change, run `yc iam whoami --profile NAME` and read the cloud and folder with `yc config get cloud-id --profile NAME` and `yc config get folder-id --profile NAME`. Do not run `yc config list`: it can print the token. State the folder in your report.
- A forwarded profile carries the whole account's rights. Read freely; create, change or delete only what the user asked for. Say what costs money before creating it.
- On an authentication error, ask the user to sign in on the host and launch agent-box again. `yc config set` and logins made in a box are lost at the next launch. Never print IAM tokens or keys.

## Run commands well

- Commands work in one folder. An empty list often means the wrong one: pass `--folder-id ID`, and list folders with `yc resource-manager folder list`.
- Use `--format json`, optionally with `--query` in jq syntax. Tables omit fields.
- Add `--no-browser` when no one can finish a login.
- `list` stops at `--limit`, 1000 by default.
- Changes wait for the operation to finish. With `--async`, follow it with `yc operation wait ID`.
- Pass resource IDs, not names, to anything that deletes or changes.
- Check unfamiliar options with `yc GROUP COMMAND --help` rather than guessing. Service names differ from AWS and Google Cloud.

## Registry and Object Storage

- Podman, if installed, needs no Docker helper: `yc iam create-token --profile NAME | podman login --username iam --password-stdin cr.yandex`. The token lasts up to 12 hours. In a box with forwarded registry logins the login file is read-only; add `--authfile /tmp/auth.json` to `login` and later commands.
- Object Storage also speaks S3 through the AWS CLI, a separate tool group: `aws s3 --endpoint-url https://storage.yandexcloud.net`, with a static access key of a service account rather than an IAM token.

## Managed Kubernetes

Kubeconfigs in a box are read-only when forwarded, so write a separate file: `yc managed-kubernetes cluster get-credentials CLUSTER --external --kubeconfig /tmp/NAME --profile NAME`. Use `--internal` only from inside that cloud network. Then follow `ab-kubernetes`, if installed.
