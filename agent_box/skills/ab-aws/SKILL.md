---
name: ab-aws
description: Use AWS CLI v2 from agent-box with the forwarded profiles. Use for aws commands, IAM policies, EKS access and AWS resource inspection or changes.
---

# ab-aws

## Know whose account it is

- List profiles with `aws configure list-profiles`. A box has only the profiles the owner forwarded and the source profiles they depend on, and there may be no `default`: ask which one to use if the task does not say, and pass `--profile NAME` in every command.
- Before the first change, run `aws sts get-caller-identity --profile NAME` and check the region with `aws configure get region --profile NAME`. State the account and region in your report.
- A forwarded profile carries the whole account's rights. Read freely; create, change or delete only what the user asked for. Say what costs money before creating it.
- On `ExpiredToken` or an SSO error, ask the user to sign in on the host and launch agent-box again. A login made in the box is lost at the next launch. Never ask for keys, and never print `~/.aws` or temporary credentials.

## Run commands well

- Disable the pager: `export AWS_PAGER=""` or `--no-cli-pager`. It hangs non-interactive sessions.
- Request what you need: `--output json --query '...'`. `--query` filters after download, `--filters` on the server.
- The CLI follows pages by itself. `--max-items` cuts the result and prints `NextToken`; a short list is not proof that nothing else exists.
- Use `aws SERVICE wait CONDITION` instead of sleep loops. EC2 supports `--dry-run`; S3 `sync`, `cp` and `rm` support `--dryrun`. Preview `s3 sync --delete` every time.
- An empty list often means the wrong region. IAM, Route 53 and CloudFront are global.
- Check unfamiliar options in `aws SERVICE COMMAND help` rather than guessing.

## IAM mistakes to avoid

- Validate each policy you write: `aws accessanalyzer validate-policy --profile NAME --policy-type IDENTITY_POLICY --policy-document file://policy.json`. For a bucket, key or role trust policy use `RESOURCE_POLICY`; a trust policy also takes `--validate-policy-resource-type AWS::IAM::AssumeRolePolicyDocument`. Say so if you could not run it.
- `iam:PassRole` on `"*"` together with rights to create compute is privilege escalation. Name the role ARNs.
- `ForAllValues` is true when the key is missing. Add a `Null` condition on the same key.
- A service role's trust policy needs `aws:SourceAccount` or `aws:SourceArn` against confused-deputy access.
- A chained role session lasts at most one hour. A new role or instance profile may take several seconds to become usable.

## EKS

A forwarded kubeconfig that runs `aws eks get-token` needs its AWS profile forwarded too. Kubeconfigs in a box are read-only: write a new one with `aws eks update-kubeconfig --kubeconfig /tmp/NAME --name CLUSTER --profile NAME`. Then follow `ab-kubernetes`, if installed.
