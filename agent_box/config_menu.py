"""A dependency-free terminal form; no writes occur until Save and apply."""
from __future__ import annotations

import copy
import json
import sys
import textwrap
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .config import (AGENT_EFFORTS, AGENT_LABELS, AGENT_PROVIDERS, CHOICES, EXTERNAL_ENDPOINTS, REVIEW_PRESETS, PersonalBrowserConfig,
                     TOOL_GROUP_HELP, TRACKER_PROVIDERS, AgentProxyConfig, Config, CredentialsConfig, EnvConfig,
                     TrackerConnection, candidate_label, candidate_list, model_entry, reviewer_list_contains, validate)
from . import api_models, freehand, speed
from .errors import AgentBoxError
from .external_config import (API_EFFORTS, MCODE_FORMATS, EFFORTS, SHARED_DEFAULTS, ExternalProvider, agy_endpoint_base, cli_models, cli_settings, draft_agy_gateway, effective_model,
                              external_model_entry, http_endpoint, model_settings, valid_model, valid_name,
                              validate_connections)
from .model_catalog import load_model_catalogs
from .usage_config import STORAGE as USAGE_LAYOUT_PATH

_HOST_BYPASS = (" Global only, off by default. Commands can run with your host permissions. "
                "Explicit permission options win. Boxes and managed roles keep their own policies.")
_FREEHAND_PERMISSIONS = ("Freehand has no sandbox or approval prompts. Its commands run automatically "
                         "with your permissions on the host or within the box's limits.")

HELP = {
    "workflow.text_max_bytes": "Maximum delivered UTF-8 bytes (default 65536). Oversized notes/reports use the configured scout once; requirements stay exact and unresolved overflow stops delivery. Diffs are read on demand. Global only; not a session spending budget.",
    "workflow.text_retention_days": "Keep temporary text pages for this many days (default 7). New entries keep their creation-time expiry; setting changes affect new entries. Writes/preparation silently clean expired owned entries. Reads do not delete files. Global only.",
    "box.network": "Publish workspace or k3s services, reach selected host services, or explicitly share the host network. Changes need a stopped workspace.",
    "box.network.mode": "default keeps isolated networking. host shares host localhost and ports, including nested containers; wildcard listeners may reach the LAN. A project file cannot set it; --network overrides one container lifetime. Not native --host execution.",
    "box.network.ports": "JSON list of [IP:]HOST:CONTAINER[/tcp|udp] workspace publications. Default 127.0.0.1 and TCP. Use [::1] for IPv6. An explicit non-loopback IP makes the service accessible from other computers (global/CLI only). Applications must listen on the container interface, not only localhost. Example: [\"8080:3000\"].",
    "box.network.host_ports": "JSON list of HOST:WORKSPACE[/tcp|udp] forwards into workspace localhost, such as [\"5432:15432\"]. Off by default; a project file cannot set it. Requires pasta. No host filesystem access; all processes in the workspace can use the selected host service.",
    "usage": (
        "Display layout for the terminal, panel and status lines. Enable built-ins individually, add named scripts "
        "or create a rotation group. New scripts start disabled. Script text appears only in its editor. "
        "Use environment variables for command secrets. Global only."
    ),
    "agents": "Choose your CLIs, permissions, provider APIs and host variables. " + _FREEHAND_PERMISSIONS,
    "box": "What the workspace box is built with, the k3s cluster and nested Podman storage beside it, sound, and its environment.",
    "credentials": "Host identity and credentials the box's own tools may use. Everything that exposes a credential is off by default.",
    "host": "Host-owned notifications, personal desktop browser access and Claude skill links. A project file cannot set it.",
    "host.herdr_desktop": "Verified Herdr Desktop terminals use automatic registration. An explicit false in the global configuration opts out.",
    "workflow.language": ("Engineering language, such as English or Deutsch: code comments, docstrings, documentation, commits, "
                 "pull requests and review replies. Also the tracker fallback unless Tracker language overrides it. "
                 "Empty keeps English for engineering and each task's language for the tracker. "
                 "Conversation with you stays in your language; agent handoffs and agent-box output stay English. A project may override it."),
    "workflow.tracker_language": ("Language of tracker tasks, plans, comments, normalization, adoption and plan sync. "
                 "Empty inherits Engineering language; when both are empty, new tasks use your interaction language "
                 "and existing tasks keep their language. A project may override it; no bulk translation."),
    "agents.default": "A bare `agent-box` starts this CLI. An explicit name wins. A project file cannot set it. " + _FREEHAND_PERMISSIONS,
    "agents.funes": "All five CLIs on the host and in outer boxes can search local transcripts across projects, including sensitive tool output. Index Claude Code, Codex and Antigravity CLI in ~/.funes or FUNES_HOME. Bound homes and homes inside agent profiles or agent-box state get a separate local index. Requires jq and about 680 MiB of downloads. Off stops new refreshes and keeps data. Stop and relaunch existing boxes to change access.",
    "agents.claude": "Claude session settings, including --host, and its status line. A project file cannot set it.",
    "agents.claude.remote_control": "Request Remote Control for new interactive Claude sessions, including --host. Off preserves native behavior. Resume and explicit settings use the ordinary launch. Requires eligible Claude login.",
    "agents.claude.bypass_permissions": "Add --dangerously-skip-permissions to ordinary Claude box sessions unless you use --safe-mode or --settings. Off keeps native permissions. Explicit permission options win. Independent of --host and managed roles.",
    "agents.claude.host_bypass_permissions": "Add --dangerously-skip-permissions to ordinary Claude --host sessions unless you use --safe-mode or --settings." + _HOST_BYPASS,
    "agents.claude.statusline": "Activate the agent-box renderer in Claude. Existing user-owned status lines stay in place. Configure its usage blocks under Usage. Changes apply after Save and apply.",
    "agents.claude.statusline.enabled": "Keep Claude's status line pointed at agent-box. An existing user-owned status line is never overwritten.",
    "agents.codex": "Codex session settings, including --host and exec.",
    "agents.mcode": "Choose permissions for MiniMax Code exec. Interactive sessions have no bypass flag. Use /permission full in the TUI to grant full access.",
    "agents.mcode.bypass_permissions": "Add --permission full only to ordinary mcode exec in a box. Global only, off by default. Explicit --permission wins. The TUI, --host and managed roles keep their own policies.",
    "agents.mcode.host_bypass_permissions": "Add --permission full only to ordinary --host mcode exec. The TUI keeps its own policy." + _HOST_BYPASS,
    "agents.agy": "Configure Antigravity CLI permissions, Remote Control and status display.",
    "agents.agy.remote_control": "Request Remote Control for new interactive Antigravity sessions on the host or in a box. Requires Google sign-in. Resume, API-key billing and explicit settings keep their native launch behavior.",
    "agents.agy.bypass_permissions": "Add --dangerously-skip-permissions to ordinary Antigravity box sessions unless you use --mode, --sandbox or a --settings file. Off keeps native permissions. Explicit permission options win. Independent of --host and workflow permissions.",
    "agents.agy.host_bypass_permissions": "Add --dangerously-skip-permissions to ordinary Antigravity --host sessions unless you use --mode, --sandbox or a --settings file. Separate from workflow permissions." + _HOST_BYPASS,
    "agents.agy.workflow_permissions": "Allow Antigravity to run agent-box tracker and workflow commands and routine Git operations. Grant its sandbox read/write access to the dedicated workflow state directory. Existing ask and deny rules take precedence.",
    "agents.agy.statusline": "Add the agent-box line alongside Antigravity's native status display in the host and workspace. A native command keeps its slot. Use Antigravity's /statusline toggle to show or hide the custom line and Usage to choose its blocks.",
    "agents.codex.remote_control": (
        "Request Remote Control through a private app-server for new interactive Codex sessions. "
        "Unsupported launches keep the ordinary CLI. Only one Remote Control server can stay online per CODEX_HOME, so host config apply disables "
        "Remote Control on the native Codex daemon. To use the native daemon for Remote Control again, "
        "turn this off and run codex app-server daemon enable-remote-control."
    ),
    "agents.codex.bypass_permissions": "Add --dangerously-bypass-approvals-and-sandbox to ordinary Codex box sessions unless you select a profile (--profile or -p). Off keeps native permissions. Explicit permission options win. Can prevent remote /resume. Independent of --host and managed roles.",
    "agents.codex.host_bypass_permissions": "Add --dangerously-bypass-approvals-and-sandbox to ordinary Codex --host sessions unless you select a profile (--profile or -p). Can prevent remote /resume." + _HOST_BYPASS,
    "agents.codex.native_agent_wait": "Cache-aware waiting for native Codex subagents in tracked workflow sessions. Global only.",
    "agents.codex.native_agent_wait.enabled": "Set the root coordinator's default wait interval for native subagents. Off leaves Codex's native wait default unchanged.",
    "agents.codex.native_agent_wait.interval_seconds": "Seconds between coordinator turns while native subagents are still running, from 10 through 3600. Default 1680 keeps each turn inside the 30-minute prompt-cache guarantee.",
    "host.notifications": "Outbound Telegram notices for top-level turns and foreground prompts. A bot token and chat ID are required.",
    "host.notifications.enabled": "Send Telegram notices when a bot token and chat ID are configured.",
    "host.notifications.telegram_token": "Telegram bot token for delivery and optional session control. The value is masked in the menu and saved in the protected config file.",
    "host.notifications.telegram_chat_id": "Telegram destination chat ID. Control requires a numeric chat ID.",
    "host.notifications.telegram_control": "Allow the configured Telegram user to read and control eligible private tmux launches. Requires notices and both numeric IDs. Relaunch to change the grant.",
    "host.notifications.telegram_user_id": "Numeric Telegram user ID authorized to control sessions in the configured chat.",
    "credentials.github": "Choose which host GitHub credentials, if any, are exposed inside workspace boxes.",
    "credentials.github.token": "Read the host gh token and forward it as GH_TOKEN. Disabled by default because it exposes a live credential to the box.",
    "credentials.github.config": "Copy the host gh configuration into the box. Disabled by default because that directory normally contains authentication data.",
    "credentials.gitlab": "Choose whether host GitLab CLI configuration is exposed inside workspace boxes.",
    "credentials.gitlab.config": "Copy glab configuration and file/keyring access tokens when creating a box. Requires host glab for keyring; OAuth copies expire without refresh. Disabled by default. For untrusted certificates, --env GLAB_SKIP_TLS_VERIFY=true disables glab TLS verification; it can also be saved in box.env.set.",
    "credentials.registries": "Forward the container registry and Helm repository logins you choose from the host's own login files. Copies are re-rendered at every launch, so a login renewed on the host reaches the box at its next launch. Off by default; --[no-]registries overrides it for one session.",
    "credentials.registries.enabled": "Forward the chosen logins into workspace boxes, read-only. Disabled by default because they reach private images and charts. Changing it recreates the box.",
    "credentials.registries.hosts": "Registry hosts found in the podman/skopeo and Helm OCI auth files on the host. Each source is filtered into its own copy; logins kept by a credential helper cannot be forwarded.",
    "credentials.registries.helm_repositories": "Helm repositories found in the host's repositories.yaml, forwarded with their credentials. The box keeps its own index cache; refresh it with helm repo update.",
    "credentials.kubernetes": "Forward the kubeconfig files you choose from the host's ~/.kube into the box's ~/.kube, each whole, unmerged and under its own name; credentials stay read-only and ~/.kube/cache stays writable. Built-in k3s selects ~/.kube/k3s.yaml through KUBECONFIG; a host file with that name conflicts. Copies are re-rendered at every launch. Off by default; --[no-]kubeconfigs overrides it for one session.",
    "credentials.kubernetes.enabled": "Forward the chosen kubeconfigs into workspace boxes, read-only. Disabled by default because a kubeconfig reaches a real cluster. Turning it on with files chosen also ticks the kubernetes tool group. Changing it recreates the box.",
    "credentials.kubernetes.files": "Kubeconfigs found in the host's ~/.kube, symlinks included, each marked with how it authenticates. exec: yc and aws eks get-token need their matching profiles and tool groups in Cloud CLI profiles; other exec plugins do not run inside the box. A chosen config is kubectl's default cluster unless k3s is on, which keeps its own as the default.",
    "credentials.cloud": "Forward the cloud CLI profiles you choose from the host into the box, each with its sign-in: the agent can then do everything those accounts may do in the cloud, not only reach one cluster. Re-rendered at every launch; nothing runs or changes on the host. Off by default; --[no-]cloud-profiles overrides it for one session.",
    "credentials.cloud.enabled": "Forward the chosen profiles into workspace boxes. Disabled by default because a profile reaches a whole cloud account. Turning it on with profiles chosen also ticks their tool group. Changing it recreates the box.",
    "credentials.cloud.yc": "Yandex Cloud CLI profiles from the host's ~/.config/yandex-cloud. The box gets a config.yaml with only these profiles and their credentials as its writable ~/.config/yandex-cloud; history and logs stay on the host.",
    "credentials.cloud.yc.profiles": "Profiles found in the host's yc config, each marked with how it signs in. A federated profile's refresh token is forwarded too, so yc in the box renews IAM tokens for up to 31 days; after that, sign in again with yc on the host. Choosing one ticks the yc tool group.",
    "credentials.cloud.aws": "AWS profiles from the host's ~/.aws/config and credentials. Only selected profiles, their role sources and referenced SSO/login caches reach the writable workspace copy.",
    "credentials.cloud.aws.profiles": "Choosing a profile also exposes its role source profiles and all access granted by a shared SSO or login session, including refresh tokens and login DPoP keys. Read the row details before selection. Choosing one ticks the aws tool group.",
    "credentials.git": "Configure how much host Git configuration is copied into workspace boxes.",
    "credentials.git.identity": "Copy only user.name and user.email for commit attribution. This exposes no Git credential settings.",
    "credentials.git.full_config": "Copy the complete host Git configuration, which may include credential helpers, headers, URL rewrites, and included files.",
    "agents.external_apis": "Named external APIs, such as DeepSeek or OpenRouter. Enable explicitly to expose their keys to agent-box sessions. Opening a provider loads its shared model list. Antigravity and Freehand can use the MiniMax Chat Completions URL. Otherwise Freehand uses the Claude URL. `ext NAME` without a CLI uses the default agent.",
    "agents.host_env": "Control which provider-related environment variables are forwarded from the host.",
    "agents.host_env.api_keys": "Forward Anthropic credentials by name to Claude, Codex, shell and doctor. Disabled by default.",
    "agents.host_env.transport": "Forward proxy and CA settings. Claude, Codex, shell and doctor also receive Anthropic endpoint, Bedrock and Vertex settings. Proxy URLs may contain credentials.",
    "agents.proxy": "HTTP proxy shared by Claude, Codex, MiniMax Code, Antigravity CLI and Freehand, on the host and in a workspace.",
    "agents.proxy.enabled": "Set the proxy environment for new agent processes. Direct networking remains available.",
    "agents.proxy.url": ("HTTP CONNECT proxy URL, for example http://proxy.lan:8082. Enter credentials separately. "
                         "The editor masks the URL. A valid URL appears in the menu summary."),
    "agents.proxy.username": "Optional HTTP Basic username. Visible while editing.",
    "agents.proxy.password": "Optional HTTP Basic password. Always masked.",
    "agents.proxy.no_proxy": "Comma-separated hosts to reach directly. Include loopback for local services and OAuth callbacks.",
    "box.env": "Additional per-launch environment policy. Forward secrets by variable name; literal values are stored in config and exposed in process arguments.",
    "box.env.forward": "JSON list of host variable names to forward without putting their values in process arguments. Use this form for secrets.",
    "box.env.set": "JSON object of literal environment values. These values are stored in config and appear in Podman arguments, so do not put secrets here.",
    "host.personal_browser": "Personal Chrome/Chromium through the official Playwright extension. Off by default. Use agent-box config --personal for one project or --[no-]personal-browser for one session. Requires a local Linux desktop and rootless Podman. Access covers the signed-in profile.",
    "host.personal_browser.enabled": "Requires Playwright Extension in each chosen profile. A single profile without it opens the store page at launch. Install it and start a new session. With several, the page opens on the first call to that profile. Install it, then repeat the call. Use the extension's Manage clients page to disconnect.",
    "host.personal_browser.browser": "Preferred browser for bare profile directories and the last-used profile. "
    "Auto prefers Google Chrome, then Chromium. The checklist and All profiles cover both installed browsers. "
    "Browser-qualified choices use the named browser. Snap/Flatpak and remote/headless desktops are unsupported.",
    "host.personal_browser.profiles": "Tick one, several, or all Chrome and Chromium profiles. Nothing ticked uses the preferred browser's last-used profile. With several, the agent names the profile for each action. You can type an unlisted profile by hand. The host reads profile names and extension registration to find the choices.",
    "host.personal_browser.auto_connect": (
        "Off by default. Turn on globally or in agent-box config --personal for one project. Use Profiles to narrow access. "
        "Any session with personal browser access can act in the chosen signed-in profiles without a click. No extra setup.\n\n"
        "agent-box reads only the Playwright extension's token from the profile's local storage on the host and never saves it. "
        "The browser receives it on its command line. Unknown profile directories still ask for consent. If the token cannot be "
        "read, approve the consent page before the call's 45-second deadline.\n\n"
        "Turn this off for new sessions and disconnect current clients on the extension's Manage clients page. Rotate token ends access "
        "with other copies of the token. agent-box picks up the new token, but may take about a minute to see it."
    ),
    "host.claude_skill_links": "Link agent-box's managed shared skills into Claude's skill directory when applying configuration.",
    "host.tool_skills": "Install short agent-box skills for the tools you enable: Kubernetes or k3s, Podman or Skopeo, AWS CLI and Yandex Cloud CLI. They appear and disappear with those tools, also when only your personal settings for a project enable one. Off removes them all.",
    "box.tools": ("Optional groups baked into the workspace image. Python, Node.js, uv, Bun and mise are built in. "
                  "Declare other toolchains in the project with mise. Changing groups changes box identity and takes effect after an image rebuild."),
    "box.k3s": "Shared per-project k3s in rootless Podman for host and container sessions. Both inherit the active project choice and use one managed kubeconfig. Host mode needs local Podman and kubectl.",
    "box.k3s.enabled": "Run the cluster and select its managed kubeconfig in host and container sessions. The agent becomes cluster-admin; privileged pods reach only the sidecar, never host files. kubectl comes from the kubernetes group in boxes; install it on the host for --host. Changes need a stopped project.",
    "box.k3s.lifetime": "persistent keeps the cluster running until `agent-box stop`, so deployments survive between sessions. box stops it after the box and last host session end; stale owners are recovered at the next project command. Detaching keeps the session active.",
    "box.k3s.persistent_data": "Keep the cluster's volume when the sidecar stops. Off creates disposable storage and refuses existing retained data. Use `agent-box stop --cluster-data` to delete this workspace's cluster data.",
    "box.k3s.traefik": "Run k3s's Traefik ingress controller. Ingresses are reachable inside the cluster or through kubectl port-forward; nothing is published on the host. Recreates the sidecar on the same data.",
    "box.k3s.metrics_server": "Run metrics-server for kubectl top and HorizontalPodAutoscalers. Recreates the sidecar on the same data.",
    "box.k3s.servicelb": "Run k3s's ServiceLB so LoadBalancer services, Traefik's included, get an address on the node. Off leaves them pending. Recreates the sidecar on the same data.",
    "box.k3s.local_storage": "Run the local-path provisioner, the default StorageClass that binds PVCs to the cluster's volume. Recreates the sidecar on the same data.",
    "box.k3s.network_policy": "Enforce NetworkPolicy with k3s's embedded controller. Recreates the sidecar on the same data.",
    "box.k3s.cpus": "CPU limit of the sidecar, such as 2 or 1.5; empty means no limit. Recreates the sidecar on the same data.",
    "box.k3s.memory": "Memory limit of the sidecar, such as 4g or 512m; empty means no limit. Pods beyond it are OOM-killed inside the cluster. Recreates the sidecar on the same data.",
    "box.k3s.ports": "JSON list of [IP:]HOST:CONTAINER[/tcp|udp] sidecar publications. Default host 127.0.0.1 and TCP. Non-loopback IPs are global/CLI only. Example [\"8080:80\"] reaches a configured ingress. Edited under Workspace box > Network. Recreates the sidecar on the same data.",
    "box.k3s.manifests": "Project-relative directory k3s applies at start and on every change (YAML and HelmChart resources), mounted read-only; empty mounts nothing. Must stay inside the project. Recreates the sidecar on the same data.",
    "box.k3s.registry_mirrors": "JSON object of registry name to mirror URLs, such as {\"docker.io\": [\"https://mirror.example\"]}, rendered into k3s's registries.yaml. No credentials: URLs with a user or password are refused. Recreates the sidecar on the same data.",
    "box.k3s.extra_args": "JSON list of extra `k3s server` flags, each starting with --, added after agent-box's own, such as [\"--cluster-cidr=10.60.0.0/16\"]. Recreates the sidecar on the same data.",
    "box.k3s.ready_timeout": "Seconds a launch waits for a Ready node before failing with the sidecar's log, from 30 through 1800.",
    "box.k3s.version": "rancher/k3s tag such as v1.33.5-k3s1; empty uses the release agent-box pins by digest. k3s cannot downgrade existing data: use `agent-box stop --cluster-data` first.",
    "tracker": "Expose configured task-tracker connections to agents. Connections remain unavailable while this integration is disabled.",
    "tracker.enabled": "Expose configured tracker connections to agents. Keep credentials out of repository files.",
    "tracker.provider": "Default tracker for repositories without a more specific binding. Unselected by default; choose a provider here or in the project.",
    "tracker.project": "Project tracker identity: the tracker project ID this repository's tasks belong to. Project setting only; setup and adopt write it.",
    "tracker.recursive": "Project tracker identity: include every project under the bound project in the workflow. Project setting only.",
    "tracker.connections": "Provider URLs and tokens rendered into minimal runtime credential files only when tracker integration is enabled.",
    "box.browser": "Isolated Playwright MCP + Chromium in a separate container per agent session. Requires local rootless Podman in host and workspace modes; first use downloads the pinned image. No personal browser/profile access.",
    "box.browser.enabled": (
        "Start the isolated browser for Claude Code, Codex CLI, MiniMax Code, Antigravity CLI and Freehand. "
        "Freehand needs this setting enabled globally to register agent_box_browser. "
        "Host sessions use host networking. Workspace sessions share their workspace network. "
        "Project files, explicit extra mounts and session outputs are accessible. "
        "Private workspace /tmp files are excluded. No workspace image rebuild needed."),
    "box.podman": "Where nested Podman's images, build cache, containers and volumes live: the host Podman volume agent-box-podman-<workspace id>. The tool group itself is under Image tools.",
    "box.persistent_cache": "Keep tool caches on the host between boxes. Off leaves the usual cache in the workspace container's filesystem until it is removed; tools may need fresh downloads next time. Installed tools and agent state stay persistent. Changing this requires stop/relaunch and never deletes an existing host cache.",
    "box.podman.persistent_data": "Keep the volume after the box is gone, so pulls and build cache survive between sessions. Off deletes it whenever the box goes away, so each box starts empty. `agent-box stop --podman-data` deletes it on demand.",
    "box.audio": "Mount the host PulseAudio/PipeWire socket so agents can use the microphone and speakers, e.g. Claude Code /voice. Everything in the box gets both. Changing it recreates the box.",
    "box.links": "Web links and temporary localhost callback routes from the box to your workstation. Separate from the agent's Playwright browser.",
    "box.links.enabled": "Expose a host URL broker to the shared box, with temporary loopback forwarding for CLI login callbacks. Off by default; changing it recreates the box. Remote workstations also need the displayed SSH/Coder tunnel.",
    "box.links.open_browser": "Open links with the host's desktop browser after preparing callback forwarding. Off by default. SSH, Coder and headless launches always display instructions instead.",
    "box.links.ssh_destination": "SSH alias or user@server used in workstation tunnel instructions. Your local SSH config can supply ProxyJump. Empty uses SSH_CONNECTION when available, otherwise a USER@SERVER placeholder.",
    "box.links.coder_workspace": "Coder workspace name used in workstation port-forward instructions. Empty uses CODER_WORKSPACE_NAME when available.",
    "workflow": "Opt-in tracked-work orchestration, role models, review, publication, and cleanup policy.",
    "workflow.enabled": "Enable agent-box's tracked-task workflow. Enabling it does not itself expose provider or tracker credentials.",
    "workflow.delegation_grant": (
        "Add a standing grant to personal Codex, Claude Code and Freehand instructions for all projects. Authorize sharing "
        "relevant task text, code, diffs and evidence with current and future reviewer, worker, scout and sync "
        "providers and fallbacks, including scout summaries and sync tracker edits. Excludes credentials. "
        "Off removes only the managed grant. Global only."),
    "workflow.worktrees": "Use begin or resume with --worktree for an isolated task checkout. Turning this off stops creating or recreating task worktrees. Existing task worktrees keep working. A project may override it.",
    "workflow.use_tiers": "Let a task's tier 1-3 select worker, reviewer and sync models by tier. Off runs each role's own Models; tier lists and task tiers are kept. A project or --[no-]tiers may override it.",
    "workflow.parallel_tasks": "Tasks a coordinator works on at once while Git worktrees are on, from 1 through 16. 1 means one at a time. With worker Delegate off, a limit above 1 lets the coordinator implement one of them and give the others to workers when their tier or Models name one. While a task waits for validation, review or a worker, the coordinator continues or starts another. The number itself is advice: starting more tasks is never refused. No effect with Git worktrees off. A project may override it.",
    "workflow.reserve_percent": "Skip subscription candidates when any applicable usage window has this percentage or less remaining and a future reset. Whole number from 0 through 99, default 5; 0 skips only exhausted windows. Session pins and external API candidates bypass it. Global only.",
    "workflow.balance": "Global vendor shares for workflow launches. Off keeps list order; weighted uses smooth round-robin among available vendors, with counters per role and effective tier. Session pins bypass balancing.",
    "workflow.balance.mode": "Off (default) runs the first available candidate. Weighted opens with a usable vendor that has a positive weight, rotating among two or more; without one, list order stands. After selection, eligible matches use the session's native profile. Other routes use a managed process.",
    "workflow.balance.weights": "JSON object of vendor weights, for example {\"claude\": 3, \"codex\": 1}. Keys are codex, claude, mcode, agy, freehand or configured external API names (prefix CLI names and unknown with @ for external APIs); values are nonnegative whole numbers. Weighted mode needs a positive weight. Missing or zero weights stay fallbacks during balancing. Global only.",
    "workflow.merge_mode": "Finish parent work through a GitHub pull request or a local fast-forward into origin's default branch.",
    "workflow.scout": "Read-only scouts the coordinator dispatches for bounded questions, and the models they run.",
    "workflow.scout.limit": "Maximum number of concurrent read-only scouts, from 1 through 16.",
    "workflow.scout.delegate": "Send bounded research questions to the scout Models. Off: the coordinator researches itself in its own session and the Models stay saved; oversized texts still use them for a summary. A --scout launch pin or one-launch --model still delegates. A project may override it.",
    "workflow.scout.models": "Scout candidates in preference order. Balance may change the opener. With an empty list or Delegate off, the coordinator researches in its own session. Scouts have no tiers. Native scouting requires an eligible matching profile in Claude Code, Codex CLI or MiniMax Code. Antigravity and Freehand candidates run managed.",
    "workflow.auto_push": "Back up unfinished task branches to origin before validation, on pause and after subtask integration. Publish the accepted base on local landing. Branch pushes can start CI. --push or --no-push overrides one pause.",
    "workflow.timeout_seconds": "Time limit for each managed run and validation, 30 to 86400 seconds. Native workers have no agent-box limit.",
    "workflow.worker": "Worker delegation and model selection for workflow delegate.",
    "workflow.worker.delegate": "Send implementation, review fixes and merge conflicts to the worker Models under the ab-work step 2 boundary. Off: the coordinator implements in its own session and the Models and tiers stay saved; with Git worktrees on, Parallel tasks above 1, workers still take the tasks it runs beside its own if their tier or Models name one. A --worker launch pin or one-launch --model still delegates. A project may override it.",
    "workflow.worker.models": "Worker candidates in preference order. Balance may change the opener. With an empty list or Delegate off, the coordinator implements in its own session, except for the parallel tasks described under Delegate. An enabled task tier can supply its own list. MiniMax Code, Antigravity and Freehand run managed. Without --write-path, MiniMax and Antigravity workers use ordinary file and command tools, while Freehand uses scoped file tools for the whole checkout.",
    "workflow.worker.tiers": "Optional worker candidates per task tier 1-3, used only when Use tiers is on. A nonempty tier list replaces Models for that tier; an empty one uses Models.",
    "workflow.sync": "The sync agent reads project files and updates only tracker task descriptions and comments. Choose its models and when plan sync runs.",
    "workflow.sync.policy": "Off disables automatic runs. Always runs at every selected event. Auto filters selected after-events by Paths when the change range is known. Manual sync works in every mode, independently of review.",
    "workflow.sync.events": "Events that start automatic plan sync: before (before implementation), after (after integration), plan (after planning or an accepted decision).",
    "workflow.sync.scope": "Discovery boundary: source parent tree or bound project, respecting recursion. Read affected candidates, not every task.",
    "workflow.sync.references": "Repair references needed by affected tasks: repository path#heading and purpose. Never edit documents or backfill unrelated tasks.",
    "workflow.sync.paths": "Repository-relative globs for auto after-events; intact managed AGENTS.md workflow-block-only changes are skipped. Always ignores this filter.",
    "workflow.sync.models": "Sync candidates in preference order, with effort and speed. If no list applies, use --sync for the session or --model for one launch. Native sync needs a matching Codex profile.",
    "workflow.sync.tiers": "Optional sync models per source task tier, following Use tiers. Empty tier lists inherit Models.",
    "workflow.review": "Review thresholds, attempts, reviewer candidates and GitHub review.",
    "workflow.review.models": "Reviewer candidates in preference order. Skip unavailable CLIs and subscriptions at or below reserve until reset. Balance may change the opener. Enabled tiers can supply their own lists. Without local candidates use --native for independent review in Codex or Claude Code. MiniMax, Antigravity and Freehand need a managed reviewer.",
    "workflow.review.final_review": "When policy triggers review, require a final PASS unless the user accepts the work. Choose the final reviewer in Models. The second candidate is suggested when available.",
    "workflow.review.final_reviewer": "Candidate selected using Use as final reviewer in the Models list.",
    "workflow.review.final_reviewer.provider": "CLI of the selected final reviewer.",
    "workflow.review.final_reviewer.api_provider": "Named external API of the final reviewer. Empty uses the CLI's own account.",
    "workflow.review.final_reviewer.model": "Model ID of the selected final reviewer.",
    "workflow.review.final_reviewer.effort": "Reasoning effort of the selected final reviewer.",
    "workflow.review.final_reviewer.speed": "Speed of the selected final reviewer.",
    "workflow.review.tiers": "Optional reviewer candidates per task tier 1-3, used only when Use tiers is on. A nonempty tier list replaces Models for that tier; an empty one uses Models.",
    "workflow.review.other_vendor_first": "Run a reviewer from another vendor than the code's authors first, keeping list order within each group; the authors' own candidates stay as last fallbacks. A vendor is a candidate's external API name, else its CLI (codex, claude, mcode, agy, freehand). Prefix external API names matching CLI names or unknown with @. The coordinator names the authors with --author on workflow inspect and review. Only configured lists are reordered. Pins and GitHub cloud review are unaffected.",
    "workflow.review.policy": "Off skips workflow review. Auto checks file and line counts (including binaries), sensitive paths and the review label. Always requires review for every task and the complete parent diff. GitHub merge may still require independent approval.",
    "workflow.review.max_files": "Automatic-review threshold for changed file count. The Review preset action can set this together with max lines.",
    "workflow.review.max_lines": "Automatic-review threshold for changed line count. The Review preset action can set this together with max files.",
    "workflow.review.max_rounds": "Verdicts allowed per task across local and PR reviews. Ask the user at the limit or after two failed rounds with invalid answers since the last verdict. Quota, timeouts, interruptions and unavailability charge neither counter.",
    "workflow.review.sensitive_paths": "JSON list of glob patterns that always trigger automatic review regardless of size thresholds, e.g. [\"**/auth/**\", \".github/**\"]. Paths are repository-relative and * also matches /.",
    "workflow.review.ignored_paths": "JSON list of glob patterns excluded from automatic-review file/line counts, e.g. [\"**/*.md\", \"docs/**\"]. Same matching as sensitive paths, which still win. Ignored paths stay in the patch.",
    "workflow.review.incremental": "Judge follow-up commits from the last applied PASS or NEEDS_WORK round whose remaining findings are at or below this level. A counted dismissal also allows an empty delta. The delta ignores file count and records no PASS. Off disables threshold acceptance for fixes.",
    "workflow.review.dismiss": "Highest severity the coordinator may dismiss with a reason from the latest applied NEEDS_WORK round. Requires incremental review and Final review off. HIGH and CRITICAL cannot be dismissed.",
    "workflow.review.label": "Tracker label that forces review for a task when the review policy is automatic.",
    "workflow.review.github_provider": "Provider requested for GitHub PR review: auto/local uses local review, Codex cannot pin model or effort, and Claude uses its configured Action.",
    "workflow.review.github_model": "Model expected in a Claude GitHub Action. Codex GitHub review rejects model overrides; leave empty unless the Claude Action pins it.",
    "workflow.review.github_effort": "Effort expected in a Claude GitHub Action. Codex GitHub review rejects effort overrides; leave empty unless the Claude Action pins it.",
    "workflow.review.wait_seconds": "How long a cloud review round waits for the bot's answer in the pull request, in seconds (default 3600). Past it the round ends without a verdict and the coordinator switches to the local route when it is within the approval scope, reporting the switch; silence is never approval. Must be a positive integer.",
    "workflow.cleanup_local_branches": "Delete integrated local task branches after Done. Preserve checked-out and unproven branches.",
    "workflow.cleanup_remote_branches": "Delete integrated task branches on origin with an exact head lease. Disabled by default.",
    "workflow.cleanup_ignored_paths": "JSON list of glob patterns for git-ignored files that cleanup may delete with a finished managed worktree, e.g. [\"target/**\"]. Same matching as review ignored paths. List only output the project can regenerate; other ignored files preserve the worktree.",
}
ACTION_HELP = {
    "save": "Validate the draft, save it, and apply selected host integrations. This is the only menu action that writes changes.",
    "cancel": "Discard the complete draft and leave configuration and host integration unchanged.",
    "preset": "Set file and line thresholds together from a named review preset; all review fields remain editable.",
}
LABELS = {
    "bypass_permissions": "Bypass permissions (container)",
    "host_bypass_permissions": "Bypass permissions (--host)",
    "agents": "Agents", "box": "Workspace box", "credentials": "Credentials", "host": "Host",
    "language": "Engineering language", "tracker_language": "Tracker language",
    "default": "Default agent", "funes": "Shared memory (Funes)", "statusline": "Status line",
    **AGENT_LABELS, "claude": "Claude", "github": "GitHub", "gitlab": "GitLab", "git": "Git",
    "workflow_permissions": "Workflow permissions",
    "command": "Custom command", "k3s": "k3s cluster", "links": "Web links", "claude_skill_links": "Claude skill links", "tool_skills": "Tool skills", "personal_browser": "Personal browser", "herdr_desktop": "Herdr Desktop",
    "env": "Environment", "host_env": "Provider environment", "tools": "Image tools",
    "registries": "Container registries", "hosts": "Registry hosts", "helm_repositories": "Helm repositories",
    "url": "URL", "token": "Access token", "effort": "Reasoning effort",
    "github_model": "GitHub review model", "github_effort": "GitHub review effort",
    "telegram_chat_id": "Telegram chat ID",
    "telegram_user_id": "Telegram user ID",
    "telegram_control": "Telegram session control",
    "worker": "Workers", "scout": "Scouts", "use_tiers": "Use tiers",
    "github_provider": "GitHub review provider", "other_vendor_first": "Other vendor first",
    "external_apis": "External APIs", "api_provider": "API provider", "api_format": "API format", "api_key": "API key",
    "model_defaults": "Model defaults",
}
#: Labels a bare key cannot carry because the same key means something else elsewhere.
PATH_LABELS = {
    "host.personal_browser.auto_connect": "Connect without confirmation",
    "workflow.worktrees": "Git worktrees",
    "workflow.parallel_tasks": "Parallel tasks",
    "agents.agy": "Antigravity CLI",
    "agents.agy.remote_control": "Remote Control",
    "agents.agy.workflow_permissions": "Workflow permissions",
    "agents.agy.statusline": "Status line",
    "agents.proxy": "HTTP proxy", "agents.proxy.no_proxy": "Bypass proxy for",
    "box.network": "Network", "box.network.mode": "Network mode",
    "box.network.ports": "Workspace published ports", "box.network.host_ports": "Host services",
    "credentials.github.token": "Forward gh token", "credentials.github.config": "Copy gh config",
    "credentials.gitlab.config": "Copy glab config",
    # The image's kubernetes tool group keeps its own label.
    "credentials.kubernetes": "Kubernetes configs", "credentials.kubernetes.files": "Kubeconfig files",
    "credentials.cloud": "Cloud CLI profiles", "credentials.cloud.yc": "Yandex Cloud (yc)",
    "credentials.cloud.yc.profiles": "yc profiles", "box.tools.yc": "Yandex Cloud CLI (yc)",
    "credentials.cloud.aws": "Amazon Web Services (aws)", "credentials.cloud.aws.profiles": "AWS profiles",
    "box.tools.aws": "AWS CLI v2 (aws)",
    "box.tools.freehand": "Freehand CLI (freehand-ai)",
    "box.browser": "Browser",
    "box.browser.enabled": "Enabled",
    "box.podman": "Nested Podman storage",
    "box.persistent_cache": "Keep tool cache between boxes",
}

#: What each offered value means, shown for the value under the cursor; the field's own
#: help stays behind "?". One shared paragraph for every value made the reader map the
#: prose back to the row themselves.
OPTION_HELP = {
    "host.personal_browser.browser": {
        "auto": "Use installed Google Chrome, otherwise Chromium; never fall back to another browser after a connection failure.",
        "chrome": "Use the native Google Chrome installation and its selected profile.",
        "chromium": "Use the native Chromium installation and its selected profile.",
    },
    "box.network.mode": {"default": "Separate network namespace using the ordinary rootless backend.",
                         "host": "Share host localhost and ports; all workspace processes gain host network access."},
    "agents.default": {
        name: f"A bare `agent-box` starts {label}." + (" " + _FREEHAND_PERMISSIONS if name == "freehand" else "")
        for name, label in AGENT_LABELS.items()
    },
    "tracker.provider": {
        "": "No default tracker. Choose a provider here or in the project before using tracker commands.",
        "vikunja": "Vikunja: projects, subprojects, columns and task relations.",
        "jira": "Jira Cloud and Server/Data Center: native issues, workflow statuses and issue links.",
        "github": "GitHub Projects: a project's Status column and this repository's issues, with sub-issues and dependencies.",
    },
    "workflow.merge_mode": {
        "github": "Parent work lands through a GitHub pull request; publishing needs GitHub integration.",
        "local": "Parent work fast-forwards into origin's default branch locally; no pull request.",
    },
    "workflow.balance.mode": {
        "off": "Run the first available candidate in list order; no allocation counters are used.",
        "weighted": "Spread managed launches by positive vendor weights with smooth round-robin, separately per role and tier.",
    },
    "workflow.sync.policy": {
        "off": "No automatic plan sync; `workflow sync` still runs on demand.",
        "auto": "Runs at selected events, filtering after-events by Paths when the change range is known.",
        "always": "Runs at every selected event, whatever changed.",
    },
    "workflow.sync.scope": {
        "parent": "Look for affected tasks only in the source task's parent tree.",
        "project": "Look for affected tasks anywhere in the bound project, respecting recursion.",
    },
    "workflow.sync.events": {
        "before": "Before implementation starts on a task.",
        "after": "After a task is integrated into its parent or base.",
        "plan": "After planning or an accepted decision changes tasks.",
    },
    "workflow.review.policy": {
        "off": "No workflow review; GitHub merge may still require independent approval.",
        "auto": "Review when file or line thresholds, sensitive paths or the review label trigger it.",
        "always": "Review every task and the complete parent diff.",
    },
    "workflow.review.incremental": {
        "off": "Use the whole task diff for thresholds. Follow-up reviews may still focus on fixes.",
        "LOW": "A NEEDS_WORK round with at most LOW remaining lets its fixes be judged by their delta.",
        "MEDIUM": "A NEEDS_WORK round with at most MEDIUM remaining lets its fixes be judged by their delta.",
        "HIGH": "A NEEDS_WORK round with at most HIGH remaining lets its fixes be judged by their delta.",
        "CRITICAL": "Any NEEDS_WORK round lets its fixes be judged by their delta.",
    },
    "workflow.review.dismiss": {
        "off": "All findings count toward the incremental threshold.",
        "LOW": "The coordinator may dismiss LOW findings with evidence and a reason.",
        "MEDIUM": "The coordinator may dismiss LOW and MEDIUM findings with evidence and a reason.",
    },
    "workflow.review.github_provider": {
        "auto": "Use local review; the same as local.",
        "local": "Review locally with the configured reviewer candidates.",
        "codex": "Ask the Codex GitHub review bot in the parent pull request; it cannot pin model or effort.",
        "claude": "Ask the configured Claude GitHub Action in the parent pull request.",
    },
    "box.k3s.lifetime": {
        "persistent": "The cluster runs until `agent-box stop`, so deployments survive between sessions.",
        "box": "The cluster stops when agent-box removes the box, or at the next agent-box command after the box ended.",
    },
}
EFFORT_HELP = {
    "default": "Send no effort override; the CLI or provider default applies.",
    "none": "No reasoning; the quickest answers.",
    "minimal": "The least reasoning short of none.",
    "low": "Light reasoning for simple, well-specified work.",
    "medium": "Balanced reasoning for ordinary tasks.",
    "high": "Deeper reasoning for harder tasks; slower and more expensive.",
    "xhigh": "Extra-high reasoning for difficult problems.",
    "max": "Maximum reasoning the model offers.",
    "ultra": "Codex's highest reasoning level; the slowest and most expensive.",
}
SPEED_HELP = {
    "inherit": "Keep the session's or provider's speed.",
    "standard": "Explicitly turn fast mode off.",
    "fast": "Request faster output at higher provider usage or cost.",
}
MODALITY_HELP = {
    "text": "Text prompts.",
    "image": "Images attached to prompts, such as screenshots.",
}
#: Fields whose list holds members of a fixed vocabulary, edited as checkboxes; order is the vocabulary's.
#: External API model lists are keyed by dynamic names, so `list_vocabulary` adds those.
MULTI_CHOICES = {
    "workflow.sync.events": ("before", "after", "plan"),
}
#: Lists ticked from what the host holds, found when the field is opened.
HOST_CHOICES = {("credentials", "registries", "hosts"), ("credentials", "registries", "helm_repositories"),
                ("credentials", "kubernetes", "files"), ("credentials", "cloud", "yc", "profiles"),
                ("credentials", "cloud", "aws", "profiles"), ("host", "personal_browser", "profiles")}

# Presentation follows the user's decisions, not dataclass serialization order.
MENU_GROUPS = {
    (): (
        ("", ("agents", "usage", "box", "credentials", "tracker", "workflow", "host")),
    ),
    ("agents",): (
        ("General", ("default", "funes")),
        ("Agent CLIs", ("claude", "codex", "agy", "mcode")),
        ("Provider access", ("proxy", "host_env", "external_apis")),
    ),
    ("box",): (
        ("Image", ("tools",)),
        ("Workspace resources", ("network", "browser", "k3s", "podman", "persistent_cache")),
        ("Inside the box", ("audio", "links", "env")),
    ),
    ("credentials",): (
        ("", ("git", "github", "gitlab", "registries", "kubernetes", "cloud")),
    ),
    ("host",): (
        ("", ("notifications", "personal_browser", "claude_skill_links", "tool_skills")),
    ),
    ("workflow",): (
        ("Workflow", ("enabled", "worktrees", "parallel_tasks")),
        ("Delivery", ("merge_mode", "auto_push", "cleanup_local_branches", "cleanup_remote_branches",
                      "cleanup_ignored_paths")),
        ("Project text", ("language", "tracker_language")),
        ("Roles", ("use_tiers", "reserve_percent", "balance", "worker", "scout", "review", "sync")),
        ("Delegation", ("delegation_grant", "timeout_seconds", "text_max_bytes", "text_retention_days")),
    ),
    ("agents", "agy"): (
        ("Remote access", ("remote_control",)),
        ("Permissions", ("bypass_permissions", "host_bypass_permissions", "workflow_permissions")),
        ("Display", ("statusline",)),
    ),
    ("agents", "mcode"): (
        ("Permissions (exec only)", ("bypass_permissions", "host_bypass_permissions")),
    ),
    ("agents", "codex"): (
        ("Native agents", ("native_agent_wait",)),
        ("Remote access", ("remote_control",)),
        ("Permissions", ("bypass_permissions", "host_bypass_permissions")),
    ),
    ("agents", "claude"): (
        ("Remote access", ("remote_control",)),
        ("Permissions", ("bypass_permissions", "host_bypass_permissions")),
        ("Display", ("statusline",)),
    ),
    ("workflow", "worker"): (
        ("Delegation", ("delegate",)),
        ("Models", ("models", "tiers")),
    ),
    ("workflow", "scout"): (
        ("Delegation", ("delegate",)),
        ("Concurrency", ("limit",)),
        ("Models", ("models",)),
    ),
    ("workflow", "sync"): (
        ("Plan sync policy", ("policy", "events", "paths")),
        ("Task scope", ("scope", "references")),
        ("Models", ("models", "tiers")),
    ),
    ("workflow", "review"): (
        ("Review triggers", ("policy", "max_files", "max_lines", "sensitive_paths", "ignored_paths", "label", "incremental", "dismiss")),
        ("Models", ("models", "tiers", "final_review", "other_vendor_first")),
        ("Review attempts", ("max_rounds",)),
        ("GitHub review", ("github_provider", "github_model", "github_effort", "wait_seconds")),
    ),
}


CLAUDE_STATUSLINE = ("agents", "claude", "statusline")


def menu_keys(data, path=(), *, include_storage=False):
    if not include_storage:
        hidden = {("workflow", "review"): ("final_reviewer",), ("host",): ("herdr_desktop",)}
        if path in hidden:
            data = {key: value for key, value in data.items() if key not in hidden[path]}
    rel = external(path)
    if rel and len(rel) == 3 and rel[1] == 'models':
        return [key for key in data if key != 'discovered' and (key not in ('mcode', 'agy') or include_storage)]
    if rel and len(rel) == 2 and rel[1] == 'mcode' and not include_storage:
        return ['url', 'api_format', 'default_model']
    if rel and len(rel) == 2 and rel[1] == 'agy' and not include_storage:
        return ['url', 'default_model']
    ordered = [key for _, keys in MENU_GROUPS.get(path, ()) for key in keys if key in data]
    return ordered + [key for key in data if key not in ordered]


def agy_route_label(provider):
    if base := draft_agy_gateway(provider):
        return f"Gateway via mcode ({base}/v1/chat/completions)"
    return "Gemini" if provider["agy"]["url"] else "No route"


def menu_model_values(data, path, tree):
    rel = external(path)
    if rel and len(rel) == 3 and rel[1] == 'models':
        provider = tree['agents']['external_apis'][rel[0]]
        return effective_model(data, provider.get('model_defaults', {}))
    return None


def model_source(data, key, resolved, path, tree):
    """Compare with the source value before a more specific effort setting adjusted it."""
    published = data.get('discovered', {})
    defaults = tree['agents']['external_apis'][path[2]].get('model_defaults', {})
    value = published.get(key, defaults.get(key, SHARED_DEFAULTS.get(key, '')))
    if resolved == value:
        return 'API' if key in published else 'inherited'
    if key in ('effort', 'supported_efforts') and published.get('reasoning_required') and (
            value == 'none' or isinstance(value, list) and 'none' in value and 'none' not in resolved):
        return 'API limits'
    if key == 'effort' and data.get('supported_efforts') is None and 'supported_efforts' in published:
        return 'API limits'
    return 'adjusted'


def character_width(character):
    if unicodedata.combining(character):
        return 0
    return 2 if unicodedata.east_asian_width(character) in ("W", "F") else 1


def display_width(text):
    return sum(character_width(character) for character in text)


def column_prefix(text, width):
    """Keep whole wide characters and the combining marks on their last base."""
    used = 0
    for index, character in enumerate(text):
        used += character_width(character)
        if used > width:
            return text[:index]
    return text


def padded(text, width):
    return text + " " * max(0, width - display_width(text))


def clipped(text, width):
    """Reserve terminal columns, not code points, before adding an ellipsis."""
    return text if display_width(text) <= width else column_prefix(text, max(0, width - 3)) + "." * min(3, width)


#: Named external APIs; every path below holds user-chosen provider and model names.
EXTERNAL = ("agents", "external_apis")


def external(path):
    """The part of ``path`` below ``agents.external_apis``, or None outside it."""
    return path[len(EXTERNAL):] if path[:len(EXTERNAL)] == EXTERNAL else None


def label_for(key, path=()):
    if ".".join((*path, key)) in PATH_LABELS:
        return PATH_LABELS[".".join((*path, key))]
    if path == EXTERNAL or external(path) is not None and path[-1:] == ('models',):
        return key
    if len(path) == 2 and path[0] == "workflow" and key == "tiers":
        return "Models by tier"
    return LABELS.get(key, f"Tier {key}" if key.isdigit() else key.replace("_", " ").capitalize()).replace('Api', 'API')


def json_field(path):
    rel = external(path)
    return (path in (USAGE_LAYOUT_PATH, ('box', 'env', 'set'), ('box', 'k3s', 'registry_mirrors'),
                     ('workflow', 'balance', 'weights')) or rel is not None
            and (len(rel) == 3 and rel[1] in EXTERNAL_ENDPOINTS and rel[-1] in ('env', 'provider_options', 'config')
                 or len(rel) == 5 and rel[1] == 'models' and rel[-1] in ('env', 'metadata')))


def help_for(path):
    """Return complete help for every static and generated menu entry."""
    dotted = ".".join(path)
    if path[0] == "workflow" and path[-1] == "speed":
        return (SPEED_HELP["inherit"] + " Standard disables fast mode. Fast requests higher speed at higher provider usage/cost. "
                "Speed is independent of effort. Without a speed control, agent-box warns and runs the same model "
                "at its default speed.")
    if dotted in HELP:
        return HELP[dotted]
    rel = external(path)
    if rel is not None:
        # Provider names and model IDs are the user's own; every fixed field below needs its own help.
        if len(rel) == 1:
            return HELP["agents.external_apis"]
        if len(rel) == 2 and path[-1] in EXTERNAL_ENDPOINTS:
            if path[-1] == "mcode":
                return "MiniMax Code endpoint, API format and default model for this connection."
            if path[-1] == "agy":
                return "Set a Gemini URL or leave it empty to use Gateway via the MiniMax openai-completions endpoint."
            return f"{path[-1].title()} endpoint of this API: its own URL, default model and environment, used only when {path[-1]} runs against it."
        if len(rel) == 3 and rel[1:] == ("mcode", "url"):
            return "HTTP(S) base URL for the selected MiniMax API format, without credentials, query or fragment."
        if len(rel) == 3 and rel[1:] == ("agy", "url"):
            return "Versionless Gemini-compatible base URL, without credentials, query or fragment. Antigravity adds /v1beta. Leave empty to use Gateway via mcode (openai-completions)."
        if len(rel) == 3 and rel[1:] == ("agy", "env"):
            return "Leave empty. Agent-box supplies the selected endpoint and API key."
        if len(rel) == 3 and rel[1] == "models":
            return ("Settings for this model ID, shared by every CLI with a URL here. Workflow candidates select it through the "
                    "model picker; the ID sent to the API is the key itself.")
        if len(rel) == 4 and rel[1] == "models" and path[-1] in EXTERNAL_ENDPOINTS:
            return f"Settings only {path[-1]} uses for this model."
        text = {"enabled": "Expose this API connection to agent-box sessions. Off by default.",
                "api_format": "Protocol MiniMax uses for model discovery and requests to this URL.",
                "api_key": "Stored in the protected global config; masked in displays and excluded from command arguments.",
                "url": ("HTTP(S) API base URL for this CLI, without credentials, query or fragment. Codex requires the Responses API, "
                        "for example https://api.deepseek.com or https://openrouter.ai/api/v1; Claude requires the Anthropic "
                        "Messages API, for example https://api.deepseek.com/anthropic or https://openrouter.ai/api."),
                "model_defaults": "Fallback settings for models on this connection, including custom IDs. Model overrides and published values take precedence.",
                "models": ("Shared model IDs. Discovery tries configured URLs in order, starting with Codex /models, "
                           "then Claude /v1/models, MiniMax using its selected API format, and explicit Gemini /v1beta/models. "
                           "Antigravity Gateway shares the MiniMax Chat Completions catalog. "
                           "Choose a suggested model or enter an ID. A listing does not guarantee account access."),
                "default_model": "Configured model used without --model. Empty uses the first ID accepted by this CLI. Explicit selection is stable across file ordering.",
                "display_name": "Optional model picker label; the model ID sent to the API stays unchanged.",
                "effort": "Model reasoning default; default leaves the CLI/provider choice. Explicit CLI/workflow effort takes priority. Claude launches a level it lacks with its own default.",
                "supported_efforts": "Effort names the model supports. None checked means unknown; declared levels constrain explicit requests. Claude uses the ones among its own levels.",
                "context_window": "Exact tokens; 0 leaves the CLI default. Claude custom IDs use CLAUDE_CODE_MAX_CONTEXT_TOKENS; recognized Claude IDs retain native window rules. Restart after changing models with different limits.",
                "max_output_tokens": "Provider output ceiling; 0 means unknown. Claude requests at most min(32000, ceiling) unless env overrides it; Codex has no mapped output-limit setting.",
                "auto_compact_token_limit": "Compaction threshold in tokens; 0 leaves the CLI default. Must be below a configured context window.",
                "input_modalities": "Input types for the Codex catalog. Select text, image, both, or neither for a model with no compatible inputs.",
                "supports_parallel_tool_calls": "Advertise parallel tool calls in the Codex model catalog.",
                "supports_reasoning_summaries": "Advertise reasoning summaries in the Codex model catalog.",
                "metadata": "Additional native Codex model metadata as JSON. Typed model fields cannot be overridden here; fields must be supported by your CLI.",
                "provider_options": ("Native Codex model-provider JSON. All text is visible here, including literal headers. "
                                     "For secret headers, use env_http_headers with names defined in endpoint env. "
                                     "There is no generic variable expansion. Agent-box manages URL and auth settings."),
                "config": ("Native Codex session JSON, for example {\"web_search\":\"live\"}. All text is visible here. "
                           "Use endpoint env for secrets. There is no generic variable expansion. CLI overrides win; "
                           "model effort defaults apply next. Keep API, auth, catalog, Remote Control and shell "
                           "environment policy outside this field."),
                "env": ("JSON object of per-process environment strings. Model values override endpoint values; typed effort/compact fields "
                        "and explicit effort take priority. API, auth, Remote Control and integration paths belong to agent-box. "
                        "The editor masks this map. Raw environment values stay out of argv.")}.get(path[-1])
        if text:
            return text
    if len(path) == 3 and path[:2] == ("box", "tools"):
        detail = " " + _FREEHAND_PERMISSIONS if path[-1] == "freehand" else ""
        return f"{TOOL_GROUP_HELP.get(path[-1], path[-1])}.{detail} A cached build applies this selection before the next new workspace. Stop/relaunch running workspaces explicitly; saving the selection does not interrupt them."
    if len(path) == 3 and path[:2] == ("tracker", "connections"):
        return f"Connection settings for the {path[-1]} tracker. It is exposed only when tracker integration is enabled."
    if path == ("tracker", "connections", "github", "url"):
        return "GitHub API URL; empty means https://api.github.com. GitHub Enterprise Server: https://HOST/api/v3."
    if path == ("tracker", "connections", "github", "token"):
        return ("Classic token or `gh auth token` with scopes repo and project; fine-grained tokens cannot reach "
                "projects of a personal account. It can also push code, so enabling the tracker gives the box that access.")
    if len(path) == 4 and path[:2] == ("tracker", "connections"):
        if path[-1] == "username":
            return "Jira Cloud account email for API-token authentication; leave empty for a Server/Data Center personal access token."
        if path[-1] == "url":
            return f"Base URL for the {path[-2]} tracker API. No network request is made while editing."
        return f"Access token for the {path[-2]} tracker. It is masked here and rendered only for enabled tracker integration."
    if candidate_list(path) and len(path) == 4:
        role = "reviewer" if path[1] == "review" else path[1]
        return (f"{role.title()} candidates for tier {path[-1]} in preference order, used only when Use tiers is on. Nonempty replaces the role's Models for this tier; "
                "empty uses them. Enter edits the list: add, reorder, change or remove candidates.")
    raise KeyError(f"No menu help for {dotted}")


def needed_tools(draft):
    """Tool groups the drafted forwarding needs: the menu keeps their ticks with it."""
    return CredentialsConfig.from_dict(draft.get("credentials")).needed_tools()


@dataclass
class EditResult:
    """A save, or an explicit navigation that must not save the global draft."""
    config: Config
    project: dict | None = None
    open_project: bool = False
    personal: dict | None = None
    open_personal: bool = False


PROXY_URL = ("agents", "proxy", "url")


def secret(path, value=None):
    """Redaction shared by menu summaries and the CLI, including global proposals."""
    return ("token" in path[-1] and path[-1] not in ('auto_compact_token_limit', 'max_output_tokens')
            or path[-1] == "api_key"
            or path[:2] == ("agents", "proxy") and path[-1] in ("username", "password")
            or path == PROXY_URL and isinstance(value, str) and "@" in value
            or json_field(path) and path[-1] in ('env', 'provider_options'))


def editor_url_error(path, value):
    if path == PROXY_URL:
        return next(iter(AgentProxyConfig(url=value).validate(editing=True)), None)
    rel = external(path)
    if value and rel is not None and len(rel) == 3 and rel[1] in EXTERNAL_ENDPOINTS and rel[2] == "url":
        try:
            (agy_endpoint_base if path[-2] == "agy" else http_endpoint)(value)
        except ValueError as exc:
            return f"{label_for(path[-2])} URL {exc}."
    return None


def editor_mask(path) -> bool:
    if path == ("agents", "proxy", "username") or path[-1] == "provider_options":
        return False
    return path == PROXY_URL or secret(path)


def parse_value(text, current):
    if isinstance(current, (list, dict)):
        value = json.loads(text)
        if not isinstance(value, type(current)):
            raise ValueError(f"Expected a JSON {type(current).__name__}")
        return value
    if isinstance(current, int):
        return int(text)
    if isinstance(current, float):
        return float(text)
    return text


def env_entries(name, value):
    """Refuse in the editor what saving would silently drop.

    Saving normalizes through ``EnvConfig.from_dict``, which discards
    malformed names so they never reach Podman; accepting them here reported
    a draft change that was then lost without a word.
    """
    kept = getattr(EnvConfig.from_dict({name: value}), name)
    dropped = [entry for entry in value if entry not in kept]
    if dropped:
        raise ValueError("Not saved: " + ", ".join(json.dumps(entry, ensure_ascii=False) for entry in dropped)
                         + "; names use letters, digits and _ and do not start with a digit; values are text")
    return kept


def effort_choices(model, vocabulary, current):
    if model.get('effort_unavailable'):
        return ('default',)
    declared = model['supported_efforts'] or vocabulary[1:]
    choices = dict.fromkeys(['default', *(e for e in declared if e in vocabulary), current])
    if model.get('reasoning_required'):
        choices.pop('none', None)
    return tuple(choices)


def freehand_endpoint(connection):
    mini = connection.get("mcode", {})
    return freehand.endpoint_name(mini.get("url"), mini.get("api_format", MCODE_FORMATS[0]),
                                  connection.get("claude", {}).get("url"))


def _agy_catalog_levels(catalogs, model):
    """Levels the Antigravity catalog lists for a model, or () when every level remains open."""
    models = (catalogs or {}).get("agy")
    if not isinstance(models, dict):
        return ()
    if model in models:
        return models[model]
    plain, _, level = model.rpartition("-")
    return (level,) if level in models.get(plain, ()) else ()


def candidate_efforts(spec, tree, catalogs=None):
    """Efforts a candidate may request: its CLI's, narrowed by an API model or Antigravity catalog."""
    provider, api, value = spec["provider"], spec.get("api_provider"), spec["effort"]
    connection = tree["agents"]["external_apis"].get(api, {}) if api else {}
    endpoint = freehand_endpoint(connection) if provider == "freehand" else provider
    if not api or endpoint not in EXTERNAL_ENDPOINTS:
        if provider == "mcode" and spec["model"].partition("#")[0] == "minimax/MiniMax-M3":
            return tuple(dict.fromkeys(["default", value]))
        if provider == "agy" and not api:
            levels = _agy_catalog_levels(catalogs, spec["model"])
            if levels:
                # Antigravity refuses any other level, so a saved one is not offered again.
                return ("default", *levels)
        return tuple(dict.fromkeys([*AGENT_EFFORTS.get(provider, ()), value]))
    if provider == "agy" and draft_agy_gateway(connection):
        return ("default",)
    defaults = connection.get('model_defaults', {})
    models = cli_models(connection.get('models', {}), endpoint, defaults)
    model = model_settings(models, spec["model"], cli_settings(effective_model({}, defaults), endpoint))
    levels = API_EFFORTS[provider]
    if provider == "mcode":
        if spec["model"].endswith("#none-thinking"):
            levels = ("default",)
        elif connection.get("mcode", {}).get("api_format") == "google-generative-ai":
            levels = tuple(e for e in levels if e != "xhigh")
    return effort_choices(model, levels, value)


def value_choices(path, section, tree, *, include_model_ids=True):
    """Menu choices or None for free input. A section description can omit endpoint model lists."""
    name = path[-1]
    options = CHOICES.get(".".join(path))
    rel = external(path)
    if rel is not None:
        if name == 'effort' and (len(rel) == 4 and rel[1] == 'models' or len(rel) == 3 and rel[1] == 'model_defaults'):
            section = menu_model_values(section, path[:-1], tree) or section
            options = effort_choices(section, EFFORTS, section[name])
        elif len(rel) == 3 and rel[1:] == ('mcode', 'api_format'):
            options = MCODE_FORMATS
        elif include_model_ids and len(rel) == 3 and rel[1] in EXTERNAL_ENDPOINTS and name == 'default_model':
            connection = tree['agents']['external_apis'][rel[0]]
            gateway = bool(draft_agy_gateway(connection))
            options = ['', *(model for model in connection['models'] if valid_model(model, rel[1], gateway=gateway))]
    return options


def option_help(path, options):
    """What each offered value means, or None when only the field's own help describes them."""
    rel = external(path)
    if rel is not None and len(rel) == 3 and rel[1] in EXTERNAL_ENDPOINTS and path[-1] == 'default_model':
        return ["Launches without --model use the first configured ID accepted by this CLI." if not option
                else f"Launches without --model use {option}." for option in options]
    if rel is not None and path[-1] in ('effort', 'supported_efforts'):
        known = EFFORT_HELP
    elif rel is not None and path[-1] == 'input_modalities':
        known = MODALITY_HELP
    else:
        known = OPTION_HELP.get(".".join(path))
    if not known:
        return None
    return [known.get(option) or help_for(path) for option in options]


def list_vocabulary(path):
    """The fixed values a list field may hold, edited as checkboxes, or None for a free list."""
    rel = external(path)
    if rel and (len(rel) == 4 and rel[1] == 'models' or len(rel) == 3 and rel[1] == 'model_defaults'):
        if path[-1] == 'supported_efforts':
            return EFFORTS[1:]
        if path[-1] == 'input_modalities':
            return tuple(MODALITY_HELP)
    return MULTI_CHOICES.get(".".join(path))


def group_headings(keys, path):
    """Row index -> heading for the first row of each named group; an unnamed group draws none."""
    headings = {}
    for heading, fields in MENU_GROUPS.get(path, ()):
        first = next((index for index, key in enumerate(keys) if key in fields), None)
        if heading and first is not None:
            headings[first] = heading
    return headings


def sync_models(api, provider, listed, *, workflow=None):
    """Stage the complete catalog in its persisted order before replacing the draft."""
    current = provider['models']
    models = {}
    updated = 0
    for model in sorted(listed):
        fields = listed[model]
        entry = current[model] if model in current else external_model_entry()
        updated += model in current and entry['discovered'] != fields
        models[model] = {**entry, 'discovered': copy.deepcopy(fields)}
    removed = current.keys() - models.keys()
    added = len(models.keys() - current.keys())
    candidate = {**provider, 'models': models}
    cleared = [cli for cli in EXTERNAL_ENDPOINTS if provider[cli]['default_model'] in removed]
    # JSON storage sorts keys. Pin the surviving implicit choice only if the new order would change it.
    kept = {}
    gateway = bool(draft_agy_gateway(provider))
    for cli in EXTERNAL_ENDPOINTS:
        implicit = next((model for model in current if valid_model(model, cli, gateway=gateway)), None)
        first = next((model for model in models if valid_model(model, cli, gateway=gateway)), None)
        if not provider[cli]['default_model'] and implicit in models and implicit != first:
            kept[cli] = implicit
    for cli in [*cleared, *kept]:
        candidate[cli] = {**provider[cli], 'default_model': kept.get(cli, '')}
    proposed = Config.from_dict({'agents': {'external_apis': {api: candidate}}, 'workflow': workflow})
    errors = validate_connections(proposed)
    if errors:
        raise AgentBoxError(errors[0])
    current.clear()
    current.update(models)
    for cli in [*cleared, *kept]:
        provider[cli]['default_model'] = candidate[cli]['default_model']
    notice = f'Synced draft: {added} added, {updated} updated, {len(removed)} removed.'
    if cleared:
        notice += ' Cleared default for ' + ', '.join(cleared) + '.'
    for model in dict.fromkeys(kept.values()):
        notice += f' Kept {model} as default for ' + ', '.join(cli for cli in kept if kept[cli] == model) + '.'
    return notice


def edit(config, *, project=None, personal=None):
    """Edit the global file, or one layer above it: ``personal`` edits over ``project``, ``project`` over ``config``."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise AgentBoxError("agent-box config needs a terminal; edit config.json and run config apply for noninteractive use")
    try:
        import curses
    except ImportError:
        raise AgentBoxError("This Python build lacks stdlib curses; edit config.json and run config apply") from None
    from . import personal_config, project_config
    from .project_config import merge
    saved = config
    # Both project layers edit sparse overrides; only their fields, checks and words differ.
    project_mode = project is not None
    if personal is not None:
        config = project_config.apply(config, project)
        layer_field, overrides = personal_config.personal_field, copy.deepcopy(personal)
        scope, below, locked = "--personal", "inherited", "Not a personal setting"
        follow, pin = "Inherit", "Copy inherited value"
        locked_hint = f"{locked}. Edit in agent-box config, or in agent-box config --project if the project may set it. "
    else:
        layer_field, overrides = project_config.project_field, copy.deepcopy(project) if project_mode else None
        scope, below, locked = "--project", "global", "Global only"
        follow, pin = "Inherit global", "Copy current global"
        locked_hint = "Global only. Edit in agent-box config, or for this project in agent-box config --personal. "
    model_suggestions = None
    inherited = copy.deepcopy(config.to_dict())
    if project_mode and hasattr(config, "_global_tracker_urls"):
        # This is an editor-only baseline, not an account for tracker requests.
        inherited["tracker"]["connections"] = {
            provider: TrackerConnection(url).to_dict()
            for provider, url in config._global_tracker_urls.items()}
    global_values = copy.deepcopy(inherited)
    draft = merge(inherited, overrides) if project_mode else copy.deepcopy(inherited)
    draft.pop("version", None)
    for provider in TRACKER_PROVIDERS:
        inherited["tracker"]["connections"].setdefault(provider, TrackerConnection().to_dict())
        draft["tracker"]["connections"].setdefault(provider, TrackerConnection().to_dict())
    for target in (inherited, draft):
        target["tracker"]["connections"]["jira"].setdefault("username", "")
    if project_mode:
        for target in (inherited, draft):
            target["tracker"].setdefault("project", "")
            target["tracker"].setdefault("recursive", False)
    initial_draft = copy.deepcopy(draft)

    def explicit(path):
        value = overrides
        for part in path:
            if not isinstance(value, dict) or part not in value:
                return False
            value = value[part]
        return True

    def record(path, value):
        target = overrides
        for part in path[:-1]:
            target = target.setdefault(part, {})
        target[path[-1]] = copy.deepcopy(value)

    def remove_override(path):
        def remove(target, parts):
            if parts[0] in target:
                if len(parts) == 1:
                    del target[parts[0]]
                else:
                    remove(target[parts[0]], parts[1:])
                    if not target[parts[0]]:
                        del target[parts[0]]
        remove(overrides, path)
        value = inherited
        for part in path:
            value = value.get(part, {})
        return copy.deepcopy(value)

    defaults = Config().to_dict()
    for provider in TRACKER_PROVIDERS:
        defaults['tracker']['connections'][provider] = TrackerConnection().to_dict()
    defaults['tracker']['connections']['jira']['username'] = ''

    def default_value(path, source):
        value = source
        for part in path:
            if part not in value:
                # Connection rows are editable defaults, but a section copy
                # must not create accounts that the global map does not hold.
                rel = external(path)
                if rel:
                    model_path = len(rel) >= 3 and rel[1] == 'models'
                    value = external_model_entry() if model_path else ExternalProvider().to_dict()
                    for part in rel[3:] if model_path else rel[1:]:
                        value = value[part]
                    break
                if path[:2] == ('tracker', 'connections') and len(path) >= 3:
                    value = TrackerConnection().to_dict()
                    if path[2] == 'jira':
                        value['username'] = ''
                    for part in path[3:]:
                        value = value[part]
                    break
                return None
            value = value[part]
        if project_mode and isinstance(value, dict):
            def allowed(value, parts):
                if layer_field(parts) is dict:
                    return copy.deepcopy(value)  # Its keys are the user's names, not settings.
                return {key: allowed(item, (*parts, key)) if isinstance(item, dict) else copy.deepcopy(item)
                        for key, item in value.items() if layer_field((*parts, key)) is not None}
            value = allowed(value, path)
        return copy.deepcopy(value)

    def drafted():
        result = Config.from_dict(draft)
        # Empty connection rows exist for editing, not as configured accounts.
        result.tracker.connections = {provider: connection for provider, connection in result.tracker.connections.items()
                                      if connection != TrackerConnection()}
        return result

    global_only_color = 0

    def add_line(screen, y, value, width, attr=0, x=0):
        try:
            visible = column_prefix(value, max(1, width - 1))
            screen.addnstr(y, x, value, len(visible), attr)
        except curses.error:
            # A resize can arrive between measuring the screen and drawing it.
            pass

    def paint(screen, rows, selected, title, help_text="", notice="", controls=None, headings=None):
        screen.erase()
        height, width = screen.getmaxyx()
        if height < 8 or width < 40:
            add_line(screen, 0, "agent-box config", width, curses.A_BOLD)
            if height > 1:
                add_line(screen, 1, "Resize terminal to at least 40 columns x 8 rows (Esc: back)", width)
            screen.refresh()
            return False
        controls = controls or "Enter open  Space set  ? help  Esc back"
        sidebar = width >= 100 and height >= 14
        help_height = min(5, max(2, height // 5))
        list_width = max(46, width // 2) if sidebar else width
        separator = height - 2 if sidebar else height - help_height - 2
        list_height = max(1, separator - 3)
        count = f"{selected + 1}/{len(rows)}"
        title_width = width - len(count) - 3
        if len(title) > title_width:
            title = "... " + title[-(title_width - 4):]
        add_line(screen, 0, title, title_width, curses.A_BOLD)
        add_line(screen, 0, count, len(count) + 1, x=width - len(count) - 1)
        add_line(screen, 1, "Up/Down: move  Home/End  PgUp/PgDn", width)
        # Preserve distinguishing suffixes such as (--host) when values need only three columns.
        compact = all(isinstance(row, tuple) and row[1] in ("[ ]", "[x]", ">") for row in rows)
        label_width = min(max((display_width(row[0]) for row in rows if isinstance(row, tuple)), default=0),
                          32, list_width - 8 if compact else list_width // 2 - 2)
        # Headings are drawn between rows, never stored in them, so selection and the
        # counter only ever see rows that can be chosen.
        lines = []
        for index, row in enumerate(rows):
            if headings and index in headings:
                lines.append((None, headings[index]))
            lines.append((index, row))
        indent = "  " if headings else ""
        at = next((line for line, (index, _) in enumerate(lines) if index == selected), 0)
        offset = min(max(0, at - list_height + 1), max(0, len(lines) - list_height))
        if offset and lines[offset][0] is not None:
            # A group whose heading scrolled away, or never fits a short terminal, keeps it above the list.
            add_line(screen, 2, next((row for index, row in reversed(lines[:offset]) if index is None), ""),
                     list_width, curses.A_BOLD | curses.A_UNDERLINE)
        for y, (index, row) in enumerate(lines[offset:offset + list_height], 3):
            if index is None:
                add_line(screen, y, row, list_width, curses.A_BOLD | curses.A_UNDERLINE)
                continue
            attr = curses.A_REVERSE | curses.A_BOLD if index == selected else 0
            if "Global only" in (row[1] if isinstance(row, tuple) else row):
                attr = global_only_color | (curses.A_BOLD | curses.A_UNDERLINE if index == selected else 0)
            if isinstance(row, tuple):
                label, value = row
                row = padded(clipped(label, label_width), label_width) + ": " + clipped(value, list_width - label_width - 3 - len(indent))
            add_line(screen, y, indent + row, list_width, attr)
        message = help_text
        if notice:
            message = notice + "\n\n" + help_text
        if sidebar:
            for y in range(2, height - 2):
                add_line(screen, y, "|", 2, x=list_width)
            help_x, help_y, help_width = list_width + 3, 3, width - list_width - 3
            add_line(screen, help_y, "About this setting", help_width, curses.A_BOLD, help_x)
            help_y += 2
            help_height = height - help_y - 2
        else:
            help_x, help_y, help_width = 0, separator + 1, width
            add_line(screen, separator, "-" * (width - 1), width)
        wrapped = []
        for paragraph in message.split("\n"):
            wrapped.extend(textwrap.wrap(paragraph, help_width - 1,
                           break_long_words=True, break_on_hyphens=False) or [""])
        if len(wrapped) > help_height:
            wrapped = wrapped[:help_height]
            wrapped[-1] = ("F1: full help" if "F1" in controls else "?: full explanation")
        for index, line in enumerate(wrapped):
            add_line(screen, help_y + index, line, help_width, x=help_x)
        add_line(screen, height - 1, controls, width, curses.A_BOLD)
        screen.refresh()
        return True

    def moved(key, selected, count, screen):
        height, width = screen.getmaxyx()
        page = max(1, height - (5 if width >= 100 and height >= 14 else min(5, max(2, height // 5)) + 5))
        if key == curses.KEY_UP:
            return (selected - 1) % count
        if key == curses.KEY_DOWN:
            return (selected + 1) % count
        if key == curses.KEY_HOME:
            return 0
        if key == curses.KEY_END:
            return count - 1
        if key == curses.KEY_PPAGE:
            return max(0, selected - page)
        if key == curses.KEY_NPAGE:
            return min(count - 1, selected + page)
        return None

    def full_help(screen, title, content):
        offset = 0
        while True:
            screen.erase()
            height, width = screen.getmaxyx()
            if height < 8 or width < 40:
                add_line(screen, 0, "Help", width, curses.A_BOLD)
                if height > 1:
                    add_line(screen, 1, "Resize terminal to at least 40 columns x 8 rows (Esc: back)", width)
                lines, page = [], 1
            else:
                lines = []
                for paragraph in content.split("\n"):
                    lines.extend(textwrap.wrap(paragraph, width - 1, break_long_words=True, break_on_hyphens=False) or [""])
                page = max(1, height - 3)
                offset = min(offset, max(0, len(lines) - page))
                add_line(screen, 0, title, width, curses.A_BOLD)
                add_line(screen, 1, "Up/Down PgUp/PgDn: scroll  Esc: back", width)
                for index, line in enumerate(lines[offset:offset + page]):
                    add_line(screen, index + 2, line, width)
            screen.refresh()
            key = screen.get_wch()
            if key in ("\x1b", "\n", "\r"):
                return
            if key == curses.KEY_UP:
                offset = max(0, offset - 1)
            elif key == curses.KEY_DOWN:
                offset += 1
            elif key == curses.KEY_PPAGE:
                offset = max(0, offset - page)
            elif key == curses.KEY_NPAGE:
                offset += page
            elif key == curses.KEY_HOME:
                offset = 0
            elif key == curses.KEY_END:
                offset = max(0, len(lines) - page)

    def input_value(screen, label, initial, hidden: bool = False, *, allow_tabs=False):
        value, cursor, scroll = initial, len(initial), 0
        explanation = label + ". Enter accepts. Esc restores the previous value. Ctrl-U clears. Home, End, Left, Right, Backspace and Delete edit at the cursor. The < and > markers show text outside the visible field."
        if allow_tabs:
            explanation += " The ⇥ symbol marks a literal tab."
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        try:
            while True:
                screen.erase()
                height, width = screen.getmaxyx()
                usable = height >= 8 and width >= 40
                available = max(1, width - 12)
                shown = "*" * len(value) if hidden else value.replace("\t", "⇥")
                columns = [0]
                for character in shown:
                    columns.append(columns[-1] + character_width(character))
                scroll = min(scroll, cursor)
                while scroll and columns[-1] - columns[scroll - 1] < available:
                    scroll -= 1
                # A viewport begins at a base character; otherwise a combining
                # mark would decorate the left scroll marker instead of its text.
                while scroll and scroll < len(shown) and not character_width(shown[scroll]):
                    scroll -= 1
                cursor_width = max(1, character_width(shown[cursor]) if cursor < len(shown) else 1)
                while scroll < cursor and columns[cursor] - columns[scroll] + cursor_width > available:
                    scroll += 1
                    while scroll < cursor and not character_width(shown[scroll]):
                        scroll += 1
                visible = column_prefix(shown[scroll:], available)
                add_line(screen, 0, clipped("Edit " + label, width - 1), width, curses.A_BOLD)
                if usable:
                    add_line(screen, 1, "Left/Right Home/End  Backspace/Delete", width)
                    add_line(screen, 3, "Value: [" + ("<" if scroll else " "), width)
                    add_line(screen, 3, padded(visible, available),
                             available + 1, curses.A_UNDERLINE, x=9)
                    add_line(screen, 3, (">" if scroll + len(visible) < len(shown) else " ") + "]",
                             3, x=9 + available)
                    add_line(screen, 4, f"Position {cursor + 1}/{len(value) + 1}  < > more text", width)
                    add_line(screen, height - 2, "Enter accepts; Esc restores previous value", width)
                    add_line(screen, height - 1, "Enter OK  Esc cancel  ^U clear  F1 help", width, curses.A_BOLD)
                elif height > 1:
                    add_line(screen, 1, "Resize terminal to at least 40 columns x 8 rows (Esc: back)", width)
                if usable and hasattr(screen, "move"):
                    try:
                        screen.move(3, 9 + columns[cursor] - columns[scroll])
                    except curses.error:
                        pass
                screen.refresh()
                key = screen.get_wch()
                if key == "\x1b":
                    return None
                if not usable:
                    continue
                if key in ("\n", "\r"):
                    return value
                if key == curses.KEY_F1:
                    full_help(screen, "Editing a value", explanation)
                elif key == curses.KEY_LEFT:
                    cursor = max(0, cursor - 1)
                elif key == curses.KEY_RIGHT:
                    cursor = min(len(value), cursor + 1)
                elif key in (curses.KEY_HOME, "\x01"):
                    cursor = 0
                elif key in (curses.KEY_END, "\x05"):
                    cursor = len(value)
                elif key == curses.KEY_DC:
                    value = value[:cursor] + value[cursor + 1:]
                elif key == "\x15":
                    value, cursor, scroll = "", 0, 0
                elif key in (curses.KEY_BACKSPACE, "\x7f", "\b") and cursor:
                    value = value[:cursor - 1] + value[cursor:]
                    cursor -= 1
                elif isinstance(key, str) and (key.isprintable() or allow_tabs and key == "\t"):
                    value = value[:cursor] + key + value[cursor:]
                    cursor += 1
        finally:
            try:
                curses.curs_set(0)
            except curses.error:
                pass

    def described(detail, explanation):
        """Full help for a row: its own description, which a short terminal may have cut, then the field's."""
        if not explanation or detail == explanation:
            return detail or explanation
        return detail + "\n\n" + explanation

    def choose(screen, rows, title, index=0, explanation="", details=None, searchable=False, reorder=None):
        """Pick one row; ``details`` describe each row under the cursor, ``explanation`` is the field's help behind ?.

        ``searchable`` lets typed text, spaces included, narrow the rows to those
        containing it regardless of case, for lists as long as a provider's
        catalog; Enter then chooses and Esc clears the filter before leaving.
        ``reorder`` enables Left/Right reordering in place and stops Left from
        leaving the screen; ``reorder(index, step)`` returns ``(rows, details,
        index)`` after a move, a short reason string when refused, or ``None``
        when the row does not move. The result is always an index into ``rows``."""
        query, notice = "", ""
        while True:
            shown = [i for i, row in enumerate(rows) if query.casefold() in row.casefold()]
            if index not in shown:
                index = shown[0] if shown else index
            help_text = details[index] if details and shown else explanation
            controls = ("Enter open  ←→ order" if reorder
                        else "Type to filter  Enter choose" if searchable else "Enter choose") + "  ? help  Esc back"
            usable = paint(screen, [rows[i] for i in shown] or [f"No row contains {query!r}"],
                           shown.index(index) if shown else 0, title + (f"  [filter: {query}]" if query else ""),
                           help_text, notice, controls=controls)
            key = screen.get_wch()
            if key == "\x1b" or (key == curses.KEY_LEFT and reorder is None):
                if query:
                    query = ""
                    continue
                return None
            if not usable:
                continue
            if reorder is not None and not query and key in (curses.KEY_LEFT, curses.KEY_RIGHT) and shown:
                moved_to = reorder(index, -1 if key == curses.KEY_LEFT else 1)
                if isinstance(moved_to, str):
                    notice = moved_to
                elif moved_to is not None:
                    rows, details, index = moved_to
                    notice = ""
                continue
            if searchable and key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                query = query[:-1]
                continue
            if searchable and isinstance(key, str) and key.isprintable() and key != "?":
                query += key
                continue
            destination = moved(key, shown.index(index), len(shown), screen) if shown else None
            if destination is not None:
                index, notice = shown[destination], ""
            elif key in (" ", "\n", "\r") and shown:
                return index
            elif key in ("?", curses.KEY_F1):
                shown_help = notice + "\n\n" + help_text if notice else help_text
                full_help(screen, title, described(shown_help, explanation))

    def check(screen, options, title, chosen, details, explanation="", marks=None, labels=None):
        """Toggle members of a fixed vocabulary; the result keeps the vocabulary's order, None on Esc.

        Options and their descriptions come from the caller, so a vocabulary found at run
        time, such as the registries logged in on the host, uses the same screen. ``marks``
        puts a short note beside each option, readable without moving the cursor onto it."""
        marked, index = {option for option in options if option in chosen}, 0
        while True:
            rows = [("[x] " if option in marked else "[ ] ") + label
                    for option, label in zip(options, options if labels is None else labels)]
            if marks:
                rows = list(zip(rows, marks))
            usable = paint(screen, rows, index, title, details[index],
                           controls="Space toggle  Enter accept  ? help  Esc cancel")
            key = screen.get_wch()
            if key in ("\x1b", curses.KEY_LEFT):
                return None
            if not usable:
                continue
            destination = moved(key, index, len(rows), screen)
            if destination is not None:
                index = destination
            elif key == " ":
                marked ^= {options[index]}
            elif key in ("\n", "\r"):
                return [option for option in options if option in marked]
            elif key in ("?", curses.KEY_F1):
                full_help(screen, title, described(details[index], explanation))

    def model_catalog():
        """Load every provider's catalog once, whether the picker or an effort menu asks first."""
        nonlocal model_suggestions
        if model_suggestions is None:
            model_suggestions = load_model_catalogs()
        return model_suggestions

    def pick_model(screen, spec):
        """``(provider, api, model)`` chosen together, or None; any CLI's model may serve any role."""
        catalogs = model_catalog()
        current = (spec["provider"], spec.get("api_provider", ""), spec["model"]) if spec else None
        apis = [(provider, '') for provider in AGENT_PROVIDERS]
        apis += [(provider, name) for name, connection in draft['agents']['external_apis'].items()
                 for provider in AGENT_PROVIDERS
                 if connection['enabled'] and (freehand_endpoint(connection) if provider == 'freehand' else
                    connection[provider]['url'] or provider == 'agy' and draft_agy_gateway(connection))]
        if current and current[:2] not in apis and current[0] in AGENT_PROVIDERS:
            # A deleted or disabled API stays editable by hand rather than silently moving the candidate.
            apis.insert(0, current[:2])
        from .agy import managed_model_error
        suggestions = [(provider, '', model, f'{model} [{provider}]')
                       for provider in AGENT_PROVIDERS for model in catalogs.get(provider, ())
                       if provider != 'agy' or not managed_model_error(model)]
        for provider, api in apis:
            connection = draft['agents']['external_apis'].get(api)
            if connection:
                gateway = provider == 'agy' and bool(draft_agy_gateway(connection))
                for model, entry in connection['models'].items():
                    if not valid_model(model, provider, gateway=gateway):
                        continue
                    if provider == 'agy' and managed_model_error(model, external=True):
                        continue
                    label = effective_model(entry, connection['model_defaults'])['display_name'] or model
                    suffix = ' (Gateway via mcode)' if gateway else ''
                    suggestions.append((provider, api, model, f'{label} [{provider}@{api}: {model}]{suffix}'))
        unlisted = current and current not in [row[:3] for row in suggestions]
        if unlisted:
            suggestions.insert(0, (*current, f'{current[2]} [{current[0]}{"@" + current[1] if current[1] else ""}]'))
        rows = [f'Enter a custom model ID... [{provider}{"@" + api if api else ""}]' for provider, api in apis]
        def api_source(provider, api):
            if provider == 'agy' and (connection := draft['agents']['external_apis'].get(api)):
                return f'{api} ({agy_route_label(connection)})'
            if api:
                return f'the {api} external API'
            if provider == 'agy':
                return 'Google sign-in or Gemini API-key billing'
            if provider == 'freehand':
                return f'the active ChatGPT plan in Freehand {freehand.IMAGE_VERSION}'
            return "the CLI's built-in account"

        details = [f'Type a model ID for {provider} through {api_source(provider, api)}.' for provider, api in apis]
        offset = len(rows)
        rows += [row[3] + (' (current)' if row[:3] == current else '') for row in suggestions]
        details += [f'{model}: the saved ID, which includes its effort.'
                    if unlisted and number == 0 and not api and provider == 'agy' and _agy_catalog_levels(catalogs, model)
                    else f'{model}: the saved ID, entered by hand; neither the {provider} CLI\'s model list nor a configured API lists it.'
                    if unlisted and number == 0
                    else f'{model}: Freehand via the {api} connection.' if api and provider == 'freehand'
                    else f'{model}: configured under External APIs / {api} / {provider}, reached through that endpoint.' if api
                    else f'{model}: a suggested {provider} model, run through {api_source(provider, api)}.'
                    for number, (provider, api, model, _) in enumerate(suggestions)]
        index = next((i + offset for i, row in enumerate(suggestions) if row[:3] == current), offset)
        about = ('Select the CLI, API and model together. Native routes need an eligible matching profile in the session CLI. '
                 'Antigravity, Freehand and named external APIs use managed execution. Account access determines model availability.')
        picked = choose(screen, rows, 'Model', index, explanation=about, details=details, searchable=True)
        if picked is None:
            return None
        if picked < offset:
            provider, api = apis[picked]
            same = current and current[:2] == (provider, api)
            changed = input_value(screen, f'{provider} / {api or "Built-in API"} / model', current[2] if same else '', False)
            return (provider, api, changed) if changed else None
        return suggestions[picked - offset][:3]

    def edit_candidates(screen, models, path):
        """Edit an ordered candidate list in place; True when the draft changed."""
        changed, index = False, 0
        review = draft["workflow"]["review"]
        reviewer_list = path[:2] == ("workflow", "review")
        title = " / ".join(label_for(part, path[:i]) for i, part in enumerate(path))

        def list_rows():
            final = review["final_reviewer"] if reviewer_list else None
            rows = [f"{number}. " + ("[Final] " if spec == final else "") + candidate_label(spec)
                    for number, spec in enumerate(models, 1)] + ["Add model"]
            details = [f"Candidate {number}: Left/Right to reorder; Enter to change its model, effort or speed, or remove it. " + help_for(path)
                       for number in range(1, len(models) + 1)] + ["Append a candidate. " + help_for(path)]
            return rows, details

        def reorder(at, step):
            nonlocal changed
            target = at + step
            if at >= len(models) or not 0 <= target < len(models):
                return None
            models[at], models[target] = models[target], models[at]
            changed = True
            return (*list_rows(), target)

        while True:
            rows, details = list_rows()
            index = choose(screen, rows, title, min(index, len(rows) - 1), details=details, reorder=reorder)
            if index is None:
                return changed
            if index == len(models):
                chosen = pick_model(screen, None)
                if chosen:
                    provider, api, model = chosen
                    models.append(model_entry({"provider": provider, "model": model, "api_provider": api}))
                    changed = True
                continue
            final = review["final_reviewer"] if reviewer_list else None
            spec = models[index]
            effort_about = "Reasoning effort; default omits agent-box's effort override."
            items = [
                ("model", f"Model: {spec['model']} [{spec['provider']}{'@' + spec['api_provider'] if spec.get('api_provider') else ''}]",
                 "Choose the CLI, API and model."),
                ("effort", f"Effort: {spec['effort']}", effort_about),
                ("speed", f"Speed: {spec.get('speed', 'inherit')}", help_for(("workflow", "speed"))),
                ("remove", "Remove", "Delete this candidate from the list."),
            ]
            if reviewer_list and not project_mode:
                items.append(("final", "Use as final reviewer",
                              "Choose this candidate for the final stage without changing its ordinary priority."))
            picked = choose(screen, [label for _, label, _ in items], f"{title} / {index + 1}", 0,
                            details=[detail for _, _, detail in items])
            if picked is None:
                continue
            action = items[picked][0]
            was_final = spec == final
            if action == "model":
                chosen = pick_model(screen, spec)
                current = (spec["provider"], spec.get("api_provider", ""), spec["model"])
                if chosen is not None and chosen != current:
                    provider, api, model = chosen
                    spec.update(provider=provider, api_provider=api, model=model)
                    # Antigravity lists levels per model; keep a compatible old effort and
                    # reset the rest so the new candidate cannot carry a conflicting level.
                    if provider == "agy" and not api:
                        if spec["effort"] not in _agy_catalog_levels(model_catalog(), spec["model"]):
                            spec["effort"] = "default"
                    elif spec["effort"] not in candidate_efforts({**spec, "effort": "default"}, draft):
                        spec["effort"] = "default"
                    changed = True
            elif action == "effort":
                catalogs = model_catalog() if spec["provider"] == "agy" and not spec.get("api_provider") else None
                options = candidate_efforts(spec, draft, catalogs)
                chosen_effort = choose(screen, list(options), f"{title} / {index + 1} / effort",
                                       options.index(spec["effort"]) if spec["effort"] in options else 0,
                                       explanation=effort_about, details=[EFFORT_HELP.get(option, effort_about) for option in options])
                if chosen_effort is not None:
                    spec["effort"], changed = options[chosen_effort], True
            elif action == "speed":
                options = speed.SPEEDS
                current = spec.get("speed", "inherit")
                chosen_speed = choose(screen, list(options), f"{title} / {index + 1} / speed",
                                      options.index(current) if current in options else 0,
                                      explanation=help_for(("workflow", "speed")),
                                      details=[SPEED_HELP[option] for option in options])
                if chosen_speed is not None:
                    spec["speed"], changed = options[chosen_speed], True
            elif action == "remove":
                del models[index]
                changed = True
            if not project_mode:
                if action == "final" or (action != "remove" and was_final and spec != final):
                    review["final_reviewer"] = model_entry(spec)
                    changed = True
                elif action == "remove" and was_final and not reviewer_list_contains(final, review["models"], review["tiers"]):
                    review["final_reviewer"] = model_entry({})

    def keep_tools(notice):
        """Forwarded configuration keeps its tool group ticked, whichever action took the tick away.

        Checked after every action rather than guarded per action: a toggle,
        a reset of the row and a reset of the whole tools section all reach
        the same draft, and forwarding turned on needs the same tick.
        """
        needed = needed_tools(draft)
        kept = [group for group in needed if not draft["box"]["tools"].get(group)]
        for group in kept:
            draft["box"]["tools"][group] = True
            if project_mode:
                record(("box", "tools", group), True)
        if not kept:
            return notice
        return (f"Image tools: {', '.join(kept)} on for {', '.join(needed[group] for group in kept)}; "
                "built before the next new workspace and kept on while they are forwarded")

    published = {}

    def provider_list(screen, api, *, sync=False):
        """``(models, error)`` the provider publishes for its current key and URLs.

        Asked once per combination in a menu session: entering the provider again
        after editing its key or a URL asks again, browsing does not."""
        spec = draft["agents"]["external_apis"][api]
        identity = (spec["api_key"], *(spec[cli]["url"] for cli in EXTERNAL_ENDPOINTS), spec["mcode"]["api_format"])
        cached = published.get(api)
        if sync or not cached or cached[0] != identity:
            paint(screen, [f"Loading the {api} model list..."], 0, "agent-box config / External APIs / " + api,
                  f"Asking the provider for its models; at most {api_models.TIMEOUT} seconds per URL.", controls="Please wait")
            models, error = api_models.load(spec, require_complete=sync)
            if error and cached and cached[0] == identity and cached[2] is None:
                return models, error
            published[api] = (identity, models, error)
        return published[api][1:]

    def listed_summary(model, fields):
        """What the provider states about one model, for the row under the cursor."""
        if api_models.routing_alias(model):
            return f"{model}: routing alias; context and capabilities depend on the selected model. Set verified limits manually."
        facts = [f"{fields['context_window']} tokens of context" if "context_window" in fields else "",
                 f"output limit {fields['max_output_tokens']} tokens" if "max_output_tokens" in fields else "",
                 "input " + (", ".join(fields["input_modalities"]) or "(none compatible)") if "input_modalities" in fields else "",
                 "efforts " + (", ".join(fields["supported_efforts"]) or "(none compatible)") if "supported_efforts" in fields else "",
                 f"default effort {fields['effort']}" if "effort" in fields else "",
                 "reasoning required" if fields.get('reasoning_required') else ""]
        stated = "; ".join(fact for fact in facts if fact)
        return f"{model}: " + (stated + "." if stated else "uses the connection's model defaults.")

    def menu_field(data, path, name):
        full = (*path, name)
        if full == CLAUDE_STATUSLINE:
            data, name = data[name], "enabled"
            full = (*full, name)
        return full, data, name

    def menu(screen, data, path=()):
        selected, notice = 0, ""
        while True:
            notice = keep_tools(notice)
            keys = menu_keys(data, path)
            if path == ("box", "k3s"):
                keys = [key for key in keys if key != "ports"]
            extras = [("Review preset", "preset", ACTION_HELP["preset"])] if path == ("workflow", "review") else []
            if path == ("box", "network"):
                extras.append(("k3s published ports: " + json.dumps(draft["box"]["k3s"]["ports"]),
                               "k3s_ports", HELP["box.k3s.ports"]))
            rel = external(path)
            listed = None
            if rel and not project_mode and rel[0] in draft["agents"]["external_apis"] and (
                    len(rel) == 1 or rel[1] == "models" and len(rel) in (2, 3)):
                listed, list_error = provider_list(screen, rel[0])
                if list_error:
                    listed = None
                    notice = notice or "Model list: " + list_error + ". Manual model entry still works."
                elif len(rel) == 2:
                    route = agy_route_label(draft['agents']['external_apis'][rel[0]])
                    notice = notice or (f"Model list: {len(listed)} models published by {rel[0]}. "
                                        f"Antigravity: {route}. Rows marked 'not listed' are absent from it.")
            if path == EXTERNAL and not project_mode:
                extras = [("Add provider", "add_provider", "Create a disabled provider with separate CLI endpoints.")]
            elif rel is not None and len(rel) == 1 and not project_mode:
                extras = [("Delete provider", "delete_provider", "Remove this definition from the draft. Existing workflow references remain visible and must be changed before use.")]
            elif rel is not None and not project_mode:
                if len(rel) == 2 and path[-1] == 'models':
                    extras = [('Add model', 'add_model', 'Enter a model ID by hand and fill its settings yourself.')]
                    if listed:
                        extras.insert(0, ('Add from provider list', 'add_listed',
                                          'Pick one of the models the provider publishes, filtered by typing; the settings '
                                          'its list states are filled in and stay editable.'))
                    extras.insert(0, ('Sync all models from API', 'sync_models',
                                      'Fetch the full list again. Refresh published settings and remove absent IDs, including manual IDs. Save and apply commits the draft.'))
                elif len(rel) == 3 and rel[1] == 'models':
                    extras = [('Use as default', 'default_model', 'Select this model for each CLI that accepts its ID.'),
                              ('Delete model', 'delete_model', 'Remove this model and clear any default selection naming it.')]
                    if listed and rel[2] in listed:
                        extras.insert(0, ('Update from API', 'update_listed',
                                          'Replace the settings the provider list states (' + (", ".join(listed[rel[2]]) or "none")
                                          + ') with its current values; every other setting stays.'))
            if not path:
                extras = [("Project settings", "project", "Open this project's .agent-box.json using saved global values. "
                           "Unsaved global edits require an explicit discard; save them first to keep them."),
                          ("Personal project settings", "personal", "Your own settings for this project, including credentials and "
                           "browser access, kept on this host outside the repository. Unsaved global edits require an explicit discard."),
                          ("Save and apply", "save", ACTION_HELP["save"]), ("Cancel", "cancel", ACTION_HELP["cancel"])]
                if personal is not None:
                    extras = [("Save personal settings", "save", "Save your own settings for this project on this host. The "
                               "repository does not change. New launches use them."), ("Cancel", "cancel", ACTION_HELP["cancel"])]
                elif project_mode:
                    extras = [("Save project", "save", "Save explicit project overrides without applying host integrations."), ("Cancel", "cancel", ACTION_HELP["cancel"])]
            labels = [label_for(key, path) for key in keys]
            rows = []
            model_values = menu_model_values(data, path, draft)
            for key, label in zip(keys, labels):
                full, section, name = menu_field(data, path, key)
                value = model_values[key] if model_values else section[name]
                if full == USAGE_LAYOUT_PATH or isinstance(value, dict) and not json_field(full):
                    shown = ">"
                elif isinstance(value, bool):
                    shown = "[x]" if value else "[ ]"
                    if full == ("workflow", "review", "final_review") and data["final_reviewer"]["model"]:
                        shown += " " + candidate_label(data["final_reviewer"])
                elif secret(full, value) or editor_url_error(full, value):
                    shown = "<configured>" if value else "<empty>"
                elif candidate_list(full) and isinstance(value, list):
                    shown = ", ".join(candidate_label(spec) for spec in value) or "(none)"
                elif (list_vocabulary(full) or full in HOST_CHOICES) and isinstance(value, list):
                    shown = ", ".join(map(str, value)) or "(none)"
                elif isinstance(value, str):
                    shown = value or "(not set)"
                else:
                    shown = json.dumps(value, ensure_ascii=False)
                if rel and len(rel) == 1 and key == "agy":
                    shown += "  " + agy_route_label(data)
                if model_values and data[key] is None:
                    shown += f'  [{model_source(data, key, value, path, draft)}]'
                if listed is not None and rel is not None and len(rel) == 2 and key not in listed:
                    shown += "  not listed"
                if project_mode:
                    status = locked if layer_field(full) is None else "Overridden" if explicit(full) else "Inherited"
                    if layer_field(full) is None:
                        shown = (">  " if isinstance(value, dict) else "") + f"[{locked}]"
                    else:
                        shown += "  [" + status + "]"
                rows.append((label, shown))
            rows += [entry[0] for entry in extras]
            selected = min(selected, len(rows) - 1)
            if selected < len(keys):
                selected_path = (*path, keys[selected])
                full, section, name = menu_field(data, path, keys[selected])
                hint, help_title = help_for(selected_path), ".".join(selected_path)
                if project_mode:
                    hint = (locked_hint if layer_field(full) is None
                            else f"R: {follow} (remove override; follow future {below} changes). "
                            + (f"{pin} unavailable: no {below} value for this project identity field. "
                               if default_value(full, global_values) is None
                               else f"G: {pin} (copy and pin current effective {below} values). ")) + hint
                elif model_values and keys[selected] not in EXTERNAL_ENDPOINTS:
                    hint = 'Edit to override. R follows the API or connection default. ' + hint
                else:
                    hint = "R: Reset to default (built-in program values; remove global override on save). " + hint
                hint = labels[selected] + "\n" + hint
            else:
                hint, help_title = extras[selected - len(keys)][2], extras[selected - len(keys)][0]
            if path == ("box", "network"):
                target = ("k3s" if selected >= len(keys) else
                          {"ports": "workspace", "host_ports": "host"}.get(keys[selected]))
                if target:
                    from .networking import port_summary
                    values = draft["box"]["k3s"]["ports"] if target == "k3s" else data[keys[selected]]
                    try:
                        hint = "\n".join([*port_summary(values, target), hint])
                    except ValueError:
                        pass  # Invalid drafts still need their editing help.
            title = (f"agent-box config {scope}" if project_mode else "agent-box config") + (" / " + " / ".join(label_for(part, path[:index]) for index, part in enumerate(path)) if path else "")
            controls = ("Enter R inherit G copy " if project_mode else "Enter open R reset ") + "? help Esc back"
            can_sync = not project_mode and rel is not None and len(rel) == 2 and rel[1] == 'models'
            if can_sync:
                controls += '  S sync all'
            headings = group_headings(keys, path)
            if headings and extras:
                # Otherwise the actions would read as members of the last group.
                headings[len(keys)] = "Actions"
            usable = paint(screen, rows, selected, title, hint, notice, controls=controls, headings=headings)
            key = screen.get_wch()
            if key in ("\x1b", curses.KEY_LEFT):
                return None
            if not usable:
                continue
            if can_sync and key in ('s', 'S'):
                selected, key = len(keys), '\n'  # Sync is the first action after the model rows.
            destination = moved(key, selected, len(rows), screen)
            if destination is not None:
                selected, notice = destination, ""
            elif key in ("?", getattr(curses, "KEY_F1", -1)):
                full_help(screen, "Help: " + help_title, notice + "\n\n" + hint if notice else hint)
            elif key in ("\x1b", curses.KEY_LEFT):
                return None
            elif key in ("r", "R", "g", "G") and selected < len(keys):
                if project_mode and layer_field(full) is None:
                    notice = locked
                elif project_mode and key in ("r", "R"):
                    section[name] = remove_override(full)
                    notice = f"{follow}: override removed; following {below} values"
                elif key in ("r", "R") or project_mode:
                    value = default_value(full, global_values if project_mode else defaults)
                    if model_values and name not in EXTERNAL_ENDPOINTS:
                        section[name] = None
                        notice = 'Model override removed'
                    elif value is None:
                        notice = f"{pin} unavailable: no {below} value for this project identity field"
                    else:
                        if project_mode:
                            if full == ("tracker",):
                                value.update({name: overrides["tracker"][name]
                                              for name in ("project", "recursive")
                                              if name in overrides.get("tracker", {})})
                            record(full, value)
                            inherits = ""
                            if overrides.get("host", {}).get("notifications", {}).get("enabled"):
                                # The personal layer can only silence them, so the global choice stays inherited.
                                remove_override(("host", "notifications", "enabled"))
                                inherits = "Notifications follow the global setting; this layer can only turn them off"
                                if full == ("host",):
                                    inherits = "Current values copied as explicit overrides. " + inherits
                            current = merge(inherited, overrides)
                            for part in full:
                                current = current[part]
                            section[name] = current
                        else:
                            if full == ("host",):
                                value["herdr_desktop"] = data["host"]["herdr_desktop"]
                            if rel and len(rel) == 2 and rel[1] == 'models':
                                value['discovered'] = section[name]['discovered']
                            section[name] = value
                        notice = (inherits if project_mode and inherits
                                  else f"{pin}: current values copied as explicit overrides" if project_mode
                                  else "Reset to default: built-in program values restored in draft")
            elif key in (" ", "\n", "\r", curses.KEY_RIGHT):
                if selected >= len(keys):
                    _, action, _ = extras[selected - len(keys)]
                    if action == "k3s_ports":
                        full = ("box", "k3s", "ports")
                        choices = ["Edit ports", follow if project_mode else "Reset to default"]
                        picked = choose(screen, choices, "k3s published ports", 0, explanation=help_for(full))
                        if picked == 1:
                            draft["box"]["k3s"]["ports"] = remove_override(full) if project_mode else []
                        elif picked == 0:
                            changed = input_value(screen, "k3s published ports", json.dumps(draft["box"]["k3s"]["ports"]), False)
                            if changed is not None:
                                try:
                                    from .networking import ports
                                    value = json.loads(changed)
                                    ports(value)
                                    draft["box"]["k3s"]["ports"] = value
                                    if project_mode:
                                        record(full, value)
                                except (ValueError, json.JSONDecodeError) as exc:
                                    notice = str(exc)
                        continue
                    if action in ("project", "personal"):
                        if draft != initial_draft and choose(
                                screen, ["Keep editing global settings", "Discard global edits and open project"],
                                "Unsaved global changes", 0) != 1:
                            continue
                        return EditResult(config, open_project=action == "project", open_personal=action == "personal")
                    if action == 'sync_models':
                        api = path[2]
                        fresh, error = provider_list(screen, api, sync=True)
                        if error:
                            notice = 'Sync failed: ' + error
                            continue
                        try:
                            notice = sync_models(api, draft['agents']['external_apis'][api], fresh,
                                                 workflow=draft['workflow'])
                        except AgentBoxError as exc:
                            notice = 'Sync failed: ' + str(exc)
                        continue
                    if action == 'add_model':
                        model = input_value(screen, 'Model ID, for example deepseek-v4-pro or openai/gpt-5.6-luna', '', False)
                        if model is not None:
                            if not valid_model(model):
                                notice = 'Invalid model ID'
                            elif model in data:
                                notice = 'Model already exists'
                            else:
                                data[model] = external_model_entry()
                                menu(screen, data[model], (*path, model))
                        continue
                    if action == 'add_listed':
                        candidates = [model for model in listed if model not in data and valid_model(model)]
                        if not candidates:
                            notice = 'Every model the provider lists is already configured'
                            continue
                        labels = [(f"{listed[m]['display_name']} [{m}]" if 'display_name' in listed[m] else m) for m in candidates]
                        picked = choose(screen, labels, 'Add from the ' + path[2] + ' model list', 0,
                                        explanation='Models the provider publishes and this list does not hold yet. '
                                        'A listed model is a suggestion, not proof that the account may use it.',
                                        details=[listed_summary(m, listed[m]) for m in candidates], searchable=True)
                        if picked is not None:
                            model = candidates[picked]
                            data[model] = {**external_model_entry(), 'discovered': copy.deepcopy(listed[model])}
                            menu(screen, data[model], (*path, model))
                        continue
                    if action == 'update_listed':
                        fields = listed[path[4]]
                        reported = data['discovered']
                        if 'supported_efforts' in fields:
                            reported.pop('effort', None)
                        elif fields.get('effort', 'default') != 'default' and 'supported_efforts' in reported:
                            if fields['effort'] not in reported['supported_efforts']:
                                del reported['supported_efforts']
                        reported.update(copy.deepcopy(fields))
                        for field in fields.keys() & data.keys():
                            data[field] = None
                        notice = 'Updated from the provider list: ' + (', '.join(listed[path[4]]) or 'nothing it states')
                        continue
                    if action in ('default_model', 'delete_model'):
                        provider = draft['agents']['external_apis'][path[2]]
                        if action == 'default_model':
                            gateway = bool(draft_agy_gateway(provider))
                            eligible = [cli for cli in EXTERNAL_ENDPOINTS if valid_model(path[4], cli, gateway=gateway)]
                            for cli in eligible:
                                provider[cli]['default_model'] = path[4]
                            notice = 'Draft default for ' + ', '.join(AGENT_LABELS[cli] for cli in eligible)
                        elif choose(screen, ['Keep model', 'Delete model'], 'Delete ' + path[4], 0) == 1:
                            del provider['models'][path[4]]
                            for cli in EXTERNAL_ENDPOINTS:
                                if provider[cli]['default_model'] == path[4]:
                                    provider[cli]['default_model'] = ''
                            return None
                        continue
                    if action == "add_provider":
                        name = input_value(screen, "Provider name (lowercase letters, digits, _ or -)", "", False)
                        if name is not None:
                            if not valid_name(name):
                                notice = "Use [a-z][a-z0-9_-]{0,47}"
                            elif name in data:
                                notice = "Provider already exists"
                            else:
                                data[name] = ExternalProvider().to_dict()
                                menu(screen, data[name], (*path, name))
                        continue
                    if action == "delete_provider":
                        chosen = choose(screen, ["Keep provider", "Delete provider"], "Delete " + path[2], 0)
                        if chosen == 1:
                            del draft["agents"]["external_apis"][path[2]]
                            return None
                        continue
                    if action == "cancel":
                        return None
                    if action == "preset":
                        names = list(REVIEW_PRESETS)
                        descriptions = [
                            f"{name.capitalize()}: review at {REVIEW_PRESETS[name][0]} changed files or "
                            f"{REVIEW_PRESETS[name][1]} changed lines. Sensitive paths and the review label "
                            "still trigger review independently. Only these two thresholds change."
                            for name in names
                        ]
                        chosen = choose(screen, names, "Review preset", 0, details=descriptions)
                        if chosen is not None:
                            data["max_files"], data["max_lines"] = REVIEW_PRESETS[names[chosen]]
                            if project_mode:
                                record((*path, "max_files"), data["max_files"])
                                record((*path, "max_lines"), data["max_lines"])
                            notice = "Review thresholds updated in the draft"
                    elif action == "save":
                        try:
                            result = drafted()
                            if project_mode:
                                if personal is not None:
                                    personal_config.validate(overrides, "draft", baseline=saved, project=project)
                                    return EditResult(result, personal=overrides)
                                project_config.validate(overrides, Path(".agent-box.json"), baseline=config)
                                return EditResult(result, project=overrides)
                            errors = validate(result)
                        except AgentBoxError as exc:
                            errors = [str(exc)]
                        except RecursionError:
                            errors = ["JSON nesting is too deep."]
                        if errors:
                            notice = errors[0]
                        else:
                            return EditResult(result)
                    continue
                value = section[name]
                if model_values:
                    value = model_values[name]
                if project_mode and layer_field(full) is None:
                    notice = locked + (": edit in agent-box config" if personal is None else "")
                    continue
                accepted = False
                options = value_choices(full, section, draft)
                personal_profiles = full == ("host", "personal_browser", "profiles")
                if full == USAGE_LAYOUT_PATH:
                    from .usage_menu import edit_layout
                    section[name] = edit_layout(value, lambda *args, **kwargs: choose(screen, *args, **kwargs),
                                                lambda *args, **kwargs: input_value(screen, *args, **kwargs),
                                                lambda *args, **kwargs: check(screen, *args, **kwargs))
                elif isinstance(value, bool):
                    section[name] = not value
                    if full == ("workflow", "review", "final_review") and section[name] and not data["final_reviewer"]["model"]:
                        models = data["models"] or next((items for items in data["tiers"].values() if items), [])
                        if models:
                            data["final_reviewer"] = model_entry(models[min(1, len(models) - 1)])
                    accepted = True
                elif candidate_list(full) and isinstance(value, list):
                    if edit_candidates(screen, value, full):
                        notice = "Draft updated; save to keep changes"
                        accepted = True
                elif full in HOST_CHOICES and isinstance(value, list) and (
                        not personal_profiles or all(isinstance(item, str) for item in value)):
                    labels = None
                    if personal_profiles:
                        from . import personal_browser
                        value = personal_browser.canonical(value, data["browser"])
                        options, labels, details, marks, problems = personal_browser.choices(value)
                        empty = ""
                    elif name == "files":
                        from . import kubeconfigs
                        options, details, marks, problems = kubeconfigs.choices(value)
                        empty = f"No kubeconfig found in {kubeconfigs.KUBECONFIG_DIR}"
                    elif full == ("credentials", "cloud", "aws", "profiles"):
                        from . import aws_cloud
                        options, details, marks, problems = aws_cloud.choices(value)
                        empty = f"No AWS profile found in {aws_cloud.AWS_CONFIG_DIR}"
                    elif name == "profiles":
                        from . import cloud
                        options, details, marks, problems = cloud.choices(value)
                        empty = f"No yc profile found in {cloud.YC_CONFIG_DIR / 'config.yaml'}"
                    else:
                        from . import registries
                        (options, details, problems), marks = registries.choices(name, value), None
                        empty = "Nothing found on the host: log in with podman, helm registry or helm repo add first"
                    if not options:
                        notice = (problems or [empty])[0]
                        continue
                    picked = check(screen, options, ".".join(full), value, details,
                                   "\n\n".join([help_for(full), *problems]), marks, labels)
                    if picked is not None and personal_profiles:
                        if personal_browser.MANUAL in picked:
                            picked.remove(personal_browser.MANUAL)
                            typed = input_value(screen, "Profiles, separated by commas", ", ".join(picked))
                            picked = None if typed is None else personal_browser.names(typed)
                        if picked and personal_browser.ALL in picked:
                            picked = [personal_browser.ALL]
                        if error := next(iter(PersonalBrowserConfig(profiles=picked or []).validate()), ""):
                            picked, notice = None, error
                    if picked is not None:
                        section[name], notice = picked, "Draft updated; save to keep changes"
                        accepted = True
                elif list_vocabulary(full) and isinstance(value, list):
                    vocabulary = list_vocabulary(full)
                    picked = check(screen, vocabulary, ".".join(full), value, option_help(full, vocabulary), help_for(full))
                    if picked is not None:
                        section[name], notice = picked, "Draft updated; save to keep changes"
                        accepted = True
                elif options:
                    if key == " ":
                        section[name] = options[(options.index(value) + 1) % len(options)] if value in options else options[0]
                        accepted = True
                    else:
                        empty_label = ("Not selected" if full == ("tracker", "provider") else
                                       "First compatible ID" if name == "default_model" else "Built-in API")
                        picked = choose(screen, [option or empty_label for option in options], ".".join(full), options.index(value) if value in options else 0, help_for(full),
                                        details=option_help(full, options))
                        if picked is not None:
                            section[name] = options[picked]
                            accepted = True
                elif isinstance(value, dict) and not json_field(full):
                    menu(screen, value, full)
                else:
                    initial = json.dumps(value) if isinstance(value, (dict, list)) else str(value)
                    displayed = (*path, name)
                    changed = input_value(screen, " / ".join(label_for(part, displayed[:index]) for index, part in enumerate(displayed)),
                                          initial, editor_mask(full))
                    if changed is not None:
                        try:
                            parsed = parse_value(changed, value)
                            if full[:2] == ("box", "env"):
                                parsed = env_entries(name, parsed)
                            if personal_profiles and (errors := PersonalBrowserConfig(profiles=parsed).validate()):
                                raise ValueError(errors[0])
                            if error := editor_url_error(full, parsed):
                                raise ValueError(error)
                            section[name], notice = parsed, "Draft updated; save to keep changes"
                            accepted = True
                        except ValueError as exc:
                            notice = str(exc)
                        except RecursionError:
                            notice = "JSON nesting is too deep."
                if project_mode and accepted:
                    record(full, section[name])

    def start(screen):
        nonlocal global_only_color
        try:
            curses.use_default_colors()
            if project_mode and curses.has_colors():
                curses.init_pair(1, curses.COLOR_RED, -1)
                global_only_color = curses.color_pair(1)
        except curses.error:
            pass
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        screen.keypad(True)
        return menu(screen, draft)

    previous_escdelay = curses.get_escdelay() if hasattr(curses, "get_escdelay") else None
    try:
        if hasattr(curses, "set_escdelay"):
            curses.set_escdelay(25)
        return curses.wrapper(start)
    except KeyboardInterrupt:
        return None
    finally:
        if previous_escdelay is not None:
            curses.set_escdelay(previous_escdelay)
