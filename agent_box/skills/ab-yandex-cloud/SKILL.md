---
name: ab-yandex-cloud
description: Use the Yandex Cloud CLI (yc) from agent-box with the forwarded profiles. Use for yc commands, Managed Kubernetes access, Container Registry and Yandex Cloud resource inspection or changes.
---

# ab-yandex-cloud

## Cloud and folder

- `yc config profile list` shows forwarded profiles. Pass `--profile NAME` always, never `profile activate` (sessions share the active one).
- Before the first change run `yc iam whoami --profile NAME`, `yc config get cloud-id` and `folder-id` (same `--profile`); report the folder. Never `yc config list`: it can print the token.
- A profile has the whole account's rights: read freely, change only what was asked, state costs before creating.
- On auth errors ask the user to sign in on the host and relaunch (box logins do not persist). Never print tokens or keys.

## Commands

- An empty list often means the wrong folder: pass `--folder-id ID` (`yc resource-manager folder list`).
- Use `--format json` (`--query` is jq); tables omit fields. Add `--no-browser` when nobody can log in.
- `list` stops at `--limit`, 1000 by default.
- Changes wait; with `--async` follow with `yc operation wait ID`.
- Delete and change by ID, not name. Check `yc GROUP COMMAND --help`; service names differ from AWS and Google.

## Registry and Object Storage

- `yc iam create-token --profile NAME | podman login --username iam --password-stdin cr.yandex` (12 hours; with forwarded read-only logins add `--authfile /tmp/auth.json`).
- Object Storage is S3: `aws s3 --endpoint-url https://storage.yandexcloud.net` (AWS tool group) with a service account static key, not an IAM token.

## Managed Kubernetes

Box kubeconfigs are read-only: `yc managed-kubernetes cluster get-credentials CLUSTER --external --kubeconfig /tmp/NAME --profile NAME` (`--internal` only inside that network), then `ab-kubernetes`.
