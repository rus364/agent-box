"""Automatic forwarding of host MiniMax and Antigravity logins into every workspace box."""
import contextlib
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from agent_box import (
    agy, completion, launch_options, mcode, mcode_account, paths, runtime, workflow,
)
from agent_box.config import Config
from agent_box.errors import AgentBoxError
from agent_box.workspace import Workspace


def _agy_payload(access="tok-access-secret", refresh="tok-refresh-secret", email="user@example.invalid",
                 expiry="2026-12-26T12:00:00Z"):
    return json.dumps({
        "token": {
            "access_token": access,
            "refresh_token": refresh,
            "expiry": expiry,
            "token_type": "Bearer",
            "expires_in": 3600,
        },
        "auth_method": "google_oauth",
        "id_token_email": email,
    }).encode("utf-8")


class LoginForwardingTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(contextlib.ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.state = self.root / "state"
        self.private = self.root / "private"
        self.locks = self.root / "locks"
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        self.workspace = Workspace(self.cwd, self.cwd)
        self.config = Config()
        self.config.agents.host_env.enabled = False
        self.config.box.browser.enabled = False
        self.config.tracker.enabled = False
        self.config.workflow.enabled = False
        for target, attr, value in (
            (paths, "HOST_HOME", self.home),
            (paths, "MCODE_PROFILES_HOME", self.home),
            (paths, "CONTAINER_AGY_ROOT", self.home / ".gemini"),
            (paths, "HOST_PRIVATE_STATE_ROOT", self.private),
            (paths, "HOST_LOCK_ROOT", self.locks),
            (paths, "HOST_RUNTIME_DIR", self.root / "run"),
            (runtime, "HOST_HOME", self.home),
            (runtime, "STATE_ROOT", self.state),
            (runtime, "AGENTS_DIR", self.root / "agents"),
            (runtime, "AGENT_SKILLS_DIR", self.root / "agents/skills"),
            (runtime, "CLAUDE_HOME", self.home / ".claude"),
            (runtime, "CODEX_HOME", self.home / ".codex"),
            (runtime, "TRACKER_RUNTIME_DIR", self.root / "tracker"),
            (runtime, "POLICY_RUNTIME_DIR", self.root / "policy"),
            (runtime, "NOTIFY_CREDENTIALS", self.root / "notify.json"),
        ):
            stack.enter_context(mock.patch.object(target, attr, value))
        stack.enter_context(mock.patch.object(runtime, "inside_box", return_value=False))
        stack.enter_context(mock.patch.object(runtime, "load_config", return_value=self.config))
        stack.enter_context(mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace))
        stack.enter_context(mock.patch.object(runtime, "ensure_workspace_image", return_value="fixture:image"))
        stack.enter_context(mock.patch.object(runtime.host_podman, "require"))
        stack.enter_context(mock.patch.object(runtime, "ensure_refresh_token"))
        stack.enter_context(mock.patch.object(runtime, "prepare_repository_guidance"))
        stack.enter_context(mock.patch.object(runtime, "desktop_launch", return_value=None))
        stack.enter_context(mock.patch.object(runtime, "existing_workspace_spec", return_value=None))
        stack.enter_context(mock.patch.object(runtime.runtime_bundle, "prepare", return_value=runtime.PACKAGE_ROOT))
        stack.enter_context(mock.patch.dict(os.environ, {}, clear=True))
        self.real_launch = runtime.launch_in_workspace_container
        self.launch = stack.enter_context(mock.patch.object(runtime, "launch_in_workspace_container", return_value=3))

    def test_state_flags_removed_from_options_and_completions(self):
        """Removed opt-in flags must not appear in parsing or shell completions."""
        for flag in ("--mcode-state", "--agy-state"):
            self.assertNotIn(flag, launch_options.FLAGS)
            parsed, rest = launch_options.parse([flag, "shell"])
            self.assertEqual(parsed, launch_options.LaunchOptions())
            self.assertEqual(rest, [flag, "shell"])
        mode, items = completion.complete(["--"], {})
        self.assertEqual(mode, "words")
        flags = {word for word, _ in items}
        self.assertNotIn("--mcode-state", flags)
        self.assertNotIn("--agy-state", flags)

    def test_legacy_mcode_container_root_is_removed(self):
        """Every MiniMax profile lives at one host-derived path with no legacy root."""
        self.assertFalse(hasattr(paths, "CONTAINER_MCODE_ROOT"))
        self.assertFalse(hasattr(runtime, "CONTAINER_MCODE_ROOT"))
        self.assertFalse(hasattr(mcode, "CONTAINER_MCODE_ROOT"))
        self.assertIsNone(paths.mcode_profile_name(Path("/var/lib/agent-box/mcode/default")))

    def test_every_new_box_mounts_minimax_profiles_and_agy_state(self):
        """Any agent or shell box gets private MiniMax profiles with host auth/ and private agy state."""
        named = self.home / ".minimax-work"
        named.mkdir()
        (named / "config.yaml").write_text("defaultModel: fixture\n")
        runtime_state = runtime.workspace_runtime_state(self.workspace)
        mcode_root = runtime.mcode_state_root(self.state, runtime_state.root.name)
        agy_root = runtime.agy_state_root(self.state, runtime_state.root.name)
        default_home = paths.mcode_profile_home("default")
        work_home = paths.mcode_profile_home("work")

        for agent in ("claude", "codex", "shell", "mcode", "agy"):
            with self.subTest(agent=agent), self.assertRaises(SystemExit):
                runtime.runtime_main([agent], runtime.PACKAGE_ROOT, launch_options.LaunchOptions(tmux=False))
            spec = self.launch.call_args.args[0]
            self.assertEqual(spec.binds[paths.CONTAINER_AGY_ROOT], (agy_root, False))
            self.assertEqual(spec.binds[default_home], (mcode_root / "default", False))
            self.assertEqual(spec.binds[default_home / "auth"], (default_home / "auth", False))
            self.assertEqual(spec.binds[work_home], (mcode_root / "work", False))
            self.assertEqual(spec.binds[work_home / "auth"], (work_home / "auth", False))
            self.assertTrue(self.launch.call_args.kwargs["sync_logins"])
            self.assertNotIn("candidate_config", self.launch.call_args.kwargs)
            runtime.protect_mounts(spec.binds, notify_workspace_source=runtime_state.notify_events)

    def test_lifetime_preparation_creates_private_auth_and_follows_safe_symlinks(self):
        """Missing host auth/ dirs are created mode 0700; safe symlink targets bind, unsafe ones warn once."""
        runtime_state = runtime.workspace_runtime_state(self.workspace)
        mcode_root = runtime.mcode_state_root(self.state, runtime_state.root.name)
        with (mock.patch.object(runtime, "ensure_state_dirs"),
              mock.patch.object(runtime, "seed_git_config"),
              mock.patch.object(runtime, "seed_state_dir")):
            runtime.prepare_container_lifetime_state(self.config, runtime_state=runtime_state)
        default_home = paths.mcode_profile_home("default")
        default_auth = default_home / "auth"
        self.assertEqual(default_auth.stat().st_mode & 0o777, 0o700)
        self.assertEqual((mcode_root / "default" / "auth").stat().st_mode & 0o777, 0o700)

        # User-owned symlinked auth/ target outside the profile dir is resolved and bound.
        outside = self.root / "outside-auth"
        outside.mkdir(mode=0o700)
        default_auth.rmdir()
        default_auth.symlink_to(outside, target_is_directory=True)
        resolved = outside.resolve()
        self.assertEqual(mcode.auth_source("default"), resolved)
        spec = runtime.workspace_container_spec(self.workspace, [], runtime.PACKAGE_ROOT, self.config)
        self.assertEqual(spec.binds[default_auth], (resolved, False))
        runtime.protect_mounts(spec.binds, notify_workspace_source=runtime_state.notify_events)

        # Unsafe symlink targets are rejected with a reason and never bound.
        inside_profile = default_home / "v2"
        inside_profile.mkdir()
        regular_file = self.root / "auth-file"
        regular_file.write_text("not a dir")
        protected = self.private / "secret-auth"
        protected.mkdir(parents=True)
        cases = (
            (self.root / "missing-auth", "does not exist"),
            (regular_file, "not a directory"),
            (inside_profile, "overlaps the host MiniMax profile"),
            (protected, "overlaps private host state"),
        )
        for target, expected in cases:
            with self.subTest(target=target):
                default_auth.unlink()
                default_auth.symlink_to(target)
                source, reason = runtime._mcode_auth_source("default")
                self.assertIsNone(source)
                self.assertIn(expected, reason)
                spec = runtime.workspace_container_spec(self.workspace, [], runtime.PACKAGE_ROOT, self.config)
                self.assertNotIn(default_auth, spec.binds)

        # A symlinked profile directory gets the same checks for its own auth/.
        default_auth.unlink()
        default_home.rename(self.root / "real-profile")
        for target, expected in ((protected, "overlaps private host state"), (self.root / "real-profile", None)):
            with self.subTest(profile=target):
                default_home.unlink(missing_ok=True)
                default_home.symlink_to(target, target_is_directory=True)
                source, reason = runtime._mcode_auth_source("default")
                self.assertEqual(source, None if expected else target.resolve() / "auth")
                self.assertIn(expected or "None", str(reason))
        default_home.unlink()
        (self.root / "real-profile").rename(default_home)
        with mock.patch.object(mcode.os, "getuid", return_value=os.getuid() + 1):
            self.assertEqual(mcode.auth_source_status("default"),
                             (None, "profile directory is not owned by the current user"))
        default_auth.symlink_to(protected)

        # Wrong owner is rejected.
        default_auth.unlink()
        default_auth.symlink_to(outside, target_is_directory=True)
        fake_stat = os.stat_result((0o040700, 1, 1, 2, os.getuid() + 1, os.getgid(), 0, 0, 0, 0))
        with mock.patch.object(Path, "stat", return_value=fake_stat):
            source, reason = mcode.auth_source_status("default")
        self.assertIsNone(source)
        self.assertIn("not owned", reason)

        # Dangling host auth/ warns once at host launch and does not tell the user a relaunch fixes it.
        default_auth.unlink()
        default_auth.symlink_to(self.root / "dangling-auth")
        with mock.patch.object(runtime, "warn") as warn, self.assertRaises(SystemExit):
            runtime.runtime_main(["claude"], runtime.PACKAGE_ROOT, launch_options.LaunchOptions(tmux=False))
        warn.assert_called_once()
        self.assertIn(str(default_auth), warn.call_args.args[0])
        self.assertIn("does not exist", warn.call_args.args[0])

        running = replace(
            runtime.workspace_container_spec(self.workspace, [], runtime.PACKAGE_ROOT, self.config),
            admitted_id="box-dangling",
        )
        running.creation_config._box_policy = runtime.workspace_box_policy(running)
        self.assertNotIn(default_auth, running.binds)
        with (mock.patch.object(runtime, "existing_workspace_spec", return_value=running),
              mock.patch.object(runtime, "warn") as warn,
              self.assertRaises(SystemExit)):
            runtime.runtime_main(["claude"], runtime.PACKAGE_ROOT, launch_options.LaunchOptions(tmux=False))
        warn.assert_called_once()
        self.assertNotIn("relaunch", warn.call_args.args[0].lower())
        self.assertIn(str(default_auth), warn.call_args.args[0])

        # Inside a box with the profile dir mounted rw and auth/ omitted, error does not suggest relaunch.
        with tempfile.NamedTemporaryFile() as mountinfo:
            mountinfo.write(f"123 10 1:2 / {default_home} rw,relatime - ext4 /dev/example rw\n".encode())
            mountinfo.flush()
            message = mcode.profile_mount_error("default", Path(mountinfo.name))
        self.assertNotIn("relaunch", message.lower())
        self.assertIn("auth/", message)

        # Managed MiniMax launch preserves MissingProfiles message instead of substituting STATE_UNAVAILABLE.
        from agent_box import mcode_launch, provider_runner
        with (mock.patch.object(mcode_account, "configured_environment",
                                side_effect=mcode_account.MissingProfiles(message)),
              self.assertRaises(provider_runner.ProviderFailure) as failure):
            mcode_launch.builtin(
                self.root / "run", self.config, {}, "minimax/MiniMax-M4", [],
            )
        self.assertEqual(str(failure.exception), message)

    def test_new_box_prepares_and_mounts_uncreated_named_mcode_profile(self):
        """Launching mcode --profile NAME on a new box prepares it, and later launches without --profile match."""
        work_home = paths.mcode_profile_home("work")
        self.assertFalse(work_home.exists())
        runtime_state = runtime.workspace_runtime_state(self.workspace)
        mcode_root = runtime.mcode_state_root(self.state, runtime_state.root.name)

        with self.assertRaises(SystemExit):
            runtime.runtime_main(["mcode", "--profile", "work", "login"], runtime.PACKAGE_ROOT,
                                 launch_options.LaunchOptions(tmux=False))
        spec = self.launch.call_args.args[0]
        self.assertEqual(spec.binds[work_home], (mcode_root / "work", False))
        self.assertEqual(spec.binds[work_home / "auth"], (work_home / "auth", False))
        runtime.protect_mounts(spec.binds, notify_workspace_source=runtime_state.notify_events)

        with (mock.patch.object(runtime, "ensure_state_dirs"),
              mock.patch.object(runtime, "seed_git_config"),
              mock.patch.object(runtime, "seed_state_dir")):
            runtime.prepare_container_lifetime_state(spec.creation_config, runtime_state=runtime_state)
        self.assertEqual(work_home.stat().st_mode & 0o777, 0o700)
        self.assertEqual((work_home / "auth").stat().st_mode & 0o777, 0o700)
        self.assertEqual((mcode_root / "work").stat().st_mode & 0o777, 0o700)
        self.assertEqual((mcode_root / "work" / "auth").stat().st_mode & 0o777, 0o700)

        # Later join or relaunch without --profile sees the now-existing host profile and matches.
        later_spec = runtime.workspace_container_spec(
            self.workspace, [], runtime.PACKAGE_ROOT, self.config, image="fixture:image",
        )
        self.assertEqual(later_spec.base_config_hash, spec.base_config_hash)
        running = replace(spec, admitted_id="box-with-work")
        running.creation_config._box_policy = runtime.workspace_box_policy(running)
        with (mock.patch.object(runtime, "existing_workspace_spec", return_value=running),
              mock.patch.object(runtime, "warn") as warn,
              self.assertRaises(SystemExit)):
            runtime.runtime_main(["claude"], runtime.PACKAGE_ROOT, launch_options.LaunchOptions(tmux=False))
        warn.assert_not_called()

        # sync_region_preferences also accepts extra_profiles.
        host_prefs = paths.mcode_profile_home("extra") / "preferences"
        host_prefs.mkdir(parents=True)
        region_cn = json.dumps({"version": 1, "regions": {"prod": "cn"}}).encode()
        (host_prefs / "mcode-region.json").write_bytes(region_cn)
        sync_root = self.root / "sync-extra"
        mcode.sync_region_preferences(sync_root, extra_profiles=("extra",))
        self.assertEqual((sync_root / "extra" / "preferences" / "mcode-region.json").read_bytes(), region_cn)

    def test_minimax_credential_key_and_separate_lock_inodes(self):
        """Host-path mounting keeps credential keys equal while keeping workspace lock files distinct."""
        default_home = paths.mcode_profile_home("default")
        self.assertEqual(
            mcode_account.credential_key(default_home, "en"),
            mcode_account.credential_key(self.home / ".minimax", "en"),
        )
        mcode_root = runtime.mcode_state_root(self.state, runtime.workspace_identity(self.workspace))
        self.assertNotEqual(default_home / paths.MCODE_LOCK, mcode_root / "default" / paths.MCODE_LOCK)

    def test_minimax_region_sync_respects_box_local_choice(self):
        """Host region preferences sync when absent or stale, never over a box-local edit."""
        host_prefs = paths.mcode_profile_home("default") / "preferences"
        host_prefs.mkdir(parents=True)
        region_en = json.dumps({"version": 1, "regions": {"prod": "en"}}).encode()
        region_cn = json.dumps({"version": 1, "regions": {"prod": "cn"}}).encode()
        (host_prefs / "mcode-region.json").write_bytes(region_en)
        mcode_root = self.root / "mcode-root"
        dest = mcode_root / "default" / "preferences" / "mcode-region.json"

        mcode.sync_region_preferences(mcode_root)
        self.assertEqual(dest.read_bytes(), region_en)
        self.assertEqual(dest.stat().st_mode & 0o777, 0o600)

        (host_prefs / "mcode-region.json").write_bytes(region_cn)
        mcode.sync_region_preferences(mcode_root)
        self.assertEqual(dest.read_bytes(), region_cn)

        dest.write_bytes(region_en)
        (host_prefs / "mcode-region.json").write_bytes(region_cn)
        mcode.sync_region_preferences(mcode_root)
        self.assertEqual(dest.read_bytes(), region_en)

    def test_minimax_region_sync_refuses_symlinked_workspace_dirs(self):
        """Region sync never creates or updates through symlinked profile, preferences, or file entries."""
        host_prefs = paths.mcode_profile_home("default") / "preferences"
        host_prefs.mkdir(parents=True)
        region_en = json.dumps({"version": 1, "regions": {"prod": "en"}}).encode()
        region_cn = json.dumps({"version": 1, "regions": {"prod": "cn"}}).encode()
        (host_prefs / "mcode-region.json").write_bytes(region_cn)

        # Create path: preferences/ is a symlink to outside dir.
        outside = self.root / "outside-prefs"
        outside.mkdir()
        root_create = self.root / "mcode-sym-create"
        (root_create / "default").mkdir(parents=True)
        (root_create / "default" / "preferences").symlink_to(outside, target_is_directory=True)
        mcode.sync_region_preferences(root_create)
        self.assertEqual(list(outside.iterdir()), [])

        # Update path: preferences/ is a symlink to outside dir containing a matching old file + marker.
        old_digest = hashlib.sha256(region_en).hexdigest()
        (outside / "mcode-region.json").write_bytes(region_en)
        (outside / mcode.REGION_SYNC_MARKER).write_text(json.dumps({"sha256": old_digest}))
        mcode.sync_region_preferences(root_create)
        self.assertEqual((outside / "mcode-region.json").read_bytes(), region_en)

        # Profile directory itself is a symlink to outside dir.
        outside_profile = self.root / "outside-profile"
        outside_profile.mkdir()
        root_profile = self.root / "mcode-sym-profile"
        root_profile.mkdir()
        (root_profile / "default").symlink_to(outside_profile, target_is_directory=True)
        mcode.sync_region_preferences(root_profile)
        self.assertEqual(list(outside_profile.iterdir()), [])

        # Dangling or valid symlink at mcode-region.json is never followed or replaced.
        root_file = self.root / "mcode-sym-file"
        prefs_dir = root_file / "default" / "preferences"
        prefs_dir.mkdir(parents=True)
        target_file = self.root / "outside-region.json"
        target_file.write_bytes(region_en)
        (prefs_dir / "mcode-region.json").symlink_to(target_file)
        mcode.sync_region_preferences(root_file)
        self.assertTrue((prefs_dir / "mcode-region.json").is_symlink())
        self.assertEqual(target_file.read_bytes(), region_en)

    def test_mount_boundaries_validate_managed_minimax_profiles(self):
        """Only the matching private workspace profile path and expected writable host auth dir may bind."""
        workspace_id = runtime.workspace_identity(self.workspace)
        mcode_root = paths.mcode_state_root(self.state, workspace_id)
        target = paths.mcode_profile_home("default")
        other = self.root / "other-auth"
        other.mkdir()
        runtime.protect_mounts({target: (mcode_root / "default", False), target / "auth": (target / "auth", False)})
        with self.assertRaisesRegex(AgentBoxError, "MiniMax profile mount"):
            runtime.protect_mounts({target: (mcode_root, False)})
        with self.assertRaisesRegex(AgentBoxError, "MiniMax profile mount"):
            runtime.protect_mounts({target: (mcode_root / "default", True)})
        with self.assertRaisesRegex(AgentBoxError, "overlaps managed MiniMax profile"):
            runtime.protect_mounts({target: (mcode_root / "default", False), target / "v2": (target / "v2", False)})
        with self.assertRaisesRegex(AgentBoxError, "MiniMax auth mount"):
            runtime.protect_mounts({target: (mcode_root / "default", False), target / "auth": (target / "auth", True)})
        with self.assertRaisesRegex(AgentBoxError, "MiniMax auth mount"):
            runtime.protect_mounts({target: (mcode_root / "default", False), target / "auth": (other, False)})
        with self.assertRaisesRegex(AgentBoxError, "MiniMax auth mount"):
            runtime.protect_mounts({target: (mcode_root / "default", False), target / "auth": (None, False)})
        # Dangling host auth/ fails auth mount exemption.
        (target / "auth").parent.mkdir(parents=True, exist_ok=True)
        (target / "auth").symlink_to(self.root / "missing-auth")
        with self.assertRaisesRegex(AgentBoxError, "MiniMax auth mount"):
            runtime.protect_mounts({target: (mcode_root / "default", False), target / "auth": (other, False)})
        (target / "auth").unlink()

    def test_agy_keyring_checks_locked_before_secret_tool_and_never_prompts(self):
        """Locked items, missing busctl, or timeouts never invoke secret-tool or leak tokens."""
        env = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"}
        payload = _agy_payload()

        def fake_which(name):
            return f"/usr/bin/{name}"

        with mock.patch.object(agy.shutil, "which", side_effect=fake_which):
            locked_resp = subprocess.CompletedProcess([], 0, json.dumps({"type": "aoao", "data": [[], ["/item/1"]]}), b"")
            with mock.patch.object(agy.subprocess, "run", return_value=locked_resp) as run:
                self.assertEqual(agy.read_keyring_login(environ=env), (None, "locked"))
                self.assertEqual(run.call_count, 1)

            unlocked_resp = subprocess.CompletedProcess([], 0, json.dumps({"type": "aoao", "data": [["/item/1"], []]}), b"")
            secret_resp = subprocess.CompletedProcess([], 0, payload, b"")
            with mock.patch.object(agy.subprocess, "run", side_effect=[unlocked_resp, secret_resp]) as run:
                raw, status = agy.read_keyring_login(environ=env, timeout=2)
                self.assertEqual((raw, status), (payload, "ok"))
                self.assertLessEqual(run.call_args_list[0].kwargs["timeout"], 2)
                self.assertLessEqual(run.call_args_list[1].kwargs["timeout"], 2)

            with mock.patch.object(agy.subprocess, "run", side_effect=subprocess.TimeoutExpired("busctl", 2)):
                self.assertEqual(agy.read_keyring_login(environ=env, timeout=2), (None, "unavailable"))

        with mock.patch.object(agy.shutil, "which", side_effect=lambda name: None if name == "busctl" else "/usr/bin/secret-tool"):
            with mock.patch.object(agy.subprocess, "run") as run:
                self.assertEqual(agy.read_keyring_login(environ=env), (None, "unavailable"))
                run.assert_not_called()

    def test_agy_sync_respects_box_login_account_and_refresh_expiry(self):
        """Sync writes 0600 with hashed email only and preserves box-made, other-account, and newer tokens."""
        ws_agy = self.root / "ws-agy"
        dest = paths.agy_oauth_paths(ws_agy)[0]
        marker = dest.with_name(agy.LOGIN_SYNC_MARKER)
        host_token = paths.agy_oauth_paths(paths.CONTAINER_AGY_ROOT)[0]
        host_token.parent.mkdir(parents=True)

        first = _agy_payload(access="first-tok", email="alice@example.invalid", expiry="2026-12-26T10:00:00Z")
        host_token.write_bytes(first)
        self.assertEqual(agy.sync_host_login(ws_agy), "ok")
        self.assertEqual(dest.read_bytes(), first)
        self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
        marker_text = marker.read_text()
        self.assertNotIn("alice@example.invalid", marker_text)
        self.assertNotIn("first-tok", marker_text)
        self.assertEqual(json.loads(marker_text)["account"], hashlib.sha256(b"alice@example.invalid").hexdigest())

        # Untouched stale copy gets replaced by newer host token.
        stale_update = _agy_payload(access="second-tok", email="alice@example.invalid", expiry="2026-12-26T11:00:00Z")
        host_token.write_bytes(stale_update)
        self.assertEqual(agy.sync_host_login(ws_agy), "ok")
        self.assertEqual(dest.read_bytes(), stale_update)

        # Same account refreshed inside the box to a newer expiry is kept.
        box_newer = _agy_payload(access="box-newer", email="alice@example.invalid", expiry="2026-12-26T13:00:00Z")
        dest.write_bytes(box_newer)
        self.assertEqual(agy.sync_host_login(ws_agy), "ok")
        self.assertEqual(dest.read_bytes(), box_newer)

        # Same account refreshed on host past the box expiry replaces it.
        host_newest = _agy_payload(access="host-newest", email="alice@example.invalid", expiry="2026-12-26T15:00:00Z")
        host_token.write_bytes(host_newest)
        self.assertEqual(agy.sync_host_login(ws_agy), "ok")
        self.assertEqual(dest.read_bytes(), host_newest)

        # Different account chosen inside the box stays untouched.
        bob = _agy_payload(access="bob-tok", email="bob@example.invalid", expiry="2026-12-25T10:00:00Z")
        dest.write_bytes(bob)
        self.assertEqual(agy.sync_host_login(ws_agy), "ok")
        self.assertEqual(dest.read_bytes(), bob)

        # Switching the host account replaces the forwarded account even after a refresh in the box.
        dest.write_bytes(_agy_payload(access="box-late", email="alice@example.invalid", expiry="2026-12-26T20:00:00Z"))
        dave = _agy_payload(access="dave-tok", email="dave@example.invalid", expiry="2026-12-26T16:00:00Z")
        host_token.write_bytes(dave)
        self.assertEqual(agy.sync_host_login(ws_agy), "ok")
        self.assertEqual(dest.read_bytes(), dave)

        # Box-made login without a marker stays untouched even when host has a login.
        marker.unlink()
        box_only = _agy_payload(access="box-only", email="carol@example.invalid", expiry="2026-12-25T09:00:00Z")
        dest.write_bytes(box_only)
        self.assertEqual(agy.sync_host_login(ws_agy), "ok")
        self.assertEqual(dest.read_bytes(), box_only)

        # Missing/locked host keyring still returns ok when the box has a valid login.
        host_token.unlink()
        with mock.patch.object(agy, "read_keyring_login", return_value=(None, "locked")):
            self.assertEqual(agy.sync_host_login(ws_agy), "ok")

    def test_agy_sync_removes_untouched_copy_only_when_host_login_is_missing(self):
        """Host logout clears an unchanged synced copy, never a modified, box-only, or locked one."""
        ws_agy = self.root / "ws-agy-logout"
        dest = paths.agy_oauth_paths(ws_agy)[0]
        marker = dest.with_name(agy.LOGIN_SYNC_MARKER)
        host_token = paths.agy_oauth_paths(paths.CONTAINER_AGY_ROOT)[0]
        host_token.parent.mkdir(parents=True)
        payload = _agy_payload(access="synced", email="alice@example.invalid")
        host_token.write_bytes(payload)
        self.assertEqual(agy.sync_host_login(ws_agy), "ok")
        self.assertTrue(dest.exists())
        self.assertTrue(marker.exists())

        # Locked or unavailable host lookup never removes the synced copy.
        host_token.unlink()
        for status in ("locked", "unavailable"):
            with mock.patch.object(agy, "read_keyring_login", return_value=(None, status)):
                self.assertEqual(agy.sync_host_login(ws_agy), "ok")
                self.assertEqual(dest.read_bytes(), payload)
                self.assertTrue(marker.exists())

        # Corrupt host token file with empty keyring is unavailable, not missing.
        host_token.write_text("{not-json")
        with mock.patch.object(agy, "read_keyring_login", return_value=(None, "missing")):
            self.assertEqual(agy.sync_host_login(ws_agy), "ok")
            self.assertEqual(dest.read_bytes(), payload)
            self.assertTrue(marker.exists())

        # Clear logout removes both the untouched copy and its sync marker.
        host_token.unlink()
        with mock.patch.object(agy, "read_keyring_login", return_value=(None, "missing")):
            self.assertEqual(agy.sync_host_login(ws_agy), "missing")
            self.assertFalse(dest.exists())
            self.assertFalse(marker.exists())

        # Modified copy (e.g. CLI refresh) survives host logout.
        host_token.write_bytes(payload)
        self.assertEqual(agy.sync_host_login(ws_agy), "ok")
        edited = _agy_payload(access="refreshed-in-box", email="alice@example.invalid")
        dest.write_bytes(edited)
        host_token.unlink()
        with mock.patch.object(agy, "read_keyring_login", return_value=(None, "missing")):
            self.assertEqual(agy.sync_host_login(ws_agy), "ok")
            self.assertEqual(dest.read_bytes(), edited)

        # Box-only login without a marker survives host logout.
        marker.unlink()
        with mock.patch.object(agy, "read_keyring_login", return_value=(None, "missing")):
            self.assertEqual(agy.sync_host_login(ws_agy), "ok")
            self.assertEqual(dest.read_bytes(), edited)

    def test_keyring_lookup_runs_before_launch_locks(self):
        """A slow keyring must never hold admission or workspace transition locks."""
        events = []
        spec = runtime.workspace_container_spec(self.workspace, [], runtime.PACKAGE_ROOT, self.config)

        @contextlib.contextmanager
        def record(name):
            events.append(f"enter:{name}")
            try:
                yield
            finally:
                events.append(f"exit:{name}")

        def fake_read():
            events.append("read_host_login")
            return None, "missing"

        class StopAfterEnsure(Exception):
            pass

        with (mock.patch.object(runtime, "launch_in_workspace_container", self.real_launch),
              mock.patch.object(runtime.host_k3s, "admission_lock", side_effect=lambda: record("admission")),
              mock.patch.object(runtime, "workspace_transition_lock", side_effect=lambda _ws: record("transition")),
              mock.patch.object(runtime, "mount_admission_lock", side_effect=lambda: record("mount")),
              mock.patch.object(runtime, "ensure_workspace_container", side_effect=StopAfterEnsure),
              mock.patch.object(runtime.herdr, "check_recovery_admission"),
              mock.patch.object(runtime.host_k3s, "verify"),
              mock.patch.object(runtime, "confirm_k3s"),
              mock.patch.object(runtime.agy, "read_host_login", side_effect=fake_read)):
            with self.assertRaises(StopAfterEnsure):
                runtime.launch_in_workspace_container(spec, self.workspace, ["true"], sync_logins=True)
        self.assertLess(events.index("read_host_login"), events.index("enter:admission"))
        self.assertLess(events.index("read_host_login"), events.index("enter:transition"))

    def test_old_box_refuses_needed_agent_and_warns_others(self):
        """Old boxes refuse agy/mcode and emit one warning with stop/relaunch commands for other agents."""
        spec = runtime.workspace_container_spec(self.workspace, [], runtime.PACKAGE_ROOT, self.config)
        old_binds = {dst: src for dst, src in spec.binds.items() if dst != paths.CONTAINER_AGY_ROOT}
        old_box = replace(spec, binds=old_binds, admitted_id="old-box")
        old_box.creation_config._box_policy = runtime.workspace_box_policy(old_box)
        options = launch_options.LaunchOptions(workspace=str(self.workspace.host_root))
        stop_cmd = f"agent-box --workspace {self.workspace.host_root} stop"
        with mock.patch.object(runtime, "existing_workspace_spec", return_value=old_box):
            with mock.patch.object(runtime, "warn") as warn, self.assertRaises(SystemExit) as result:
                runtime.runtime_main(["claude"], runtime.PACKAGE_ROOT, options)
            self.assertEqual(result.exception.code, 3)
            warn.assert_called_once()
            self.assertIn(stop_cmd, warn.call_args.args[0])
            self.assertIn(f"agent-box --workspace {self.workspace.host_root} claude", warn.call_args.args[0])

            with self.assertRaises(AgentBoxError) as error:
                runtime.runtime_main(["agy", "login"], runtime.PACKAGE_ROOT, options)
            message = str(error.exception)
            self.assertIn(stop_cmd, message)
            self.assertIn(f"agent-box --workspace {self.workspace.host_root} agy", message)

    def test_late_named_minimax_profile_warns_only_when_requested(self):
        """A named profile added on the host after box creation never disturbs other agents."""
        created = runtime.workspace_container_spec(self.workspace, [], runtime.PACKAGE_ROOT, self.config)
        running = replace(created, admitted_id="box-id")
        running.creation_config._box_policy = runtime.workspace_box_policy(running)
        late = self.home / ".minimax-late"
        late.mkdir()
        (late / "config.yaml").write_text("defaultModel: fixture\n")
        with mock.patch.object(runtime, "existing_workspace_spec", return_value=running):
            with mock.patch.object(runtime, "warn") as warn, self.assertRaises(SystemExit):
                runtime.runtime_main(["claude"], runtime.PACKAGE_ROOT, launch_options.LaunchOptions(tmux=False))
            warn.assert_not_called()
            with self.assertRaisesRegex(AgentBoxError, "MiniMax profile 'late'.*agent-box stop.*agent-box mcode --profile late"):
                runtime.runtime_main(["mcode", "--profile", "late"], runtime.PACKAGE_ROOT,
                                     launch_options.LaunchOptions(tmux=False))

    def test_agy_preflight_reports_state_unavailable_without_mount(self):
        """Unmounted Antigravity state reports stop/relaunch inside a box and on old-box host launches."""
        config = Config.from_dict({
            "workflow": {
                "enabled": True,
                "worker": {"models": [{"provider": "agy", "model": "gemini-2.5-pro"}]},
            }
        })
        with (mock.patch.object(agy, "in_managed_workspace", return_value=True),
              mock.patch.object(agy, "state_mounted", return_value=False)):
            issues = workflow.candidate_preflight_issues(config, agy_state_root=self.root / "empty-agy")
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["reason"], agy.STATE_UNAVAILABLE)

        # Even with API-key billing configured, missing mount still reports STATE_UNAVAILABLE.
        keyed = self.root / "keyed-unmounted"
        settings = paths.agy_settings_path(keyed)
        settings.parent.mkdir(parents=True)
        settings.write_text('{"modelProvider": "gemini"}')
        with (mock.patch.object(agy, "in_managed_workspace", return_value=True),
              mock.patch.object(agy, "state_mounted", return_value=False)):
            issues = workflow.candidate_preflight_issues(config, agy_state_root=keyed)
        self.assertEqual(issues[0]["reason"], agy.STATE_UNAVAILABLE)

        # A key exported only on the host never reaches the box, so the launch must say so.
        with mock.patch.dict(os.environ, {agy.API_KEY_ENV: "synthetic"}):
            issue, = workflow.candidate_preflight_issues(config, agy_state_root=keyed)
            self.assertIn(agy.API_KEY_REQUIRED, issue["reason"])
            config._env_forward = (agy.API_KEY_ENV,)
            self.assertEqual(workflow.candidate_preflight_issues(config, agy_state_root=keyed), [])
            del config._env_forward

        # Host launch joining an old box (config._agy_state_mounted is False) gives the same reason.
        config._agy_state_mounted = False
        warnings = workflow.candidate_warnings(config, agy_login_status="locked", agy_state_root=self.root / "empty-agy")
        self.assertEqual(len(warnings), 1)
        self.assertIn(agy.STATE_UNAVAILABLE, warnings[0])

    def test_mcode_preflight_reads_workspace_region_and_does_not_duplicate_relaunch(self):
        """Host launch sees a box-made region preference and never repeats MiniMax's stop/relaunch text."""
        config = Config.from_dict({
            "workflow": {
                "enabled": True,
                "worker": {"models": [{"provider": "mcode", "model": "minimax/MiniMax-M4"}]},
            }
        })
        default_home = paths.mcode_profile_home("default")
        store = default_home / "auth" / "prod" / "en" / "mcode-public"
        store.mkdir(parents=True)
        key = mcode_account.credential_key(default_home, "en")
        expires = 4_000_000_000_000
        state_doc = {
            "schemaVersion": 2, "status": "authenticated", "storeKind": "file",
            "region": "en", "buildEnv": "prod", "clientId": "mcode-public",
            "audience": "agent-backend", "scopes": ["agent.default"],
            "generation": 1, "expiresAtMs": expires,
        }
        auth_doc = {
            "schemaVersion": 1,
            "records": {key: {
                "schemaVersion": 1, "tokenType": "Bearer", "accessToken": "synthetic-access",
                "refreshToken": "synthetic-refresh", "loginEpoch": "epoch-1",
                "clientId": "mcode-public", "audience": "agent-backend",
                "scopes": ["agent.default"], "generation": 1, "expiresAtMs": expires,
            }},
        }
        (store / "auth-state.json").write_text(json.dumps(state_doc))
        auth_file = store / "auth.json"
        auth_file.write_text(json.dumps(auth_doc))
        auth_file.chmod(0o600)

        mcode_root = self.root / "ws-mcode"
        prefs = mcode_root / "default" / "preferences"
        prefs.mkdir(parents=True)
        (prefs / "mcode-region.json").write_text(json.dumps({"version": 1, "regions": {"prod": "en"}}))

        self.assertEqual(workflow.candidate_preflight_issues(config, mcode_state_root=mcode_root), [])
        self.assertTrue(workflow.candidate_preflight_issues(config))

        # Only the box's own settings count: a host API key is not mounted, an unforwarded auth/ is unusable.
        workspace_config = mcode_root / "default" / "config.yaml"
        keyed = "minimaxModelSource: minimax_api_key\nminimax_api:\n  apiKey: synthetic\n"
        (store.parents[2]).rename(default_home / "saved-auth")
        (default_home / "config.yaml").write_text(keyed)
        self.assertEqual(workflow.candidate_preflight_issues(config), [])
        self.assertTrue(workflow.candidate_preflight_issues(config, mcode_state_root=mcode_root))
        workspace_config.write_text(keyed)
        self.assertEqual(workflow.candidate_preflight_issues(config, mcode_state_root=mcode_root), [])
        workspace_config.unlink()
        (default_home / "config.yaml").unlink()
        (default_home / "saved-auth").rename(store.parents[2])
        with mock.patch.object(runtime, "_mcode_auth_source", return_value=(None, "protected")):
            issue, = workflow.candidate_preflight_issues(config, mcode_state_root=mcode_root)
        self.assertEqual(issue["reason"], mcode.auth_unavailable_error("default"))

        # A directory exported on the host stays there; the box still uses its default profile.
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        with mock.patch.dict(os.environ, {"MINIMAX_DATA_DIR": str(elsewhere)}):
            self.assertEqual(workflow.candidate_preflight_issues(config, mcode_state_root=mcode_root), [])
            # A forwarded one is mounted at the same path and is judged by its own settings.
            config.box.env.forward = ["MINIMAX_DATA_DIR"]
            self.assertTrue(workflow.candidate_preflight_issues(config, mcode_state_root=mcode_root))
            (elsewhere / "config.yaml").write_text(keyed)
            self.assertEqual(workflow.candidate_preflight_issues(config, mcode_state_root=mcode_root), [])
            config.box.env.forward = []
        config.box.env.set = {"MINIMAX_DATA_DIR": str(elsewhere)}
        self.assertEqual(workflow.candidate_preflight_issues(config, mcode_state_root=mcode_root), [])
        config.box.env.set = {}

        # Symlinked workspace preferences/ must not be trusted.
        sym_root = self.root / "ws-mcode-sym"
        (sym_root / "default").mkdir(parents=True)
        (sym_root / "default" / "preferences").symlink_to(prefs, target_is_directory=True)
        self.assertTrue(workflow.candidate_preflight_issues(config, mcode_state_root=sym_root))

        # STATE_UNAVAILABLE already contains stop/relaunch; do not append it again.
        with mock.patch.object(mcode_account, "configured_environment",
                               side_effect=mcode_account.MissingProfiles(mcode.STATE_UNAVAILABLE)):
            issues = workflow.candidate_preflight_issues(config)
        self.assertEqual(issues[0]["reason"], mcode.STATE_UNAVAILABLE)
        self.assertEqual(issues[0]["reason"].count("agent-box stop"), 1)

    def test_workspace_claude_fast_warnings_follow_the_invocation_environment(self):
        """Startup and in-box inspection must agree even when the host uses another Claude transport."""
        self.config.workflow.enabled = True
        self.config.workflow.scout.models = [dict(provider="claude", model="opus", effort="high", speed="fast")]
        aws = "CLAUDE_CODE_USE_ANTHROPIC_AWS"
        foundry = "CLAUDE_CODE_USE_FOUNDRY"
        bedrock = "CLAUDE_CODE_USE_BEDROCK"
        disabled = "CLAUDE_CODE_DISABLE_FAST_MODE"
        for host, flags, expected in (
            ({aws: "1", foundry: "1", disabled: "1"}, [], None),
            ({aws: "1"}, [(aws, None)], "Claude Platform on AWS"),
            ({bedrock: "1"}, [], "Bedrock"),
            ({bedrock: "1"}, [(bedrock, "0")], None),
            ({"AGENT_BOX_ENV_" + foundry: "1"}, [], "Foundry"),
            ({"AGENT_BOX_ENV_" + foundry: "1"}, [(foundry, "0")], None),
            ({disabled: "1"}, [(disabled, None)], disabled),
        ):
            with self.subTest(host=host, flags=flags), mock.patch.dict(os.environ, host):
                with self.assertRaises(SystemExit):
                    runtime.runtime_main(["claude"], runtime.PACKAGE_ROOT,
                                         launch_options.LaunchOptions(tmux=False, env=flags))
                warnings = self.launch.call_args.kwargs["check_candidates"]("ok", self.root, self.root)
                invocation, env = self.launch.call_args.args[3:5]
                inside = {key: value if sep else env[key] for item in invocation
                          for key, sep, value in [item.partition("=")] if key.startswith("CLAUDE_CODE_")}
                with (mock.patch.dict(os.environ, inside, clear=True), mock.patch.object(runtime, "inside_box", return_value=True),
                      mock.patch.object(workflow.shutil, "which", return_value="/bin/claude")):
                    self.assertEqual(warnings, workflow.candidate_warnings(self.config))
                if expected:
                    warning, = warnings
                    self.assertIn(expected, warning)
                else:
                    self.assertEqual(warnings, [])

    def test_named_freehand_startup_matches_the_claude_environment_after_key_filtering(self):
        """The named Freehand process clears provider selectors before launching any roles."""
        from agent_box import external_launch
        from test_freehand import named_settings

        settings = named_settings()
        settings.box.env.set = {"CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CODE_DISABLE_FAST_MODE": "1"}
        _, launched = external_launch.prepare(
            ["freehand"], "team-a", "freehand", settings, self.root, settings.box.env.set,
        )
        expected = {k: v for k, v in launched.items() if k.startswith("CLAUDE_CODE_")}
        self.assertEqual(expected, {"CLAUDE_CODE_DISABLE_FAST_MODE": "1"})
        self.assertEqual(runtime._workspace_speed_environment(settings, "freehand", freehand_connection="team-a"),
                         expected)
        self.assertEqual(runtime._workspace_speed_environment(settings, "freehand"), settings.box.env.set)

    def test_locked_keyring_reported_once_with_agy_candidate(self):
        """A locked keyring warning is not emitted twice when an agy candidate already reports it."""
        spec = runtime.workspace_container_spec(self.workspace, [], runtime.PACKAGE_ROOT, self.config)
        wf_config = Config.from_dict({
            "workflow": {
                "enabled": True,
                "worker": {"models": [{"provider": "agy", "model": "gemini-2.5-pro"}]},
            }
        })

        class StopAfterWarnings(Exception):
            pass

        with (mock.patch.object(runtime, "launch_in_workspace_container", self.real_launch),
              mock.patch.object(runtime.host_k3s, "admission_lock", contextlib.nullcontext),
              mock.patch.object(runtime, "workspace_transition_lock", lambda _ws: contextlib.nullcontext()),
              mock.patch.object(runtime, "mount_admission_lock", contextlib.nullcontext),
              mock.patch.object(runtime, "ensure_workspace_container"),
              mock.patch.object(runtime.herdr, "check_recovery_admission"),
              mock.patch.object(runtime.host_k3s, "verify"),
              mock.patch.object(runtime, "confirm_k3s"),
              mock.patch.object(runtime.agy, "read_host_login", return_value=(None, "locked")),
              mock.patch.object(runtime, "warn") as warn,
              mock.patch.object(runtime, "prepare_agy_box_profile", side_effect=StopAfterWarnings)):
            with self.assertRaises(StopAfterWarnings):
                runtime.launch_in_workspace_container(
                    replace(spec, setup_agy=True), self.workspace, ["true"], sync_logins=True,
                    check_candidates=lambda status, agy_root, mcode_root: workflow.candidate_warnings(
                        wf_config, agy_login_status=status, agy_state_root=agy_root, mcode_state_root=mcode_root,
                    ),
                )
        locked_lines = [call.args[0] for call in warn.call_args_list if "keyring is locked" in call.args[0]]
        self.assertEqual(len(locked_lines), 1)
        self.assertIn("Workflow candidate", locked_lines[0])

        with (mock.patch.object(runtime, "launch_in_workspace_container", self.real_launch),
              mock.patch.object(runtime.host_k3s, "admission_lock", contextlib.nullcontext),
              mock.patch.object(runtime, "workspace_transition_lock", lambda _ws: contextlib.nullcontext()),
              mock.patch.object(runtime, "mount_admission_lock", contextlib.nullcontext),
              mock.patch.object(runtime, "ensure_workspace_container"),
              mock.patch.object(runtime.herdr, "check_recovery_admission"),
              mock.patch.object(runtime.host_k3s, "verify"),
              mock.patch.object(runtime, "confirm_k3s"),
              mock.patch.object(runtime.agy, "read_host_login", return_value=(None, "locked")),
              mock.patch.object(runtime, "warn") as warn,
              mock.patch.object(runtime, "prepare_agy_box_profile", side_effect=StopAfterWarnings)):
            with self.assertRaises(StopAfterWarnings):
                runtime.launch_in_workspace_container(
                    replace(spec, setup_agy=True), self.workspace, ["true"], sync_logins=True,
                )
        locked_lines = [call.args[0] for call in warn.call_args_list if "keyring is locked" in call.args[0]]
        self.assertEqual(len(locked_lines), 1)

    def test_candidate_warnings_report_missing_or_locked_logins(self):
        """Workflow launch warnings reuse preflight checks and name the reason and fix."""
        config = Config.from_dict({
            "workflow": {
                "enabled": True,
                "worker": {"models": [
                    {"provider": "agy", "model": "gemini-2.5-pro"},
                    {"provider": "mcode", "model": "minimax/MiniMax-M4"},
                ]},
            }
        })
        warnings = workflow.candidate_warnings(config, agy_login_status="locked", agy_state_root=self.root / "empty-agy")
        self.assertTrue(any("keyring is locked" in line and "Unlock" in line for line in warnings))
        self.assertTrue(any("No MiniMax login" in line and "mcode login" in line for line in warnings))

        # Key billing needs no login, so a missing one is not a problem.
        keyed = self.root / "keyed-agy"
        settings = paths.agy_settings_path(keyed)
        settings.parent.mkdir(parents=True)
        settings.write_text('{"modelProvider": "gemini"}')
        with mock.patch.object(agy, "native_api_key", return_value="synthetic"):
            warnings = workflow.candidate_warnings(config, agy_login_status="missing", agy_state_root=keyed)
        self.assertFalse(any("agy:" in line for line in warnings))

    def test_preflight_skips_keyring_without_agy_candidate_and_never_caches(self):
        """Preflight avoids keyring lookups when unused and queries once per call with multiple agy entries."""
        no_agy = Config.from_dict({
            "workflow": {
                "enabled": True,
                "worker": {"models": [{"provider": "codex", "model": "gpt-5"}]},
            }
        })
        with mock.patch.object(agy, "read_host_login", return_value=(None, "missing")) as lookup:
            workflow.candidate_preflight_issues(no_agy)
            lookup.assert_not_called()

        with_agy = Config.from_dict({
            "workflow": {
                "enabled": True,
                "worker": {"models": [
                    {"provider": "agy", "model": "gemini-2.5-pro", "effort": "low"},
                    {"provider": "agy", "model": "gemini-2.5-pro", "effort": "high"},
                ]},
            }
        })
        empty_agy = self.root / "empty-agy-preflight"
        with mock.patch.object(agy, "read_host_login", return_value=(None, "missing")) as lookup:
            workflow.candidate_preflight_issues(with_agy, agy_state_root=empty_agy)
            self.assertEqual(lookup.call_count, 1)
            workflow.candidate_preflight_issues(with_agy, agy_state_root=empty_agy)
            self.assertEqual(lookup.call_count, 2)
