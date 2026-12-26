---
name: ab-yandex-cloud
description: Use the Yandex Cloud CLI (yc) from agent-box with the forwarded profiles. Use for yc commands, Managed Kubernetes access, Container Registry and Yandex Cloud resource inspection or changes.
---

# ab-yandex-cloud

## Cloud and folder

- `yc config profile list` shows forwarded profiles. Pass `--profile NAME` always, never `profile activate` (sessions share the active one).
- Before the first change run `yc iam whoami --profile NAME`, `yc config get cloud-id --profile NAME` and `yc config get folder-id --profile NAME`; report the folder. Never `yc config list`: it can print the token.
- Treat forwarded profiles and cached refresh tokens as account access. Change only what was requested. Explain costs before creating resources.
- On auth errors ask the user to sign in on the host and relaunch (`yc config set` and logins are overwritten at launch). Never print tokens or keys.

## Commands

- An empty list often means the wrong folder: pass `--folder-id ID` (`yc resource-manager folder list --profile NAME`).
- Use `--format json` (`--query` is jq); tables omit fields. Add `--no-browser` when nobody can log in.
- `list` stops at `--limit`, 1000 by default.
- Changes wait; with `--async` follow with `yc operation wait ID --profile NAME`.
- Delete and change by ID, not name. Check `yc GROUP COMMAND --help`; service names differ from AWS and Google.

## Registry and Object Storage

- `yc iam create-token --profile NAME | podman login --username iam --password-stdin cr.yandex` (up to 12 hours). With forwarded read-only logins add `--authfile /tmp/auth.json` to login and later commands.
- Object Storage is S3: `aws s3 --endpoint-url https://storage.yandexcloud.net` (AWS tool group) with a service account static key, not an IAM token.

## Managed Kubernetes

Forwarded kubeconfigs are read-only. Write a separate file with `yc managed-kubernetes cluster get-credentials CLUSTER --external --kubeconfig /tmp/NAME --profile NAME` (`--internal` only inside that network), then follow `ab-kubernetes` if installed.
