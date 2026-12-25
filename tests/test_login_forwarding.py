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

    def test_lifetime_preparation_creates_private_auth_and_refuses_symlinks(self):
        """Missing host auth/ dirs are created mode 0700 and symlinked auth/ dirs are never bound."""
        runtime_state = runtime.workspace_runtime_state(self.workspace)
        mcode_root = runtime.mcode_state_root(self.state, runtime_state.root.name)
        with (mock.patch.object(runtime, "ensure_state_dirs"),
              mock.patch.object(runtime, "seed_git_config"),
              mock.patch.object(runtime, "seed_state_dir")):
            runtime.prepare_container_lifetime_state(self.config, runtime_state=runtime_state)
        default_auth = paths.mcode_profile_home("default") / "auth"
        self.assertEqual(default_auth.stat().st_mode & 0o777, 0o700)
        self.assertEqual((mcode_root / "default" / "auth").stat().st_mode & 0o777, 0o700)

        outside = self.root / "outside-auth"
        outside.mkdir()
        default_auth.rmdir()
        default_auth.symlink_to(outside, target_is_directory=True)
        self.assertIsNone(mcode.auth_source("default"))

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

    def test_mount_boundaries_validate_managed_minimax_profiles(self):
        """Only the matching private workspace profile path may bind over ~/.minimax."""
        workspace_id = runtime.workspace_identity(self.workspace)
        mcode_root = paths.mcode_state_root(self.state, workspace_id)
        target = paths.mcode_profile_home("default")
        runtime.protect_mounts({target: (mcode_root / "default", False), target / "auth": (target / "auth", False)})
        with self.assertRaisesRegex(AgentBoxError, "MiniMax profile mount"):
            runtime.protect_mounts({target: (mcode_root, False)})
        with self.assertRaisesRegex(AgentBoxError, "MiniMax profile mount"):
            runtime.protect_mounts({target: (mcode_root / "default", True)})
        with self.assertRaisesRegex(AgentBoxError, "overlaps managed MiniMax profile"):
            runtime.protect_mounts({target: (mcode_root / "default", False), target / "v2": (target / "v2", False)})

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
            with self.assertRaisesRegex(AgentBoxError, "MiniMax profile 'late'.*agent-box stop.*agent-box mcode"):
                runtime.runtime_main(["mcode", "--profile", "late"], runtime.PACKAGE_ROOT,
                                     launch_options.LaunchOptions(tmux=False))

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
