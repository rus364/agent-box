"""The k3s sidecar as seen from the box and the commands around it.

The box reaches its cluster only through pasta's loopback forward and a
read-only kubeconfig, so both belong to the box's identity: a recreated
sidecar publishes a new port and must recreate the box. A switched-off
cluster must leave the box exactly as it was and cost no Podman calls, and
the lifetime setting decides whether a cluster outlives its box.
"""
import io
import os
import tempfile
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from agent_box import nested_podman, cli, paths, runtime
from agent_box.config import Config
from agent_box.errors import AgentBoxError
from agent_box.launch_options import LaunchOptions
from agent_box.workspace import Workspace
from test_k3s import FakePodman
from test_runtime import IsolatedRuntimeTest
from test_workflow_session_storage import bind_checkout


def k3s_config(**settings) -> Config:
    config = Config()
    config.box.k3s.enabled = True
    for key, value in settings.items():
        setattr(config.box.k3s, key, value)
    return config


def setUpModule():
    """The fake Podman of these tests answers only the k3s module, while the host query is shared."""
    host = {"cgroupVersion": "v2", "cgroupControllers": ["cpuset", "cpu", "io", "memory", "pids"],
            "rootlessNetworkCmd": "pasta"}
    unittest.enterModuleContext(mock.patch.object(nested_podman, "host_info", return_value=host))


class K3sRuntimeTest(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        # Git is a stub in many of these tests, and the suite itself can run in a linked worktree.
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self._state_tmp.name)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "project"
        root.mkdir()
        self.enterContext(mock.patch.object(paths, "HOST_LOCK_ROOT", root.parent / "locks"))
        self.enterContext(mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", root.parent / "private"))
        self.workspace = Workspace(root, root)
        self.state = runtime.k3s_state_dir(runtime.workspace_runtime_state(self.workspace))

    def record_box(self, config):
        """Use the actual persisted policy produced for a newly created workspace box."""
        with mock.patch.object(runtime.k3s, "api_port", return_value=41234):
            spec = runtime.workspace_container_spec(self.workspace, [], Path.cwd(), config)
        spec.runtime_state.root.mkdir(parents=True, exist_ok=True)
        runtime.atomic_write_json(runtime.box_policy_path(spec.runtime_state.root),
                                  runtime.workspace_box_policy(spec), 0o600)


class BoxIdentityTests(K3sRuntimeTest):
    def spec(self, config, port=41234):
        with mock.patch.object(runtime.k3s, "api_port", return_value=port):
            return runtime.workspace_container_spec(self.workspace, [], Path.cwd(), config)

    def test_the_box_reaches_the_cluster_through_loopback_and_a_read_only_kubeconfig(self):
        argv = self.spec(k3s_config()).create_argv
        self.assertIn("--network=pasta:-T,41234", argv)
        self.assertIn(f"--env=KUBECONFIG={runtime.HOST_HOME / '.kube/k3s.yaml'}", argv)
        self.assertIn(f"type=bind,src={self.state},dst={self.state},ro=true", argv)

    def test_a_switched_off_cluster_leaves_the_box_untouched_and_asks_podman_nothing(self):
        with mock.patch.object(runtime.k3s, "api_port") as port:
            argv = runtime.workspace_container_spec(self.workspace, [], Path.cwd(), Config()).create_argv
        port.assert_not_called()
        self.assertFalse(any("pasta" in arg or "KUBECONFIG" in arg or str(self.state) in arg for arg in argv))

    def test_a_new_sidecar_port_recreates_the_box(self):
        """A box still forwarding the old port would hold a dead kubeconfig."""
        original = self.spec(k3s_config(), 41234)
        recreated = self.spec(k3s_config(), 41235)
        self.assertNotEqual(original.base_config_hash, recreated.base_config_hash)
        self.assertEqual(original.recovery_config_hash, recreated.recovery_config_hash)
        different = k3s_config()
        different.box.network.host_ports = ["5432:15432"]
        self.assertNotEqual(original.recovery_config_hash, self.spec(different, 41235).recovery_config_hash)

    def test_lifetime_and_readiness_settings_do_not_recreate_the_box(self):
        self.assertEqual(self.spec(k3s_config()).base_config_hash,
                         self.spec(k3s_config(lifetime="box", ready_timeout=900)).base_config_hash)


class LaunchPreflightTests(K3sRuntimeTest):
    def test_unsupported_network_or_k3s_refuses_before_build_browser_and_integrations(self):
        """Exercise CLI dispatch too, since a pending package update can write integrations."""
        self.enterContext(mock.patch("agent_box.project_config.load", return_value={}))
        self.enterContext(mock.patch("agent_box.external_launch.selected_model"))
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace))
        self.enterContext(mock.patch.object(runtime, "inspect_workspace_container", return_value=None))
        for provider in ([], ["ext", "example"]):
            for cluster, backend, error in ((False, "other", "pasta"), (True, "other", "pasta"),
                                            (True, "pasta", "missing cgroup"),
                                            (True, "pasta", "manifests is not a directory")):
                config = k3s_config() if cluster else Config()
                config.box.browser.enabled = True
                if not cluster:
                    config.box.network.host_ports = ["5432:15432"]
                if "manifests" in error:
                    config.box.k3s.manifests = "deploy/missing"
                with (self.subTest(provider=provider, cluster=cluster, backend=backend),
                      mock.patch("sys.argv", ["agent-box", *provider, "codex"]),
                      mock.patch("agent_box.upgrades.before_launch") as refresh,
                      mock.patch.object(runtime, "launch_config", return_value=config),
                      mock.patch.object(runtime.nested_podman, "host_info", return_value={"rootlessNetworkCmd": backend}),
                      mock.patch.object(runtime.k3s, "check_host",
                                        side_effect=AgentBoxError(error) if error == "missing cgroup" else None),
                      mock.patch.object(runtime, "prepare_repository_guidance") as guidance,
                      mock.patch.object(runtime, "ensure_workspace_image", return_value="fixture") as image,
                      mock.patch.object(runtime, "desktop_launch", return_value=None) as desktop,
                      mock.patch.object(runtime, "browser_session", return_value=self.state.parent / "browser") as session,
                      mock.patch.object(runtime.browser, "prepare") as prepare,
                      mock.patch.object(runtime.k3s, "_podman", return_value=runtime.subprocess.CompletedProcess(
                          [], 1, "", "absent")),
                      redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as status):
                    cli.main()
                self.assertEqual(status.exception.code, 1)
                self.assertIn(error, err.getvalue())
                for mutation in (refresh, guidance, image, desktop, session, prepare):
                    mutation.assert_not_called()
                self.assertFalse(runtime.TOOLS_REFRESH_FILE.exists())
                self.assertFalse(runtime.CLAUDE_HOME.exists())

    def test_conflicting_mounts_refuse_before_integrations(self):
        """Bind conflicts are known from the configuration, so an update must not be applied first."""
        from agent_box.launch_options import LaunchOptions
        shared = k3s_config()
        shared.credentials.kubernetes.enabled = True
        shared.credentials.kubernetes.files = ["k3s.yaml"]
        bind_checkout(self.workspace.host_root)
        bound = Config()
        bound.workflow.enabled = True
        inside = mock.patch.object(runtime, "WORKFLOW_STATE", self.workspace.host_root / "workflow")
        cases = ((shared, LaunchOptions(), nullcontext(), "share ~/.kube/k3s.yaml"),
                 (Config(), LaunchOptions(mounts=[str(paths.CONFIG_ROOT)]), nullcontext(), "mount"),
                 (bound, LaunchOptions(), inside, "outside the checkout"))
        paths.CONFIG_ROOT.mkdir(parents=True, exist_ok=True)
        for config, options, layout, error in cases:
            refresh = mock.Mock()
            with (self.subTest(error=error), layout,
                  mock.patch.object(runtime.host_podman, "require"),
                  mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace),
                  mock.patch.object(runtime, "launch_config", return_value=config),
                  mock.patch.object(runtime, "prepare_network"),
                  mock.patch.object(runtime.k3s, "check_start"),
                  mock.patch.object(runtime.host_k3s, "kept_api_port", return_value=None),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
                  mock.patch.object(runtime, "prepare_repository_guidance") as guidance,
                  self.assertRaisesRegex(AgentBoxError, error)):
                runtime.runtime_main(["codex"], runtime.PACKAGE_ROOT, options, before_launch=refresh)
            refresh.assert_not_called()
            guidance.assert_not_called()

    def test_successful_box_checks_run_the_package_hook_once_before_launch(self):
        """A pending upgrade still runs after both checks and before workspace preparation."""
        events = []
        with (mock.patch("sys.argv", ["agent-box", "claude"]),
              mock.patch("agent_box.project_config.load", return_value={}),
              mock.patch("agent_box.upgrades.before_launch", side_effect=lambda: events.append("apply")),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "launch_config", return_value=k3s_config()),
              mock.patch.object(runtime, "prepare_network", side_effect=lambda _: events.append("network")),
              mock.patch.object(runtime.k3s, "check_start", side_effect=lambda *_: events.append("k3s")),
              mock.patch.object(runtime.host_k3s, "kept_api_port", return_value=None),
              mock.patch.object(runtime, "prepare_repository_guidance", side_effect=SystemExit(0)),
              self.assertRaises(SystemExit) as status):
            cli.main()
        self.assertEqual(status.exception.code, 0)
        self.assertEqual(events, ["network", "k3s", "apply"])

    def test_information_commands_do_not_pull_missing_workspace_or_cluster_images(self):
        """A cold box must not turn a local query into an implicit image download."""
        for args in (["doctor"], ["codex", "--help"], ["claude", "--version"]):
            with (self.subTest(args=args),
                  mock.patch.object(runtime.host_podman, "require"),
                  mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace),
                  mock.patch.object(runtime, "launch_config", return_value=k3s_config()),
                  mock.patch.object(runtime.nested_podman, "host_info", return_value={"rootlessNetworkCmd": "pasta"}),
                  mock.patch.object(runtime.k3s, "check_host"),
                  mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
                  mock.patch.object(runtime, "ensure_workspace_image", return_value="fixture") as image,
                  mock.patch.object(runtime.k3s, "_podman", return_value=runtime.subprocess.CompletedProcess(
                      [], 1, "", "absent")) as podman,
                  self.assertRaisesRegex(AgentBoxError, "agent-box build")):
                runtime.runtime_main(args, runtime.PACKAGE_ROOT)
            self.assertFalse(image.call_args.kwargs["allow_pull"])
            self.assertNotIn("pull", [call.args[0] for call in podman.call_args_list])


class PrepareTests(K3sRuntimeTest):
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(runtime.k3s, "check_replacement", return_value=None))

    def prepare(self, *, box_running):
        box = {"State": {"Status": "running"}} if box_running else None
        with mock.patch.object(runtime, "workspace_transition_lock", return_value=nullcontext()), \
                mock.patch.object(runtime, "inspect_workspace_container", return_value=box), \
                mock.patch.object(runtime.k3s, "ensure") as ensure:
            runtime.prepare_k3s(k3s_config(), self.workspace, runtime.workspace_runtime_state(self.workspace))
        return ensure

    def test_creation_race_never_reconfigures_the_cluster_of_the_winning_box(self):
        """Matching settings still belong to another box's creation policy."""
        with mock.patch.object(runtime, "workspace_transition_lock", return_value=nullcontext()), \
             mock.patch.object(runtime, "inspect_workspace_container", return_value={"State": {"Status": "running"}}), \
             mock.patch.object(runtime.k3s, "ensure") as ensure, \
             self.assertRaisesRegex(runtime.LaunchRaced, "appeared"):
            runtime.prepare_k3s(k3s_config(), self.workspace, runtime.workspace_runtime_state(self.workspace))
        ensure.assert_not_called()

    def test_a_box_bound_cluster_left_by_a_box_that_ended_on_its_own_restarts_clean(self):
        """With persistent_data off the new box would otherwise inherit the old cluster."""
        self.state.mkdir(parents=True)
        exited = {"State": {"Status": "exited"}}
        for lifetime, box, stops in (("box", None, 1), ("box", exited, 1), ("persistent", None, 0)):
            with self.subTest(lifetime=lifetime, box=box), \
                    mock.patch.object(runtime, "workspace_transition_lock", return_value=nullcontext()), \
                    mock.patch.object(runtime, "inspect_workspace_container", return_value=box), \
                    mock.patch.multiple(runtime.k3s, ensure=mock.DEFAULT, stop=mock.DEFAULT) as sidecar, \
                    redirect_stderr(io.StringIO()):
                runtime.prepare_k3s(k3s_config(lifetime=lifetime, persistent_data=False), self.workspace,
                                    runtime.workspace_runtime_state(self.workspace))
            self.assertEqual(sidecar["stop"].call_count, stops)
            sidecar["ensure"].assert_called_once()

    def test_cluster_settings_apply_when_no_box_runs(self):
        self.prepare(box_running=False).assert_called_once()

    def test_retry_after_incomplete_box_start_discards_disposable_cluster_first(self):
        """A container created but never started must not keep a previous disposable cluster."""
        self.state.mkdir(parents=True)
        self.record_box(k3s_config(lifetime="box", persistent_data=False))
        config = k3s_config(lifetime="box", persistent_data=True)
        for state in ("created", "initialized"):
            box = {"State": {"Status": state}}
            with self.subTest(state=state), \
                 mock.patch.object(runtime, "inspect_workspace_container", return_value=box), \
                 mock.patch.multiple(runtime.k3s, ensure=mock.DEFAULT, stop=mock.DEFAULT) as sidecar, \
                 redirect_stderr(io.StringIO()):
                sidecar["stop"].return_value = True
                events = mock.Mock()
                events.attach_mock(sidecar["stop"], "stop")
                events.attach_mock(sidecar["ensure"], "ensure")
                runtime.prepare_k3s(config, self.workspace, runtime.workspace_runtime_state(self.workspace))
                self.assertEqual([call[0] for call in events.mock_calls], ["stop", "ensure"])
                self.assertFalse(sidecar["stop"].call_args.args[1].persistent_data)
                self.assertTrue(sidecar["ensure"].call_args.args[1].persistent_data)


class NestedHostLaunchTests(K3sRuntimeTest):
    def test_saved_k3s_is_skipped_in_an_unmanaged_container_unless_asked_for(self):
        """A saved switch is not a request about this container; an explicit --k3s is."""
        missing = Path(self._state_tmp.name) / "no-keeper"
        for options, warned in ((LaunchOptions(host=True), True),
                                (LaunchOptions(host=True, overrides={"k3s": True}), False)):
            config = k3s_config()
            with (self.subTest(warned=warned), mock.patch.object(runtime, "inside_box", return_value=True),
                  mock.patch.object(runtime, "KEEPER_PATH", missing),
                  mock.patch.object(runtime, "launch_config", return_value=config),
                  mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace),
                  mock.patch.object(runtime.shutil, "which", return_value=None),
                  mock.patch.object(runtime, "warn") as warn):
                with self.assertRaisesRegex(AgentBoxError, "not found on PATH" if warned else "Drop --k3s"):
                    runtime.host_main("claude", [], options)
            self.assertEqual(config.box.k3s.enabled, not warned)
            self.assertEqual(any("starting without it" in str(call) for call in warn.call_args_list), warned)


class CreationCheckTests(K3sRuntimeTest):
    """An ``agent-box stop`` between preparing the sidecar and creating the box
    must not leave a box forwarding to a cluster that is gone."""

    def confirm(self, *, status="running", port=41234, config=None, start=None, changed=False):
        config = config or k3s_config()
        with mock.patch.object(runtime.k3s, "api_port", return_value=41234):
            spec = runtime.workspace_container_spec(self.workspace, [], Path.cwd(), config, cluster_start=start)
        recipe = runtime.k3s.spec_hash(spec.workspace_id, config.box.k3s, self.state, self.workspace.host_root)
        sidecar = {"Id": "cluster", "State": {"Status": status, "StartedAt": "now"},
                   "Config": {"Labels": {runtime.k3s.SPEC_LABEL: "different" if changed else recipe}}} if status else None
        with mock.patch.multiple(runtime.k3s, inspect=mock.Mock(return_value=sidecar),
                                 api_port=mock.Mock(return_value=port)):
            runtime.confirm_k3s(spec)

    def test_replacement_cannot_hide_behind_host_network_or_a_reused_api_port(self):
        """The host mode omits the forward and pasta can reuse it after a restart."""
        config = k3s_config()
        for network in ("host", config.box.network.mode):
            config.box.network.mode = network
            with self.subTest(network=network), self.assertRaises(runtime.LaunchRaced):
                self.confirm(config=config, changed=True)
            for instance in (("cluster", "earlier"), ("other", "now")):
                with (self.subTest(network=network, instance=instance),
                      self.assertRaises(runtime.LaunchRaced)):
                    self.confirm(config=config, start=runtime.k3s.PreparedCluster(instance, False, True))
            self.confirm(config=config, start=runtime.k3s.PreparedCluster(("cluster", "now"), False, True))

    def test_a_concurrent_promotion_blocks_a_prepared_disposable_box(self):
        """The same sidecar port does not prove that storage is still disposable."""
        with self.assertRaisesRegex(AgentBoxError, "retained"):
            self.confirm(config=k3s_config(persistent_data=False))

    def test_the_prepared_cluster_is_accepted(self):
        self.confirm()

    def test_a_stopped_removed_or_recreated_cluster_refuses_the_box(self):
        for status, port in (("exited", 41234), (None, 41234), ("running", 41235)):
            with self.subTest(status=status, port=port), self.assertRaises(runtime.LaunchRaced):
                self.confirm(status=status, port=port)

    def test_a_switched_off_cluster_asks_podman_nothing(self):
        with mock.patch.object(runtime.k3s, "inspect") as inspect:
            runtime.confirm_k3s(runtime.workspace_container_spec(self.workspace, [], Path.cwd(), Config()))
        inspect.assert_not_called()


class ReleaseTests(K3sRuntimeTest):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.multiple(runtime.k3s, stop=mock.Mock(return_value=True))
        patcher.start()
        self.addCleanup(patcher.stop)

    def release(self, config, *, box=None):
        with mock.patch.object(runtime, "inspect_workspace_container", return_value=box), \
                redirect_stderr(io.StringIO()):
            runtime.release_k3s(self.workspace, config)

    def test_gone_container_uses_recorded_lifetime_and_retention_without_host_history(self):
        """Attach cleanup must protect container-first data after saved defaults change."""
        self.state.mkdir(parents=True)
        self.record_box(k3s_config(lifetime="persistent", persistent_data=True))
        self.release(k3s_config(lifetime="box", persistent_data=False))
        runtime.k3s.stop.assert_not_called()

    def test_unreadable_container_policy_cannot_authorize_automatic_disposal(self):
        """Damaged or future records preserve data until the owner repairs or removes it."""
        self.state.mkdir(parents=True)
        (self.state.parent / "box-test.json").write_text('{"format_version":999}')
        self.release(k3s_config(lifetime="box", persistent_data=False))
        runtime.k3s.stop.assert_not_called()

    def started_once(self):
        self.state.mkdir(parents=True)
        (self.state / "kubeconfig").write_text("x")

    def test_a_workspace_that_never_ran_a_cluster_costs_no_podman_call(self):
        with mock.patch.object(runtime, "inspect_workspace_container") as inspect:
            runtime.release_k3s(self.workspace, Config())
        inspect.assert_not_called()
        runtime.k3s.stop.assert_not_called()

    def test_a_persistent_cluster_outlives_its_box(self):
        self.started_once()
        self.release(k3s_config())
        runtime.k3s.stop.assert_not_called()

    def test_a_box_bound_cluster_stops_once_the_box_is_gone(self):
        self.started_once()
        self.release(k3s_config(lifetime="box"), box={"State": {"Status": "running"}})
        runtime.k3s.stop.assert_not_called()
        self.release(k3s_config(lifetime="box"))
        runtime.k3s.stop.assert_called_once()

    def test_an_exited_box_left_by_a_reboot_does_not_hold_a_box_bound_cluster(self):
        self.started_once()
        self.release(k3s_config(lifetime="box"), box={"State": {"Status": "exited"}})
        runtime.k3s.stop.assert_called_once()

    def test_paused_or_transitioning_workspace_still_owns_its_disposable_cluster(self):
        """A failed attach cannot authorize removal of a paused box's cluster volume."""
        self.started_once()
        for status in ("paused", "stopping", "restarting", None):
            with self.subTest(status=status):
                self.release(k3s_config(lifetime="box", persistent_data=False),
                             box={"State": {"Status": status}})
        runtime.k3s.stop.assert_not_called()

    def test_a_start_that_timed_out_still_stops_once_switched_off(self):
        """A readiness timeout leaves a running sidecar and no kubeconfig."""
        self.state.mkdir(parents=True)
        self.release(Config())
        runtime.k3s.stop.assert_called_once()

    def test_a_cluster_switched_off_stops_before_a_new_box_but_keeps_its_data(self):
        """Even a throwaway cluster: switching it off is not asking for its data to go."""
        self.started_once()
        config = Config()
        config.box.k3s.persistent_data = False
        self.release(config)
        settings = runtime.k3s.stop.call_args.args[1]
        self.assertTrue(settings.persistent_data)


class StopCommandTests(K3sRuntimeTest):
    def setUp(self):
        super().setUp()
        self.podman = FakePodman()
        self.podman.owner = self.state.parent.name
        for patch in (
            mock.patch.object(runtime.host_podman, "require"),
            mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace),
            mock.patch.object(runtime, "workspace_transition_lock", return_value=nullcontext()),
            mock.patch.object(runtime, "inspect_workspace_container", return_value=None),
            mock.patch.object(runtime.k3s, "_podman", side_effect=lambda *args, **kw: self.podman(["podman", *args], **kw)),
            mock.patch.object(runtime.k3s, "stop", return_value=True),
            mock.patch.object(runtime.k3s, "remove", wraps=runtime.k3s.remove),
            # stop also deletes disposable nested Podman data; none exists here.
            mock.patch.object(runtime, "_nested_podman_volume_owner", return_value=None),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def stop(self, *args, config=None):
        with mock.patch.object(runtime, "effective_config", return_value=config or Config()), \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(runtime.stop_main(list(args)), 0)
        return err.getvalue()

    def test_browser_failure_reports_failure_after_box_links_and_cluster_cleanup(self):
        """An optional browser must not strand the workspace or its other services."""
        self.state.mkdir(parents=True)
        browser_dir = self.state.parent / "browser"
        browser_dir.mkdir()
        box = {"State": {"Status": "running"}}
        failures = (AgentBoxError("cannot list browsers"), OSError("browser error"),
                    runtime.subprocess.TimeoutExpired("podman", 20))
        for current, error in zip((box, None, box), failures):
            with (self.subTest(current=current, error=error),
                  mock.patch.object(runtime, "inspect_workspace_container", side_effect=[current, None]),
                  mock.patch.object(runtime, "tmux_sessions", return_value=[]),
                  mock.patch.object(runtime.browser, "stop", side_effect=error),
                  mock.patch.object(runtime.subprocess, "run", return_value=mock.Mock(returncode=0)) as remove,
                  mock.patch.object(runtime.links, "stop") as links,
                  mock.patch.object(runtime, "effective_config", return_value=k3s_config()),
                  redirect_stderr(io.StringIO()) as err):
                runtime.k3s.stop.reset_mock()
                self.assertEqual(runtime.stop_main([]), 1)
                if current:
                    self.assertIn(["podman", "rm", "-f", runtime.workspace_container_name(self.workspace)],
                                  [call.args[0] for call in remove.call_args_list])
                links.assert_called_once_with(self.state.parent.name)
                runtime.k3s.stop.assert_called_once()
                self.assertIn("browser", err.getvalue())
                self.assertTrue(browser_dir.exists(), "a retry must rediscover the browser")

    def test_broker_timeout_reports_incomplete_stop_after_cluster_cleanup(self):
        """A broker that outlives its box leaves host policy behind until another stop."""
        self.state.mkdir(parents=True)
        with (mock.patch.object(runtime.links, "stop", side_effect=ValueError("broker did not stop")),
              mock.patch.object(runtime, "effective_config", return_value=k3s_config()),
              redirect_stderr(io.StringIO()) as err):
            self.assertEqual(runtime.stop_main([]), 1)
        runtime.k3s.stop.assert_called_once()
        self.assertIn("broker did not stop", err.getvalue())
        self.assertIn("agent-box stop", err.getvalue())

    def test_unconfirmed_box_removal_still_protects_the_cluster(self):
        """A browser error does not authorize dismantling a box that might be live."""
        self.state.mkdir(parents=True)
        (self.state.parent / "browser").mkdir()
        with (mock.patch.object(runtime, "inspect_workspace_container", return_value={"State": {"Status": "exited"}}),
              mock.patch.object(runtime.browser, "stop", side_effect=AgentBoxError("cannot list browsers")),
              mock.patch.object(runtime.subprocess, "run", return_value=mock.Mock(returncode=0)),
              mock.patch.object(runtime.links, "stop") as links,
              mock.patch.object(runtime, "effective_config", return_value=k3s_config()),
              self.assertRaisesRegex(AgentBoxError, "still exists")):
            runtime.stop_main([])
        links.assert_not_called()
        runtime.k3s.stop.assert_not_called()

    def test_stop_stops_the_cluster_whatever_its_lifetime_and_keeps_its_data(self):
        self.state.mkdir(parents=True)
        output = self.stop(config=k3s_config())
        runtime.k3s.stop.assert_called_once()
        runtime.k3s.remove.assert_not_called()
        self.assertIn("stopped the k3s cluster", output)

    def test_stop_uses_container_creation_retention_without_host_history(self):
        """Changing defaults cannot change what ordinary stop keeps or discards."""
        self.state.mkdir(parents=True)
        for keep in (True, False):
            with self.subTest(keep=keep):
                for policy in self.state.parent.glob("box-*.json"):
                    policy.unlink()
                self.record_box(k3s_config(persistent_data=keep))
                with mock.patch.object(runtime, "inspect_workspace_container",
                                       return_value={"State": {"Status": "running"}}), \
                     mock.patch.object(runtime, "tmux_sessions", return_value=[]), \
                     mock.patch.object(runtime, "remove_workspace_container_then_confirm_absent"):
                    self.stop(config=k3s_config(persistent_data=not keep))
                self.assertEqual(runtime.k3s.stop.call_args.args[1].persistent_data, keep)

    def test_stop_preserves_data_when_container_creation_policy_is_unreadable(self):
        """Explicit stop may stop an idle cluster, but a broken policy cannot delete its data."""
        self.state.mkdir(parents=True)
        (self.state.parent / "box-test.json").write_text('{"format_version":999}')
        self.stop(config=k3s_config(persistent_data=False))
        self.assertTrue(runtime.k3s.stop.call_args.args[1].persistent_data)

    def test_a_workspace_that_never_ran_a_cluster_asks_podman_nothing_about_one(self):
        self.stop()
        runtime.k3s.stop.assert_not_called()

    def test_cluster_data_does_not_claim_a_deletion_when_nothing_existed(self):
        """Running stop twice should report the deletion only once."""
        output = self.stop("--cluster-data")
        self.assertIn("no k3s cluster or data", output)
        self.assertNotIn("removed", output)

    def test_cluster_data_reports_managed_files_left_without_podman_resources(self):
        """A partial removal can leave only credentials, mirrors or interrupted writes."""
        for filename, label in (("kubeconfig", "kubeconfig"), ("registries.yaml", "registries.yaml"),
                                (".agent-box.tmp.abcd1234", "temporary")):
            with self.subTest(filename=filename):
                self.state.mkdir(parents=True)
                (self.state / filename).write_text("managed")
                output = self.stop("--cluster-data")
                self.assertIn(f"removed k3s {label}", output)
                self.assertNotIn("no k3s cluster or data", output)
                self.assertFalse(self.state.exists())
                self.assertIn("no k3s cluster or data", self.stop("--cluster-data"))

    def test_cluster_data_reports_only_the_resources_left_after_an_interruption(self):
        """Cleaning up a leftover network cannot imply deletion of a data volume."""
        name = runtime.k3s.name(self.state.parent.name)
        for resources, description in ((self.podman.networks, "network"), (self.podman.volumes, "data volume")):
            with self.subTest(resource=description):
                resources.add(name)
                output = self.stop("--cluster-data")
                self.assertIn(f"removed k3s {description} for {name}", output)
                self.assertFalse(resources)

    def test_cluster_data_deletes_the_cluster_even_without_a_box(self):
        """An ended workspace can still own a complete, running cluster."""
        runtime.k3s.ensure(self.podman.owner, k3s_config().box.k3s, self.state, self.workspace.host_root)
        output = self.stop("--cluster-data")
        runtime.k3s.remove.assert_called_once()
        self.assertTrue(runtime.k3s.remove.call_args.kwargs["data"])
        self.assertIn("removed k3s container, network, data volume", output)
        self.assertFalse(self.state.exists())

    def test_an_unknown_argument_is_refused(self):
        with self.assertRaisesRegex(AgentBoxError, "--cluster-data"):
            runtime.stop_main(["--everything"])


class BuildAndWarningTests(K3sRuntimeTest):
    def test_build_fetches_the_sidecar_image_only_when_the_cluster_is_on(self):
        """Inside a box the cluster belongs to the outer box, so the image would be dead weight."""
        for config, inside, pulls in ((Config(), False, 0), (k3s_config(), False, 1), (k3s_config(), True, 0)):
            with self.subTest(pulls=pulls, inside=inside), \
                    mock.patch.object(runtime, "inside_box", return_value=inside), \
                    mock.patch.object(runtime.image_build, "build", return_value=(0, "image-id")), \
                    mock.patch.object(runtime, "detect_host_identity"), \
                    mock.patch.object(runtime, "nested_podman_build_args", return_value=[]), \
                    mock.patch.object(runtime.k3s, "pull") as pull:
                self.assertEqual(runtime.build_image(runtime.PACKAGE_ROOT, False, False, config=config), 0)
            self.assertEqual(pull.call_count, pulls)

    def test_a_cluster_without_kubectl_in_the_image_is_reported(self):
        config = k3s_config()
        config.box.tools.groups["kubernetes"] = False
        self.assertEqual(len(runtime.k3s_warnings(config)), 1)
        self.assertEqual(runtime.k3s_warnings(k3s_config()), [])

    def test_config_show_carries_the_warning(self):
        """``config show`` is where a user checks a setting before launching."""
        config = k3s_config()
        config.box.tools.groups["kubernetes"] = False
        with mock.patch.object(cli, "effective_config", return_value=config), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            cli.config_show()
        self.assertIn("no kubectl or helm", err.getvalue())


class HostModeTests(K3sRuntimeTest):
    def test_version_queries_preserve_the_host_environment_without_a_cluster(self):
        """A version query is not an agent session and needs no cluster.

        The user's KUBECONFIG, or its absence, reaches the agent unchanged; the
        suite may itself run inside a box whose session sets one.
        """
        for agent, kubeconfig in (("claude", None), ("codex", None), ("claude", "/home/user/.kube/config")):
            environ = {name: value for name, value in os.environ.items() if name != "KUBECONFIG"}
            if kubeconfig:
                environ["KUBECONFIG"] = kubeconfig
            with self.subTest(agent=agent, kubeconfig=kubeconfig), \
                    mock.patch.dict(os.environ, environ, clear=True), \
                    mock.patch.object(runtime.shutil, "which", return_value=f"/usr/bin/{agent}"), \
                    mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace), \
                    mock.patch.object(runtime, "load_config", return_value=k3s_config()), \
                    mock.patch.object(runtime.claude_settings, "reconcile_claude_settings"), \
                    mock.patch.multiple(runtime.k3s, ensure=mock.DEFAULT, stop=mock.DEFAULT,
                                        api_port=mock.DEFAULT) as sidecar, \
                    mock.patch.object(runtime.subprocess, "call", return_value=0) as call, \
                    redirect_stderr(io.StringIO()) as err:
                runtime.host_main(agent, ["--version"])
            self.assertEqual([m.call_count for m in sidecar.values()], [0, 0, 0])
            # Compare the one variable: the whole environment would print its secrets on failure.
            self.assertEqual(call.call_args.kwargs["env"].get("KUBECONFIG"), kubeconfig)
            self.assertEqual(err.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
