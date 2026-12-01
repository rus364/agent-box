"""Owned native-agent definitions; provider CLIs remain the portable fallback."""
import hashlib
import json
import os
import re
import tomllib
from pathlib import Path

from .atomicio import atomic_write_text
from .config import TIERED_ROLES, TIERS
from .delegation import profile_instructions
from .external_config import has_toml_spelling, toml_string
from .speed import configuration_error, native_limitation


PROFILE_SUFFIXES = {"codex": ".toml", "claude": ".md"}
PROJECT_REVIEWER_TIER = "project"


def _codex_field(value):
    """One profile field as TOML text.

    Strings need the project's TOML escaper: a model ID is not restricted to
    TOML's safe characters, and ``json.dumps`` writes a non-BMP one as a
    surrogate pair, which TOML rejects.
    """
    return toml_string(value) if isinstance(value, str) else json.dumps(value)


def profile_name(role, tier=None):
    return f"ab-{role}" + (f"-{tier}" if tier is not None else "")


PROJECT_REVIEWER_PROFILE = profile_name("reviewer", PROJECT_REVIEWER_TIER)


def describe(provider, role, tier, spec, position=None):
    """What the agent list shows: the pinned candidate and when spawning it is right.

    Every provider gets a profile of the same name, and a session lists only its
    own, so a bare "configured reviewer" read as the route even when it was a
    later, fallback candidate and the route was managed.
    """
    where = f", candidate {position[0]} of {position[1]}" if position else ""
    return (f"agent-box {role}" + (f" tier {tier}" if tier is not None else "")
            + f" on {provider} {spec['model']}{where}. Spawn only when agent-box workflow inspect lists it "
            f"under native.{provider} for this role or a workflow launch returns it; otherwise run the route's managed command")


def body(provider, role, tier, spec, position=None):
    name = profile_name(role, tier)
    description = ("Independent Codex reviewer. Spawn only when agent-box workflow review names this profile; "
                   "apply spawn_options when supplied."
                   if spec is None else describe(provider, role, tier, spec, position))
    instructions = profile_instructions(role)
    if provider == "codex":
        fields = {"name": name, "description": description}
        if role == "reviewer":
            fields["features.memories"] = False
        if spec is not None:
            fields["model"] = spec["model"]
            if spec["effort"] != "default":
                fields["model_reasoning_effort"] = spec["effort"]
        fields.update(sandbox_mode="workspace-write" if role == "worker" else "read-only",
                      developer_instructions=instructions)
        suffix = ""
        if role == "sync":
            fields.pop("sandbox_mode")
            fields["default_permissions"] = "agent_box_sync"
            # A native agent inherits the session's TMPDIR, often unset, so bash's
            # heredoc spill falls back to /tmp; the workspace stays read-only even
            # when it lives under /tmp, because the more specific entry wins.
            suffix = ('\n[permissions.agent_box_sync]\nextends = ":read-only"\n'
                      '[permissions.agent_box_sync.network]\nenabled = true\n'
                      '[permissions.agent_box_sync.filesystem]\n":tmpdir" = "write"\n":slash_tmp" = "write"\n'
                      '[permissions.agent_box_sync.filesystem.":workspace_roots"]\n"." = "read"\n')
        return "\n".join(f"{key} = {_codex_field(value)}" for key, value in fields.items()) + "\n" + suffix
    tools = ("Read, Grep, Glob, Bash, Edit, Write" if role == "worker" else
             "Read, Grep, Glob, Bash" if role == "sync" else "Read, Grep, Glob")
    effort = "" if spec["effort"] == "default" else f"effort: {json.dumps(spec['effort'])}\n"
    return (f"---\nname: {name}\ndescription: {json.dumps(description)}\n"
            f"model: {json.dumps(spec['model'])}\n{effort}tools: {tools}\n---\n{instructions}\n")


def content_for(provider, role, tier, spec, models):
    position = (models.index(spec) + 1, len(models)) if spec is not None else None
    return body(provider, role, tier, spec, position)


def profile_lists(config):
    """``(role, tier, candidates)`` for each profile: every role's own list, and each nonempty tier list.

    A tier whose list is empty runs the role's own list, so its profile would
    only duplicate the role's; the route then names the role's profile.
    """
    workflow = config.workflow
    lists = [(role, None, workflow.role(role).models) for role in ("scout", *TIERED_ROLES)]
    for role in TIERED_ROLES:
        tiers = workflow.role(role).tiers
        lists += [(role, tier, tiers[str(tier)]) for tier in TIERS
                  if isinstance(tiers, dict) and tiers.get(str(tier))]
    return lists


def profile_candidate(models, provider):
    """The first candidate a native agent of ``provider`` could run, or an empty one.

    A profile serves the provider's own session, so candidates of the other CLI
    and API candidates (which native agents cannot reach) are passed over.
    """
    return next((spec for spec in (models if isinstance(models, list) else [])
                 if spec["provider"] == provider and not spec.get("api_provider")),
                {"provider": provider, "model": "", "effort": "medium", "speed": "inherit", "api_provider": ""})


def ownership_digests(marker):
    """One committed hash, or the old/new pair prepared before replacing content."""
    if not marker.is_file() or marker.is_symlink():
        return []
    try:
        values = marker.read_text(encoding="ascii").splitlines()
    except UnicodeError:
        return []
    return values if 1 <= len(values) <= 2 and all(re.fullmatch(r"[0-9a-f]{64}", v) for v in values) else []


def codex_reviewer_unambiguous(owned, cwd):
    """Codex resolves a role by its declared name across user and checkout layers."""
    name = owned.stem
    home = owned.parent.parent
    layers = {home}
    for folder in (cwd, *cwd.parents):
        layers.add(folder / ".codex")
        if (folder / ".git").exists():
            break

    def competes(path, declared=None):
        if not path.is_file() or path.samefile(owned):
            return False
        try:
            with path.open("rb") as source:
                explicit = tomllib.load(source).get("name")
        except (UnicodeError, tomllib.TOMLDecodeError):
            return False  # Codex ignores malformed role definitions.
        effective = explicit.strip() if isinstance(explicit, str) else ""
        return (effective or declared) == name

    def scan_error(error):
        raise error

    for layer in layers:
        config = layer / "config.toml"
        if config.is_file():
            with config.open("rb") as source:
                agents = tomllib.load(source).get("agents", {})
            if isinstance(agents, dict):
                for declared, role in agents.items():
                    path = role.get("config_file") if isinstance(role, dict) else None
                    if isinstance(path, str) and competes(layer / path, declared):
                        return False
        agents = layer / "agents"
        if not agents.is_dir():
            continue
        seen = set()
        for directory, folders, files in os.walk(agents, onerror=scan_error, followlinks=True):
            root = Path(directory)
            resolved = root.resolve()
            if resolved in seen:
                folders.clear()
                continue
            seen.add(resolved)
            if any(competes(root / file) for file in files if file.endswith(".toml")):
                return False
    return True


def installed_profile_matches(home, provider, role, tier, spec, models):
    """A preserved or stale profile may pin a different model or role contract."""
    home = Path(home)
    directory = home / "agents"
    path = directory / (profile_name(role, tier) + PROFILE_SUFFIXES[provider])
    # Claude requires frontmatter at the start, so ownership uses a sidecar.
    marker = path.with_name(path.name + ".agent-box")
    try:
        if home.is_symlink() or directory.is_symlink() or path.is_symlink() or not path.is_file():
            return False
        digests = ownership_digests(marker)
        if not digests:
            return False
        current = path.read_bytes()
        expected = content_for(provider, role, tier, spec, models).encode()
        if current != expected or hashlib.sha256(current).hexdigest() not in digests:
            return False
        return provider != "codex" or role != "reviewer" or codex_reviewer_unambiguous(path, Path.cwd())
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return False


def sync(config, codex_home, claude_home):
    messages = []
    for provider, home in (("codex", codex_home), ("claude", claude_home)):
        directory = Path(home) / "agents"
        if directory.is_symlink() or Path(home).is_symlink():
            messages.append(f"Preserved user-owned agent directory: {directory}")
            continue
        suffix = PROFILE_SUFFIXES[provider]
        desired = {profile_name(role, tier) + suffix: (role, tier, models)
                   for role, tier, models in profile_lists(config)}
        if provider == "codex":
            # Codex applies role pins after spawn overrides. Leave both fields unset for project picks.
            desired[PROJECT_REVIEWER_PROFILE + suffix] = ("reviewer", PROJECT_REVIEWER_TIER, None)
        # A profile agent-box no longer defines is removed like a disabled one, and only while intact.
        owned = {marker.name.removesuffix(".agent-box") for marker in directory.glob(f"ab-*{suffix}.agent-box")}
        for name in [*desired, *sorted(owned - desired.keys())]:
            role, tier, models = desired.get(name, (None, None, []))
            spec = profile_candidate(models, provider) if models is not None else None
            path = directory / name
            marker = directory / (path.name + ".agent-box")
            digests = ownership_digests(marker)
            current = None
            if path.is_file() and not path.is_symlink():
                current = hashlib.sha256(path.read_bytes()).hexdigest()
            # A marker without its file is an interrupted creation/removal.
            intact = bool(digests) and (current in digests or not path.exists())
            if path.is_symlink() or marker.is_symlink() or (path.exists() or marker.exists()) and not intact:
                messages.append(f"Preserved user-owned or edited agent profile: {path}")
                continue
            enabled = config.workflow.enabled and (spec is None or bool(spec["model"]))
            if enabled and spec is not None:
                limitation = configuration_error(provider, spec) or native_limitation(provider, spec.get("speed", "inherit"))
                if limitation:
                    messages.append(f"{path.name}: {limitation}; native profile disabled")
                    enabled = False
            if not enabled:
                if intact:
                    path.unlink(missing_ok=True)
                    marker.unlink()
                continue
            content = content_for(provider, role, tier, spec, models)
            if not has_toml_spelling(content):
                # Any configured field can carry a lone surrogate, which
                # no UTF-8 write can encode: report the profile as
                # uninstalled instead of raising out of the write. Checking
                # the composed text keeps this from being a field list.
                messages.append(f"{path.name}: the profile would carry text no UTF-8 file can hold; "
                                "native profile not installed")
                continue
            directory.mkdir(parents=True, exist_ok=True)
            digest = hashlib.sha256(content.encode()).hexdigest()
            # Prepare ownership first: interruption at either later write
            # leaves both the old and the new complete file recognizable.
            prepared = [current, digest] if current and current != digest else [digest]
            atomic_write_text(marker, "\n".join(prepared) + "\n", 0o644)
            atomic_write_text(path, content, 0o644)
            atomic_write_text(marker, digest + "\n", 0o644)
    return messages
