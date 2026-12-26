# Cloud CLI profiles

Off by default. Chosen profiles of the host's `yc` and AWS CLI are copied into the
box, so agents run these CLIs there, including
[kubeconfigs](kubeconfigs.md) that authenticate with them.

**A profile gives the box the account's permissions.** A federated profile
can also expose a long-lived refresh token.

```bash
agent-box config    # Credentials → Cloud CLI profiles
```

Turn **Enabled** on and tick **yc profiles** (from `~/.config/yandex-cloud`) or
**AWS profiles** (from `~/.aws`); nothing is ticked for you, `default` included.
Rows show how each profile signs in and never a key or token. A chosen profile the
host no longer has stays listed so you can untick it. With forwarding on, the
menu selects the matching `yc` or `aws` [image group](../image.md). You can
install either tool alone. A missing group warns at launch. One switch covers
both clouds.

```bash
agent-box --cloud-profiles claude       # forward the chosen profiles to the box
agent-box --no-cloud-profiles claude    # withhold them
```

## In the box

The box gets its own writable `~/.config/yandex-cloud` and/or `~/.aws` with only
the chosen profiles and what they depend on. Host history, logs and other profiles
stay on the host, agent-box never runs `yc` or AWS on the host, and it never writes
the host's files. Changes made in the box, such as `yc config set`, are lost: each
launch copies the files from the host again, with the selection the box was
created with. Changing the switch or selection needs `agent-box stop` and a
relaunch.

### Yandex Cloud

`yc` is on PATH and at `~/yandex-cloud/bin/yc`. The host's `current` profile stays
current if chosen, otherwise the first available selection. Instance service
accounts require Yandex Cloud VM metadata. A federated profile brings any cached
credentials. An available refresh token can renew IAM access for up to 31 days
without a browser. If renewal fails or leaves the host token stale, sign in on
the host and relaunch. For a temporary box login use [web links](links.md) and
the displayed tunnel for remote launches.

### AWS CLI v2

Only `~/.aws/config`, `~/.aws/credentials` and referenced caches under the account
home are read. Host `AWS_CONFIG_FILE`, `AWS_SHARED_CREDENTIALS_FILE`,
`AWS_LOGIN_CACHE_DIRECTORY`, `AWS_PROFILE` and credential variables are ignored.
The box has `aws`, `/usr/local/bin/aws` and `/usr/bin/aws`. Each refresh drops
missing or invalid copies and clears `~/.aws/cli/cache` so removed sources
cannot leave usable role credentials.

| Authentication | What is copied |
| --- | --- |
| Static or session keys | The selected entries; session keys cannot renew |
| IAM role with `source_profile` | The source chain, including static keys in a self-referencing profile. Roles are assumed in the box |
| IAM Identity Center (SSO) | The `sso-session` section and its token cache with refresh material; legacy SSO needs a new login after expiry |
| `aws login` (`login_session`) | The login cache with its temporary credentials, refresh token and DPoP key |

**A role also exposes its source accounts**, shown in the selection details. A
shared SSO token can grant every account and role of that session, and a shared
login session its full access. Copying a profile is not a permission boundary.

Profiles keep their names: a bare `aws` uses `default` only if you forwarded it.
`aws sso login --profile NAME` (with [web links](links.md), or `--use-device-code`
for a remote browser) and `aws login --profile NAME` (`--remote`) work in the
box. If token rotation leaves the host copy stale, sign in again on the host.

Profiles using `credential_process`, `credential_source`, external web-identity
token files or MFA are reported and skipped, with the roles that depend on them,
as are missing sources, other cycles and incomplete SSO settings. Referenced
`services` sections are copied. External `ca_bundle` files stay on the host.
