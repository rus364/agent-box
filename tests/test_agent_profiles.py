"""Native profile pins and local edits survive the apply/remove lifecycle."""
import contextlib
import fcntl
import hashlib
import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path
import tomllib
from agent_box.agent_profiles import body, sync
from agent_box import agent_profiles, atomicio
from agent_box.errors import ProfileRefreshError, SharedFileConflict
from agent_box.config import Config


def entry(provider, model, effort, **fields):
    return {"provider": provider, "model": model, "effort": effort, "speed": "inherit", "api_provider": "", **fields}


class AgentProfileTests(unittest.TestCase):
    def test_open_writer_keeps_the_inode_for_a_late_save_during_upgrade_or_removal(self):
        """A successful flush after cleanup must still be readable by name."""
        for content in ("replacement", None):
            for sidecar in (False, True):
                with self.subTest(content=content, sidecar=sidecar), tempfile.TemporaryDirectory() as directory:
                    profile = Path(directory) / "agent.md"
                    agent_profiles.reconcile_file(profile, "initial", [])
                    target = profile.with_name("agent.md.agent-box") if sidecar else profile
                    with target.open("r+b") as editor:
                        with contextlib.suppress(SharedFileConflict):
                            agent_profiles.reconcile_file(profile, content, [])
                        editor.write(b"late save")
                        editor.truncate()
                    self.assertEqual(target.read_bytes(), b"late save")

    def test_reader_does_not_prevent_owned_profile_replacement_or_retirement(self):
        """A provider may still be reading the previous profile during a normal update."""
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "agent.md"
            agent_profiles.reconcile_file(profile, "initial", [])
            with profile.open() as first:
                agent_profiles.reconcile_file(profile, "replacement", [])
                with profile.open() as second:
                    agent_profiles.reconcile_file(profile, None, [])
                    self.assertFalse(profile.exists())
                    self.assertEqual((first.read(), second.read()), ("initial", "replacement"))

    def test_unavailable_leases_keep_late_saves_outside_the_active_profile_names(self):
        """A lease-free mount needs usable roles and recoverable editor writes through removal."""
        control = fcntl.fcntl

        def unavailable(file, cmd, *args):
            if cmd == fcntl.F_SETLEASE:
                raise BlockingIOError("leases disabled")
            return control(file, cmd, *args)

        for name in ("ab-scout.toml", "ab-scout.md"):
            for content in ("replacement", None):
                with self.subTest(name=name, content=content), tempfile.TemporaryDirectory() as directory:
                    profile = Path(directory) / name
                    marker = profile.with_name(name + ".agent-box")
                    agent_profiles.reconcile_file(profile, "initial", [])
                    messages = []
                    with (profile.open("r+b") as editor, marker.open("r+b") as owner,
                          mock.patch.object(fcntl, "fcntl", unavailable)):
                        agent_profiles.reconcile_file(profile, content, messages)
                        for stream, value in ((editor, b"late profile"), (owner, b"late marker")):
                            stream.write(value)
                            stream.truncate()
                    self.assertEqual(profile.read_text() if profile.exists() else None, content)
                    self.assertEqual(marker.exists(), content is not None)
                    copies = {p.read_bytes(): p for p in profile.parent.glob("*/*") if p.is_file()}
                    for value in (b"late profile", b"late marker"):
                        self.assertIn(str(copies[value]), "\n".join(messages))
                        self.assertNotIn(copies[value].suffix, {".toml", ".md", ".agent-box"})
                    if content:
                        agent_profiles.reconcile_file(profile, None, [])
                        self.assertFalse(profile.exists())

    def test_first_install_and_unchanged_apply_do_not_require_leases(self):
        """An exclusive new name displaces no inode even when the host disables leases."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = Config()
            config.workflow.enabled = True
            config.workflow.scout.models = [entry(p, "model", "high") for p in ("codex", "claude")]
            with mock.patch.object(fcntl, "fcntl", side_effect=PermissionError("leases disabled")):
                for _ in range(2):
                    self.assertEqual(sync(config, root / "codex", root / "claude"), [])
                temporary = [entry("mcode", "minimax/MiniMax-M4", "low")]
                self.assertIn("open writers", " ".join(agent_profiles.sync_mcode(root, temporary)))
                self.assertFalse(list((root / "agents/ab-scout").iterdir()))
            self.assertTrue((root / "codex/agents/ab-scout.toml").is_file())
            self.assertTrue((root / "claude/agents/ab-scout.md").is_file())

    def test_exclusive_rename_after_link_refusal_preserves_a_new_editor_save(self):
        """Retrying publication on a different filesystem primitive cannot clobber a new name."""
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "agent.md"
            def denied(source, destination):
                if destination == profile:
                    profile.write_text("mine")
                raise PermissionError("links unavailable")
            with mock.patch.object(os, "link", denied), self.assertRaises(SharedFileConflict):
                agent_profiles.reconcile_file(profile, "ours", [])
            self.assertEqual(profile.read_text(), "mine")
            self.assertFalse(list(profile.parent.glob(".agent-box-edit-*")))

    def test_unsupported_exchange_updates_profiles_with_ordinary_rename_and_hard_links(self):
        """Updating must work on a mount without rename flags, including a late editor flush."""
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "agent.md"
            with mock.patch.object(atomicio, "_rename_shared_file", side_effect=PermissionError("flags denied")):
                agent_profiles.reconcile_file(profile, "original", [])
                with profile.open("r+b") as editor:
                    with self.assertRaises(SharedFileConflict):
                        agent_profiles.reconcile_file(profile, "deferred", [])
                    editor.write(b"original")
                self.assertEqual(profile.read_text(), "original")
                agent_profiles.reconcile_file(profile, "new", [])
                self.assertEqual(profile.read_text(), "new")
                agent_profiles.reconcile_file(profile, None, [])
                self.assertFalse(list(profile.parent.iterdir()))

    def test_no_exclusive_publication_keeps_the_existing_pair_at_their_live_names(self):
        """Ordinary rename alone cannot safely restore a claim if another process saves."""
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "agent.md"
            agent_profiles.reconcile_file(profile, "original", [])
            before = {p: p.read_bytes() for p in profile.parent.iterdir()}
            with (mock.patch.object(atomicio, "_rename_shared_file", side_effect=PermissionError("flags denied")),
                  mock.patch.object(os, "link", side_effect=PermissionError("links denied")),
                  self.assertRaises(SharedFileConflict)):
                agent_profiles.reconcile_file(profile, "new", [])
            self.assertEqual({p: p.read_bytes() if p.is_file() else None for p in profile.parent.iterdir()}, before)

    def test_retirement_without_safe_rollback_keeps_an_editors_live_name(self):
        """Even a failed uninstall must keep delayed edits reachable at their original paths."""
        for target_name in ("agent.md", "agent.md.agent-box"):
            with self.subTest(name=target_name), tempfile.TemporaryDirectory() as directory:
                profile = Path(directory) / "agent.md"
                agent_profiles.reconcile_file(profile, "original", [])
                target = profile.with_name(target_name)
                with (mock.patch.object(atomicio, "_rename_shared_file", side_effect=PermissionError("flags denied")),
                      mock.patch.object(os, "link", side_effect=PermissionError("links denied")),
                      target.open("r+b") as editor):
                    with self.assertRaises(SharedFileConflict):
                        agent_profiles.reconcile_file(profile, None, [])
                    editor.write(b"late edit")
                    editor.truncate()
                self.assertEqual(target.read_bytes(), b"late edit")
                self.assertFalse(list(profile.parent.glob(".agent-box-retire-*")))

    def test_profile_fallback_does_not_overwrite_a_save_in_the_claim_window(self):
        """The live name may be filled by an editor just before exclusive publication."""
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "agent.md"
            agent_profiles.reconcile_file(profile, "original", [])
            rename = os.rename
            def save(source, target):
                rename(source, target)
                if source == profile:
                    profile.write_text("mine")
            with (mock.patch.object(atomicio, "_exchange_files", side_effect=PermissionError("exchange denied")),
                  mock.patch.object(os, "rename", save)):
                with self.assertRaises(SharedFileConflict):
                    agent_profiles.reconcile_file(profile, "new", [])
                self.assertEqual(profile.read_text(), "mine")

    def test_editor_save_at_publication_or_retirement_keeps_the_users_file(self):
        """The editor does not participate in the account lock, even during automatic cleanup."""
        for action in ("create", "upgrade", "retire"):
            for sidecar in (False, True):
                with self.subTest(action=action, sidecar=sidecar), tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "agent.md"
                    target = path.with_name("agent.md.agent-box") if sidecar else path
                    if action != "create":
                        agent_profiles.reconcile_file(path, "original", [])
                    editor = path.with_name("editor")
                    editor.write_text("mine")
                    replace = os.replace

                    def race(operation, position):
                        def save(*args, **kwargs):
                            if args[position] == target and editor.exists():
                                replace(editor, target)
                            return operation(*args, **kwargs)
                        return save

                    with contextlib.ExitStack() as stack:
                        for module, name, index in ((os, "replace", 1), (os, "link", 1), (atomicio, "_exchange_files", 1),
                                                    (os, "rename", 0), (os, "unlink", 0)):
                            stack.enter_context(mock.patch.object(module, name, race(getattr(module, name), index)))
                        with contextlib.suppress(SharedFileConflict):
                            agent_profiles.reconcile_file(path, None if action == "retire" else "new", [])
                    self.assertFalse(editor.exists())
                    self.assertEqual(target.read_text(), "mine")

    def test_native_profile_verification_requires_owned_regular_files(self):
        """Even matching rendered bytes cannot establish ownership through a foreign file or symlink."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            codex = root / "codex"
            config = Config()
            config.workflow.enabled = True
            spec = entry("codex", "scout-model", "high")
            config.workflow.scout.models = [spec]
            sync(config, codex, root / "claude")
            profile = codex / "agents/ab-scout.toml"
            marker = profile.with_suffix(".toml.agent-box")
            self.assertTrue(agent_profiles.installed_profile_matches(codex, "codex", "scout", None, spec, [spec]))
            marker_contents = marker.read_bytes()
            marker.unlink()
            self.assertFalse(agent_profiles.installed_profile_matches(codex, "codex", "scout", None, spec, [spec]))
            marker.write_bytes(marker_contents)
            for path in (profile, marker, profile.parent, codex):
                with self.subTest(path=path):
                    target = path.rename(root / f"moved-{path.name}")
                    path.symlink_to(target)
                    self.assertFalse(agent_profiles.installed_profile_matches(codex, "codex", "scout", None, spec, [spec]))
                    path.unlink()
                    target.rename(path)

    def test_a_reordered_list_keeps_the_profile_of_the_same_model(self):
        """A running session keeps its starting list, so a later reorder must not take away its own subagent."""
        for provider, suffix in (("codex", ".toml"), ("claude", ".md")):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                home = Path(directory) / provider
                config = Config()
                config.workflow.enabled = True
                spec, other = entry(provider, "chosen", "high"), entry("agy", "gemini-helium", "high")
                config.workflow.review.models = [spec, other]
                sync(config, Path(directory) / "codex", Path(directory) / "claude")

                def matches(candidate, models):
                    return agent_profiles.installed_profile_matches(home, provider, "reviewer", None, candidate, models)

                self.assertTrue(matches(spec, [other, other, spec]))
                for changed in (dict(spec, model="replaced"), dict(spec, effort="low")):
                    self.assertFalse(matches(changed, [changed, other]))
                # An edit of the position alone is still an edit agent-box does not own.
                profile = home / f"agents/ab-reviewer{suffix}"
                profile.write_text(profile.read_text().replace("candidate 1 of 2", "candidate 2 of 2"))
                self.assertFalse(matches(spec, [spec, other]))

    def test_replaced_profile_directory_cannot_redirect_an_apply_away_from_its_lock(self):
        """A link installed after discovery must not receive a profile or ownership marker."""
        for provider in ("codex", "claude"):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                agents = root / provider / "agents"
                agents.mkdir(parents=True)
                other = root / "other"
                other.mkdir()
                config = Config()
                config.workflow.enabled = True
                config.workflow.scout.models = [entry(provider, "sample", "high")]
                reconcile = agent_profiles.reconcile_file

                def replace(path, *args, **kwargs):
                    if path.name == "ab-scout" + agent_profiles.PROFILE_SUFFIXES[provider] and not agents.is_symlink():
                        agents.rename(root / "moved")
                        agents.symlink_to(other)
                    return reconcile(path, *args, **kwargs)

                with mock.patch.object(agent_profiles, "reconcile_file", replace):
                    with self.assertRaises(ProfileRefreshError):
                        sync(config, root / "codex", root / "claude")
                self.assertFalse(list(other.iterdir()))
                agents.unlink()
                (root / "moved").rename(agents)
                self.assertEqual(sync(config, root / "codex", root / "claude"), [])

    def test_competing_applies_cannot_orphan_a_generated_profile_between_marker_writes(self):
        """Host and workspace applies share the profile directory but not the package lock."""
        for provider, suffix in (("codex", ".toml"), ("claude", ".md")):
            with self.subTest(provider=provider), tempfile.TemporaryDirectory() as directory:
                codex, claude = Path(directory) / "codex", Path(directory) / "claude"
                name = "ab-scout" + suffix

                def apply(model):
                    config = Config()
                    config.workflow.enabled = True
                    config.workflow.scout.models = [entry(provider, model, "high")]
                    return sync(config, codex, claude)

                apply("original")
                write = agent_profiles.write_shared_text
                attempts = []

                def compete(path, *args, **kwargs):
                    if path.name == name:
                        with mock.patch.object(agent_profiles, "write_shared_text", write):
                            with self.assertRaisesRegex(ProfileRefreshError, "busy"):
                                apply("second")
                            with self.assertRaisesRegex(ProfileRefreshError, "busy"):
                                sync(Config(), codex, claude)
                        attempts.append(name)
                    return write(path, *args, **kwargs)

                with mock.patch.object(agent_profiles, "write_shared_text", compete):
                    self.assertEqual(apply("first"), [])
                self.assertEqual(attempts, [name])
                profile = Path(directory) / provider / "agents" / name
                def matches(model):
                    spec = entry(provider, model, "high")
                    return agent_profiles.installed_profile_matches(
                        profile.parent.parent, provider, "scout", None, spec, [spec])

                self.assertTrue(matches("first"))
                self.assertEqual(apply("retry"), [])
                self.assertTrue(matches("retry"))
                self.assertEqual(sync(Config(), codex, claude), [])
                self.assertFalse(profile.exists())

    def test_interrupted_profile_creation_or_upgrade_retries_with_ownership_intact(self):
        """Every write boundary must preserve ownership through retry and later removal."""
        for existing in (False, True):
            for fail_at in (1, 2, 3):
                with self.subTest(existing=existing, fail_at=fail_at), tempfile.TemporaryDirectory() as directory:
                    codex, claude = Path(directory) / "codex", Path(directory) / "claude"
                    config = Config()
                    config.workflow.enabled = True
                    config.workflow.scout.models = [entry("codex", "old-model", "high")]
                    if existing:
                        sync(config, codex, claude)
                    config.workflow.scout.models = [entry("codex", "new-model", "high")]
                    write = agent_profiles.write_shared_text
                    calls = 0
                    def interrupted(*args, **kwargs):
                        nonlocal calls
                        calls += 1
                        if calls == fail_at:
                            raise OSError("interrupted profile publication")
                        return write(*args, **kwargs)
                    with mock.patch.object(agent_profiles, "write_shared_text", side_effect=interrupted):
                        with self.assertRaisesRegex(ProfileRefreshError, "interrupted profile publication"):
                            sync(config, codex, claude)
                    self.assertEqual(sync(config, codex, claude), [])
                    profile = codex / "agents/ab-scout.toml"
                    self.assertEqual(tomllib.loads(profile.read_text())["model"], "new-model")
                    config.workflow.enabled = False
                    sync(config, codex, claude)
                    self.assertFalse(profile.exists())
                    self.assertFalse(profile.with_suffix(".toml.agent-box").exists())

    def test_user_edit_during_interrupted_profile_upgrade_is_never_adopted(self):
        """Prepared ownership authorizes only exact old/new content, never a later edit."""
        with tempfile.TemporaryDirectory() as directory:
            codex, claude = Path(directory) / "codex", Path(directory) / "claude"
            config = Config()
            config.workflow.enabled = True
            config.workflow.scout.models = [entry("codex", "old-model", "high")]
            sync(config, codex, claude)
            config.workflow.scout.models = [entry("codex", "new-model", "high")]
            write = agent_profiles.write_shared_text
            def interrupted(path, *args, **kwargs):
                if path.suffix == ".toml":
                    raise OSError("interrupted")
                return write(path, *args, **kwargs)
            with mock.patch.object(agent_profiles, "write_shared_text", side_effect=interrupted):
                with self.assertRaisesRegex(ProfileRefreshError, "interrupted"):
                    sync(config, codex, claude)
            profile = codex / "agents/ab-scout.toml"
            profile.write_text("# user's replacement\n")
            self.assertTrue(sync(config, codex, claude))
            self.assertEqual(profile.read_text(), "# user's replacement\n")

    def test_native_profiles_bound_each_role_before_reading_the_assignment(self):
        """An incomplete handoff must not leave a native agent free to choose another role or act."""
        scopes = {"worker": "Change only assigned project files", "scout": "Read only",
                  "reviewer": "Read only", "sync": "Change only tracker descriptions and journal comments"}
        for provider in ("codex", "claude"):
            for role, scope in scopes.items():
                with self.subTest(provider=provider, role=role):
                    content = body(provider, role, 1, {"model": "chosen-model", "effort": "high"})
                    instructions = (tomllib.loads(content)["developer_instructions"]
                                    if provider == "codex" else content.split("---\n", 2)[2])
                    self.assertIn(scope, instructions)
                    self.assertIn("Do not delegate", instructions)
                    self.assertIn("Report in English", instructions)
                    self.assertIn("Stop and report missing or truncated delivery", instructions)
                    if role == "scout":
                        self.assertIn("workflow delegate", content)
                        self.assertNotIn("under native.", content)

    def test_empty_reviewer_models_never_install_worker_models_as_reviewers(self):
        with tempfile.TemporaryDirectory() as directory:
            codex, claude = Path(directory) / "codex", Path(directory) / "claude"
            config = Config()
            config.workflow.enabled = True
            config.workflow.worker.tiers["2"] = [entry(p, "worker-model", "medium") for p in ("codex", "claude")]
            config.workflow.review.tiers["2"] = [entry(p, "reviewer-model", "default") for p in ("codex", "claude")]
            sync(config, codex, claude)
            self.assertNotIn("model_reasoning_effort", tomllib.loads((codex / "agents/ab-reviewer-2.toml").read_text()))
            self.assertNotIn("effort:", (claude / "agents/ab-reviewer-2.md").read_text())
            config.workflow.review.tiers["2"] = []
            sync(config, codex, claude)
            for home, suffix in ((codex, "toml"), (claude, "md")):
                self.assertFalse((home / f"agents/ab-reviewer-2.{suffix}").exists())
                self.assertTrue((home / f"agents/ab-worker-2.{suffix}").exists())

    def test_profiles_exist_for_each_role_list_and_only_nonempty_tier_lists(self):
        """A tier with an empty list runs the role's own list, so its profile would only duplicate that one."""
        with tempfile.TemporaryDirectory() as directory:
            codex, claude = Path(directory) / "codex", Path(directory) / "claude"
            config = Config()
            config.workflow.enabled = True
            for role in ("scout", "worker", "reviewer"):
                config.workflow.role(role).models = [entry("codex", f"{role}-model", "high")]
            config.workflow.review.tiers["3"] = [entry("codex", "reviewer-tier3", "high")]
            sync(config, codex, claude)
            self.assertEqual(sorted(path.name for path in (codex / "agents").glob("*.toml")),
                             ["ab-reviewer-3.toml", "ab-reviewer-project.toml", "ab-reviewer.toml",
                              "ab-scout-unpinned.toml", "ab-scout.toml", "ab-worker-unpinned.toml", "ab-worker.toml"])
            self.assertEqual(tomllib.loads((codex / "agents/ab-reviewer-3.toml").read_text())["model"], "reviewer-tier3")
            project = tomllib.loads((codex / "agents/ab-reviewer-project.toml").read_text())
            shared = tomllib.loads((codex / "agents/ab-reviewer.toml").read_text())
            self.assertNotIn("model", project)
            self.assertNotIn("model_reasoning_effort", project)
            self.assertEqual(project["sandbox_mode"], "read-only")
            self.assertEqual(project["developer_instructions"], shared["developer_instructions"])
            self.assertTrue(tomllib.loads((codex / "agents/ab-scout.toml").read_text())["description"].startswith(
                "agent-box scout on codex scout-model, candidate 1 of 1."))

    def test_unpinned_codex_delegates_keep_role_permissions_and_respect_local_edits(self):
        """An explicit spawn needs both fields free even with empty lists, and cleanup may only retire owned files."""
        with tempfile.TemporaryDirectory() as directory:
            codex, claude = Path(directory) / "codex", Path(directory) / "claude"
            config = Config()
            config.workflow.enabled = True
            self.assertEqual(sync(config, codex, claude), [])
            for role, sandbox in (("worker", "workspace-write"), ("scout", "read-only")):
                name = f"ab-{role}-unpinned"
                profile = tomllib.loads((codex / f"agents/{name}.toml").read_text())
                self.assertEqual((profile["name"], profile["sandbox_mode"]), (name, sandbox))
                self.assertNotIn("model", profile)
                self.assertNotIn("model_reasoning_effort", profile)
                self.assertIn("workflow delegate", profile["description"])
                self.assertEqual(profile["developer_instructions"], agent_profiles.profile_instructions(role))
                self.assertFalse((claude / f"agents/{name}.md").exists())

            edited = codex / "agents/ab-scout-unpinned.toml"
            edited.write_text("# custom scout\n")
            config.workflow.enabled = False
            self.assertTrue(any(edited.name in message for message in sync(config, codex, claude)))
            self.assertEqual(edited.read_text(), "# custom scout\n")
            self.assertFalse((codex / "agents/ab-worker-unpinned.toml").exists())
            self.assertFalse((codex / "agents/ab-worker-unpinned.toml.agent-box").exists())

    def test_only_codex_reviewer_profiles_override_automatic_memory(self):
        """Every independent review starts without automatic memories; other roles inherit the choice."""
        spec = entry("codex", "agent-model", "high")
        for role in ("reviewer", "scout", "worker", "sync"):
            tiers = (None, "3", "project") if role == "reviewer" else (None,)
            for tier in tiers:
                with self.subTest(role=role, tier=tier):
                    profile = tomllib.loads(body("codex", role, tier, None if tier == "project" else spec))
                    self.assertIs(profile.get("features", {}).get("memories"), False if role == "reviewer" else None)

    def test_a_fallback_profile_names_its_candidate_and_when_it_may_be_spawned(self):
        """Each provider's profile shares one name, so the agent list must show which candidate it pins.

        A Claude session listed "Configured agent-box reviewer" pinned to a later
        fallback while its route was managed, and the name read as the route.
        """
        with tempfile.TemporaryDirectory() as directory:
            codex, claude = Path(directory) / "codex", Path(directory) / "claude"
            config = Config()
            config.workflow.enabled = True
            config.workflow.review.models = [entry("codex", "first", "high"), entry("codex", "second", "high"),
                                             entry("claude", "fallback", "high")]
            sync(config, codex, claude)
            frontmatter = (claude / "agents/ab-reviewer.md").read_text().split("---\n")[1]
            line = next(item for item in frontmatter.splitlines() if item.startswith("description: "))
            # Quoted, so the description's own colons and punctuation stay one YAML scalar.
            described = json.loads(line.removeprefix("description: "))
            self.assertIn("claude fallback, candidate 3 of 3", described)
            self.assertIn("under native.claude", described)
            self.assertIn("managed command", described)
            self.assertIn("codex first, candidate 1 of 3",
                          tomllib.loads((codex / "agents/ab-reviewer.toml").read_text())["description"])

    def test_a_profile_agent_box_no_longer_defines_is_removed_only_while_intact(self):
        """Removing a role list or tier list retires its owned profile; an edited one stays the user's."""
        with tempfile.TemporaryDirectory() as directory:
            codex, claude = Path(directory) / "codex", Path(directory) / "claude"
            config = Config()
            config.workflow.enabled = True
            config.workflow.worker.tiers["1"] = [entry("codex", "worker-tier1", "high")]
            config.workflow.worker.tiers["2"] = [entry("codex", "worker-tier2", "high")]
            sync(config, codex, claude)
            edited = codex / "agents/ab-worker-2.toml"
            edited.write_text(edited.read_text() + "# mine\n")
            config.workflow.worker.tiers["1"] = config.workflow.worker.tiers["2"] = []
            messages = sync(config, codex, claude)
            self.assertFalse((codex / "agents/ab-worker-1.toml").exists())
            self.assertFalse((codex / "agents/ab-worker-1.toml.agent-box").exists())
            self.assertTrue(edited.exists())
            self.assertIn(f"Preserved user-owned or edited agent profile: {edited}", messages)

    def test_managed_only_speed_and_effort_do_not_mask_native_fallback_profiles(self):
        """A managed opener can leave a later exact model as the only usable native pick."""
        with tempfile.TemporaryDirectory() as directory:
            codex, claude = Path(directory) / "codex", Path(directory) / "claude"
            config = Config()
            config.workflow.enabled = True
            for role in ("scout", "reviewer", "sync"):
                models = []
                for provider in ("codex", "claude"):
                    models.extend([entry(provider, "managed", "high", speed="standard") if role == "scout"
                                   else entry(provider, "managed", "default"), entry(provider, "native", "low")])
                config.workflow.role(role).models = models
                sync(config, codex, claude)
                self.assertEqual(tomllib.loads((codex / f"agents/ab-{role}.toml").read_text())["model"],
                                 "managed" if role == "scout" else "native")
                claude_profile = claude / f"agents/ab-{role}.md"
                if role == "sync":
                    self.assertFalse(claude_profile.exists())
                else:
                    self.assertIn('model: "native"', claude_profile.read_text())

    def test_apply_retires_only_intact_owned_claude_sync_profiles(self):
        """Managed Claude sync retires stale native profiles while preserving Codex and user files."""
        with tempfile.TemporaryDirectory() as directory:
            codex, claude = Path(directory) / "codex", Path(directory) / "claude"
            config = Config()
            config.workflow.enabled = True
            config.workflow.sync.models = [entry("codex", "gpt-sync", "high"), entry("claude", "haiku", "high")]
            config.workflow.sync.tiers = {"1": [entry("claude", "sonnet", "high")],
                                          "2": [entry("claude", "opus", "high")]}
            profiles = claude / "agents"
            profiles.mkdir(parents=True)
            former = b"Former agent-box sync profile\n"
            marker = hashlib.sha256(former).hexdigest()
            for name in ("ab-sync.md", "ab-sync-1.md", "ab-sync-3.md"):
                (profiles / name).write_bytes(former)
                (profiles / (name + ".agent-box")).write_text(marker + "\n")
            user = profiles / "ab-sync-2.md"
            user.write_text("User profile\n")

            messages = sync(config, codex, claude)

            self.assertEqual(set(profiles.iterdir()), {user})
            self.assertEqual(user.read_text(), "User profile\n")
            self.assertIn("ab-sync.md: Claude Plan sync requires managed execution; native profile disabled", messages)
            self.assertEqual(tomllib.loads((codex / "agents/ab-sync.toml").read_text())["model"], "gpt-sync")

    def test_each_provider_profile_takes_that_providers_first_native_candidate(self):
        """A mixed list installs a profile per CLI: the other CLI's and API candidates are not native to it."""
        with tempfile.TemporaryDirectory() as directory:
            codex, claude = Path(directory) / "codex", Path(directory) / "claude"
            config = Config()
            config.workflow.enabled = True
            config.workflow.scout.models = [entry("codex", "gpt-5.6-luna", "high"),
                                            entry("claude", "deepseek-v4-flash", "high", api_provider="deepseek"),
                                            entry("claude", "haiku", "low")]
            sync(config, codex, claude)
            self.assertEqual(tomllib.loads((codex / "agents/ab-scout.toml").read_text())["model"], "gpt-5.6-luna")
            self.assertIn('model: "haiku"', (claude / "agents/ab-scout.md").read_text())

    def test_apply_with_a_malformed_list_removes_profiles_instead_of_crashing(self):
        """config apply reports validation warnings and still syncs; a wrong container means no candidate."""
        with tempfile.TemporaryDirectory() as directory:
            codex, claude = Path(directory) / "codex", Path(directory) / "claude"
            config = Config.from_dict({"workflow": {"enabled": True, "scout": {"models": "luna"}, "worker": {"tiers": ["x"]}}})
            self.assertTrue(config.workflow.validate())
            self.assertEqual(sync(config, codex, claude), [])
            self.assertFalse((codex / "agents/ab-scout.toml").exists())

    def test_profile_toml_carries_what_toml_can_spell(self):
        """A profile is TOML Codex parses, so its fields need the TOML escaper.

        A tier model is not restricted to TOML's safe characters; json.dumps
        wrote a non-BMP one as a surrogate pair, which TOML rejects, and left
        DEL literal, which a basic string forbids.
        """
        spec = {"model": "🚀 del\x7fmodel", "effort": "low", "speed": "inherit"}
        self.assertEqual(tomllib.loads(body("codex", "worker", 1, spec))["model"],
                         "🚀 del\x7fmodel")

    def test_a_configured_field_toml_cannot_carry_leaves_the_profile_uninstalled(self):
        """A lone surrogate cannot reach a UTF-8 file, whichever field holds it.

        Tier models and efforts arrive from JSON without a charset check and the
        profile write is strict UTF-8: each has to be reported as uninstalled
        instead of raising out of `config apply`.
        """
        for held in ("model", "effort"):
            with self.subTest(held=held), tempfile.TemporaryDirectory() as directory:
                codex, claude = Path(directory) / "codex", Path(directory) / "claude"
                config = Config()
                config.workflow.enabled = True
                config.workflow.worker.tiers["1"] = [{**entry("codex", "pinned-model", "high"), held: "\ud83d"}]
                messages = sync(config, codex, claude)
                self.assertTrue(any("ab-worker-1.toml" in message and "UTF-8" in message
                                    for message in messages), messages)
                self.assertFalse((codex / "agents/ab-worker-1.toml").exists())

    def test_exact_models_are_installed_and_locally_edited_profiles_survive_disable(self):
        with tempfile.TemporaryDirectory() as directory:
            codex, claude = Path(directory) / "codex", Path(directory) / "claude"
            config = Config()
            config.workflow.enabled = True
            config.workflow.worker.tiers["1"] = [entry("codex", "pinned-model", "high"), entry("claude", "other-model", "medium")]
            config.workflow.review.tiers["1"] = [entry("codex", "review-model", "low"), entry("claude", "review-claude", "high")]
            self.assertEqual(sync(config, codex, claude), [])
            profile = codex / "agents/ab-reviewer-1.toml"
            data = tomllib.loads(profile.read_text())
            self.assertEqual((data["model"], data["model_reasoning_effort"], data["sandbox_mode"]), ("review-model", "low", "read-only"))
            worker = tomllib.loads((codex / "agents/ab-worker-1.toml").read_text())
            self.assertEqual(worker["model"], "pinned-model")
            self.assertIn('model: "review-claude"', (claude / "agents/ab-reviewer-1.md").read_text())
            self.assertTrue((claude / "agents/ab-worker-1.md").read_text().startswith("---\n"))
            profile.write_text(profile.read_text() + "# user customization\n")
            config.workflow.enabled = False
            self.assertTrue(sync(config, codex, claude))
            self.assertTrue(profile.read_text().endswith("# user customization\n"))
            self.assertFalse((claude / "agents/ab-worker-1.md").exists())

    def test_default_effort_is_omitted_from_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            codex, claude = Path(directory) / "codex", Path(directory) / "claude"
            config = Config()
            config.workflow.enabled = True
            config.workflow.worker.tiers["1"] = [entry("codex", "chosen-model", "default"),
                                                 entry("claude", "chosen-model", "default")]
            self.assertEqual(sync(config, codex, claude), [])
            codex_profile = codex / "agents/ab-worker-1.toml"
            claude_profile = claude / "agents/ab-worker-1.md"
            self.assertNotIn("model_reasoning_effort", tomllib.loads(codex_profile.read_text()))
            self.assertNotIn("effort:", claude_profile.read_text())
