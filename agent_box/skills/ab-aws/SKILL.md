---
name: ab-aws
description: Use AWS CLI v2 from agent-box with the forwarded profiles. Use for aws commands, IAM policies, EKS access and AWS resource inspection or changes.
---

# ab-aws

## Account

- `aws configure list-profiles`: a box starts with forwarded profiles and their sources, possibly no `default`. Ask which if unclear and pass `--profile NAME` always.
- Before the first change run `aws sts get-caller-identity --profile NAME` and `aws configure get region --profile NAME`; report both.
- Treat profiles, role sources and shared SSO sessions as account access. Change only what was requested. Explain costs before creating resources.
- On `ExpiredToken` or SSO errors ask the user to sign in on the host and relaunch (box logins do not persist). Never ask for keys or print `~/.aws` or temporary credentials.

## Commands

- Use `--no-cli-pager` or `export AWS_PAGER=""` to prevent hangs.
- `--output json --query '...'` (client side), `--filters` (server side).
- Pages are followed automatically; if `--max-items` truncates output, follow `NextToken` before concluding anything is absent.
- Use `aws SERVICE wait CONDITION`, not sleep loops. Use `--dry-run` where supported in EC2. `s3 sync`, `cp`, `rm` have `--dryrun`. Always preview `s3 sync --delete`.
- An empty list often means the wrong region; IAM, Route 53 and CloudFront are global. Check options with `aws SERVICE COMMAND help`.

## IAM

- Validate each policy: `aws accessanalyzer validate-policy --profile NAME --policy-type IDENTITY_POLICY --policy-document file://policy.json` (bucket, key, trust: `RESOURCE_POLICY`; trust also `--validate-policy-resource-type AWS::IAM::AssumeRolePolicyDocument`). Say if you could not.
- `iam:PassRole` on `"*"` plus compute creation is privilege escalation: name role ARNs.
- `ForAllValues` is true when the key is missing: require the same key with `Null` set to false.
- Where supported, limit service trust with `aws:SourceAccount` or `aws:SourceArn`.
- Chained role sessions last at most an hour; new roles and instance profiles can take time to propagate.

## EKS

A forwarded kubeconfig using `aws eks get-token` needs the `aws` tool group and its profile forwarded. Forwarded kubeconfigs are read-only. Create a separate config with `aws eks update-kubeconfig --kubeconfig /tmp/NAME --name CLUSTER --profile NAME`. Follow `ab-kubernetes` if installed.
