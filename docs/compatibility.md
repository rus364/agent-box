# Experimental releases and stored data

## Semantic Versioning

agent-box uses the initial-development `0.MINOR.PATCH` line of
[Semantic Versioning 2.0.0](https://semver.org/), restarted at `0.1.0`. Commands,
JSON output, configuration, defaults, platform requirements and stored formats may
change without compatibility guarantees, and breaking changes do not require 1.x.
Release notes describe changes and any fresh setup needed; published artifacts are
never replaced. The former 1.x-4.x releases are unsupported, with no upgrade or
downgrade path, so you may need to reinstall and configure again. See
[updating](installation.md#updating) and the
[publication reset](releasing.md#the-010-reset).

## Direct upgrades

Throughout 0.x there are no historical migrations, compatibility fallbacks, legacy
aliases, transitional releases or upgrade matrix. Missing optional settings take
current defaults. An unsupported stored format stops the operation and leaves the
original untouched. agent-box never silently resets or deletes user data.

The installer (uv, pipx or pacman) replaces the package. The first host agent
launch after a change refreshes configured integrations under a lock and records
success only when it completes. Unchanged launches and read-only commands do not
reapply; `agent-box config apply` applies by hand or retries. Running boxes keep
their launcher version: stop and relaunch to adopt a new one. Project files,
volumes and third-party data are never converted by a package change.

## Stored formats

Schema numbers describe representations, not product maturity, and are separate
from package versions. Global, project and personal settings use `version` 4, 2
and 1 respectively. Global proposals and workspace creation policies use
`format_version: 2`. An omitted version means schema 1.

agent-box refuses all earlier global formats. Move the old `config.json` out of its
active path, keep it as a private backup and run `agent-box config` to recreate
your settings. Changing only the version number leaves the old format in place.

Unreadable or unsupported records are refused without overwrite. A workspace
policy or cluster ownership record that cannot be read never authorizes cleanup.
User-edited and unowned skills, hooks and settings are kept. A later save can
remove abandoned `.agent-box.tmp.*` files over a day old in the same directory.

## Writing a migration

No historical handlers exist during 0.x. `agent_box/migrations.py` keeps the
generic schema, conversion, private backup, locking and atomic replacement
machinery for a future 1.x policy, which needs a separate explicit decision and
does not revive support for the former releases. Backups may contain credentials:
never log, commit or silently remove them.
