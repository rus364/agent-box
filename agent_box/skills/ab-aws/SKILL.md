---
name: ab-aws
description: Use AWS CLI v2 from agent-box with the forwarded profiles. Use for aws commands, IAM policies, EKS access and AWS resource inspection or changes.
---

# ab-aws

## Account

- `aws configure list-profiles`: only forwarded profiles and their sources, maybe no `default`; ask which if unclear and pass `--profile NAME` always.
- Before the first change run `aws sts get-caller-identity --profile NAME` and `aws configure get region --profile NAME`; report both.
- A profile has the whole account's rights: read freely, change only what was asked, state costs before creating.
- On `ExpiredToken` or SSO errors ask the user to sign in on the host and relaunch (box logins do not persist). Never ask for keys or print `~/.aws` or temporary credentials.

## Commands

- Use `--no-cli-pager` or `AWS_PAGER=""`; the pager hangs.
- `--output json --query '...'` (client side), `--filters` (server side).
- Pages are followed automatically; `--max-items` cuts and prints `NextToken`.
- Use `aws SERVICE wait CONDITION`, not sleep loops. EC2 has `--dry-run`; `s3 sync`, `cp`, `rm` have `--dryrun`. Always preview `s3 sync --delete`.
- An empty list often means the wrong region; IAM, Route 53 and CloudFront are global. Check options with `aws SERVICE COMMAND help`.

## IAM

- Validate each policy: `aws accessanalyzer validate-policy --profile NAME --policy-type IDENTITY_POLICY --policy-document file://policy.json` (bucket, key, trust: `RESOURCE_POLICY`; trust also `--validate-policy-resource-type AWS::IAM::AssumeRolePolicyDocument`). Say if you could not.
- `iam:PassRole` on `"*"` plus compute creation is privilege escalation: name role ARNs.
- `ForAllValues` is true when the key is missing: add a `Null` condition.
- Service role trust needs `aws:SourceAccount` or `aws:SourceArn`.
- Chained role sessions last at most an hour; new roles take seconds to work.

## EKS

A forwarded kubeconfig using `aws eks get-token` needs its profile forwarded. Box kubeconfigs are read-only: `aws eks update-kubeconfig --kubeconfig /tmp/NAME --name CLUSTER --profile NAME`, then `ab-kubernetes`.
