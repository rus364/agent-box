"""Kubeconfigs reach a box only as chosen, whole, unmerged and labelled honestly.

A kubeconfig usually reaches a real cluster, so the risks tested here are an
unchosen file leaking into the box, a copy that is not the user's file, a
stale copy outliving its switch or its source, a credential in Podman's argv
or on the menu, and a file that cannot authenticate in the box passing
silently for one that can.
"""
import os
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from agent_box import kubeconfigs, launch_options, paths, runtime
from agent_box.config import Config
from agent_box.errors import AgentBoxError
from agent_box.workspace import Workspace

STATIC = """\
apiVersion: v1
clusters:
- cluster:
    certificate-authority-data: CA-DATA
    server: https://static.example:6443
  name: static
contexts:
- context:
    cluster: static
    user: robot
  name: default
current-context: default
kind: Config
users:
- name: robot
  user:
    token: SECRET-TOKEN
"""

EXEC = """\
apiVersion: v1
kind: Config
contexts:
  - context:
      cluster: managed
      user: yc
    name: yc-managed
  - name: second
    context:
      cluster: managed
users:
  - name: yc
    user:
      exec:
        apiVersion: client.authentication.k8s.io/v1beta1
        args:
        - k8s
        - create-token
        - --profile
        - dixy
        - --token
        - SECRET-ARG
        command: /home/someone/yandex-cloud/bin/yc
"""


HELPER = EXEC.replace("command: /home/someone/yandex-cloud/bin/yc", "command: kubectl-helper-cloudera")
# yc where the box has it too: the installer's path under the home the box mirrors.
YC = EXEC.replace("/home/someone/yandex-cloud/bin/yc", str(paths.YC_INSTALLER_BIN))


def kube_config(files=(), enabled=True, yc=()):
    config = Config()
    config.credentials.kubernetes.enabled = enabled
    config.credentials.kubernetes.files = list(files)
    config.credentials.cloud.enabled = bool(yc)
    config.credentials.cloud.yc = list(yc)
    return config


class IsolatedKube(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.kube = self.root / "kube"
        self.kube.mkdir()
        for patcher in (mock.patch.object(kubeconfigs, "KUBECONFIG_DIR", self.kube),
                        mock.patch.object(kubeconfigs, "KUBECONFIG_RUNTIME_DIR", self.root / "state")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name, value):
        path = self.kube / name
        if isinstance(value, bytes):
            path.write_bytes(value)
        else:
            path.write_text(value)
        return path

    def copy(self, name, workspace="ws"):
        return kubeconfigs.runtime_dir(workspace) / name


class ConfigTests(unittest.TestCase):
    def test_nothing_is_forwarded_until_asked_for(self):
        kubernetes = Config().credentials.kubernetes
        self.assertEqual((kubernetes.enabled, kubernetes.files, kubernetes.active), (False, [], False))

    def test_a_saved_name_cannot_reach_outside_kube(self):
        """A name with a slash or a dot path would copy some other readable file into the box."""
        loaded = Config.from_dict({"credentials": {"kubernetes": {
            "enabled": True, "files": ["dev config", "../.ssh/id_ed25519", "/etc/shadow", "..", ".", "", 3, "dev config"]}}})
        self.assertEqual(loaded.credentials.kubernetes.files, ["dev config"])
        self.assertEqual(Config.from_dict(Config().to_dict()).credentials.kubernetes.to_dict(),
                         Config().credentials.kubernetes.to_dict())


class DescribeTests(unittest.TestCase):
    def test_a_static_file_is_labelled_without_its_secret(self):
        summary = kubeconfigs.describe(STATIC)
        self.assertEqual((summary.kubeconfig, summary.contexts, summary.auth, summary.warnings),
                         (True, ["default"], ["token"], []))

    def test_an_exec_user_is_named_by_command_and_profile_and_warned_about(self):
        """Other exec arguments may carry a credential, so only the profile is shown. A helper
        the box cannot run is a warning by itself; yc runs there once its profile is forwarded,
        so whether yc is a problem is left to the launch that knows."""
        summary = kubeconfigs.describe(YC)
        self.assertEqual(summary.contexts, ["yc-managed", "second"])
        self.assertEqual((summary.auth, summary.warnings, summary.yc_profiles),
                         (["exec: yc --profile=dixy"], [], ["dixy"]))
        self.assertNotIn("SECRET", repr(summary))

    def test_a_yc_the_box_does_not_have_is_named_by_its_path(self):
        """kubectl runs the command as written; a host-only path fails whatever profile is forwarded."""
        summary = kubeconfigs.describe(EXEC)
        self.assertEqual((summary.auth, summary.yc_profiles), (["exec: yc --profile=dixy"], []))
        self.assertEqual(len(summary.warnings), 1)
        self.assertIn("runs /home/someone/yandex-cloud/bin/yc, which the box does not have", summary.warnings[0])
        self.assertEqual(kubeconfigs.describe(YC.replace(str(paths.YC_INSTALLER_BIN), "yc")).yc_profiles, ["dixy"])
        helper = kubeconfigs.describe(HELPER)
        self.assertEqual(helper.auth, ["exec: kubectl-helper-cloudera --profile=dixy"])
        self.assertEqual(len(helper.warnings), 1)
        self.assertIn("does not run inside the box", helper.warnings[0])

    def test_files_the_kubeconfig_points_at_are_reported(self):
        """A copy in another directory loses the host files it names; the box may not have them."""
        text = STATIC.replace("certificate-authority-data: CA-DATA", "certificate-authority: ca.crt").replace(
            "token: SECRET-TOKEN", "client-certificate: /certs/client.crt\n    client-key: /certs/client.key")
        summary = kubeconfigs.describe(text)
        self.assertEqual(summary.auth, ["client certificate"])
        self.assertEqual([warning.split(" ", 1)[0] for warning in summary.warnings],
                         ["certificate-authority", "client-certificate", "client-key"])

    def test_an_auth_provider_is_named_and_warned_about(self):
        text = STATIC.replace("token: SECRET-TOKEN", "auth-provider:\n      config:\n        id-token: SECRET\n      name: oidc")
        summary = kubeconfigs.describe(text)
        self.assertEqual(summary.auth, ["auth-provider: oidc"])
        self.assertIn("may not authenticate", summary.warnings[0])

    def test_authentication_the_scanner_cannot_read_is_flagged_not_called_absent(self):
        """Flow-style YAML is valid; a file whose exec went unseen must not look like one with no credentials."""
        for user in ("user: {exec: {command: yc}}", "user: {token: SECRET}", "user:\n    other: 1"):
            text = STATIC.replace("user:\n    token: SECRET-TOKEN", user)
            summary = kubeconfigs.describe(text)
            self.assertIn("unrecognised", summary.auth, user)
            self.assertIn("could not be read", summary.warnings[-1])
        mixed = STATIC + "- name: other\n  user: {exec: {command: yc}}\n"
        self.assertEqual(kubeconfigs.describe(mixed).auth, ["token", "unrecognised"])
        self.assertEqual(kubeconfigs.describe("kind: Config\nusers: [{name: u, user: {exec: {command: yc}}}]\n").auth,
                         ["unrecognised"])
        self.assertEqual(kubeconfigs.describe("kind: Config\nusers: []\n").auth, [])

    def test_other_yaml_is_not_offered_as_a_kubeconfig(self):
        self.assertFalse(kubeconfigs.describe("apiVersion: v1\nkind: Pod\nmetadata:\n  name: x\n").kubeconfig)


class DiscoveryTests(IsolatedKube):
    def test_only_kubeconfigs_at_the_top_of_kube_are_offered(self):
        self.write("prod.kubeconfig", STATIC)
        self.write("dev", EXEC)
        self.write("notes.txt", "kind: Pod\n")
        self.write(".hidden", STATIC)
        (self.kube / "cache").mkdir()
        (self.kube / "cache/config").write_text(STATIC)
        self.assertEqual(list(kubeconfigs.discover().files), ["dev", "prod.kubeconfig"])

    def test_choices_mark_each_file_and_keep_vanished_choices_visible(self):
        self.write("prod.kubeconfig", STATIC)
        self.write("dev", YC)
        options, details, marks, problems = kubeconfigs.choices(["gone", "dev"])
        self.assertEqual(options, ["dev", "prod.kubeconfig", "gone"])
        self.assertEqual(marks, ["exec: yc --profile=dixy", "token", "missing"])
        self.assertIn("works in the box once yc profile dixy is forwarded in Cloud CLI profiles", details[0])
        self.assertIn("no longer found", details[2])
        self.assertNotIn("SECRET", "\n".join([*details, *marks, *problems]))

    def test_a_missing_kube_directory_offers_nothing(self):
        with mock.patch.object(kubeconfigs, "KUBECONFIG_DIR", self.root / "absent"):
            self.assertEqual(kubeconfigs.choices([]), ([], [], [], []))


class SyncTests(IsolatedKube):
    def test_runtime_link_cannot_overwrite_a_staged_minimax_profile(self):
        """Refreshing selected kubeconfigs must leave the linked account and its mode intact."""
        self.write("config.yaml", STATIC)
        account = self.root / "custom-minimax"
        account.mkdir()
        account.chmod(0o750)
        files = {"config.yaml": "minimaxModelSource: token_plan\n", "settings": "personal"}
        for name, data in files.items():
            (account / name).write_text(data)
        directory = kubeconfigs.runtime_dir("ws")
        directory.parent.mkdir(parents=True)
        directory.symlink_to(account, target_is_directory=True)

        with self.assertRaisesRegex(AgentBoxError, "runtime directory"):
            kubeconfigs.sync(kube_config(["config.yaml"]), "ws")

        self.assertEqual(directory.readlink(), account)
        self.assertEqual(account.stat().st_mode & 0o777, 0o750)
        self.assertEqual({entry.name: entry.read_text() for entry in account.iterdir()}, files)

    def test_non_directory_runtime_path_remains_untouched(self):
        """A file in the runtime directory's place is a launch error and must be preserved."""
        directory = kubeconfigs.runtime_dir("ws")
        directory.parent.mkdir(parents=True)
        directory.write_text("personal")
        with self.assertRaisesRegex(AgentBoxError, "runtime directory"):
            kubeconfigs.sync(kube_config(["config.yaml"]), "ws")
        self.assertEqual(directory.read_text(), "personal")

    def test_runtime_path_replaced_during_account_check_refuses_refresh(self):
        """The MiniMax account check must still describe the directory that receives the copies."""
        self.write("config.yaml", STATIC)
        directory = kubeconfigs.runtime_dir("ws")
        directory.mkdir(parents=True)
        original = self.root / "moved"
        target = self.root / "target"
        target.mkdir()
        check = runtime.mcode_bridge.check_credential_store

        def replace(path):
            path.rename(original)
            path.symlink_to(target, target_is_directory=True)
            check(path)

        with (mock.patch.object(runtime.mcode_bridge, "check_credential_store", side_effect=replace),
              self.assertRaisesRegex(AgentBoxError, "changed during refresh")):
            kubeconfigs.sync(kube_config(["config.yaml"]), "ws")
        self.assertEqual(list(original.iterdir()), [])
        self.assertEqual(list(target.iterdir()), [])

    def test_only_chosen_files_are_copied_byte_for_byte_and_privately(self):
        exact = STATIC.encode() + b"# \xff not UTF-8\r\n"
        self.write("prod.kubeconfig", exact)
        self.write("other.kubeconfig", STATIC)
        self.assertEqual(kubeconfigs.sync(kube_config(["prod.kubeconfig"]), "ws"), [])
        directory = kubeconfigs.runtime_dir("ws")
        self.assertEqual([path.name for path in directory.iterdir()], ["prod.kubeconfig"])
        self.assertEqual(self.copy("prod.kubeconfig").read_bytes(), exact)
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.copy("prod.kubeconfig").stat().st_mode & 0o777, 0o600)

    def test_a_changed_host_file_replaces_the_copy_inside_the_mounted_directory(self):
        """The box mounts the directory, so only a replace within it reaches a running box."""
        self.write("prod.kubeconfig", STATIC)
        kubeconfigs.sync(kube_config(["prod.kubeconfig"]), "ws")
        directory = kubeconfigs.runtime_dir("ws").stat().st_ino
        self.write("prod.kubeconfig", STATIC.replace("SECRET-TOKEN", "RENEWED"))
        kubeconfigs.sync(kube_config(["prod.kubeconfig"]), "ws")
        self.assertIn("RENEWED", self.copy("prod.kubeconfig").read_text())
        self.assertEqual(kubeconfigs.runtime_dir("ws").stat().st_ino, directory)

    def test_unticked_and_vanished_files_leave_the_box(self):
        self.write("a", STATIC)
        self.write("b", STATIC)
        kubeconfigs.sync(kube_config(["a", "b"]), "ws")
        (self.kube / "b").unlink()
        problems = kubeconfigs.sync(kube_config(["b"]), "ws")
        self.assertEqual(list(kubeconfigs.runtime_dir("ws").iterdir()), [])
        self.assertEqual(len(problems), 1)
        self.assertIn("Kubeconfig b is not in", problems[0])

    @unittest.skipIf(os.geteuid() == 0, "root reads a file whatever its mode")
    def test_an_unreadable_file_is_reported_and_its_old_copy_withdrawn(self):
        path = self.write("a", STATIC)
        kubeconfigs.sync(kube_config(["a"]), "ws")
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        problems = kubeconfigs.sync(kube_config(["a"]), "ws")
        self.assertFalse(self.copy("a").exists())
        self.assertEqual(problems, [f"Kubeconfig {path}: unreadable (PermissionError); not forwarded"])

    def test_a_symlink_is_offered_by_its_name_and_copied_as_its_targets_content(self):
        """The box mounts the copies, not the links, so where a link points must not matter there."""
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "real.yaml").write_text(STATIC)
        (self.kube / "linked.kubeconfig").symlink_to(elsewhere / "real.yaml")
        (self.kube / "folder").symlink_to(elsewhere)
        self.assertEqual(kubeconfigs.choices([])[0], ["linked.kubeconfig"])
        self.assertEqual(kubeconfigs.sync(kube_config(["linked.kubeconfig"]), "ws"), [])
        self.assertFalse(self.copy("linked.kubeconfig").is_symlink())
        self.assertEqual(self.copy("linked.kubeconfig").read_text(), STATIC)

    def test_a_broken_chosen_symlink_is_named_as_one_and_its_copy_withdrawn(self):
        link = self.kube / "linked.kubeconfig"
        link.symlink_to(self.root / "real.yaml")
        (self.root / "real.yaml").write_text(STATIC)
        kubeconfigs.sync(kube_config(["linked.kubeconfig"]), "ws")
        (self.root / "real.yaml").unlink()
        problems = kubeconfigs.sync(kube_config(["linked.kubeconfig"]), "ws")
        self.assertFalse(self.copy("linked.kubeconfig").exists())
        self.assertEqual(problems, [f"Kubeconfig linked.kubeconfig is a symlink to the missing {self.root / 'real.yaml'}; "
                                    "not forwarded"])

    def test_what_cannot_authenticate_in_the_box_is_reported_without_failing(self):
        self.write("dev", YC)
        self.write("helper", HELPER)
        problems = kubeconfigs.sync(kube_config(["dev", "helper"]), "ws")
        self.assertTrue(self.copy("dev").exists() and self.copy("helper").exists())
        self.assertEqual([problem.split(":", 1)[0] for problem in problems], ["Kubeconfig dev", "Kubeconfig helper"])
        self.assertIn("yc profile dixy is not forwarded", problems[0])
        self.assertIn("kubectl-helper-cloudera --profile=dixy does not run", problems[1])

    def test_a_yc_user_signs_in_once_its_own_profile_is_forwarded(self):
        """With the profile forwarded yc signs in inside the box, so a warning would be noise;
        another profile does not stand in for the one the kubeconfig names."""
        self.write("dev", YC)
        self.assertEqual(kubeconfigs.sync(kube_config(["dev"], yc=["dixy"]), "ws"), [])
        problems = kubeconfigs.sync(kube_config(["dev"], yc=["gb"]), "ws")
        self.assertEqual(len(problems), 1)
        self.assertIn("yc profile dixy is not forwarded", problems[0])
        current = YC.replace("        - --profile\n        - dixy\n", "")
        self.write("current", current)
        self.assertEqual(kubeconfigs.sync(kube_config(["current"], yc=["gb"]), "ws"), [])
        self.assertIn("no yc profile is forwarded", kubeconfigs.sync(kube_config(["current"]), "ws")[0])

    def test_turning_forwarding_off_removes_the_copies(self):
        self.write("a", STATIC)
        for config in (kube_config(["a"], enabled=False), kube_config()):
            kubeconfigs.sync(kube_config(["a"]), "ws")
            self.assertEqual(kubeconfigs.sync(config, "ws"), [])
            self.assertFalse(kubeconfigs.runtime_dir("ws").exists())
            self.assertEqual(kubeconfigs.mounts(config, "ws"), [])


class BoxTargetTests(unittest.TestCase):
    def test_the_copies_become_the_boxs_own_kube_and_never_kubeconfig_or_a_credential(self):
        """Paths match the host's; KUBECONFIG stays k3s's, since a merged list resolves shared names wrongly.

        The box's ~/.kube is the directory discovery reads, so a nested launch offers the
        copies its box was given; its standard cache has a separate writable overlay.
        """
        workspace = Workspace(Path("/project"), Path("/project"))
        state = runtime.workspace_runtime_state(workspace)
        args = runtime.container_lifetime_args(workspace, [], Path("/checkout"), kube_config(["prod.kubeconfig"]),
                                               runtime_state=state)
        target = runtime.HOST_HOME / ".kube"
        self.assertEqual(kubeconfigs.KUBECONFIG_DIR, target)
        self.assertIn(f"type=bind,src={kubeconfigs.runtime_dir(state.root.name)},dst={target},ro=true", args)
        self.assertTrue(any(arg.startswith(f"--tmpfs={target / 'cache'}:rw,") for arg in args))
        self.assertFalse(any(arg.startswith("--env=KUBECACHEDIR=") for arg in args))
        self.assertFalse(any("SECRET" in arg or arg.startswith("--env=KUBECONFIG=") for arg in args))
        plain = runtime.container_lifetime_args(workspace, [], Path("/checkout"), Config(), runtime_state=state)
        self.assertFalse(any(f"dst={target}," in arg or "KUBECACHEDIR" in arg for arg in plain))

    def test_disposable_kube_cache_uses_only_tmpfs_options_podman_accepts(self):
        """Podman 6 refuses tmpfs uid=/gid= ("unknown mount option") before creating
        the box, so every kubeconfig or k3s launch failed; its U option instead gives
        the box user the private writable cache under the read-only ~/.kube."""
        workspace = Workspace(Path("/project"), Path("/project"))
        args = runtime.container_lifetime_args(workspace, [], Path("/checkout"), kube_config(["prod.kubeconfig"]),
                                               runtime_state=runtime.workspace_runtime_state(workspace))
        self.assertIn(f"--tmpfs={runtime.HOST_HOME / '.kube/cache'}:rw,mode=0700,U", args)


class K3sStandardPathTests(IsolatedKube):
    def test_k3s_refresh_preserves_host_config_and_standard_cache(self):
        """Selecting k3s must never replace the user's separately forwarded default config."""
        self.write("config", STATIC)
        settings = kube_config(["config"])
        settings.box.k3s.enabled = True
        source = self.root / "k3s-source"
        source.write_text(STATIC.replace("static", "k3s"))
        root = kubeconfigs.runtime_dir("ws")
        (root / "cache").mkdir(parents=True)
        cached = root / "cache/kept"
        cached.write_text("discovery")
        stale = root / "stale"
        stale.symlink_to(cached)
        kubeconfigs.sync(settings, "ws", k3s_config=source)
        self.assertEqual((root / "config").read_text(), STATIC)
        self.assertEqual((root / "k3s.yaml").read_bytes(), source.read_bytes())
        self.assertFalse(stale.is_symlink())
        source.write_text(STATIC + "# renewed\n")
        inode = root.stat().st_ino
        kubeconfigs.sync(settings, "ws", k3s_config=source)
        self.assertEqual(root.stat().st_ino, inode)
        self.assertEqual((root / "k3s.yaml").read_bytes(), source.read_bytes())
        self.assertEqual(cached.read_text(), "discovery")
        settings.box.k3s.enabled = False
        kubeconfigs.sync(settings, "ws")
        self.assertFalse((root / "k3s.yaml").exists())
        self.assertEqual((root / "config").read_text(), STATIC)

    def test_k3s_without_host_forwarding_still_gets_a_standard_kubeconfig(self):
        """The sidecar's own credential must not depend on host kubeconfig opt-in."""
        settings = Config()
        settings.box.k3s.enabled = True
        source = self.root / "k3s-source"
        source.write_text(STATIC)
        kubeconfigs.sync(settings, "ws", k3s_config=source)
        self.assertEqual((kubeconfigs.runtime_dir("ws") / "k3s.yaml").read_text(), STATIC)
        workspace = Workspace(Path("/project"), Path("/project"))
        with mock.patch.object(runtime.k3s, "api_port", return_value=24443):
            args = runtime.container_lifetime_args(workspace, [], Path("/checkout"), settings)
        self.assertIn(f"--env=KUBECONFIG={runtime.HOST_HOME / '.kube/k3s.yaml'}", args)

    def test_reserved_names_fail_before_overwriting_host_copies(self):
        """Cache and sidecar names cannot silently hide a selected credential."""
        for name in ("cache", "k3s.yaml"):
            self.write(name, STATIC)
            settings = kube_config([name])
            settings.box.k3s.enabled = True
            with self.assertRaisesRegex(AgentBoxError, "rename the host kubeconfig"):
                kubeconfigs.sync(settings, "ws", k3s_config=self.root / "not-read")
            self.assertEqual((self.kube / name).read_text(), STATIC)
            workspace = Workspace(self.root, self.root)
            with mock.patch.object(runtime, "workspace_transition_lock") as lock:
                with self.assertRaisesRegex(AgentBoxError, "rename the host kubeconfig"):
                    runtime.prepare_k3s(settings, workspace, runtime.workspace_runtime_state(workspace))
            lock.assert_not_called()


class BoxTests(IsolatedKube):
    def test_a_launch_refused_by_a_running_box_leaves_its_copies_alone(self):
        """--no-kubeconfigs against a running box with copies must not delete them under it."""
        self.write("a", STATIC)
        kubeconfigs.sync(kube_config(["a"]), "ws")
        spec = mock.Mock(creation_config=kube_config(enabled=False), runtime_state=mock.Mock(root=Path("/state/ws")))
        with mock.patch.object(runtime, "workspace_transition_lock", side_effect=lambda _workspace: nullcontext()), \
             mock.patch.object(runtime, "confirm_k3s"), \
             mock.patch.object(runtime, "ensure_workspace_container",
                               side_effect=runtime.AgentBoxError("incompatible")):
            with self.assertRaises(runtime.AgentBoxError):
                runtime.launch_in_workspace_container(spec, mock.Mock(), ["bash"], [])
        self.assertTrue(self.copy("a").exists())


class SessionSwitchTests(unittest.TestCase):
    def test_the_session_flag_overrides_the_saved_switch_both_ways(self):
        for argv, saved, expected in ((["--kubeconfigs"], False, True), (["--no-kubeconfigs"], True, False)):
            options, rest = launch_options.parse([*argv, "claude"])
            self.assertEqual(rest, ["claude"])
            config = kube_config(["a"], enabled=saved)
            launch_options.apply(config, options.overrides)
            self.assertIs(config.credentials.kubernetes.enabled, expected)
            self.assertEqual(config.credentials.kubernetes.files, ["a"])

    def test_turning_forwarding_on_with_nothing_chosen_says_what_is_missing(self):
        """The launch still does what was asked for, so the empty selection is named instead of refused."""
        config = kube_config(enabled=False)
        launch_options.apply(config, {"kubeconfigs": True})
        [line] = launch_options.ineffective(config, {"kubeconfigs": True})
        self.assertIn("--kubeconfigs has nothing to forward", line)
        self.assertEqual(launch_options.ineffective(kube_config(), {"kubeconfigs": False}), [])


if __name__ == "__main__":
    unittest.main()
