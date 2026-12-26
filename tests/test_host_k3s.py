"""Native consumers must not lose a shared cluster through another session's exit."""
import copy
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest import mock

from agent_box import host_k3s, k3s, nested_podman, paths, personal_config, pidfd, runtime
from agent_box.config import Config
from agent_box.errors import AgentBoxError
from agent_box.launch_options import LaunchOptions
from test_k3s import FakePodman
from test_k3s_runtime import K3sRuntimeTest, k3s_config

# SharedPolicyTests replace box_policy; the running-box admission tests need the real one.
BOX_POLICY = host_k3s.box_policy


def setUpModule():
    """The fake Podman of these tests answers only the k3s module, while the host query is shared."""
    host = {"cgroupVersion": "v2", "cgroupControllers": ["cpuset", "cpu", "io", "memory", "pids"],
            "rootlessNetworkCmd": "pasta"}
    unittest.enterModuleContext(mock.patch.object(nested_podman, "host_info", return_value=host))


class RetainedVolumeTests(K3sRuntimeTest):
    def test_rejected_relaunch_keeps_an_uncollected_box_cluster_in_both_modes(self):
        """A vanished keeper must not let cleanup preempt the replacement checks."""
        state = runtime.workspace_runtime_state(self.workspace)
        podman = FakePodman()
        podman.owner = state.root.name
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/kubectl"),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw))):
            for keep in (False, True):
                previous = k3s_config(lifetime="box", persistent_data=keep)
                runtime.prepare_k3s(previous, self.workspace, state)
                self.record_box(previous)
                host_k3s.record_box(previous, state.root)
                admission = k3s.last_admission(podman.owner)
                podman.calls.clear()
                for host in (False, True):
                    for change in ({"traefik": True}, {"ready_timeout": 300}, {"persistent_data": False}):
                        replacement = k3s_config(**(previous.box.k3s.to_dict() | change))
                        refusal = "retained" if keep and "persistent_data" in change else "offline"
                        with (self.subTest(host=host, keep=keep, change=change),
                              mock.patch.object(k3s, "pull", side_effect=AgentBoxError("offline")),
                              self.assertRaisesRegex(AgentBoxError, refusal)):
                            if host:
                                host_k3s.reserve(replacement, LaunchOptions(), self.workspace)
                            else:
                                runtime.prepare_k3s(replacement, self.workspace, state)
                        self.assertFalse(podman.did("stop") or podman.did("rm") or podman.did("volume", "rm"))
                        self.assertEqual(k3s.last_admission(podman.owner), admission)
            with mock.patch.object(k3s, "pull", wraps=k3s.pull) as pull:
                runtime.prepare_k3s(k3s_config(traefik=True), self.workspace, state)
            pull.assert_called_once()

    def test_same_profile_disable_preserves_rollback_until_the_pending_launch_finishes(self):
        """Stopping a pending process does not turn its disposable data into retained data."""
        state = runtime.workspace_runtime_state(self.workspace)
        plan = k3s_config(lifetime="box", persistent_data=False)
        podman = FakePodman()
        podman.owner = state.root.name
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=None) as inspect,
              mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw))):
            for winner in ("box", "host"):
                with self.subTest(winner=winner):
                    start = runtime.prepare_k3s(plan, self.workspace, state)
                    if winner == "box":
                        host_k3s.record_box(Config(), state.root)
                        inspect.return_value = {"State": {"Status": "running"}, "Config": {"Labels": {
                            runtime.WORKSPACE_CONTAINER_LABEL: "true",
                            runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: podman.owner,
                            runtime.WORKSPACE_CONTAINER_SCHEMA_LABEL: runtime.WORKSPACE_CONTAINER_SCHEMA,
                            runtime.WORKSPACE_CONTAINER_K3S_LABEL: "false"}}}
                    else:
                        reservation = host_k3s.reserve(Config(), LaunchOptions(), self.workspace)
                    self.assertFalse(podman.container["running"])
                    runtime.release_k3s(self.workspace, plan, state, failed_start=start)
                    self.assertFalse(podman.volumes)
                    self.assertIsNone(podman.container)
                    inspect.return_value = None
                    if winner == "host":
                        host_k3s.release(*reservation)

    def test_pending_start_can_roll_back_when_another_profile_wins_without_k3s(self):
        """A running box without the API route cannot adopt a losing plan's cluster."""
        state = runtime.workspace_runtime_state(self.workspace)
        podman = FakePodman()
        podman.owner = state.root.name
        plan = k3s_config(lifetime="box", persistent_data=False)
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=None) as inspect,
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw))):
            start = runtime.prepare_k3s(plan, self.workspace, state)
            with mock.patch.object(runtime, "STATE_ROOT", self.workspace.host_root.parent / "other-state"):
                winner = runtime.workspace_container_spec(self.workspace, [], Path.cwd(), Config())
                host_k3s.record_box(winner.creation_config, winner.runtime_state.root)
            labels = dict(arg.removeprefix("--label=").split("=", 1) for arg in winner.create_argv
                          if arg.startswith("--label="))
            inspect.return_value = {"Id": "winner", "State": {"Status": "running"},
                                    "Config": {"Labels": labels, "CreateCommand": winner.create_argv}}
            with mock.patch.dict(labels, {runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: "different"}):
                runtime.release_k3s(self.workspace, plan, state, failed_start=start)
                self.assertTrue(podman.container["running"])
            with mock.patch.dict(labels):
                labels.pop(runtime.WORKSPACE_CONTAINER_K3S_LABEL)
                runtime.release_k3s(self.workspace, plan, state, failed_start=start)
                self.assertTrue(podman.container["running"])
            with mock.patch.dict(labels, {runtime.WORKSPACE_CONTAINER_K3S_LABEL: "true"}):
                runtime.release_k3s(self.workspace, plan, state, failed_start=start)
                self.assertTrue(podman.container["running"])
            runtime.release_k3s(self.workspace, plan, state, failed_start=start)
            self.assertIsNone(podman.container)
            self.assertFalse(podman.volumes)

    def test_disabling_an_adopted_cluster_cannot_revive_an_old_rollback(self):
        """Ending ownership must not let a delayed planner delete a volume another session used."""
        state = runtime.workspace_runtime_state(self.workspace)
        podman = FakePodman()
        podman.owner = state.root.name
        plan = k3s_config(lifetime="box", persistent_data=False)
        adopter = k3s_config(lifetime="persistent", persistent_data=False)
        with (mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/kubectl"),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw)),
              mock.patch.object(host_k3s.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ok", ""))):
            started = runtime.prepare_k3s(plan, self.workspace, state)
            host_k3s.release(*host_k3s.reserve(adopter, LaunchOptions(), self.workspace))
            self.assertEqual(k3s.running_instance(podman.owner), started.instance)
            disabled = LaunchOptions(overrides={"k3s": False})
            host_k3s.release(*host_k3s.reserve(Config(), disabled, self.workspace))
            self.assertFalse(podman.container["running"])
            self.assertIsNone(k3s.last_admission(podman.owner)[1])
            self.assertTrue(podman.volumes)
            runtime.release_k3s(self.workspace, plan, state, failed_start=started)
            self.assertTrue(podman.volumes)
            self.assertFalse(started.still_pending(podman.owner))
            # A later authorized disposable launch can still collect its volume.
            host_k3s.release(*host_k3s.reserve(plan, LaunchOptions(), self.workspace))
            self.assertFalse(podman.volumes)

    def test_rollback_collects_only_the_same_crashed_disposable_start(self):
        """An exit after readiness must not leak storage or authorize collecting a restart."""
        state = runtime.workspace_runtime_state(self.workspace)
        podman = FakePodman()
        podman.owner = state.root.name
        config = k3s_config(lifetime="box", persistent_data=False)
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw))):
            start = runtime.prepare_k3s(config, self.workspace, state)
            podman.container.update(running=False, started="later")
            runtime.release_k3s(self.workspace, config, state, failed_start=start)
            self.assertTrue(podman.volumes)
            podman.container["started"] = start.instance[1]
            runtime.release_k3s(self.workspace, config, state, failed_start=start)
            self.assertFalse(podman.volumes)
            self.assertIsNone(podman.container)

    def test_failed_restart_cannot_release_a_crashed_clusters_profile(self):
        """A retry owns its sidecar start, never the previous admission for that volume."""
        state = runtime.workspace_runtime_state(self.workspace)
        podman = FakePodman()
        podman.owner = state.root.name
        persistent = k3s_config(lifetime="persistent")
        retry = k3s_config(lifetime="box")
        other = self.workspace.host_root / "other" / state.root.name
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/kubectl"),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw)),
              mock.patch.object(host_k3s.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "offline"))):
            runtime.prepare_k3s(persistent, self.workspace, state)
            self.record_box(persistent)
            host_k3s.record_box(persistent, state.root)
            admission = k3s.last_admission(state.root.name)
            podman.container["running"] = False
            for failure in ("readiness", "host probe", "box creation"):
                with self.subTest(failure=failure):
                    if failure == "readiness":
                        with (mock.patch.object(k3s, "wait_ready", side_effect=AgentBoxError("not ready")),
                              self.assertRaisesRegex(AgentBoxError, "not ready")):
                            runtime.prepare_k3s(retry, self.workspace, state)
                    elif failure == "host probe":
                        with self.assertRaisesRegex(AgentBoxError, "host cannot reach"):
                            host_k3s.reserve(retry, LaunchOptions(), self.workspace)
                    else:
                        start = runtime.prepare_k3s(retry, self.workspace, state)
                        runtime.release_k3s(self.workspace, retry, state, failed_start=start)
                    self.assertFalse(podman.container["running"])
                    self.assertTrue(podman.volumes)
                    self.assertEqual(k3s.last_admission(state.root.name), admission)
                    with self.assertRaisesRegex(AgentBoxError, "another state profile"):
                        host_k3s.require_cluster_profile(other)
            k3s.stop(state.root.name, persistent.box.k3s, self.state)
            host_k3s.require_cluster_profile(other)

    def test_persistent_and_reused_preparations_check_the_instance_without_owning_rollback(self):
        """A restart can reuse both the sidecar recipe and port after readiness succeeds."""
        podman = FakePodman()
        state = runtime.workspace_runtime_state(self.workspace)
        podman.owner = state.root.name
        config = k3s_config(lifetime="persistent", persistent_data=False)
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw))):
            for network in ("host", "default"):
                config.box.network.mode = network
                for attempt in ("new", "reused"):
                    with self.subTest(network=network, attempt=attempt):
                        prepared = runtime.prepare_k3s(config, self.workspace, state)
                        spec = runtime.workspace_container_spec(self.workspace, [], Path.cwd(), config,
                                                                cluster_start=prepared)
                        runtime.confirm_k3s(spec)
                        podman.container["started"] = network + attempt
                        with self.assertRaises(runtime.LaunchRaced):
                            runtime.confirm_k3s(spec)
                        self.assertFalse(prepared.rollback)
                k3s.stop(podman.owner, config.box.k3s, self.state)

    def check_foreign_persistent_cluster(self, *, host):
        podman = FakePodman()
        state = runtime.workspace_runtime_state(self.workspace)
        podman.owner = state.root.name
        config = k3s_config(lifetime="box", persistent_data=False)
        persistent = k3s_config(lifetime="persistent", persistent_data=False)
        with (mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/kubectl"),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw)),
              mock.patch.object(host_k3s.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ok", ""))):
            # A former box's policy survives stop. The second profile can
            # acquire the cluster only once that ownership has been released.
            self.record_box(config)
            self.state.mkdir(parents=True, exist_ok=True)
            with mock.patch.object(runtime, "STATE_ROOT", self.workspace.host_root.parent / "other-state"):
                other = runtime.workspace_runtime_state(self.workspace)
                if host:
                    owner = host_k3s.reserve(persistent, LaunchOptions(), self.workspace)
                    host_k3s.release(*owner)
                else:
                    runtime.prepare_k3s(persistent, self.workspace, other)
                    self.record_box(persistent)
                    host_k3s.record_box(persistent, other.root)
                    runtime.release_k3s(self.workspace, persistent, other)
                self.assertFalse(k3s.foreign_cluster_in_use(other.root))
            with runtime.workspace_transition_lock(self.workspace):
                runtime.release_k3s(self.workspace, config, state)
            self.assertFalse(podman.did("stop") or podman.did("volume", "rm"))
            with self.assertRaisesRegex(AgentBoxError, "another state profile"):
                runtime.prepare_k3s(config, self.workspace, state)
            with self.assertRaisesRegex(AgentBoxError, "another state profile"):
                host_k3s.uninstall_admissions()
            self.assertTrue(podman.container["running"])
            self.assertTrue(podman.volumes)
            podman.container["running"] = False
            self.enterContext(mock.patch.object(paths, "HOST_LOCK_ROOT", self.workspace.host_root.parent / "reboot"))
            with runtime.workspace_transition_lock(self.workspace):
                runtime.release_k3s(self.workspace, config, state)
            with self.assertRaisesRegex(AgentBoxError, "another state profile"):
                runtime.prepare_k3s(config, self.workspace, state)
            self.assertTrue(podman.volumes)
            if host:
                host_k3s.stop(owner[0])
            else:
                k3s.stop(other.root.name, persistent.box.k3s, runtime.k3s_state_dir(other))
            self.assertFalse(podman.volumes)
            self.assertTrue(runtime.prepare_k3s(config, self.workspace, state).rollback)

    def test_exited_host_blocks_stale_disposal_until_its_persistent_cluster_stops(self):
        """A detached box can leave a stale disposal policy behind when a host adopts its cluster."""
        self.check_foreign_persistent_cluster(host=True)

    def test_exited_box_blocks_stale_disposal_until_its_persistent_cluster_stops(self):
        """An adopter in another workspace profile needs the same protection without a host session."""
        self.check_foreign_persistent_cluster(host=False)

    def test_new_host_profile_cannot_bypass_live_box_k3s_by_defaulting_to_disabled(self):
        """A fresh profile lacks local box policy but shares the same Podman engine."""
        state = runtime.workspace_runtime_state(self.workspace)
        with runtime.workspace_transition_lock(self.workspace):
            host_k3s.record_box(k3s_config(lifetime="box"), state.root)
        with (mock.patch.object(runtime, "STATE_ROOT", self.workspace.host_root.parent / "other-state"),
              mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value={"State": {"Status": "running"}})):
            for overrides in ({}, {"k3s": False}, {"k3s": True}):
                with self.subTest(overrides=overrides), self.assertRaisesRegex(AgentBoxError, "state profile"):
                    host_k3s.reserve(Config(), LaunchOptions(overrides=overrides), self.workspace)

    def test_foreign_stop_cannot_remove_a_box_and_leave_its_cluster_running(self):
        """The second profile has no local sidecar directory and cannot clean up the first one's box."""
        state = runtime.workspace_runtime_state(self.workspace)
        with runtime.workspace_transition_lock(self.workspace):
            host_k3s.record_box(k3s_config(lifetime="box"), state.root)
        with (mock.patch.object(runtime, "STATE_ROOT", self.workspace.host_root.parent / "other-state"),
              mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "effective_config", return_value=Config()),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value={"State": {"Status": "running"}}),
              mock.patch.object(runtime, "tmux_sessions", return_value=[]),
              mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent") as remove,
              mock.patch.object(runtime, "_nested_podman_volume_owner", return_value=None),
              mock.patch.object(k3s, "remove") as purge):
            for flags in ([], ["--cluster-data"]):
                with self.subTest(flags=flags), self.assertRaisesRegex(AgentBoxError, "another state profile"):
                    runtime.stop_main(flags)
            remove.assert_not_called()
            purge.assert_not_called()

    def check_adoption_before_rollback(self, *, other_profile=False, failure=None, box=False, keep=False):
        state = runtime.workspace_runtime_state(self.workspace)
        config = k3s_config(lifetime="box", persistent_data=False)
        persistent = k3s_config(lifetime="persistent", persistent_data=keep)
        podman = FakePodman()
        podman.owner = state.root.name
        profile = self.workspace.host_root.parent / "other-state" if other_profile else runtime.STATE_ROOT
        probe = subprocess.CompletedProcess([], int(failure == "probe"), "ok", "")
        with (mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/kubectl"),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw)),
              mock.patch.object(host_k3s.subprocess, "run", return_value=probe)):
            started = runtime.prepare_k3s(config, self.workspace, state)
            self.assertTrue(started.created_disposable)
            spec = runtime.workspace_container_spec(self.workspace, [], Path.cwd(), config, cluster_start=started)
            runtime.confirm_k3s(spec)
            with mock.patch.object(runtime, "STATE_ROOT", profile):
                if failure == "box-admission":
                    attempted = k3s_config(lifetime="box", persistent_data=False)
                    target = runtime.workspace_runtime_state(self.workspace)
                    prepared = runtime.prepare_k3s(attempted, self.workspace, target)
                    spec2 = runtime.workspace_container_spec(self.workspace, [], Path.cwd(), attempted,
                                                            cluster_start=prepared)
                    with (mock.patch.object(runtime, "ensure_workspace_container",
                                            side_effect=lambda spec: self.record_box(attempted)),
                          mock.patch.object(runtime, "stop_workspace_browser"),
                          mock.patch.object(runtime, "release_nested_podman"),
                          mock.patch.object(k3s, "atomic_write_json", side_effect=OSError("disk full")),
                          self.assertRaisesRegex(OSError, "disk full")):
                        runtime.launch_in_workspace_container(spec2, self.workspace)
                    runtime.release_k3s(self.workspace, runtime_state=target)
                elif failure == "create":
                    prepared = runtime.prepare_k3s(persistent, self.workspace, state)
                    self.assertFalse(prepared.rollback)
                    other = runtime.workspace_container_spec(self.workspace, [], Path.cwd(), persistent,
                                                             cluster_start=prepared)
                    with (mock.patch.object(runtime, "ensure_workspace_container", side_effect=AgentBoxError("refused")),
                          self.assertRaisesRegex(AgentBoxError, "refused")):
                        runtime.launch_in_workspace_container(other, self.workspace)
                elif box:
                    self.assertFalse(runtime.prepare_k3s(persistent, self.workspace, state).rollback)
                    with runtime.workspace_transition_lock(self.workspace):
                        self.record_box(persistent)
                        host_k3s.record_box(persistent, state.root)
                        runtime.release_k3s(self.workspace, persistent, state)
                elif failure == "promotion":
                    with (mock.patch.object(k3s, "atomic_write_json", side_effect=OSError("promotion failed")),
                          self.assertRaisesRegex(OSError, "promotion failed")):
                        host_k3s.reserve(persistent, LaunchOptions(), self.workspace)
                elif failure == "write":
                    save = host_k3s.save

                    def fail_owner(root, data):
                        if data["owners"]:
                            raise OSError("no space")
                        save(root, data)

                    with (mock.patch.object(host_k3s, "save", side_effect=fail_owner),
                          self.assertRaisesRegex(OSError, "no space")):
                        host_k3s.reserve(persistent, LaunchOptions(), self.workspace)
                elif not failure:
                    owner = host_k3s.reserve(persistent, LaunchOptions(), self.workspace)
                    self.assertEqual(owner[0] != state.root, other_profile)
                    host_k3s.release(*owner)
                else:
                    with self.assertRaisesRegex(AgentBoxError, "host cannot reach"):
                        host_k3s.reserve(persistent, LaunchOptions(), self.workspace)
            with runtime.workspace_transition_lock(self.workspace):
                self.assertEqual(k3s.running_instance(podman.owner), started.instance)
                if not failure:
                    with self.assertRaisesRegex(AgentBoxError, "another launch"):
                        runtime.confirm_k3s(spec)
                else:
                    runtime.confirm_k3s(spec)
                runtime.release_k3s(self.workspace, config, state, failed_start=started)
            if not failure:
                self.assertFalse(podman.did("stop") or podman.did("volume", "rm"))
                self.assertTrue(podman.container["running"])
                self.assertTrue(podman.volumes)
                if box:
                    return
                host_k3s.stop(owner[0])
            self.assertEqual(bool(podman.volumes), keep and not failure)

    def test_unadmitted_box_cannot_collect_another_pending_start(self):
        """The other profile's volume has a disposal token but no admitted cleanup policy yet."""
        self.check_adoption_before_rollback(failure="box-admission", other_profile=True)

    def test_failed_foreign_promotion_leaves_the_original_planner_in_control(self):
        """A failed retention commit must allow the first profile to reclaim its start and data."""
        self.check_adoption_before_rollback(failure="promotion", keep=True, other_profile=True)

    def test_exited_host_keeps_its_persistent_cluster_after_box_rollback(self):
        """No live owners remain to witness the transfer of the very same sidecar."""
        self.check_adoption_before_rollback()

    def test_exited_foreign_host_keeps_its_persistent_cluster_after_box_rollback(self):
        """Retiring a foreign profile pointer cannot restore the original launch's authority."""
        self.check_adoption_before_rollback(other_profile=True)

    def test_exited_box_keeps_its_persistent_cluster_after_earlier_box_rollback(self):
        """A later workspace can also adopt the cluster while the first launch is planning."""
        self.check_adoption_before_rollback(box=True)

    def test_failed_host_probe_does_not_adopt_the_prepared_cluster(self):
        """Probing readiness alone must not strand a disposable sidecar on cancellation."""
        self.check_adoption_before_rollback(failure="probe")

    def test_failed_retaining_probe_does_not_promote_temporary_storage(self):
        """The first planner must still be able to use and roll back its disposable volume."""
        self.check_adoption_before_rollback(failure="probe", keep=True)

    def test_failed_workspace_creation_does_not_promote_temporary_storage(self):
        """The box must be created before it can adopt another planner's disposable data."""
        self.check_adoption_before_rollback(failure="create", keep=True)

    def test_failed_owner_write_cannot_retire_a_pending_start(self):
        """A successful probe without a published owner cannot transfer cleanup authority."""
        self.check_adoption_before_rollback(failure="write")

    def test_failed_retaining_owner_write_cannot_promote_the_volume(self):
        """A request for retention alone does not constitute adoption."""
        self.check_adoption_before_rollback(failure="write", keep=True)

    def test_successful_host_adoption_keeps_promoted_storage_on_stop(self):
        """Once admission succeeds even stale disposable policies must spare this volume."""
        self.check_adoption_before_rollback(keep=True)

    def test_concurrent_host_in_another_profile_protects_prepared_box_cluster(self):
        """The other profile can join between the two holds of the box admission lock."""
        state = runtime.workspace_runtime_state(self.workspace)
        config = k3s_config(lifetime="box", persistent_data=False)
        podman = FakePodman()
        podman.owner = state.root.name
        with (mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/kubectl"),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw)),
              mock.patch.object(host_k3s.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ok", ""))):
            started = runtime.prepare_k3s(config, self.workspace, state)
            self.assertTrue(started.created_disposable)
            with mock.patch.object(runtime, "STATE_ROOT", self.workspace.host_root.parent / "other-state"):
                owner = host_k3s.reserve(copy.deepcopy(config), LaunchOptions(), self.workspace)
                self.assertNotEqual(owner[0], state.root)
            with runtime.workspace_transition_lock(self.workspace):
                runtime.release_k3s(self.workspace, config, state, failed_start=started)
                runtime.release_k3s(self.workspace, config, state)
                host_k3s.cleanup(state.root, {"box": {"k3s": config.box.k3s.to_dict()},
                                              "project": str(self.workspace.host_root)}, explicit=True)
                for operation in (lambda: host_k3s.verify(config, state.root),
                                  lambda: host_k3s.refuse_owners(state.root),
                                  host_k3s.uninstall_admissions):
                    with self.assertRaisesRegex(AgentBoxError, "another state profile"):
                        operation()
            with self.assertRaisesRegex(AgentBoxError, "another state profile"):
                host_k3s.reserve(copy.deepcopy(config), LaunchOptions(), self.workspace)
            self.assertTrue(podman.container["running"])
            self.assertEqual(podman.volumes, {k3s.name(podman.owner)})
            self.assertFalse(podman.did("stop") or podman.did("volume", "rm"))
            host_k3s.release(*owner)
            self.assertFalse(k3s.foreign_cluster_in_use(state.root))
            self.assertIsNone(k3s.last_admission(state.root.name)[1])
            self.assertEqual(len(podman.did("volume", "rm")), 1)
            self.assertFalse(podman.volumes)

    def test_interrupted_disable_keeps_the_owner_until_stop_is_confirmed(self):
        """A killed launcher cannot run exception handlers to reclaim a still-running sidecar."""
        state = runtime.workspace_runtime_state(self.workspace)
        other = state.root.parent / "other" / state.root.name
        for keep, after in ((False, False), (False, True), (True, False), (True, True)):
            podman = FakePodman()
            podman.owner = state.root.name
            config = k3s_config(lifetime="persistent", persistent_data=keep)
            with (self.subTest(keep=keep, after=after),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
                  mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw))):
                runtime.prepare_k3s(config, self.workspace, state)
                host_k3s.record_box(config, state.root)
                original = k3s.last_admission(podman.owner)
                checked = k3s._checked

                def interrupted(*args, **kwargs):
                    if args[0] == "stop":
                        if after:
                            checked(*args, **kwargs)
                        os._exit(42)
                    return checked(*args, **kwargs)

                pid = os.fork()
                if pid == 0:
                    try:
                        with runtime.workspace_transition_lock(self.workspace), mock.patch.object(k3s, "_checked", interrupted):
                            host_k3s.record_box(Config(), state.root)
                    finally:
                        os._exit(1)
                self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 42)
                # The child shares on-disk admission state, but not FakePodman's memory.
                podman.container["running"] = not after
                with runtime.workspace_transition_lock(self.workspace):
                    self.assertEqual(k3s.last_admission(podman.owner), original)
                    with self.assertRaisesRegex(AgentBoxError, "another state profile"):
                        host_k3s.require_cluster_profile(other)
                    host_k3s.record_box(Config(), state.root)
                    self.assertFalse(podman.container["running"])
                    self.assertTrue(podman.volumes)
                    host_k3s.require_cluster_profile(other)

    def test_disabled_launch_cannot_withdraw_access_before_admission(self):
        """A failed --no-k3s must not interrupt the original persistent cluster or free its profile."""
        state = runtime.workspace_runtime_state(self.workspace)
        podman = FakePodman()
        podman.owner = state.root.name
        original = k3s_config(lifetime="persistent", persistent_data=False)
        with (mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw))):
            runtime.prepare_k3s(original, self.workspace, state)
            self.record_box(original)
            host_k3s.record_box(original, state.root)
            admission = k3s.last_admission(podman.owner)
            with (mock.patch.object(host_k3s, "save", side_effect=OSError("no space")),
                  self.assertRaisesRegex(OSError, "no space")):
                host_k3s.reserve(Config(), LaunchOptions(), self.workspace)
            self.assertTrue(podman.container["running"])
            self.assertEqual(k3s.last_admission(podman.owner), admission)
            runtime.prepare_k3s(Config(), self.workspace, state)
            spec = runtime.workspace_container_spec(self.workspace, [], Path.cwd(), Config())
            with (mock.patch.object(runtime, "ensure_workspace_container", side_effect=OSError("cannot publish")),
                  self.assertRaisesRegex(OSError, "cannot publish")):
                runtime.launch_in_workspace_container(spec, self.workspace)
            self.assertTrue(podman.container["running"])
            self.assertEqual(k3s.last_admission(podman.owner), admission)
            self.record_box(Config())
            checked = k3s._checked

            def reject_stop(*args, **kwargs):
                if args[0] == "stop":
                    raise AgentBoxError("podman stop")
                return checked(*args, **kwargs)

            for source in ("host", "box"):
                for failure in ("ownership write", "podman stop"):
                    fault = (mock.patch.object(k3s, "atomic_write_json", side_effect=OSError(failure))
                             if failure == "ownership write" else
                             mock.patch.object(k3s, "_checked", side_effect=reject_stop))
                    with self.subTest(source=source, failure=failure), fault:
                        with self.assertRaisesRegex((AgentBoxError, OSError), failure):
                            if source == "host":
                                host_k3s.reserve(Config(), LaunchOptions(overrides={"k3s": False}), self.workspace)
                            else:
                                host_k3s.record_box(Config(), state.root)
                        self.assertTrue(podman.container["running"])
                        self.assertEqual(k3s.last_admission(podman.owner), admission)
                        self.assertFalse(host_k3s.load(state.root)["owners"])
                        self.assertTrue(podman.volumes)
            host_k3s.record_box(Config(), state.root)
            self.assertFalse(podman.container["running"])
            self.assertIsNone(k3s.last_admission(podman.owner)[1])
            self.assertTrue(podman.volumes)

    def test_disposable_stop_keeps_its_retry_directory_until_ownership_is_released(self):
        """Even after volume deletion an ordinary stop must be able to finish releasing its profile."""
        state = runtime.workspace_runtime_state(self.workspace)
        podman = FakePodman()
        podman.owner = state.root.name
        original = k3s_config(lifetime="persistent", persistent_data=False)
        with (mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "effective_config", return_value=Config()),
              mock.patch.object(runtime, "_nested_podman_volume_owner", return_value=None),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw))):
            runtime.prepare_k3s(original, self.workspace, state)
            self.record_box(original)
            host_k3s.record_box(original, state.root)
            admission = k3s.last_admission(podman.owner)
            checked = k3s._checked

            def interrupted(*args, **kwargs):
                if args[:len(step)] == step:
                    raise AgentBoxError("interrupted removal")
                return checked(*args, **kwargs)

            for step in (("rm",), ("network", "rm"), ("volume", "rm")):
                with mock.patch.object(k3s, "_checked", interrupted), self.assertRaisesRegex(AgentBoxError, "interrupted"):
                    runtime.stop_main([])
                self.assertEqual(k3s.last_admission(podman.owner), admission)
                self.assertTrue(self.state.is_dir())
            with mock.patch.object(k3s._Admission, "save", side_effect=OSError("busy")), \
                    self.assertRaisesRegex(AgentBoxError, "removed .*data volume.*busy"):
                runtime.stop_main([])
            self.assertFalse(podman.volumes)
            self.assertEqual(k3s.last_admission(podman.owner), admission)
            self.assertTrue(self.state.is_dir())
            runtime.stop_main([])
            self.assertIsNone(k3s.last_admission(podman.owner)[1])
            self.assertFalse(self.state.exists())

    def test_ordinary_stop_ignores_failed_promotion_after_box_policy_publication(self):
        """A stopped disposable cluster must not silently reappear after a rejected retention change."""
        state = runtime.workspace_runtime_state(self.workspace)
        podman = FakePodman()
        podman.owner = state.root.name
        original = k3s_config(lifetime="persistent", persistent_data=False)
        proposed = k3s_config(lifetime="persistent", persistent_data=True)
        with (mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "effective_config", return_value=Config()),
              mock.patch.object(runtime, "_nested_podman_volume_owner", return_value=None),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw))):
            runtime.prepare_k3s(original, self.workspace, state)
            self.record_box(original)
            host_k3s.record_box(original, state.root)
            self.record_box(proposed)
            with (mock.patch.object(k3s, "atomic_write_json", side_effect=OSError("no space")),
                  self.assertRaisesRegex(OSError, "no space")):
                host_k3s.record_box(proposed, state.root)
            runtime.stop_main([])
            self.assertFalse(podman.volumes)

    def test_failed_lifetime_change_cannot_delete_an_admitted_volume(self):
        """Publishing host or box settings before admission must not authorize idle cleanup."""
        state = runtime.workspace_runtime_state(self.workspace)
        podman = FakePodman()
        podman.owner = state.root.name
        original = k3s_config(lifetime="persistent", persistent_data=False)
        proposed = k3s_config(lifetime="box", persistent_data=False)
        with (mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime, "stop_workspace_browser"),
              mock.patch.object(runtime, "release_nested_podman"),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/kubectl"),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw)),
              mock.patch.object(host_k3s.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ok", ""))):
            for host in (False, True):
                with self.subTest(host=host):
                    if host:
                        host_k3s.release(*host_k3s.reserve(original, LaunchOptions(), self.workspace))
                    else:
                        runtime.prepare_k3s(original, self.workspace, state)
                        self.record_box(original)
                        host_k3s.record_box(original, state.root)
                    with (mock.patch.object(k3s, "atomic_write_json", side_effect=OSError("admission failed")),
                          self.assertRaisesRegex(OSError, "admission failed")):
                        if host:
                            host_k3s.reserve(proposed, LaunchOptions(), self.workspace)
                        else:
                            start = runtime.prepare_k3s(proposed, self.workspace, state)
                            spec = runtime.workspace_container_spec(self.workspace, [], Path.cwd(), proposed,
                                                                   cluster_start=start)
                            with mock.patch.object(runtime, "ensure_workspace_container",
                                                   side_effect=lambda spec: self.record_box(proposed)):
                                runtime.launch_in_workspace_container(spec, self.workspace)
                    runtime.release_k3s(self.workspace, runtime_state=state)
                    if host:
                        host_k3s.cleanup(state.root, host_k3s.load(state.root))
                    self.assertTrue(podman.volumes)
                    self.assertTrue(podman.container["running"])
            # A successful change must still apply the new lifetime and remove temporary data.
            host_k3s.release(*host_k3s.reserve(proposed, LaunchOptions(), self.workspace))
            self.assertFalse(podman.volumes)

    def check_existing_disposable_after_refusal(self, *, original_box=False, next_box=False):
        """A long-running cluster has no pending marker, but its storage policy is still in force."""
        podman = FakePodman()
        state = runtime.workspace_runtime_state(self.workspace)
        podman.owner = state.root.name
        disposable = k3s_config(lifetime="persistent", persistent_data=False)
        kept = k3s_config(lifetime="persistent", persistent_data=True)
        with (mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/kubectl"),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw)),
              mock.patch.object(host_k3s.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ok", "")) as probe):
            if original_box:
                runtime.prepare_k3s(disposable, self.workspace, state)
                self.record_box(disposable)
                host_k3s.record_box(disposable, state.root)
            else:
                host_k3s.release(*host_k3s.reserve(disposable, LaunchOptions(), self.workspace))
            if next_box:
                runtime.prepare_k3s(kept, self.workspace, state)
                spec = runtime.workspace_container_spec(self.workspace, [], Path.cwd(), kept)
                with (mock.patch.object(runtime, "ensure_workspace_container", side_effect=AgentBoxError("refused")),
                      self.assertRaisesRegex(AgentBoxError, "refused")):
                    runtime.launch_in_workspace_container(spec, self.workspace)
            else:
                probe.return_value = subprocess.CompletedProcess([], 1, "", "unavailable")
                with self.assertRaisesRegex(AgentBoxError, "host cannot reach"):
                    host_k3s.reserve(kept, LaunchOptions(), self.workspace)
            self.assertTrue(podman.container["running"])
            recorded = host_k3s.load(state.root)
            if recorded:
                self.assertFalse(recorded["box"]["k3s"]["persistent_data"])
            runtime.prepare_k3s(disposable, self.workspace, state)
            k3s.stop(state.root.name, disposable.box.k3s, self.state)
            self.assertFalse(podman.volumes)

    def test_failed_host_probe_preserves_existing_host_storage_policy(self):
        """A native session can retry with the same disposable cluster after a failed probe."""
        self.check_existing_disposable_after_refusal()

    def test_failed_host_probe_preserves_existing_workspace_storage_policy(self):
        """A first host connection must respect the last box's existing volume."""
        self.check_existing_disposable_after_refusal(original_box=True)

    def test_failed_box_creation_preserves_existing_host_storage_policy(self):
        """Workspace preparation alone cannot change the policy of an idle native cluster."""
        self.check_existing_disposable_after_refusal(next_box=True)

    def check_stop_after_failed_persistent_launch(self, *, host, retry=False):
        podman = FakePodman()
        root = self.state.parent
        podman.owner = root.name
        with (mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(host_k3s, "box_policy", return_value=None),
              mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "effective_config", return_value=Config()),
              mock.patch.object(runtime, "_nested_podman_volume_owner", return_value=None),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/kubectl"),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw)),
              mock.patch.object(host_k3s.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "down"))):
            if retry:
                # A failed network setup leaves the directory and a proposed
                # policy but no Podman volume to which that policy belongs.
                with (mock.patch.object(k3s, "_ensure_labeled", side_effect=AgentBoxError("network failed")),
                      self.assertRaisesRegex(AgentBoxError, "network failed")):
                    host_k3s.reserve(k3s_config(lifetime="persistent"), LaunchOptions(), self.workspace)
                self.assertTrue(self.state.is_dir())
                self.assertFalse(podman.volumes)
            for keep in (False, True):
                with self.subTest(keep=keep):
                    config = k3s_config(lifetime="persistent", persistent_data=keep)
                    with self.assertRaisesRegex(AgentBoxError, "host cannot reach"):
                        host_k3s.reserve(config, LaunchOptions(), self.workspace)
                    self.assertFalse(host_k3s.has_owners(root))
                    self.assertEqual(host_k3s.load(root)["box"]["k3s"]["persistent_data"], keep)
                    self.assertTrue(podman.container["running"])
                    self.assertTrue(podman.volumes)
                    if host:
                        host_k3s.stop(root)
                    else:
                        runtime.stop_main([])
                    self.assertEqual(bool(podman.volumes), keep)
                    self.assertFalse(podman.container and podman.container["running"])

    def test_host_stop_honors_storage_of_failed_first_persistent_launch(self):
        """A failed probe must leave a stoppable cluster with the requested volume policy."""
        self.check_stop_after_failed_persistent_launch(host=True)

    def test_workspace_stop_honors_storage_of_failed_first_host_launch(self):
        """The ordinary stop command uses the same policy even with no published host owner."""
        self.check_stop_after_failed_persistent_launch(host=False)

    def test_host_stop_follows_retry_after_network_creation_failure(self):
        """An empty state directory must not preserve the failed launch's retention choice."""
        self.check_stop_after_failed_persistent_launch(host=True, retry=True)

    def test_workspace_stop_follows_retry_after_network_creation_failure(self):
        """Both stop paths must use the policy of the attempt that actually created storage."""
        self.check_stop_after_failed_persistent_launch(host=False, retry=True)

    def test_failed_first_host_probe_reclaims_fresh_box_storage(self):
        """Both the in-cluster and the host readiness probes precede reservation publication."""
        podman = FakePodman()
        podman.owner = self.state.parent.name
        with (mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(host_k3s, "box_policy", return_value=None),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/kubectl"),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw)),
              mock.patch.object(host_k3s.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "down"))):
            for stage in ("sidecar", "host"):
                failure = AgentBoxError("not ready") if stage == "sidecar" else None
                with (self.subTest(stage=stage), mock.patch.object(k3s, "wait_ready", side_effect=failure),
                      self.assertRaisesRegex(AgentBoxError, "not ready" if failure else "host cannot reach")):
                    host_k3s.reserve(k3s_config(lifetime="box", persistent_data=False), LaunchOptions(), self.workspace)
                self.assertFalse(podman.volumes or podman.networks or podman.container)
                self.assertFalse(self.state.exists())

    def test_host_and_box_refuse_to_downgrade_before_starting_the_agent(self):
        """A missing Node preload cannot cost data even when there is no box policy to recover."""
        podman = FakePodman()
        podman.owner = self.state.parent.name
        state = runtime.workspace_runtime_state(self.workspace)
        with (mock.patch.object(host_k3s, "local_podman"),
              mock.patch.object(host_k3s, "box_policy", return_value=None),
              mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
              mock.patch.object(runtime.shutil, "which", return_value="/bin/kubectl"),
              mock.patch.object(k3s, "_podman", side_effect=lambda *args, **kw: podman(["podman", *args], **kw)),
              mock.patch.dict(os.environ, NODE_OPTIONS="--require=/absent-preload.js")):
            kept = k3s_config()
            runtime.prepare_k3s(kept, self.workspace, state)
            k3s.stop(podman.owner, kept.box.k3s, self.state)
            original = k3s.kubeconfig_path(self.state).read_bytes()
            podman.calls.clear()
            for host in (False, True, False):
                requested = k3s_config(lifetime="box", persistent_data=False)
                with self.subTest(host=host), self.assertRaisesRegex(AgentBoxError, "retained"):
                    if host:
                        host_k3s.reserve(requested, LaunchOptions(), self.workspace)
                    else:
                        runtime.prepare_k3s(requested, self.workspace, state)
                self.assertEqual(k3s.kubeconfig_path(self.state).read_bytes(), original)
                self.assertEqual(podman.volumes, {k3s.name(podman.owner)})
            self.assertFalse(podman.did("start") + podman.did("volume", "rm"))
            runtime.prepare_k3s(kept, self.workspace, state)
            self.assertTrue(podman.container["running"])


class SharedPolicyTests(K3sRuntimeTest):
    def setUp(self):
        super().setUp()
        self.root = self.state.parent
        self.patchers = [
            mock.patch.object(host_k3s, "local_podman"),
            mock.patch.object(host_k3s, "box_policy", return_value=None),
            mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
            mock.patch.object(runtime.shutil, "which", return_value="/bin/kubectl"),
            mock.patch.object(k3s, "check_replacement", return_value=None),
            mock.patch.object(k3s, "ensure", side_effect=self.ensure),
            mock.patch.object(k3s, "has_volume", return_value=True),
            mock.patch.object(k3s, "inspect", side_effect=lambda *_: self.sidecar),
            mock.patch.object(k3s, "stop"),
            mock.patch.object(host_k3s.subprocess, "run",
                              return_value=subprocess.CompletedProcess([], 0, "ok", "")),
        ]
        self.sidecar = None
        for patch in self.patchers:
            patch.start()
            self.addCleanup(patch.stop)

    def ensure(self, workspace_id, settings, state, project, *, allow_pull=True, checked_spec=None):
        started = self.sidecar is None
        if started and not settings.persistent_data and not paths.cluster_admission_path(workspace_id).exists():
            # The real ensure publishes a matching token when creating a disposable volume.
            k3s._Admission(disposal="a" * 32).save(workspace_id)
        self.sidecar = {"Id": "cluster", "State": {"Status": "running", "StartedAt": "now"}, "Config": {"Labels": {
            k3s.SPEC_LABEL: k3s.spec_hash(workspace_id, settings, state, project)}}}
        state.mkdir(parents=True, exist_ok=True)
        (state / "kubeconfig").write_text("test managed kubeconfig")
        return k3s.PreparedCluster(("cluster", "now"), False, started and settings.lifetime == "box",
                                   k3s.last_admission(workspace_id)[0])

    def reserve(self, config=None, options=None):
        return host_k3s.reserve(config or k3s_config(), options or LaunchOptions(), self.workspace)

    def test_host_join_inherits_enabled_policy_after_saved_defaults_change(self):
        """A later launch must not redirect a running project's agent to unrelated Kubernetes."""
        first = self.reserve()
        changed = Config()
        second = self.reserve(changed)
        self.assertTrue(changed.box.k3s.enabled)
        self.assertNotEqual(first[1], second[1])
        self.assertEqual(len(host_k3s.load(self.root)["owners"]), 2)
        self.assertEqual(list(self.state.iterdir()), [self.state / "kubeconfig"])

    def test_disabled_host_environment_cannot_be_enabled_by_a_join(self):
        """Disabled is also a shared creation choice, not absence of a policy."""
        self.reserve(Config())
        with self.assertRaisesRegex(AgentBoxError, "conflicts"):
            self.reserve(k3s_config(), LaunchOptions(overrides={"k3s": True}))
        joined = k3s_config()
        self.reserve(joined)
        self.assertFalse(joined.box.k3s.enabled)
        k3s.ensure.assert_not_called()
        host_k3s.local_podman.assert_not_called()

    def test_container_creation_inherits_host_policy_and_refuses_conflicting_flags(self):
        """Container creation follows the host-first policy symmetrically."""
        self.reserve()
        config = Config()
        host_k3s.inherit(config, LaunchOptions(), self.root)
        self.assertTrue(config.box.k3s.enabled)
        with self.assertRaisesRegex(AgentBoxError, "conflicts"):
            host_k3s.inherit(Config(), LaunchOptions(overrides={"k3s": False}), self.root)

    def test_host_stop_in_progress_can_clear_before_retrying_admission(self):
        """Both launches can wait for stop while no pane or provider has started."""
        root, token = self.reserve(Config())
        data = host_k3s.load(root)
        host_k3s.save(root, dict(data, stopping=True))
        reservation = json.dumps([str(root), token])
        with self.assertRaisesRegex(runtime.LaunchRaced, "stopping"):
            host_k3s.inherit(Config(), LaunchOptions(), root)
        with self.assertRaisesRegex(runtime.LaunchRaced, "stopping"):
            host_k3s.verify(Config(), root)
        with self.assertRaisesRegex(runtime.LaunchRaced, "stopping"):
            host_k3s.register_tmux(reservation, "codex-1", root)
        with (mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "launch_config", side_effect=lambda _: Config()),
              mock.patch.object(runtime, "warn") as warn,
              mock.patch("time.sleep", side_effect=lambda _: host_k3s.save(root, data)),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as run):
            self.assertEqual(runtime.host_main("claude", ["-p", "test"]), 0)
        self.assertIn("trying again", str(warn.call_args_list))
        run.assert_called_once()

    def test_host_launch_waits_for_a_box_in_transition_before_diagnosing_its_policy(self):
        """The first launch can be publishing its policy when a host session arrives."""
        box = {"State": {"Status": "starting"}}
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=box),
              self.assertRaisesRegex(runtime.LaunchRaced, "starting")):
            self.reserve()
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value=box),
              mock.patch.object(k3s, "last_admission", return_value=("generation", self.root)),
              self.assertRaisesRegex(runtime.LaunchRaced, "starting")):
            BOX_POLICY(self.root, self.workspace)

    def test_host_joins_box_policy_without_enabling_a_disabled_box(self):
        """A live workspace box, rather than new saved defaults, owns its choice."""
        with mock.patch.object(host_k3s, "box_policy", return_value={"k3s": Config().box.k3s.to_dict()}):
            joined = k3s_config()
            self.reserve(joined)
            self.assertFalse(joined.box.k3s.enabled)
            with self.assertRaisesRegex(AgentBoxError, "conflicts"):
                self.reserve(k3s_config(), LaunchOptions(overrides={"k3s": True}))
        k3s.ensure.assert_not_called()

    def test_host_joins_enabled_box_with_the_same_sidecar_recipe(self):
        """Host admission must reuse a container-created cluster despite disabled defaults."""
        settings = k3s_config()
        self.ensure(self.root.name, settings.box.k3s, self.state, self.workspace.host_root)
        with mock.patch.object(host_k3s, "box_policy", return_value={"k3s": settings.box.k3s.to_dict()}):
            joined = Config()
            self.reserve(joined)
            self.assertTrue(joined.box.k3s.enabled)
        self.assertEqual(k3s.ensure.call_count, 1)

    def test_first_host_launch_cleans_up_a_gone_box_by_its_creation_policy(self):
        """A detached box's disposable cluster must not leak into the next host environment."""
        created = k3s_config(lifetime="box", persistent_data=False)
        self.record_box(created)
        self.ensure(self.root.name, created.box.k3s, self.state, self.workspace.host_root)
        host_k3s.record_box(created, self.root)
        events = []
        ensure = self.ensure

        def start(*args, **kwargs):
            events.append("start")
            return ensure(*args, **kwargs)

        with mock.patch.object(k3s, "stop", side_effect=lambda *args, **kwargs: events.append("stop")) as stop, \
             mock.patch.object(k3s, "ensure", side_effect=start):
            self.reserve(k3s_config(lifetime="persistent", persistent_data=True))
        self.assertEqual(events, ["stop", "start"])
        self.assertFalse(stop.call_args.args[1].persistent_data)

    def test_disabled_first_host_launch_stops_a_gone_boxes_cluster_but_retains_data(self):
        """Withdrawing access after a container session must stop its sidecar without erasure."""
        created = k3s_config(lifetime="box", persistent_data=False)
        self.record_box(created)
        self.ensure(self.root.name, created.box.k3s, self.state, self.workspace.host_root)
        host_k3s.record_box(created, self.root)
        self.reserve(Config())
        k3s.stop.assert_called_once()
        self.assertTrue(k3s.stop.call_args.args[1].persistent_data)
        k3s.ensure.assert_not_called()

    def run_reserved(self, reservation):
        root, token = reservation
        env = {host_k3s.ENV: json.dumps([str(root), token])}
        self.assertEqual(host_k3s.run([sys.executable, "-c", "pass"], env), 0)

    def test_sidecar_stop_failure_preserves_the_runner_result_and_can_be_retried(self):
        """Both direct and pane runners owe the caller the actual process status."""
        root, token = self.reserve(k3s_config(lifetime="box"))
        env = {host_k3s.ENV: json.dumps([str(root), token])}
        k3s.stop.side_effect = AgentBoxError("stop failed")
        with mock.patch.object(runtime, "warn") as warn:
            self.assertEqual(host_k3s.run([sys.executable, "-c", "raise SystemExit(7)"], env), 7)
        self.assertIn("stop failed", warn.call_args.args[0])
        self.assertFalse(host_k3s.has_owners(root))
        with self.assertRaisesRegex(AgentBoxError, "stop failed"):
            host_k3s.stop(root)
        k3s.stop.side_effect = None
        host_k3s.stop(root)
        self.assertEqual(k3s.stop.call_count, 3)

    def test_failed_handoff_releases_a_fresh_disposable_cluster(self):
        """A reservation can fail before the tmux pane claims it or while the runner starts."""
        for stage in ("handoff", "spawn"):
            with self.subTest(stage=stage):
                reservation = self.reserve(k3s_config(lifetime="box", persistent_data=False))
                if stage == "handoff":
                    host_k3s.release(*reservation, pending=True)
                else:
                    with (mock.patch.object(host_k3s.subprocess, "Popen", side_effect=OSError("spawn failed")),
                          self.assertRaisesRegex(OSError, "spawn failed")):
                        self.run_reserved(reservation)
                self.assertFalse(host_k3s.has_owners(self.root))
                self.assertFalse(k3s.stop.call_args.args[1].persistent_data)
                runtime.prepare_k3s(Config(), self.workspace, runtime.workspace_runtime_state(self.workspace))
                host_k3s.record_box(Config(), self.root)
                self.assertTrue(k3s.stop.call_args.args[1].persistent_data)

    def test_failed_exec_after_gate_releases_a_fresh_disposable_cluster(self):
        """A missing program can fail after its Python runner has a registered PID."""
        root, token = self.reserve(k3s_config(lifetime="box", persistent_data=False))
        env = {host_k3s.ENV: json.dumps([str(root), token])}
        self.assertEqual(host_k3s.run([str(root / "missing-agent")], env), 127)
        k3s.stop.assert_called_once()
        self.assertFalse(k3s.stop.call_args.args[1].persistent_data)

    def test_workspace_start_inherits_a_disposable_host_cluster(self):
        """The box may start before the host client that requested the shared policy."""
        reservation = self.reserve(k3s_config(lifetime="box", persistent_data=False))
        config = Config()
        host_k3s.inherit(config, LaunchOptions(), self.root)
        self.assertFalse(config.box.k3s.persistent_data)
        host_k3s.verify(config, self.root)
        host_k3s.record_box(config, self.root)
        host_k3s.release(*reservation, pending=True)
        self.assertFalse(k3s.stop.call_args.args[1].persistent_data)

    def test_last_consumer_controls_box_lifetime_and_retention(self):
        """One exit cannot stop another consumer or use changed data-retention defaults."""
        first = self.reserve(k3s_config(lifetime="box", persistent_data=False))
        second = self.reserve()
        self.run_reserved(first)
        runtime.release_k3s(self.workspace, Config())
        k3s.stop.assert_not_called()
        host_k3s.release(*second)
        k3s.stop.assert_called_once()
        self.assertFalse(k3s.stop.call_args.args[1].persistent_data)

    def test_box_keeps_cluster_after_last_host_exits(self):
        """The box's consumer survives host-session cleanup."""
        reservation = self.reserve(k3s_config(lifetime="box"))
        with mock.patch.object(runtime, "inspect_workspace_container",
                               return_value={"State": {"Status": "running"}}):
            host_k3s.release(*reservation)
        k3s.stop.assert_not_called()

    def test_stop_refuses_before_removing_box_or_cluster(self):
        """Explicit container stop cannot partly destroy a project with host consumers."""
        self.reserve()
        with mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace), \
             mock.patch.object(runtime.host_podman, "require"), \
             mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent") as remove, \
             self.assertRaisesRegex(AgentBoxError, "host sessions"):
            runtime.stop_main([])
        remove.assert_not_called()
        k3s.stop.assert_not_called()

    def test_failed_api_probe_never_starts_the_agent(self):
        """A local connectivity failure cannot fall back to the user's kube context."""
        with mock.patch.object(host_k3s.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 1, "", "connection refused")), \
             self.assertRaisesRegex(AgentBoxError, "host cannot reach"):
            self.reserve()
        self.assertFalse(host_k3s.has_owners(self.root))
        self.reserve()
        self.assertTrue(host_k3s.has_owners(self.root))

    def test_failed_host_join_cannot_override_a_running_boxes_disposal_policy(self):
        """The box already owns the cluster, so no provisional host policy is needed."""
        config = k3s_config(lifetime="persistent", persistent_data=False)
        self.record_box(config)
        self.ensure(self.root.name, config.box.k3s, self.state, self.workspace.host_root)
        with (mock.patch.object(host_k3s, "box_policy", return_value={"k3s": config.box.k3s.to_dict()}),
              mock.patch.object(host_k3s.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "down")),
              self.assertRaisesRegex(AgentBoxError, "host cannot reach")):
            self.reserve(config)
        self.assertIsNone(host_k3s.load(self.root))
        self.assertFalse(runtime.last_box_config(runtime.workspace_runtime_state(self.workspace)).box.k3s.persistent_data)
        k3s.stop.assert_not_called()

    def test_failed_host_admission_cannot_make_a_retained_volume_disposable_on_retry(self):
        """A rejected lifetime change must not let the next reservation delete existing data."""
        self.reserve(k3s_config(lifetime="persistent", persistent_data=True))
        data = host_k3s.load(self.root)
        data["owners"] = {}
        host_k3s.save(self.root, data)
        original = (self.root / host_k3s.FILE).read_bytes()
        self.sidecar = None
        with (mock.patch.object(host_k3s.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "down")),
              self.assertRaisesRegex(AgentBoxError, "host cannot reach")):
            self.reserve(k3s_config(lifetime="box", persistent_data=False))
        after_failure = (self.root / host_k3s.FILE).read_bytes()
        self.reserve(k3s_config(lifetime="persistent", persistent_data=True))
        self.assertTrue(all(call.args[1].persistent_data for call in k3s.stop.call_args_list))
        k3s.stop.assert_called_once()
        self.assertEqual(original, after_failure)

    def test_host_probe_timeout_stops_its_start_without_claiming_the_volume(self):
        """A timeout before the token is returned cannot rely on the caller to release it."""
        with (mock.patch.object(host_k3s.subprocess, "run", side_effect=subprocess.TimeoutExpired("kubectl", 15)),
              self.assertRaises(subprocess.TimeoutExpired)):
            self.reserve(k3s_config(lifetime="box", persistent_data=False))
        self.assertFalse(host_k3s.has_owners(self.root))
        k3s.stop.assert_called_once()
        self.assertTrue(k3s.stop.call_args.args[1].persistent_data)

    def test_failed_reservation_write_releases_a_new_start(self):
        """Publishing the owner must be the last fallible action before returning the token."""
        save = host_k3s.save

        def fail_owner(root, data):
            if data["owners"]:
                raise OSError("disk full")
            save(root, data)

        with mock.patch.object(host_k3s, "save", side_effect=fail_owner), self.assertRaisesRegex(OSError, "disk full"):
            self.reserve(k3s_config(lifetime="box"))
        self.assertFalse(host_k3s.has_owners(self.root))
        k3s.stop.assert_called_once()

    def test_failed_host_probe_leaves_a_shared_cluster_running(self):
        """An existing owner still needs the API after a second client's probe fails."""
        _, token = self.reserve(k3s_config(lifetime="box"))
        with (mock.patch.object(host_k3s.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "down")),
              self.assertRaisesRegex(AgentBoxError, "host cannot reach")):
            self.reserve(k3s_config(lifetime="box"))
        self.assertEqual(list(host_k3s.load(self.root)["owners"]), [token])
        k3s.stop.assert_not_called()

    def test_unsupported_topology_cannot_clean_up_or_replace_a_stale_policy(self):
        """A failed host launch must not erase old data through another Podman endpoint."""
        self.reserve(k3s_config(lifetime="box", persistent_data=False))
        data = host_k3s.load(self.root)
        data["owners"] = {}
        host_k3s.save(self.root, data)
        original = (self.root / host_k3s.FILE).read_bytes()
        for enabled in (True, False):
            with self.subTest(enabled=enabled), \
                 mock.patch.object(host_k3s, "local_podman", side_effect=AgentBoxError("unsupported endpoint")), \
                 self.assertRaisesRegex(AgentBoxError, "unsupported endpoint"):
                self.reserve(k3s_config() if enabled else Config())
            self.assertEqual((self.root / host_k3s.FILE).read_bytes(), original)
        k3s.stop.assert_not_called()
        self.assertEqual(k3s.ensure.call_count, 1)

    def test_unsupported_stop_preserves_live_owners_without_signaling_them(self):
        """Changing Podman endpoint must fail before ending local consumers or marking stop."""
        self.reserve()
        original = (self.root / host_k3s.FILE).read_bytes()
        with mock.patch.object(host_k3s, "local_podman", side_effect=AgentBoxError("unsupported endpoint")), \
             mock.patch.object(pidfd, "send_signal") as send, \
             self.assertRaisesRegex(AgentBoxError, "unsupported endpoint"):
            host_k3s.stop(self.root)
        send.assert_not_called()
        k3s.stop.assert_not_called()
        self.assertEqual((self.root / host_k3s.FILE).read_bytes(), original)
        self.assertTrue(host_k3s.has_owners(self.root))

    def test_automatic_host_cleanup_cannot_use_an_unsupported_endpoint(self):
        """A session environment override must never redirect local-cluster cleanup remotely."""
        self.reserve(k3s_config(lifetime="box"))
        data = host_k3s.load(self.root)
        data["owners"] = {}
        with mock.patch.object(host_k3s, "local_podman", side_effect=AgentBoxError("unsupported endpoint")), \
             self.assertRaisesRegex(AgentBoxError, "unsupported endpoint"):
            host_k3s.cleanup(self.root, data)
        k3s.stop.assert_not_called()

    def test_container_cleanup_of_an_idle_host_environment_rejects_remote_podman(self):
        """The ordinary stop/attach routes must not bypass a host-created cluster's topology."""
        self.reserve(k3s_config(lifetime="box"))
        data = host_k3s.load(self.root)
        data["owners"] = {}
        host_k3s.save(self.root, data)
        for action in (lambda: host_k3s.refuse_owners(self.root),
                       lambda: runtime.release_k3s(self.workspace)):
            with self.subTest(action=action), \
                 mock.patch.object(host_k3s, "local_podman", side_effect=AgentBoxError("unsupported endpoint")), \
                 self.assertRaisesRegex(AgentBoxError, "unsupported endpoint"):
                action()
        k3s.stop.assert_not_called()

    def test_unreadable_and_future_ownership_formats_are_preserved(self):
        """Admission must preserve records it cannot safely update."""
        self.root.mkdir(parents=True)
        path = self.root / host_k3s.FILE
        for original, error in (('{"format_version":999,"owners":{}}', "newer schema"),
                                ("{", "cannot read host cluster ownership")):
            with self.subTest(error=error):
                path.write_text(original)
                with self.assertRaisesRegex(AgentBoxError, error):
                    self.reserve(Config())
                self.assertEqual(path.read_text(), original)

    def test_pid_reuse_and_reboot_do_not_keep_stale_consumers(self):
        """PID reuse and reboot must not pin an idle cluster forever."""
        self.reserve()
        data = host_k3s.load(self.root)
        for field, value in (("pid_start", "wrong"), ("boot_id", "previous boot")):
            stale = copy.deepcopy(data)
            next(iter(stale["owners"].values()))["process"][field] = value
            host_k3s.save(self.root, stale)
            self.assertFalse(host_k3s.has_owners(self.root))

    def test_process_exit_during_stat_read_drops_stale_owner(self):
        """An exit after opening proc stat is not corrupt cluster ownership."""
        self.reserve()
        with mock.patch.object(host_k3s.pidfd, "process_start_ticks",
                               return_value=host_k3s.pidfd.process_start_ticks(os.getpid())):
            for error in (FileNotFoundError, ProcessLookupError):
                with self.subTest(error=error.__name__):
                    stat_file = mock.mock_open()
                    stat_file.return_value.read.side_effect = error("process exited")
                    original_open = Path.open

                    def open_stat(path, *args, **kwargs):
                        if path == Path(f"/proc/{os.getpid()}/stat"):
                            return stat_file(*args, **kwargs)
                        return original_open(path, *args, **kwargs)

                    with mock.patch.object(Path, "open", open_stat):
                        self.assertFalse(host_k3s.has_owners(self.root))
                    stat_file.return_value.read.assert_called_once()

    def test_stat_permission_error_does_not_discard_live_owner(self):
        """Unreadable process state must not authorize cleanup of a live consumer."""
        self.reserve()
        stat_file = mock.mock_open()
        stat_file.return_value.read.side_effect = PermissionError("access denied")
        original_open = Path.open

        def open_stat(path, *args, **kwargs):
            if path == Path(f"/proc/{os.getpid()}/stat"):
                return stat_file(*args, **kwargs)
            return original_open(path, *args, **kwargs)

        with mock.patch.object(host_k3s.pidfd, "process_start_ticks",
                               return_value=host_k3s.pidfd.process_start_ticks(os.getpid())), \
             mock.patch.object(Path, "open", open_stat):
            with self.assertRaises(AgentBoxError) as raised:
                host_k3s.has_owners(self.root)
        self.assertIsInstance(raised.exception.__cause__, PermissionError)
        self.assertTrue(host_k3s.has_owners(self.root))

    def test_pending_tmux_handoff_survives_early_client_detach(self):
        """The launcher may detach before the pane has consumed its environment."""
        reservation = self.reserve(Config())
        encoded = json.dumps([str(reservation[0]), reservation[1]])
        host_k3s.register_tmux(encoded, "codex-test", self.root / "host")
        with mock.patch("agent_box.sessions.tmux_sessions", return_value=["codex-test"]):
            host_k3s.release(*reservation, pending=True)
            self.assertTrue(host_k3s.has_owners(self.root))

    def test_stop_uses_the_desktop_server_for_a_pending_unrecorded_pane(self):
        """The owner cannot disappear from the registry until its actual pane is stopped."""
        from agent_box import paths
        root, token = self.reserve(Config())
        name = "codex-" + "e" * 32
        host = self.root / "host"
        host_k3s.register_tmux(json.dumps([str(root), token]), name, host)
        self.assertFalse((host / (name + ".status")).exists())
        running = True

        def tmux(argv, **kwargs):
            nonlocal running
            self.assertIn("-S", argv)
            self.assertEqual(argv[argv.index("-S") + 1], str(paths.private_host_tmux_socket(host)))
            if "kill-session" in argv:
                self.assertEqual(argv[-1], "=" + name)
                self.assertLessEqual(kwargs["timeout"], 8)
                running = False
            return subprocess.CompletedProcess(argv, 0, name if running else "", "")

        with (mock.patch.object(host_k3s, "alive", return_value=False),
              mock.patch.object(host_k3s.subprocess, "run", side_effect=tmux)):
            self.assertEqual(host_k3s.stop(root), [token])
        self.assertFalse(running)

    def test_launch_uses_the_shared_file_without_changing_user_environment(self):
        """Both modes use one managed file, while the parent shell keeps its context."""
        config = personal_config.layered(k3s_config(), {}, {}, ["/project"])
        with mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace), \
             mock.patch.object(runtime, "launch_config", return_value=config), \
             mock.patch.object(runtime, "tmux_enabled", return_value=False), \
             mock.patch.object(k3s, "check_host"), \
             mock.patch.object(runtime.subprocess, "call", return_value=0) as call, \
             mock.patch.dict(os.environ, {"KUBECONFIG": "/user/original"}):
            runtime.host_main("codex", ["exec", "test"])
            environment = call.call_args.kwargs["env"]
            self.assertEqual(environment["KUBECONFIG"], str(self.state / "kubeconfig"))
            self.assertEqual(os.environ["KUBECONFIG"], "/user/original")
            # A launch in another project leaves this cluster by what its session recorded.
            session = json.loads(Path(environment["AGENT_BOX_RUNTIME_CONFIG"]).read_text())["personal"]
            self.assertLessEqual({"KUBECONFIG", host_k3s.ENV}, set(session["environment"]))
            self.assertEqual(session["restore"]["KUBECONFIG"], "/user/original")

    def test_missing_prerequisites_refuse_before_the_package_hook_and_guidance(self):
        """A pending package update must not rewrite integrations for a launch that cannot start."""
        config = k3s_config(manifests="deploy/missing")
        with (mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "launch_config", return_value=config),
              mock.patch.object(runtime.shutil, "which") as which,
              mock.patch.object(k3s, "check_host") as check,
              mock.patch.object(k3s, "inspect", return_value=None),
              mock.patch.object(k3s, "has_volume", return_value=True),
              mock.patch.object(runtime, "prepare_repository_guidance") as guidance):
            for missing, failure, error in (("codex", None, "not found on PATH"),
                                            ("kubectl", None, "requires kubectl"),
                                            (None, AgentBoxError("missing cgroup"), "missing cgroup"),
                                            (None, None, "manifests is not a directory"),
                                            (None, None, "without a comma"),
                                            (None, None, "retained cluster data")):
                if "comma" in error:
                    config.box.k3s.manifests = ""
                    config.box.k3s.registry_mirrors = {"docker.io": ["https://mirror.example"]}
                    moved = mock.patch.object(runtime, "STATE_ROOT", runtime.STATE_ROOT / "a,b")
                    moved.start()
                    self.addCleanup(moved.stop)
                if "retained" in error:
                    config.box.k3s.registry_mirrors, config.box.k3s.persistent_data = {}, False
                which.side_effect = lambda name: None if name == missing else f"/bin/{name}"
                check.side_effect = failure
                refresh = mock.Mock()
                with self.subTest(error=error), self.assertRaisesRegex(AgentBoxError, error):
                    runtime.host_main("codex", ["exec", "test"], before_launch=refresh)
                refresh.assert_not_called()
                guidance.assert_not_called()

    def test_lost_shared_cluster_or_podman_refuses_both_modes_before_the_package_hook(self):
        """The state left by earlier sessions decides these refusals, not the new configuration."""
        root, token = self.reserve()
        self.sidecar["State"]["Status"] = "exited"
        with (mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "launch_config", side_effect=lambda *_, **__: k3s_config()),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "prepare_network"),
              mock.patch.object(runtime, "ensure_workspace_image") as image,
              mock.patch.object(k3s, "check_host"),
              mock.patch.object(runtime, "prepare_repository_guidance") as guidance):
            for launch in (lambda hook: runtime.host_main("codex", ["exec", "test"], before_launch=hook),
                           lambda hook: runtime.runtime_main(["codex"], runtime.PACKAGE_ROOT, before_launch=hook)):
                refresh = mock.Mock()
                with self.assertRaisesRegex(AgentBoxError, "shared k3s is unavailable"):
                    launch(refresh)
                refresh.assert_not_called()
            host_k3s.release(root, token)
            self.state.mkdir(parents=True, exist_ok=True)
            refresh = mock.Mock()
            with (mock.patch.object(runtime, "launch_config", side_effect=lambda *_, **__: Config()),
                  mock.patch.object(host_k3s, "local_podman", side_effect=AgentBoxError("Podman is unavailable")),
                  self.assertRaisesRegex(AgentBoxError, "Podman is unavailable")):
                runtime.host_main("codex", ["exec", "test"], before_launch=refresh)
            refresh.assert_not_called()
            guidance.assert_not_called()
            image.assert_not_called()

    def test_port_of_a_kept_cluster_refuses_a_conflict_before_the_package_hook(self):
        """Only a cluster that keeps running has a fixed port; a restarted one gets another."""
        config = k3s_config()
        config.box.network.host_ports = ["5432:41234"]
        self.ensure(self.root.name, config.box.k3s, self.state, self.workspace.host_root)
        with (mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "launch_config", return_value=config),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "prepare_network"),
              mock.patch.object(k3s, "check_host"), mock.patch.object(k3s, "api_port", return_value=41234)):
            refresh = mock.Mock()
            with self.assertRaisesRegex(AgentBoxError, "41234/tcp is reserved"):
                runtime.runtime_main(["codex"], runtime.PACKAGE_ROOT, before_launch=refresh)
            refresh.assert_not_called()
            config.box.k3s.lifetime = "box"
            self.ensure(self.root.name, config.box.k3s, self.state, self.workspace.host_root)
            self.assertIsNone(host_k3s.kept_api_port(self.root, config.box.k3s, self.workspace.host_root))

    def test_snapshot_reports_the_joined_policy_after_project_settings_change(self):
        """Config diagnostics in a session must describe its actual cluster choice."""
        from agent_box.config import effective_config
        config = Config()
        config._project_base = Config()
        host_k3s.apply(config, LaunchOptions(), {"k3s": k3s_config().box.k3s.to_dict()})
        snapshot = runtime.session_runtime(config, container=False)
        with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}), \
             mock.patch("agent_box.project_config.load", return_value={"box": {"k3s": {"enabled": False}}}):
            self.assertTrue(effective_config().box.k3s.enabled)

    def test_host_join_preserves_older_owner_when_k3s_is_disabled(self):
        """A package update must allow another session when owners share no cluster."""
        with mock.patch.object(host_k3s.runtime_bundle, "identity", return_value="older-package"):
            _, old_token = self.reserve(Config())
        path = self.root / host_k3s.FILE
        original = json.loads(path.read_text())

        joined = k3s_config()
        _, new_token = self.reserve(joined)
        self.assertFalse(joined.box.k3s.enabled)
        host_k3s.verify(joined, self.root)

        current = json.loads(path.read_text())
        self.assertEqual(current["format_version"], 1)
        self.assertNotEqual(old_token, new_token)
        self.assertEqual(set(current["owners"]), {old_token, new_token})
        del current["owners"][new_token]
        self.assertEqual(current, original)
        k3s.ensure.assert_not_called()

    def test_incompatible_host_runtime_blocks_joining_enabled_k3s(self):
        """Enabled k3s still requires matching runtimes if its local state goes missing."""
        config = k3s_config()
        with mock.patch.object(host_k3s.runtime_bundle, "identity", return_value="older-package"):
            self.reserve(config)
        shutil.rmtree(self.state)

        with self.assertRaisesRegex(AgentBoxError, "incompatible runtime"):
            self.reserve(Config())
        with self.assertRaisesRegex(AgentBoxError, "project cluster policy changed"):
            host_k3s.verify(config, self.root)

    def test_host_join_ignores_data_retained_after_k3s_was_disabled(self):
        """Disabling k3s withdraws admission; retained data and its disposal token wait for an explicit stop."""
        with mock.patch.object(host_k3s.runtime_bundle, "identity", return_value="older-package"):
            self.reserve(Config())
        self.state.mkdir()

        for disposal in (None, "a" * 32):
            with self.subTest(disposal=disposal):
                k3s._Admission(disposal=disposal).save(self.root.name)
                joined = Config()
                self.reserve(joined)
                host_k3s.verify(joined, self.root)
        self.assertEqual(len(host_k3s.load(self.root)["owners"]), 3)

    def test_incompatible_host_runtime_with_a_pending_cluster_admission_blocks_admission(self):
        """An admitted cluster can still be cleaned up by an older owner under a disabled policy."""
        with mock.patch.object(host_k3s.runtime_bundle, "identity", return_value="older-package"):
            self.reserve(Config())
        self.state.mkdir()
        k3s._Admission("b" * 32, self.root.resolve(), None, "box").save(self.root.name)

        with self.assertRaisesRegex(AgentBoxError, "incompatible runtime"):
            host_k3s.inherit(Config(), LaunchOptions(), self.root)
        with self.assertRaisesRegex(AgentBoxError, "project cluster policy changed"):
            host_k3s.verify(Config(), self.root)

    def older_running_box(self, k3s_enabled):
        policy_id = "c" * 32
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "box-current.json").write_text(json.dumps({
            "format_version": 2, "policy_id": policy_id, "box": {"k3s": {"enabled": k3s_enabled}}}))
        return {"State": {"Status": "running"}, "Config": {"Labels": {
            runtime.WORKSPACE_RUNTIME_LABEL: "older-package",
            runtime.WORKSPACE_CONTAINER_WORKSPACE_LABEL: self.root.name,
            runtime.WORKSPACE_CONTAINER_LABEL: "true",
            runtime.WORKSPACE_CONTAINER_POLICY_LABEL: policy_id}}}

    def test_host_join_accepts_an_older_running_box_without_a_cluster(self):
        """A running box from before a package update shares no cluster with a new host session."""
        box = self.older_running_box(False)
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=box):
            self.assertFalse(Config.from_dict({"box": BOX_POLICY(self.root, self.workspace)}).box.k3s.enabled)

    def test_older_running_box_with_k3s_blocks_host_join(self):
        """A box sharing k3s must run the same runtime as the host sessions that join it."""
        box = self.older_running_box(True)
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=box), \
                self.assertRaisesRegex(AgentBoxError, "running workspace uses an incompatible runtime"):
            BOX_POLICY(self.root, self.workspace)

    def test_unreadable_running_box_policy_gives_relaunch_guidance(self):
        """A damaged creation policy must stop a host join with guidance, never pass as k3s disabled."""
        box = self.older_running_box(False)
        path = self.root / "box-current.json"
        valid = json.loads(path.read_text())
        for damaged in ("{", json.dumps({**valid, "box": {"k3s": {"enabled": "true"}}}),
                        json.dumps({**valid, "box": {"k3s": {"enabled": False, "lifetime": "forever"}}})):
            with self.subTest(damaged=damaged):
                path.write_text(damaged)
                with mock.patch.object(runtime, "inspect_workspace_container", return_value=box), \
                        self.assertRaisesRegex(AgentBoxError, "cannot read the running workspace box's creation policy"):
                    BOX_POLICY(self.root, self.workspace)

    def test_explicit_k3s_conflicts_with_disabled_policy_on_older_runtime(self):
        """A package update does not let a new session enable k3s for existing owners."""
        with mock.patch.object(host_k3s.runtime_bundle, "identity", return_value="older-package"):
            self.reserve(Config())

        with self.assertRaisesRegex(AgentBoxError, "explicit k3s choice conflicts"):
            self.reserve(k3s_config(), LaunchOptions(overrides={"k3s": True}))
        k3s.ensure.assert_not_called()

    def test_disabling_an_idle_cluster_preserves_its_data(self):
        """Withdrawing access cannot delete disposable data before explicit stop."""
        self.reserve(k3s_config(lifetime="persistent", persistent_data=False))
        data = host_k3s.load(self.root)
        data["owners"] = {}
        host_k3s.save(self.root, data)
        self.reserve(Config())
        k3s.stop.assert_called_once()
        self.assertTrue(k3s.stop.call_args.args[1].persistent_data)
        host_k3s.local_podman.reset_mock()
        self.reserve(Config())
        host_k3s.local_podman.assert_not_called()

    def test_stale_host_cleanup_uses_creation_policy_instead_of_changed_defaults(self):
        """An attach after both processes died cannot discard previously retained data."""
        self.reserve(k3s_config(lifetime="persistent", persistent_data=True))
        data = host_k3s.load(self.root)
        next(iter(data["owners"].values()))["process"]["pid_start"] = "previous process"
        host_k3s.save(self.root, data)
        with mock.patch.object(runtime, "effective_config",
                               return_value=k3s_config(lifetime="box", persistent_data=False)):
            runtime.release_k3s(self.workspace)
        k3s.stop.assert_not_called()

        data["box"]["k3s"]["lifetime"] = "box"
        host_k3s.save(self.root, data)
        runtime.release_k3s(self.workspace, k3s_config(lifetime="box", persistent_data=False))
        k3s.stop.assert_not_called()
        k3s.admit(self.root, k3s_config(lifetime="box", persistent_data=True).box.k3s)
        runtime.release_k3s(self.workspace, k3s_config(lifetime="box", persistent_data=False))
        k3s.stop.assert_called_once()
        self.assertTrue(k3s.stop.call_args.args[1].persistent_data)

    def test_disabled_container_creation_stops_idle_host_cluster_without_erasing_data(self):
        """A new disabled box withdraws access but never converts that into data removal."""
        self.reserve(k3s_config(lifetime="persistent", persistent_data=False))
        data = host_k3s.load(self.root)
        data["owners"] = {}
        host_k3s.save(self.root, data)
        runtime.prepare_k3s(Config(), self.workspace, runtime.workspace_runtime_state(self.workspace))
        k3s.stop.assert_not_called()
        host_k3s.record_box(Config(), self.root)
        k3s.stop.assert_called_once()
        self.assertTrue(k3s.stop.call_args.args[1].persistent_data)

    def test_retained_host_policy_discards_an_idle_disposable_cluster_after_failed_box_start(self):
        """The previous shared cluster is disposable once its last host owner has left."""
        reservation = self.reserve(k3s_config(lifetime="box", persistent_data=False))
        self.run_reserved(reservation)
        k3s.stop.reset_mock()
        runtime.inspect_workspace_container.return_value = {"State": {"Status": "initialized"}}
        config = k3s_config(lifetime="box", persistent_data=True)
        runtime.prepare_k3s(config, self.workspace, runtime.workspace_runtime_state(self.workspace))
        k3s.stop.assert_called_once()
        self.assertFalse(k3s.stop.call_args.args[1].persistent_data)


class RealOwnerTests(K3sRuntimeTest):
    def start_fixture(self, code, *arguments, **kwargs):
        # The real child must take the same coordination locks as the test parent.
        bootstrap = (f"import sys\nsys.path.insert(0, {str(Path(__file__).parent)!r})\n"
                     "from run_suite import isolate_fixed_paths\nisolate_fixed_paths()\n")
        return subprocess.Popen([sys.executable, "-c", bootstrap + code, *arguments], **kwargs)

    def start_host_session(self, *command, **kwargs):
        code = "import runpy\nsys.argv = sys.argv[1:]\nrunpy.run_path(sys.argv[0], run_name='__main__')"
        return self.start_fixture(code, str(runtime.HOST_SESSION_RUNNER), "--direct", *command, **kwargs)

    def test_surviving_external_and_remote_agents_keep_ownership_when_their_wrapper_dies(self):
        """Owned wrappers are not the agent; their death must not hide surviving consumers."""
        from test_external_config import external_config
        from agent_box.external_launch import BASELINE_ENV
        root = self.state.parent
        executable = self.workspace.host_root / "agent-probe"
        marker = self.workspace.host_root / "agent.json"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, signal, time\n"
            "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
            f"assert {host_k3s.CHILD_ENV!r} not in os.environ\n"
            f"assert {host_k3s.ENV!r} not in os.environ\n"
            f"pathlib.Path({str(marker.with_suffix('.tmp'))!r}).write_text(json.dumps("
            f"{{'pid':os.getpid(), 'parent':os.getppid(), 'baseline':os.environ.get({BASELINE_ENV!r})}}))\n"
            f"pathlib.Path({str(marker.with_suffix('.tmp'))!r}).replace({str(marker)!r})\n"
            "time.sleep(60)\n")
        executable.chmod(0o700)
        for mode in ("external", "remote", "herdr-local", "herdr-external", "herdr-remote", "herdr-status"):
            with self.subTest(mode=mode):
                marker.unlink(missing_ok=True)
                with mock.patch.object(host_k3s, "box_policy", return_value=None):
                    reservation = host_k3s.reserve(Config(), LaunchOptions(), self.workspace)
                env = dict(os.environ)
                env[host_k3s.ENV] = json.dumps([str(root), reservation[1]])
                env["AGENT_BOX_RUNTIME_CONFIG"] = str(runtime.session_runtime(external_config(), container=False))
                if mode.endswith("external"):
                    agent = "codex"
                    args = runtime.external_command([str(executable), "--model", "external-small"],
                                                    agent, "deepseek", container=False)
                elif mode.endswith("remote"):
                    agent = "claude"
                    config = Config()
                    config.agents.claude.remote_control = True
                    args = runtime.remote_control_command([str(executable), "--remote-control"],
                                                         agent, config, container=False)
                else:
                    from agent_box import mcode_bridge
                    agent, args = "mcode", mcode_bridge.command([str(executable)], {})
                master = slave = None
                if mode.startswith("herdr"):
                    master, slave = os.openpty()
                    env.update(TMUX_PANE="%7")
                    env[runtime.herdr.HELPERS_ENV] = "/bin/true"
                    if mode == "herdr-status":
                        args = ["--status-only", *args]
                    else:
                        env[runtime.herdr.RUN_ENV] = f"{agent}/" + "a" * 32
                    args = [*runtime.helper(False), "_herdr-pane", agent, *args]
                runner = self.start_host_session(*args, env=env, stdin=slave, stdout=slave, stderr=subprocess.DEVNULL)
                payload = None
                owner = None
                try:
                    deadline = time.monotonic() + 10
                    while not marker.exists() and runner.poll() is None and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertTrue(marker.exists())
                    payload = json.loads(marker.read_text())
                    with runtime.workspace_transition_lock(self.workspace):
                        owner = host_k3s.load(root)["owners"][reservation[1]]
                    self.assertIn(payload["pid"], [p["pid"] for p in owner.get("descendants", [])])
                    # Kill the immediate supervisor first. Closing a PTY can
                    # otherwise let it shut down the provider normally.
                    self.assertIn(payload["parent"], [p["pid"] for p in host_k3s.children(owner)])
                    os.kill(payload["parent"], signal.SIGKILL)
                    if payload["parent"] != owner["child"]["pid"] and host_k3s.alive(owner["child"]):
                        os.kill(owner["child"]["pid"], signal.SIGKILL)
                    runner.wait(timeout=5)
                    self.assertTrue(host_k3s.has_owners(root))
                    with self.assertRaisesRegex(AgentBoxError, "host sessions"):
                        host_k3s.refuse_owners(root)
                    host_k3s.stop(root)
                    self.assertFalse(host_k3s.has_owners(root))
                finally:
                    if runner.poll() is None:
                        runner.kill()
                        runner.wait(timeout=5)
                    if owner:
                        for child in host_k3s.children(owner):
                            if host_k3s.alive(child):
                                os.kill(child["pid"], signal.SIGTERM)
                    runner.communicate(timeout=5)
                    if master is not None:
                        os.close(master)
                        os.close(slave)
                    if payload and owner and payload["pid"] not in [p["pid"] for p in host_k3s.children(owner)]:
                        # A regression can leave the fixture process outside the ownership record.
                        try:
                            os.kill(payload["pid"], signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                    if payload and payload["baseline"] and Path(payload["baseline"]).exists():
                        shutil.rmtree(Path(payload["baseline"]).parent)

    def test_sigkill_before_child_registration_never_executes_the_agent(self):
        """An interrupted ownership handoff must leave no untracked agent using the API."""
        root = self.state.parent
        with mock.patch.object(host_k3s, "box_policy", return_value=None):
            reservation = host_k3s.reserve(Config(), LaunchOptions(), self.workspace)
        marker = self.workspace.host_root / "agent-started"
        child_record = self.workspace.host_root / "child.json"
        env = dict(os.environ)
        env[host_k3s.ENV] = json.dumps([str(root), reservation[1]])
        code = """
import json, os, signal, sys, time
from pathlib import Path
from agent_box import host_k3s
save = host_k3s.save
def interrupted_save(root, data):
    child = next(iter(data['owners'].values())).get('child')
    if child:
        Path(sys.argv[2]).write_text(json.dumps(child))
        deadline = time.monotonic() + .3
        while not Path(sys.argv[1]).exists() and time.monotonic() < deadline:
            time.sleep(.01)
        os.kill(os.getpid(), signal.SIGKILL)
    save(root, data)
host_k3s.save = interrupted_save
child_code = "from pathlib import Path; import time; Path(%r).write_text('started'); time.sleep(60)" % sys.argv[1]
host_k3s.run([sys.executable, '-c', child_code], dict(os.environ))
"""
        runner = self.start_fixture(code, str(marker), str(child_record), env=env)
        child = None
        try:
            self.assertEqual(runner.wait(timeout=10), -signal.SIGKILL)
            child = json.loads(child_record.read_text())
            deadline = time.monotonic() + 5
            while host_k3s.alive(child) and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertFalse(marker.exists(), "the agent executed before durable ownership")
            self.assertFalse(host_k3s.alive(child), "an untracked child survived the failed handoff")
            self.assertFalse(host_k3s.has_owners(root))
        finally:
            if runner.poll() is None:
                runner.kill()
                runner.wait(timeout=5)
            if child and host_k3s.alive(child):
                os.kill(child["pid"], signal.SIGTERM)

    def test_unsupported_topology_fails_before_podman_prerequisite_work(self):
        """Remote and nested requests cannot silently create a cluster elsewhere."""
        for nested, environment in ((True, {}), (False, {"CONTAINER_HOST": "ssh://test"}),
                                    (False, {"CONTAINER_CONNECTION": "test"})):
            with self.subTest(nested=nested, environment=environment), \
                 mock.patch.dict(os.environ, environment, clear=True), \
                 mock.patch.object(runtime, "inside_box", return_value=nested), \
                 mock.patch.object(runtime.host_podman, "problem") as require, \
                 self.assertRaises(AgentBoxError):
                host_k3s.local_podman()
            require.assert_not_called()

    def test_remote_config_and_rootful_podman_are_refused(self):
        """Environment variables alone do not describe the selected Podman service; a launch
        learns it from Podman refusing ``unshare`` to a remote client and to a rootful one."""
        for refusal in ('cannot use command "podman unshare" with the remote podman client',
                        "please use unshare with rootless"):
            def podman(*args):
                if args[0] == "--version":
                    return subprocess.CompletedProcess(args, 0, "podman version 5.0.0", "")
                return subprocess.CompletedProcess(args, 125, "", f"Error: {refusal}")
            with self.subTest(refusal=refusal), mock.patch.dict(os.environ, {}, clear=True), \
                 mock.patch.object(runtime.host_podman.os, "geteuid", return_value=1000), \
                 mock.patch.object(runtime.host_podman.shutil, "which", return_value="/usr/bin/podman"), \
                 mock.patch.object(runtime.host_podman, "_run", side_effect=podman), \
                 mock.patch.object(runtime.host_podman, "namespace_policy", return_value=None), \
                 mock.patch.object(runtime.host_podman, "helper_privileges", return_value=None), \
                 self.assertRaisesRegex(AgentBoxError, refusal):
                host_k3s.local_podman()

    def test_explicit_stop_can_retry_a_direct_host_agent_after_signal_denial(self):
        """A failed stop keeps the session registered until its verified owner exits."""
        root = self.state.parent
        with mock.patch.object(host_k3s, "box_policy", return_value=None):
            reservation = host_k3s.reserve(Config(), LaunchOptions(), self.workspace)
        marker = self.workspace.host_root / "started"
        env = dict(os.environ)
        env[host_k3s.ENV] = json.dumps([str(root), reservation[1]])
        code = "import pathlib,time; pathlib.Path(%r).write_text('ready'); time.sleep(60)" % str(marker)
        runner = self.start_host_session(sys.executable, "-c", code, env=env)
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(marker.exists())
            for operation in ("open_process", "send_signal"):
                with (self.subTest(operation=operation),
                      mock.patch.object(pidfd, operation, side_effect=PermissionError("denied")),
                      mock.patch.object(os, "kill") as kill,
                      self.assertRaisesRegex(AgentBoxError, "retry agent-box --host stop")):
                    host_k3s.stop(root)
                kill.assert_not_called()
                self.assertIsNone(runner.poll())
                self.assertTrue(host_k3s.has_owners(root))
            host_k3s.stop(root)
            runner.wait(timeout=5)
            self.assertFalse(host_k3s.has_owners(root))
        finally:
            if runner.poll() is None:
                runner.kill()
                runner.wait(timeout=5)

    def test_surviving_agent_retains_ownership_after_runner_sigkill(self):
        """A killed supervisor does not make its still-running child safe to clean up."""
        root = self.state.parent
        with mock.patch.object(host_k3s, "box_policy", return_value=None):
            reservation = host_k3s.reserve(Config(), LaunchOptions(), self.workspace)
        marker = self.workspace.host_root / "started"
        env = dict(os.environ)
        env[host_k3s.ENV] = json.dumps([str(root), reservation[1]])
        child_code = "import pathlib,time; pathlib.Path(%r).write_text('ready'); time.sleep(60)" % str(marker)
        runner = self.start_host_session(sys.executable, "-c", child_code, env=env)
        child = None
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and runner.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(marker.exists())
            with runtime.workspace_transition_lock(self.workspace):
                child = next(iter(host_k3s.load(root)["owners"].values()))["child"]
            runner.kill()
            runner.wait(timeout=5)
            self.assertTrue(host_k3s.has_owners(root))
            with self.assertRaisesRegex(AgentBoxError, "host sessions"):
                host_k3s.refuse_owners(root)
        finally:
            if runner.poll() is None:
                runner.terminate()
                runner.wait(timeout=5)
            if child and host_k3s.alive(child):
                os.kill(child["pid"], signal.SIGTERM)

