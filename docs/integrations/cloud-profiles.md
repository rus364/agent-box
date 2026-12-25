# Cloud CLI profiles

Off by default. Chosen profiles of the host's `yc` and AWS CLI are copied into the
box, so agents run these CLIs there, including
[kubeconfigs](kubeconfigs.md) that authenticate with them.

**A profile is the whole cloud account.** It lets the agent do everything that
account may do, and a federated profile carries a refresh token valid for up to a
month. Forward one only to a box you would hand the account to.

```bash
agent-box config    # Credentials → Cloud CLI profiles
```

Turn **Enabled** on and tick **yc profiles** (from `~/.config/yandex-cloud`) or
**AWS profiles** (from `~/.aws`); nothing is ticked for you, `default` included.
Rows show how each profile signs in and never a key or token. A chosen profile the
host no longer has stays listed so you can untick it. Ticking a profile also ticks
the `yc` or `aws` [image group](../image.md), which is then needed for
`agent-box build`; without it the launch warns and still starts. One switch covers
both clouds.

```bash
agent-box --cloud-profiles claude       # forward the chosen profiles for this session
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
current if chosen, otherwise the first chosen one. A federated profile brings its
IAM and refresh token, which `yc` renews in the box without a browser. Sign in on
the host and launch again to refresh an expired copy, or sign in from the box with
[web links](links.md) (remote launches also need the displayed tunnel); that login
is replaced by the next launch. A box without host link access can still use cached
federated credentials.

Yandex reissues a refresh token used in its last seven days. If the old one then
stops working, a box that renewed it leaves the host's copy stale and you sign in
once on the host.

### AWS CLI v2

Only `~/.aws/config`, `~/.aws/credentials` and referenced caches under the account
home are read. Host `AWS_CONFIG_FILE`, `AWS_SHARED_CREDENTIALS_FILE`,
`AWS_LOGIN_CACHE_DIRECTORY`, `AWS_PROFILE` and credential variables are ignored.
The box has `aws`, `/usr/local/bin/aws` and `/usr/bin/aws`.

| Authentication | What is copied |
| --- | --- |
| Static or session keys | The selected entries; session keys cannot renew |
| IAM role with `source_profile` | The whole source chain; roles are assumed in the box |
| IAM Identity Center (SSO) | The `sso-session` section and its token cache with refresh material; legacy SSO needs a new login after expiry |
| `aws login` (`login_session`) | The login cache with its temporary credentials, refresh token and DPoP key |

**A role also exposes its source accounts**, shown in the selection details. A
shared SSO token can grant every account and role of that session, and a shared
login session its full access. Copying a profile is not a permission boundary.

Profiles keep their names: a bare `aws` uses `default` only if you forwarded it.
`aws sso login --profile NAME` (with [web links](links.md), or `--use-device-code`
for a remote browser) and `aws login` (`--remote`) work in the box; if the host
copy becomes stale after token rotation, sign in again on the host.

Profiles using `credential_process`, `credential_source`, external web-identity
token files or MFA are reported and skipped, with the roles that depend on them,
as are missing sources, cycles and incomplete SSO settings. External `ca_bundle`
files are not copied.
