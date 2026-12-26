"""The k3s sidecar: its configuration, and how agent-box keeps one cluster per workspace.

The cluster holds the user's deployments and volumes across sessions, so the
lifecycle's promises are the point: a changed definition recreates the
container but never its data, stopping keeps data unless the user chose a
throwaway cluster, and removing what is already gone is not an error. The
box reaches the API only through the rendered kubeconfig, so that file has to
point at the published loopback port and stay private.
"""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest import mock

from agent_box import k3s, nested_podman, paths, runtime
from agent_box.config import BoxConfig, Config, K3sConfig, load_config, save_config
from agent_box.errors import AgentBoxError

WID = "0123456789abcdef"
STATE, ROOT = Path("/state/k3s"), Path("/project")
NAME = f"agent-box-k3s-{WID}"
KUBECONFIG = """apiVersion: v1
clusters:
- cluster:
    certificate-authority-data: Q0E=
    server: https://127.0.0.1:6443
  name: default
contexts:
- context:
    cluster: default
    user: default
  name: default
current-context: default
kind: Config
users:
- name: default
  user:
    client-certificate-data: Q0VSVA==
"""


class FakePodman:
    """Just enough Podman state for the sidecar lifecycle."""

    def __init__(self, *, ready=True, dies=False):
        self.container = None  # {"running": bool, "spec": str}
        self.networks, self.volumes = set(), set()
        # The rancher/k3s image declares VOLUME paths beside the data volume.
        self.anonymous = set()
        self.ready, self.dies = ready, dies
        self.calls = []
        self.controllers = ["cpuset", "cpu", "io", "memory", "pids"]
        self.owner = WID  # the io.agent-box.k3s label of every existing object
        self.disposable = ""
        self.broken = False
        self.probe_hangs = False
        self.probe_timeouts = []
        self.inspect_timeouts = []

    def __call__(self, argv, **_):
        assert argv[0] == "podman"
        args = argv[1:]
        self.calls.append(args)
        ok = lambda out="": CompletedProcess(argv, 0, out, "")  # noqa: E731
        fail = CompletedProcess(argv, 1, "", "no such object")
        if self.broken:
            return CompletedProcess(argv, 125, "", "cannot connect to Podman")
        match args:
            case ["container", "exists", _]:
                self.inspect_timeouts.append(_.get("timeout"))
                return ok() if self.container is not None else fail
            case ["container", "inspect", _]:
                return ok(json.dumps([{"Id": "sidecar", "State": {"StartedAt": self.container.get("started", "now"),
                                       "Status": "running" if self.container["running"] else "exited"},
                                       "Config": {"Labels": {k3s.LABEL: self.owner,
                                                             k3s.SPEC_LABEL: self.container["spec"]}}}]))
            case ["volume", "inspect", fmt, _] if k3s.DISPOSABLE_LABEL in fmt:
                return ok(self.disposable)
            case [("network" | "volume"), "inspect", _, _]:
                return ok(self.owner + "\n")
            case ["info", _]:
                return ok(json.dumps({"host": {"security": {"rootless": True}, "cgroupVersion": "v2", "cgroupControllers": self.controllers}}))
            case ["image", "exists", _]:
                return ok()
            case [("network" | "volume") as kind, "exists", resource]:
                return ok() if resource in getattr(self, kind + "s") else fail
            case [("network" | "volume") as kind, "create", *flags, resource]:
                if kind == "volume":
                    self.disposable = next((f.split("=", 2)[2] for f in flags
                                            if f.startswith(f"--label={k3s.DISPOSABLE_LABEL}=")), "")
                getattr(self, kind + "s").add(resource)
                return ok()
            case [("network" | "volume") as kind, "rm", resource]:
                getattr(self, kind + "s").discard(resource)
                return ok()
            case ["create", *rest]:
                spec = next(a.split("=", 2)[2] for a in rest if a.startswith(f"--label={k3s.SPEC_LABEL}="))
                own = {f"{spec}-{path}" for path in ("log", "cni", "kubelet")}
                self.container = {"running": False, "spec": spec, "anonymous": own}
                self.anonymous |= own
                return ok()
            case ["start", _]:
                self.container["running"] = not self.dies
                return ok()
            case ["stop", *_]:
                self.container["running"] = False
                return ok()
            case ["rm", *flags, _]:
                # Like Podman, --volumes takes only this container's own volumes.
                if "--volumes" in flags:
                    self.anonymous -= self.container["anonymous"]
                self.container = None
                return ok()
            case ["exec", _, "kubectl", "get", "nodes", *_]:
                self.probe_timeouts.append(_["timeout"])
                if self.probe_hangs:
                    raise k3s.subprocess.TimeoutExpired(argv, _["timeout"])
                return ok("True" if self.ready else "False")
            case ["exec", _, "kubectl", "get", "--raw=/readyz"]:
                return ok("ok")
            case ["exec", _, "cat", _]:
                return ok(KUBECONFIG)
            case [("ps" | "network" | "volume"), *_] if any(a.startswith("--filter=label=") for a in args):
                names = [NAME] if self.container else []
                return ok("\n".join(sorted({*names, *self.networks, *self.volumes})))
            case ["port", *_]:
                return ok("127.0.0.1:41234\n")
            case ["logs", *_]:
                return ok("E0923 kubelet failed: open /dev/kmsg\n")
        raise AssertionError(f"unexpected podman call {args}")

    def did(self, *prefix):
        return [call for call in self.calls if tuple(call[:len(prefix)]) == prefix]


class SidecarTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "k3s"
        self.root = Path(tmp.name) / "project"
        self.root.mkdir()
        self.enterContext(mock.patch.object(paths, "HOST_LOCK_ROOT", self.root.parent / "locks"))
        self.enterContext(mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", self.root.parent / "private"))
        self.podman = FakePodman()
        for query in (nested_podman.host_info, k3s._host_info):
            query.cache_clear()
            self.addCleanup(query.cache_clear)
        patcher = mock.patch.object(k3s.subprocess, "run", side_effect=lambda *a, **k: self.podman(*a, **k))
        patcher.start()
        self.addCleanup(patcher.stop)
        sleep = mock.patch.object(k3s.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)


class ConfigTests(unittest.TestCase):
    def test_the_cluster_is_off_by_default_and_a_saved_file_stays_sparse(self):
        """The agent becomes cluster-admin, so the cluster must be asked for."""
        self.assertFalse(Config().box.k3s.enabled)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            config = Config()
            config.box.k3s.enabled = True
            config.box.k3s.lifetime = "box"
            save_config(config, path)
            self.assertEqual(json.loads(path.read_text())["box"], {"k3s": {"enabled": True, "lifetime": "box"}})
            self.assertEqual(load_config(path).box.k3s, config.box.k3s)

    def test_a_non_boolean_does_not_enable_the_cluster(self):
        self.assertFalse(BoxConfig.from_dict({"k3s": {"enabled": "yes"}}).k3s.enabled)
        self.assertFalse(BoxConfig.from_dict({"k3s": "on"}).k3s.enabled)

    def test_an_unknown_lifetime_or_malformed_version_is_reported(self):
        """A typo must not silently run the pinned release or a different lifetime."""
        problems = BoxConfig.from_dict({"k3s": {"lifetime": "forever", "version": "1.33"}}).validate()
        self.assertEqual(len(problems), 2)
        self.assertEqual(BoxConfig.from_dict({"k3s": {"version": "v1.35.0-rc1-k3s1"}}).validate(), [])
        self.assertTrue(BoxConfig.from_dict({"k3s": {"lifetime": ""}}).validate())

    def test_the_cluster_never_reaches_the_image_build_or_its_label(self):
        """k3s builds nothing into the image, so it must not be reported as drift."""
        config = Config()
        config.box.k3s.enabled = True
        args = " ".join(runtime.tool_build_args(config))
        self.assertNotIn("K3S", args)
        self.assertNotIn("k3s", args)
        self.assertNotIn("k3s", config.box.tools.enabled_groups())
        with mock.patch.object(runtime, "image_tool_groups", return_value=config.box.tools.enabled_groups()):
            self.assertEqual(runtime.image_tool_drift(config), ([], []))


class DefinitionTests(unittest.TestCase):
    def test_components_and_version_change_the_definition(self):
        """Each of these changes what runs, so each must recreate the sidecar."""
        base = K3sConfig(enabled=True)
        variants = [K3sConfig(enabled=True, traefik=True), K3sConfig(enabled=True, metrics_server=True),
                    K3sConfig(enabled=True, version="v1.33.5-k3s1")]
        hashes = {k3s.spec_hash(WID, config, STATE, ROOT) for config in [base, *variants]}
        self.assertEqual(len(hashes), 4)
        self.assertIn("--disable=traefik,metrics-server", k3s.server_args(base))
        self.assertNotIn("--disable=metrics-server", k3s.server_args(K3sConfig(traefik=True, metrics_server=True)))

    def test_lifetime_and_data_policy_do_not_recreate_a_running_cluster(self):
        base = K3sConfig(enabled=True)
        self.assertEqual(k3s.spec_hash(WID, base, STATE, ROOT), k3s.spec_hash(WID, K3sConfig(
            enabled=True, lifetime="box", persistent_data=False, ready_timeout=900), STATE, ROOT))

    def test_the_pinned_release_is_addressed_by_digest(self):
        self.assertIn("@sha256:", k3s.image_ref(K3sConfig()))
        self.assertEqual(k3s.image_ref(K3sConfig(version="v1.33.5-k3s1")), "docker.io/rancher/k3s:v1.33.5-k3s1")

    def test_the_api_is_published_on_host_loopback_only(self):
        """Publishing on every address would hand the LAN a cluster-admin endpoint's door."""
        published = [arg for arg in k3s.container_args(WID, K3sConfig(), STATE, ROOT) if arg.startswith("--publish")]
        self.assertEqual(published, ["--publish=127.0.0.1::6443/tcp"])



class ClusterSettingsTests(unittest.TestCase):
    """The submenu's cluster settings: each shapes only the sidecar, and safely."""

    def test_defaults_keep_the_recipe_the_first_release_shipped(self):
        """A user who never opens the submenu must not have their cluster recreated."""
        args = k3s.container_args(WID, K3sConfig(), STATE, ROOT)
        self.assertIn("--disable=traefik,metrics-server", args)
        self.assertEqual([a for a in args if a.startswith(("--cpus", "--memory", "--disable-network-policy"))], [])
        self.assertEqual([a for a in args if a.startswith("--mount=type=bind")], [])
        self.assertEqual(args[-1], "--kube-proxy-arg=conntrack-max-per-core=0")

    def test_every_sidecar_setting_changes_the_definition_but_the_wait_does_not(self):
        variants = [dict(servicelb=False), dict(local_storage=False), dict(network_policy=False),
                    dict(cpus="2"), dict(memory="4g"), dict(ports=["8080:80"]),
                    dict(registry_mirrors={"docker.io": ["https://mirror.example"]}),
                    dict(registry_mirrors={"docker.io": ["https://other.example"]}),
                    dict(extra_args=["--cluster-cidr=10.60.0.0/16"])]
        hashes = {k3s.spec_hash(WID, K3sConfig(**v), STATE, ROOT) for v in [{}, *variants]}
        self.assertEqual(len(hashes), len(variants) + 1)
        self.assertEqual(k3s.spec_hash(WID, K3sConfig(), STATE, ROOT),
                         k3s.spec_hash(WID, K3sConfig(ready_timeout=900), STATE, ROOT))

    def test_components_map_to_k3s_flags_and_extra_args_come_last(self):
        args = k3s.server_args(K3sConfig(traefik=True, metrics_server=True, servicelb=False, local_storage=False,
                                         network_policy=False, extra_args=["--node-label=x=y"]))
        self.assertIn("--disable=servicelb,local-storage", args)
        self.assertIn("--disable-network-policy", args)
        self.assertEqual(args[-1], "--node-label=x=y")

    def test_ports_are_published_on_host_loopback_only(self):
        args = k3s.container_args(WID, K3sConfig(ports=["8080:80", "8443:443"]), STATE, ROOT)
        self.assertEqual([a for a in args if a.startswith("--publish")], [
            "--publish=127.0.0.1::6443/tcp", "--publish=127.0.0.1:8080:80", "--publish=127.0.0.1:8443:443"])

    def test_malformed_settings_are_named_not_dropped(self):
        for field, value in (("cpus", "0"), ("cpus", "two"), ("memory", "4x"), ("memory", "0g"),
                             ("ports", ["80"]), ("ports", ["70000:80"]), ("ports", ["80:80", "80:81"]),
                             ("ports", "8080:80"), ("manifests", "../deploy"), ("manifests", "/etc"),
                             ("registry_mirrors", {"docker.io": []}),
                             ("registry_mirrors", {"docker.io": ["https://user:secret@mirror.example"]}),
                             ("registry_mirrors", {"docker.io": ["ftp://mirror.example"]}),
                             ("registry_mirrors", {"docker.io": ["https://mirror.example:abc"]}),
                             ("registry_mirrors", {"docker.io": ["https://mirror.example:70000"]}),
                             ("extra_args", ["cluster-cidr=x"]), ("ready_timeout", 5), ("ready_timeout", 30.5)):
            with self.subTest(field=field, value=value):
                problems = K3sConfig.from_dict({field: value}).validate()
                self.assertEqual(len(problems), 1)
                self.assertIn(f"box.k3s.{field}", problems[0])

    def test_extended_settings_round_trip_sparsely(self):
        config = Config()
        config.box.k3s.ports = ["8080:80"]
        config.box.k3s.registry_mirrors = {"docker.io": ["https://mirror.example"]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config(config, path)
            self.assertEqual(json.loads(path.read_text())["box"]["k3s"], {
                "ports": ["8080:80"], "registry_mirrors": {"docker.io": ["https://mirror.example"]}})
            self.assertEqual(load_config(path).box.k3s, config.box.k3s)

    def test_a_project_may_set_mirrors_but_never_credentials(self):
        from agent_box import project_config
        path = Path("/project/.agent-box.json")
        project_config.validate({"box": {"k3s": {"registry_mirrors": {"docker.io": ["https://m.example"]}}}}, path)
        with self.assertRaisesRegex(AgentBoxError, "registry_mirrors"):
            project_config.validate({"box": {"k3s": {"registry_mirrors": {
                "docker.io": ["https://user:secret@m.example"]}}}}, path)

    def test_a_mount_path_podman_would_split_is_refused(self):
        with self.assertRaisesRegex(AgentBoxError, "without a comma"):
            k3s.container_args(WID, K3sConfig(registry_mirrors={"docker.io": ["https://m.example"]}),
                               Path("/state,ro=false/k3s"), ROOT)

    def test_registries_yaml_lists_each_mirror_as_an_endpoint(self):
        text = k3s.registries_yaml(K3sConfig(registry_mirrors={"docker.io": ["https://m.example"]}))
        self.assertEqual(json.loads(text), {"mirrors": {"docker.io": {"endpoint": ["https://m.example"]}}})
        self.assertEqual(k3s.registries_yaml(K3sConfig()), "")


class ManifestsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "project"
        (self.root / "deploy").mkdir(parents=True)
        self.outside = Path(tmp.name) / "outside"
        self.outside.mkdir()

    def test_the_directory_is_mounted_read_only_beside_k3s_own_manifests(self):
        args = k3s.container_args(WID, K3sConfig(manifests="deploy"), STATE, self.root)
        self.assertIn(f"--mount=type=bind,src={(self.root / 'deploy').resolve()},"
                      f"dst={k3s.DATA_DIR}/server/manifests/agent-box,ro=true", args)

    def test_a_symlink_out_of_the_project_is_refused(self):
        """The mount must never hand the sidecar an arbitrary host directory."""
        (self.root / "escape").symlink_to(self.outside)
        with self.assertRaisesRegex(AgentBoxError, "outside the project"):
            k3s.container_args(WID, K3sConfig(manifests="escape"), STATE, self.root)

    def test_a_missing_directory_is_an_error(self):
        with self.assertRaisesRegex(AgentBoxError, "not a directory"):
            k3s.container_args(WID, K3sConfig(manifests="nope"), STATE, self.root)

class EnsureTests(SidecarTestCase):
    def test_first_start_creates_network_volume_and_container_and_renders_kubeconfig(self):
        self.assertFalse(k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root).rollback)
        self.assertEqual(k3s.api_port(WID), 41234)
        self.assertEqual((self.podman.networks, self.podman.volumes), ({NAME}, {NAME}))
        self.assertTrue(self.podman.container["running"])
        path = k3s.kubeconfig_path(self.state)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        text = path.read_text()
        self.assertIn("server: https://127.0.0.1:41234\n", text)
        self.assertIn("current-context: agent-box\n", text)
        self.assertNotIn("default", text)
        self.assertIn("client-certificate-data: Q0VSVA==", text)

    def test_only_the_launcher_starting_a_box_cluster_can_undo_it(self):
        """A second caller joining the running instance cannot claim the same rollback."""
        config = K3sConfig(enabled=True, lifetime="box")
        self.assertEqual(k3s.ensure(WID, config, self.state, self.root), k3s.PreparedCluster(("sidecar", "now"), False, True))
        self.assertFalse(k3s.ensure(WID, config, self.state, self.root).rollback)

    def test_box_start_failure_removes_only_new_disposable_storage(self):
        """Before admission there may be no owner record to clean up a failed start."""
        requested = K3sConfig(enabled=True, lifetime="box", persistent_data=False)
        for failure in ("create", "start", "exec"):
            original = k3s._checked
            def fail(*args, **kwargs):
                if args[0] == failure:
                    raise AgentBoxError("failed creation")
                return original(*args, **kwargs)
            with (self.subTest(failure=failure), mock.patch.object(k3s, "_checked", side_effect=fail),
                  self.assertRaisesRegex(AgentBoxError, "failed creation")):
                k3s.ensure(WID, requested, self.state, self.root)
            self.assertFalse(self.podman.volumes or self.podman.networks or self.podman.container)
            self.assertFalse(paths.cluster_admission_path(WID).exists())

    def test_failed_retry_keeps_a_preexisting_disposable_volume(self):
        """A new sidecar start and new storage are separate ownership decisions."""
        config = K3sConfig(enabled=True, lifetime="box", persistent_data=False)
        k3s.ensure(WID, config, self.state, self.root)
        self.podman.container["running"] = False
        with (mock.patch.object(k3s, "wait_ready", side_effect=AgentBoxError("not ready")),
              self.assertRaisesRegex(AgentBoxError, "not ready")):
            k3s.ensure(WID, config, self.state, self.root)
        self.assertEqual(self.podman.volumes, {NAME})
        self.assertEqual(k3s.status(WID), "stopped")
        k3s.ensure(WID, config, self.state, self.root)
        k3s.stop(WID, config, self.state)
        self.assertFalse(self.podman.volumes)

    def test_failed_box_start_rolls_back_only_its_own_start_and_preserves_prior_data(self):
        """Readiness precedes the new box policy, so an old persistent policy cannot own this start."""
        persistent = K3sConfig(enabled=True)
        requested = K3sConfig(enabled=True, lifetime="box")
        k3s.ensure(WID, persistent, self.state, self.root)
        k3s.stop(WID, persistent, self.state)
        with mock.patch.object(k3s, "wait_ready", side_effect=AgentBoxError("readiness failed")):
            with self.assertRaisesRegex(AgentBoxError, "readiness failed"):
                k3s.ensure(WID, requested, self.state, self.root)
        self.assertEqual(k3s.status(WID), "stopped")
        self.assertEqual(self.podman.volumes, {NAME})
        self.assertTrue(k3s.kubeconfig_path(self.state).exists())

    def test_reused_and_persistent_clusters_survive_failed_launch(self):
        """Another consumer's running cluster and an intentionally persistent start must stay up."""
        for lifetime in ("persistent", "box"):
            with (self.subTest(lifetime=lifetime), mock.patch.object(k3s, "render_kubeconfig",
                  side_effect=OSError("write failed")), self.assertRaisesRegex(OSError, "write failed")):
                k3s.ensure(WID, K3sConfig(enabled=True, lifetime=lifetime), self.state, self.root)
            self.assertEqual(k3s.status(WID), "ready")
        self.assertEqual(len(self.podman.did("start")), 1)
        self.assertFalse(self.podman.did("stop"))

    def test_a_running_cluster_is_reused(self):
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        self.podman.calls.clear()
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        self.assertEqual(self.podman.did("create") + self.podman.did("start") + self.podman.did("rm"), [])

    def test_a_stopped_cluster_is_started_not_recreated(self):
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        self.podman.container["running"] = False
        self.podman.calls.clear()
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        self.assertEqual(len(self.podman.did("start")), 1)
        self.assertEqual(self.podman.did("create"), [])

    def test_refused_replacement_preserves_the_running_sidecar_and_its_credentials(self):
        """A failed host check or image pull must not interrupt existing deployments."""
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        original = self.podman.container
        credential = k3s.kubeconfig_path(self.state).read_bytes()
        self.podman.calls.clear()
        for check in ("check_host", "pull"):
            with (self.subTest(check=check), mock.patch.object(k3s, check, side_effect=AgentBoxError(check)),
                  self.assertRaisesRegex(AgentBoxError, check)):
                k3s.ensure(WID, K3sConfig(enabled=True, traefik=True), self.state, self.root)
            self.assertIs(self.podman.container, original)
            self.assertTrue(original["running"])
            self.assertFalse(self.podman.did("rm") or self.podman.did("stop"))
            self.assertEqual(k3s.kubeconfig_path(self.state).read_bytes(), credential)

    def test_a_changed_definition_recreates_the_container_on_the_same_volume(self):
        """Turning on Traefik must not cost the user their cluster's data."""
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        self.podman.calls.clear()
        k3s.ensure(WID, K3sConfig(enabled=True, traefik=True), self.state, self.root)
        self.assertEqual(len(self.podman.did("rm")), 1)
        self.assertEqual(len(self.podman.did("create")), 1)
        self.assertEqual(self.podman.did("volume", "rm") + self.podman.did("volume", "create"), [])
        self.assertEqual(self.podman.volumes, {NAME})

    def test_the_cluster_names_its_project_on_its_volume_and_container(self):
        """agent-box workspaces reads the directory back from these; the id alone cannot give it."""
        with mock.patch.object(paths, "STATE_ROOT", self.state.parent):
            k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        label = f"--label={k3s.WORKSPACE_PATH_LABEL}={self.root.resolve()}"
        state_label = f"--label=io.agent-box.state-dir={self.state.parent.resolve()}"
        volume = self.podman.did("volume", "create")[0]
        container = self.podman.did("create")[0]
        self.assertIn(label, volume)
        self.assertIn(label, container)
        self.assertIn(state_label, volume)
        self.assertNotIn(state_label, container)

    def test_reusing_a_running_cluster_checks_the_recipe_but_ignores_lifetime(self):
        """Changing lifetime alone must not force a restart or image download."""
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        self.podman.calls.clear()
        k3s.ensure(WID, K3sConfig(enabled=True, lifetime="box"), self.state, self.root)
        self.assertFalse(self.podman.did("image", "exists") or self.podman.did("start") or self.podman.did("rm"))

    def test_a_host_without_delegated_controllers_is_refused_before_anything_is_created(self):
        self.podman.controllers = ["memory", "pids"]
        with self.assertRaisesRegex(AgentBoxError, "missing: cpu, cpuset, io"):
            k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        self.assertEqual((self.podman.container, self.podman.networks, self.podman.volumes), (None, set(), set()))

    def test_host_checks_of_one_launch_share_a_single_query(self):
        """Every step of a cluster start checks the host, and each `podman info` takes over a second."""
        for _ in range(3):
            k3s.check_host()
        self.assertEqual(sum(call[0] == "info" for call in self.podman.calls), 1)
        host = json.dumps({"host": {"cgroupVersion": "v2", "cgroupControllers": self.podman.controllers}})
        nested_podman.host_info.cache_clear()
        k3s._host_info.cache_clear()
        replies = [CompletedProcess([], -9, "", ""), CompletedProcess([], 0, host, "")]
        with mock.patch.object(k3s.subprocess, "run", side_effect=replies):
            for _ in range(2):  # A failure that has passed costs one more query, not one per check.
                k3s.check_host()
        k3s._host_info.cache_clear()
        with (mock.patch.object(k3s.subprocess, "run", return_value=CompletedProcess([], -9, "", "")),
              self.assertRaisesRegex(AgentBoxError, "k3s: podman info --format=json failed: exit -9")):
            k3s.check_host()

    def test_waiting_is_bounded_and_the_failure_shows_the_sidecar_log(self):
        self.podman.ready = False
        with mock.patch.object(k3s.time, "monotonic", side_effect=[0, 0, 30]), \
                self.assertRaisesRegex(AgentBoxError, r"not ready within 30s(.|\n)*open /dev/kmsg"):
            k3s.ensure(WID, K3sConfig(enabled=True, ready_timeout=30), self.state, self.root)

    def test_a_hanging_probe_is_cut_off_so_the_deadline_still_holds(self):
        self.podman.probe_hangs = True
        with mock.patch.object(k3s.time, "monotonic", side_effect=[0, 25, 30]), \
                self.assertRaisesRegex(AgentBoxError, "not ready within 30s"):
            k3s.ensure(WID, K3sConfig(enabled=True, ready_timeout=30), self.state, self.root)
        self.assertEqual(self.podman.probe_timeouts, [5])
        # The hanging probe used up the rest, so no liveness check runs past the deadline.
        self.assertEqual([t for t in self.podman.inspect_timeouts if t is not None], [])

    def test_same_named_objects_agent_box_did_not_create_are_never_touched(self):
        """A user's own container, network or volume must not be reused or deleted."""
        self.podman.networks.add(NAME)
        self.podman.owner = ""
        with self.assertRaisesRegex(AgentBoxError, "not created by agent-box"):
            k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        self.assertEqual(self.podman.did("network", "rm") + self.podman.did("create"), [])
        self.podman.container = {"running": True, "spec": "other"}
        for action in (lambda: k3s.remove(WID, self.state, data=True),
                       lambda: k3s.stop(WID, K3sConfig(enabled=True), self.state)):
            with self.assertRaisesRegex(AgentBoxError, "not created by agent-box"):
                action()
        self.assertEqual(self.podman.did("rm") + self.podman.did("stop"), [])

    def test_a_failing_podman_is_an_error_not_an_absent_cluster(self):
        """Reporting "absent" would let stop claim success while the cluster runs on."""
        self.podman.broken = True
        for action in (lambda: k3s.status(WID), lambda: k3s.stop(WID, K3sConfig(enabled=True), self.state),
                       k3s.all_workspaces):
            with self.assertRaisesRegex(AgentBoxError, "cannot connect to Podman"):
                action()

    def test_invalid_settings_are_refused_before_podman_is_touched(self):
        with self.assertRaisesRegex(AgentBoxError, "box.k3s.memory"):
            k3s.ensure(WID, K3sConfig(enabled=True, memory="lots"), self.state, self.root)
        self.assertEqual(self.podman.calls, [])

    def test_mirrors_are_rendered_before_the_sidecar_that_mounts_them_is_created(self):
        config = K3sConfig(enabled=True, registry_mirrors={"docker.io": ["https://m.example"]})
        k3s.ensure(WID, config, self.state, self.root)
        self.assertIn("https://m.example", (self.state / k3s.REGISTRIES_FILE).read_text())
        k3s.remove(WID, self.state, data=True)
        self.assertFalse((self.state / k3s.REGISTRIES_FILE).exists())

    def test_a_sidecar_that_dies_fails_at_once_instead_of_waiting_out_the_timeout(self):
        self.podman.ready, self.podman.dies = False, True
        with self.assertRaisesRegex(AgentBoxError, "stopped while starting"):
            k3s.ensure(WID, K3sConfig(enabled=True, ready_timeout=1800), self.state, self.root)

    def test_a_restart_during_readiness_invalidates_the_probe_and_rollback(self):
        """The replacement never passed the original probe and cannot be stopped by its rollback."""
        settings = K3sConfig(enabled=True, lifetime="box", persistent_data=False)
        with (mock.patch.object(k3s, "wait_ready", side_effect=lambda *_: self.podman.container.update(started="new")),
              self.assertRaisesRegex(runtime.LaunchRaced, "changed during readiness")):
            k3s.ensure(WID, settings, self.state, self.root)
        self.assertFalse(self.podman.did("stop") or self.podman.did("volume", "rm"))

    def test_a_transitional_sidecar_cannot_be_reconfigured_or_joined_until_it_settles(self):
        """Treat transient Podman states as a launch race before touching the cluster."""
        settings = K3sConfig(enabled=True)
        for status in ("starting", "restarting", "stopping", "removing"):
            with self.subTest(status=status), mock.patch.object(k3s, "inspect", return_value={"State": {"Status": status}}):
                with self.assertRaisesRegex(runtime.LaunchRaced, status):
                    k3s.ensure(WID, settings, self.state, self.root)
                with self.assertRaisesRegex(runtime.LaunchRaced, status):
                    k3s.matches_running(WID, settings, self.state, self.root)
                with self.assertRaisesRegex(runtime.LaunchRaced, status):
                    runtime.joined_cluster_endpoint(WID)
        self.assertEqual(self.podman.calls, [])

    def test_a_failed_start_still_marks_the_workspace_as_having_a_sidecar(self):
        """Without the mark, switching the cluster off would never stop what the failed start left."""
        self.podman.ready, self.podman.dies = False, True
        with self.assertRaises(AgentBoxError):
            k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        self.assertTrue(self.state.is_dir())


class StopAndRemoveTests(SidecarTestCase):
    def test_an_in_flight_transition_is_rechecked_before_stopping_or_releasing_the_owner(self):
        """Podman may still be starting the sidecar or finishing the only requested stop."""
        config = K3sConfig(enabled=True)
        k3s.ensure(WID, config, self.state, self.root)
        k3s.admit(self.root / WID, config)
        with (mock.patch.object(k3s, "inspect", wraps=k3s.inspect,
                                side_effect=[{"State": {"Status": "starting"}}, mock.DEFAULT,
                                             {"State": {"Status": "stopping"}}, mock.DEFAULT]),
              mock.patch("time.sleep") as pause):
            self.assertTrue(k3s.stop(WID, config, self.state))
        self.assertEqual(pause.call_count, 2)
        self.assertEqual(len(self.podman.did("stop")), 1)
        self.assertIsNone(k3s.last_admission(WID)[1])
        self.assertTrue(self.podman.volumes)

    def test_paused_and_unconfirmed_stops_preserve_the_original_owner_until_retry(self):
        """A paused kubelet may resume and cannot surrender its volume to another profile."""
        config = K3sConfig(enabled=True)
        k3s.ensure(WID, config, self.state, self.root)
        k3s.admit(self.root / WID, config)
        original = k3s.last_admission(WID)
        for status in ("paused", "stopping", "unknown", "running"):
            with (self.subTest(status=status), mock.patch.object(k3s, "inspect", return_value={
                    "State": {"Status": status}}), self.assertRaisesRegex(AgentBoxError, "stop")):
                k3s.stop(WID, config, self.state)
            self.assertEqual(k3s.last_admission(WID), original)
            self.assertTrue(k3s.foreign_cluster_in_use(self.state / WID))
        k3s.stop(WID, config, self.state)
        self.assertIsNone(k3s.last_admission(WID)[1])
        self.assertTrue(self.podman.volumes)

    def test_future_admission_cannot_be_replaced_or_retired(self):
        """An unknown ownership format must block both admission and destructive cleanup."""
        path = paths.cluster_admission_path(WID)
        path.parent.mkdir(mode=0o700)
        path.write_text('{"format_version": 999}')
        for operation in (lambda: k3s.admit(self.root / WID, K3sConfig(enabled=True)),
                          lambda: k3s.stop(WID, K3sConfig(enabled=True), self.state),
                          lambda: k3s.remove(WID, self.state, data=True)):
            with self.assertRaisesRegex(AgentBoxError, "newer schema"):
                operation()
            self.assertEqual(path.read_text(), '{"format_version": 999}')
            self.assertFalse(self.podman.calls)

    def test_stop_keeps_the_data_of_a_persistent_cluster(self):
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        self.assertTrue(k3s.stop(WID, K3sConfig(enabled=True), self.state))
        self.assertEqual(k3s.status(WID), "stopped")
        self.assertEqual(self.podman.volumes, {NAME})
        self.assertTrue(k3s.kubeconfig_path(self.state).exists())

    def test_stop_of_a_throwaway_cluster_deletes_its_data_and_credential(self):
        config = K3sConfig(enabled=True, persistent_data=False)
        k3s.ensure(WID, config, self.state, self.root)
        k3s.stop(WID, config, self.state)
        self.assertEqual((self.podman.container, self.podman.networks, self.podman.volumes), (None, set(), set()))
        self.assertFalse(self.state.exists(), "a leftover state directory makes every later launch ask Podman")

    def test_stop_names_the_data_it_deletes_even_when_the_sidecar_has_already_exited(self):
        """The return value only says that nothing was running, so a silent stop would hide the loss."""
        config = K3sConfig(enabled=True, persistent_data=False)
        k3s.ensure(WID, config, self.state, self.root)
        self.podman.container["running"] = False
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertFalse(k3s.stop(WID, config, self.state))
        self.assertIn("data volume", err.getvalue())

    def test_retained_data_blocks_disposable_recreation_before_sidecar_or_agent_start(self):
        """Even a failed wrapper launch must never authorize erasing a previous cluster."""
        kept = K3sConfig(enabled=True)
        fresh = K3sConfig(enabled=True, persistent_data=False, traefik=True)
        k3s.ensure(WID, kept, self.state, self.root)
        self.podman.calls.clear()
        with self.assertRaisesRegex(AgentBoxError, "stop --cluster-data"):
            k3s.ensure(WID, fresh, self.state, self.root)
        self.assertTrue(self.podman.container["running"])
        self.assertFalse(self.podman.did("rm"))
        k3s.stop(WID, fresh, self.state)
        self.assertEqual(self.podman.volumes, {NAME})
        k3s.ensure(WID, kept, self.state, self.root)
        k3s.remove(WID, self.state, data=True)
        k3s.ensure(WID, fresh, self.state, self.root)
        k3s.stop(WID, fresh, self.state)
        self.assertFalse(self.podman.volumes)

    def test_promoting_disposable_storage_revokes_cleanup_even_with_an_old_policy(self):
        """A subsequent launch with stale defaults must respect a decision to retain data."""
        disposable = K3sConfig(enabled=True, persistent_data=False)
        k3s.ensure(WID, disposable, self.state, self.root)
        k3s.ensure(WID, disposable, self.state, self.root)
        other_profile = self.state.parent / "other" / "k3s"
        other_profile.mkdir(parents=True)
        k3s.ensure(WID, K3sConfig(enabled=True), other_profile, self.root)
        k3s.admit(other_profile.parent / WID, K3sConfig(enabled=True))
        k3s.stop(WID, disposable, self.state)
        with self.assertRaisesRegex(AgentBoxError, "retained"):
            k3s.ensure(WID, disposable, self.state, self.root)
        self.assertEqual(self.podman.volumes, {NAME})
        self.assertFalse(self.podman.did("volume", "rm"))

    def test_disposable_permission_cannot_transfer_to_another_volume_at_the_same_name(self):
        """A missing, corrupt or stale local record cannot identify the original volume."""
        config = K3sConfig(enabled=True, persistent_data=False)
        k3s.ensure(WID, config, self.state, self.root)
        marker = paths.cluster_admission_path(WID)
        record = json.loads(marker.read_text())
        marker.write_text(json.dumps(dict(record, disposal="bad")))
        with self.assertRaisesRegex(AgentBoxError, "cannot verify"):
            k3s.stop(WID, config, self.state)
        self.assertTrue(self.podman.container["running"])
        marker.write_text(json.dumps(record))
        self.podman.disposable = "a" * 32
        for missing in (False, True):
            if missing:
                marker.unlink()
            k3s.stop(WID, config, self.state)
            with self.assertRaisesRegex(AgentBoxError, "retained"):
                k3s.ensure(WID, config, self.state, self.root)
            self.assertEqual(self.podman.volumes, {NAME})

    def test_remove_clears_interrupted_credential_writes_and_reports_actual_resources(self):
        """A killed atomic write must not leave credentials or a phantom cluster behind."""
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        (self.state / ".agent-box.tmp.abcd1234").write_text("partial credential")
        self.assertIn("container, network, data volume", k3s.remove(WID, self.state, data=True))
        self.assertFalse(self.state.exists())
        self.assertFalse(k3s.remove(WID, self.state, data=True))

    def test_remove_reports_unexpected_state_instead_of_erasing_user_files(self):
        """A retry finds the volume gone, so only this error can say that it was deleted."""
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        extra = self.state / "notes"
        extra.write_text("keep")
        with self.assertRaisesRegex(AgentBoxError, "removed .*data volume.* but could not remove state directory"):
            k3s.remove(WID, self.state, data=True)
        self.assertEqual(self.podman.volumes, set())
        self.assertEqual(extra.read_text(), "keep")
        extra.unlink()
        self.assertFalse(k3s.remove(WID, self.state, data=True))
        self.assertFalse(self.state.exists())

    def test_remove_names_finished_deletions_when_a_later_step_fails(self):
        """A volume still in use must not hide that the sidecar and network are already gone."""
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        checked = k3s._checked

        def busy(*args, **kwargs):
            if args[:2] == ("volume", "rm"):
                raise AgentBoxError("k3s: volume is in use")
            return checked(*args, **kwargs)

        with mock.patch.object(k3s, "_checked", busy), \
                self.assertRaisesRegex(AgentBoxError, f"^k3s: removed container, network for {NAME}, but volume is in use"):
            k3s.remove(WID, self.state, data=True)
        self.assertEqual(self.podman.volumes, {NAME})

    def test_remove_refuses_a_redirected_state_directory_before_deleting_data(self):
        """A writable parent must not let a box redirect host credential cleanup."""
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        moved = self.root / "other"
        self.state.rename(moved)
        self.state.symlink_to(moved, target_is_directory=True)
        with self.assertRaisesRegex(AgentBoxError, "k3s.*directory"):
            k3s.remove(WID, self.state, data=True)
        self.assertTrue(k3s.kubeconfig_path(moved).exists())
        self.assertEqual(self.podman.volumes, {NAME})

    def test_remove_without_data_keeps_the_volume(self):
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        k3s.remove(WID, self.state, data=False)
        self.assertEqual((self.podman.container, self.podman.networks, self.podman.volumes), (None, set(), {NAME}))

    def test_removing_or_recreating_the_sidecar_leaves_no_anonymous_volume(self):
        """The image's VOLUME paths die with each container; Podman keeps them unless asked.

        Every throwaway-cluster session recreated the sidecar, and 537 empty
        volumes had piled up on a developer host before this was noticed.
        """
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        k3s.ensure(WID, K3sConfig(enabled=True, traefik=True), self.state, self.root)
        k3s.remove(WID, self.state, data=False)
        self.assertEqual(self.podman.anonymous, set())
        self.assertEqual(self.podman.volumes, {NAME}, "the cluster's named data volume is not anonymous")

    def test_absent_objects_are_not_an_error(self):
        self.assertFalse(k3s.stop(WID, K3sConfig(enabled=True), self.state))
        k3s.remove(WID, self.state, data=True)
        self.assertEqual(k3s.status(WID), "absent")

    def test_uninstall_finds_every_workspace_that_still_owns_something(self):
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        k3s.remove(WID, self.state, data=False)
        self.assertEqual(k3s.all_workspaces(), [WID])

    def test_status_distinguishes_a_ready_api(self):
        k3s.ensure(WID, K3sConfig(enabled=True), self.state, self.root)
        self.assertEqual(k3s.status(WID), "ready")


if __name__ == "__main__":
    unittest.main()
