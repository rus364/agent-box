"""Registry and Helm logins reach a box only as chosen, each from its own source.

Forwarding copies live credentials, so the risks are the ones tested here:
an unchosen login leaking into the box, one source's entries landing in
another's file, a stale copy outliving its switch, a credential in Podman's
argv, and a renewed host login never reaching a running box.
"""
import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

from agent_box import launch_options, registries, runtime
from agent_box.config import Config
from agent_box.workspace import Workspace

REPOSITORIES = """\
apiVersion: ""
generated: "2026-01-01T00:00:00Z"
repositories:
- caFile: ""
  certFile: ""
  insecure_skip_tls_verify: false
  keyFile: ""
  name: private
  pass_credentials_all: true
  password: "p\\"a#ss\\x41"
  url: https://user:secret@charts.example/PATH-SECRET/private?token=SECRET#frag
  username: robot
- name: public
  password: ''
  url: https://charts.example/public  # a comment
  username: 'it''s'
"""


def registry_config(hosts=(), repositories=(), enabled=True):
    config = Config()
    config.credentials.registries.enabled = enabled
    config.credentials.registries.hosts = list(hosts)
    config.credentials.registries.helm_repositories = list(repositories)
    return config


class IsolatedSources(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime_auth = self.root / "run/containers/auth.json"
        self.config_auth = self.root / "config/containers/auth.json"
        self.helm_auth = self.root / "config/helm/registry/config.json"
        self.repositories = self.root / "config/helm/repositories.yaml"
        for patcher in (
                mock.patch.object(registries, "CONTAINERS_AUTH_FILES", (self.runtime_auth, self.config_auth)),
                mock.patch.object(registries, "HELM_REGISTRY_CONFIG", self.helm_auth),
                mock.patch.object(registries, "HELM_REPOSITORY_CONFIG", self.repositories),
                mock.patch.object(registries, "REGISTRY_RUNTIME_DIR", self.root / "state")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value))

    def rendered(self, name, workspace="ws"):
        return json.loads((registries.runtime_dir(workspace) / name).read_text())


class ConfigTests(unittest.TestCase):
    def test_nothing_is_forwarded_until_asked_for(self):
        registries_config = Config().credentials.registries
        self.assertEqual((registries_config.enabled, registries_config.hosts, registries_config.helm_repositories),
                         (False, [], []))
        self.assertFalse(registries_config.active)

    def test_round_trips_and_drops_entries_no_registry_could_match(self):
        loaded = Config.from_dict({"credentials": {"registries": {
            "enabled": True, "hosts": ["cr.yandex", " cr.yandex ", "", "two words", 7],
            "helm_repositories": ["private", " private charts ", "", "private"]}}}).credentials.registries
        self.assertEqual((loaded.enabled, loaded.hosts, loaded.helm_repositories),
                         (True, ["cr.yandex"], ["private", " private charts "]))
        self.assertEqual(Config.from_dict(Config().to_dict()).credentials.registries.to_dict(),
                         Config().credentials.registries.to_dict())


class FilteringTests(IsolatedSources):
    def test_only_chosen_hosts_reach_each_tool_from_its_own_source(self):
        """Helm and podman keep different logins; merging them would hand each the other's."""
        self.write(self.runtime_auth, {"auths": {"cr.yandex": {"auth": "runtime"},
                                                 "cr.yandex/folder/app": {"auth": "scoped"},
                                                 "other.example": {"auth": "unchosen"}}})
        self.write(self.config_auth, {"auths": {"cr.yandex": {"auth": "stale"}, "registry.b": {"auth": "saved"}}})
        self.write(self.helm_auth, {"auths": {"https://registry.b/v2/": {"auth": "helm"},
                                              "other.example": {"auth": "unchosen"}}})
        problems = registries.sync(registry_config(["cr.yandex", "registry.b"]), "ws")
        self.assertEqual(problems, [])
        self.assertEqual(self.rendered("containers/auth.json"), {"auths": {
            "cr.yandex": {"auth": "runtime"}, "cr.yandex/folder/app": {"auth": "scoped"},
            "registry.b": {"auth": "saved"}}})
        self.assertEqual(self.rendered("helm/registry/config.json"), {"auths": {"https://registry.b/v2/": {"auth": "helm"}}})
        self.assertFalse((registries.runtime_dir("ws") / "helm/repositories.yaml").exists())

    def test_scoped_logins_follow_podmans_order_across_both_files(self):
        """Podman tries the files in order per image: a later scope counts unless an earlier key covers it."""
        self.write(self.runtime_auth, {"auths": {"reg.a/team-a": {"auth": "a"}, "reg.b": {"auth": "host"}}})
        self.write(self.config_auth, {"auths": {"reg.a/team-b": {"auth": "b"}, "reg.a/team-a": {"auth": "stale"},
                                                "https://reg.b/v2/": {"auth": "legacy"}, "reg.b/team": {"auth": "covered"}}})
        registries.sync(registry_config(["reg.a", "reg.b"]), "ws")
        self.assertEqual(self.rendered("containers/auth.json"), {"auths": {
            "reg.a/team-a": {"auth": "a"}, "reg.a/team-b": {"auth": "b"}, "reg.b": {"auth": "host"}}})

    def test_a_path_ending_like_a_legacy_key_covers_only_its_own_path(self):
        """Only a URL-form key covers its whole host in podman; reg.a/team/v2 is one repository path."""
        self.write(self.runtime_auth, {"auths": {"reg.a/team/v2": {"auth": "team"}}})
        self.write(self.config_auth, {"auths": {"reg.a/other": {"auth": "other"}}})
        registries.sync(registry_config(["reg.a"]), "ws")
        self.assertEqual(sorted(self.rendered("containers/auth.json")["auths"]), ["reg.a/other", "reg.a/team/v2"])

    def test_a_nested_launch_reads_the_copy_its_box_was_given(self):
        """Inside a box HELM_REPOSITORY_CONFIG names agent-box's JSON copy, which must forward again."""
        self.write(self.repositories, REPOSITORIES)
        registries.sync(registry_config(repositories=["private"]), "outer")
        copy = registries.runtime_dir("outer") / "helm/repositories.yaml"
        with mock.patch.object(registries, "HELM_REPOSITORY_CONFIG", copy):
            self.assertEqual(registries.sync(registry_config(repositories=["private"]), "nested"), [])
        self.assertEqual(self.rendered("helm/repositories.yaml", "nested"), self.rendered("helm/repositories.yaml", "outer"))

    def test_chosen_helm_repositories_keep_their_credentials_and_types(self):
        self.write(self.repositories, REPOSITORIES)
        self.assertEqual(registries.sync(registry_config(repositories=["private"]), "ws"), [])
        rendered = self.rendered("helm/repositories.yaml")
        self.assertEqual([entry["name"] for entry in rendered["repositories"]], ["private"])
        entry = rendered["repositories"][0]
        self.assertEqual((entry["password"], entry["username"], entry["insecure_skip_tls_verify"],
                          entry["pass_credentials_all"]), ('p"a#ssA', "robot", False, True))
        self.assertFalse((registries.runtime_dir("ws") / "containers/auth.json").exists())

    def test_quoted_and_commented_values_read_as_helm_wrote_them(self):
        public = {entry["name"]: entry for entry in registries.parse_repositories(REPOSITORIES)[0]}["public"]
        self.assertEqual((public["password"], public["username"], public["url"]),
                         ("", "it's", "https://charts.example/public"))

    def test_a_nested_field_cannot_pass_for_an_entrys_own(self):
        """A nested name would index an unchosen repository, and its password, under a chosen name."""
        for nested in ("  metadata:\n    name: private\n", "  metadata:\n    - name: private\n      password: theirs\n"):
            with self.subTest(nested=nested):
                self.write(self.repositories, "repositories:\n- name: other\n  password: theirs\n" + nested
                           + "- name: private\n  password: mine\n")
                self.assertEqual(registries.sync(registry_config(repositories=["private"]), "ws"), [])
                self.assertEqual([(entry["name"], entry["password"]) for entry in
                                  self.rendered("helm/repositories.yaml")["repositories"]], [("private", "mine")])
                problems = registries.sync(registry_config(repositories=["other"]), "ws")
                self.assertEqual(len(problems), 1)
                self.assertIn("line 5", problems[0])
                self.assertIn("the entry for other cannot be read", problems[0])
                self.assertEqual(self.rendered("helm/repositories.yaml")["repositories"], [])

    def test_an_unreadable_entry_costs_only_itself(self):
        """One odd entry must not withhold every other repository; a nameless one is always reported."""
        self.write(self.repositories, "repositories:\n- url: https://x\n  password: &a x\n"
                                      "- name: kept\n  password: k\n")
        problems = registries.sync(registry_config(repositories=["kept"]), "ws")
        self.assertEqual([entry["name"] for entry in self.rendered("helm/repositories.yaml")["repositories"]], ["kept"])
        self.assertEqual(len(problems), 1)
        self.assertIn("line 3", problems[0])
        self.assertIn("an entry cannot be read", problems[0])

    def test_a_repeated_name_forwards_the_entry_helm_would_use(self):
        """Helm takes the first entry of a name, and an unreadable first one must not let the second stand in."""
        self.write(self.repositories, "repositories:\n- name: dup\n  password: first\n- name: dup\n  password: second\n")
        registries.sync(registry_config(repositories=["dup"]), "ws")
        self.assertEqual([entry["password"] for entry in self.rendered("helm/repositories.yaml")["repositories"]], ["first"])
        self.write(self.repositories, "repositories:\n- name: dup\n  password: >\n    x\n- name: dup\n  password: second\n")
        problems = registries.sync(registry_config(repositories=["dup"]), "ws")
        self.assertEqual(self.rendered("helm/repositories.yaml")["repositories"], [])
        self.assertEqual(len(problems), 1)
        self.write(self.repositories, "repositories:\n- name: dup\n  password: first\n- name: dup\n  password: >\n    x\n")
        self.assertEqual(registries.sync(registry_config(repositories=["dup"]), "ws"), [])
        self.assertEqual([entry["password"] for entry in self.rendered("helm/repositories.yaml")["repositories"]], ["first"])

    def test_values_folded_onto_more_lines_read_as_one(self):
        """go-yaml wraps a long value containing spaces; refusing it lost the repository."""
        entries, failures = registries.parse_repositories(
            'repositories:\n- name: plain\n  password: first part\n    second part\n\n    third\n  url: https://p\n'
            '- name: hash\n  password: a#b\n    c\n'
            '- name: quoted\n  password: "a b\n    c\\\n    d\\x41"\n'
            "- name: single\n  password: 'it''s\n    folded'\n")
        self.assertEqual(failures, [])
        self.assertEqual({entry["name"]: entry["password"] for entry in entries},
                         {"plain": "first part second part\nthird", "hash": "a#b c", "quoted": "a b cdA",
                          "single": "it's folded"})
        self.assertEqual(entries[0]["url"], "https://p")

    def test_a_folded_plain_value_cannot_swallow_a_nested_key_or_a_comment(self):
        for value in ("p\n    name: other", "p # note\n    more"):
            with self.subTest(value=value):
                _, failures = registries.parse_repositories(f"repositories:\n- name: n\n  password: {value}\n")
                self.assertEqual(failures, [("n", "line 4: unsupported YAML structure", 0)])

    def test_a_repeated_top_level_key_makes_the_file_ambiguous(self):
        with self.assertRaisesRegex(ValueError, "line 3"):
            registries.parse_repositories("repositories:\n- name: a\nrepositories:\n- name: b\n")

    def test_a_multi_line_password_survives_as_helm_writes_it(self):
        """Helm puts a JSON key used as a password in a literal block; refusing it lost every repository."""
        entries, _ = registries.parse_repositories(
            'repositories:\n- name: gcr\n  password: |-\n    {\n      "type": "key"\n    }\n\n  url: https://g\n'
            '- name: kept\n  password: |\n    line\n  username: u\n')
        self.assertEqual([(e["name"], e["password"]) for e in entries],
                         [("gcr", '{\n  "type": "key"\n}'), ("kept", "line\n")])
        self.assertEqual(entries[0]["url"], "https://g")

    def test_an_escaped_backslash_keeps_the_password_it_belongs_to(self):
        """Reading "\\\\x41" as an escape would forward a different password than the host's."""
        entries, _ = registries.parse_repositories('repositories:\n- name: a\n  password: "p\\\\x41\\\\\\"q"\n')
        self.assertEqual(entries[0]["password"], 'p\\x41\\"q')

    def test_yaml_beyond_what_helm_writes_is_refused_rather_than_half_read(self):
        self.write(self.repositories, "repositories:\n- name: private\n  password: >\n    secret\n")
        problems = registries.sync(registry_config(repositories=["private"]), "ws")
        self.assertEqual(len(problems), 1)
        self.assertIn("line 3", problems[0])
        self.write(self.repositories, "repositories:\n  key: value\n")
        problems = registries.sync(registry_config(repositories=["private"]), "ws")
        self.assertIn("no Helm repository is forwarded", problems[0])
        self.assertEqual(self.rendered("helm/repositories.yaml")["repositories"], [])

    def test_rendered_copies_are_private_to_the_user(self):
        self.write(self.runtime_auth, {"auths": {"cr.yandex": {"auth": "runtime"}}})
        registries.sync(registry_config(["cr.yandex"]), "ws")
        directory = registries.runtime_dir("ws")
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
        self.assertEqual({path.stat().st_mode & 0o777 for path in directory.rglob("*") if path.is_file()}, {0o600})
        self.assertEqual({path.stat().st_mode & 0o777 for path in directory.rglob("*") if path.is_dir()}, {0o700})

    def test_nested_podman_keeps_its_storage_driver_under_forwarded_logins(self):
        """The read-only copy hides the image's ~/.config/containers, and rootless
        Podman reads its storage driver from nowhere else; without the image's
        storage.conf there, forwarding a login would leave nested Podman on an
        auto-detected backend instead of the configured overlay."""
        from agent_box import nested_podman
        self.write(self.runtime_auth, {"auths": {"cr.yandex": {"auth": "runtime"}}})
        config = registry_config(["cr.yandex"])
        config.box.tools.groups["podman"] = True
        storage = registries.runtime_dir("ws") / "containers/storage.conf"
        registries.sync(config, "ws")
        self.assertEqual(storage.read_text(), nested_podman.USER_STORAGE_CONF)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(nested_podman.os, "chown"):
            (Path(tmp) / "etc").mkdir()
            nested_podman.configure_image(Path(tmp), "tester", 1000, 1000, Path("/home/tester"),
                                          [[1, 999]], [[1, 999]])
            image = Path(tmp) / "home/tester/.config/containers"
            self.assertEqual({path.name: path.read_text() for path in image.iterdir()},
                             {"storage.conf": storage.read_text()})
        # Without nested Podman nothing beyond the login is added.
        config.box.tools.groups["podman"] = False
        registries.sync(config, "ws")
        self.assertFalse(storage.exists())

    def test_a_renewed_host_login_replaces_the_copy_inside_the_mounted_directory(self):
        """The box mounts the directory, so only a replace within it reaches a running box."""
        self.write(self.runtime_auth, {"auths": {"cr.yandex": {"auth": "old"}}})
        config = registry_config(["cr.yandex"])
        registries.sync(config, "ws")
        mounted = {path: path.stat().st_ino for path, _, _ in registries.mounts(config, "ws")}
        self.write(self.runtime_auth, {"auths": {"cr.yandex": {"auth": "renewed"}}})
        registries.sync(registry_config(["cr.yandex"]), "ws")
        self.assertEqual(self.rendered("containers/auth.json"), {"auths": {"cr.yandex": {"auth": "renewed"}}})
        self.assertEqual({path: path.stat().st_ino for path in mounted}, mounted)

    def test_turning_forwarding_off_removes_the_copies(self):
        self.write(self.runtime_auth, {"auths": {"cr.yandex": {"auth": "runtime"}}})
        registries.sync(registry_config(["cr.yandex"]), "ws")
        for config in (registry_config(["cr.yandex"], enabled=False), registry_config()):
            registries.sync(registry_config(["cr.yandex"]), "ws")
            self.assertEqual(registries.sync(config, "ws"), [])
            self.assertFalse(registries.runtime_dir("ws").exists())
            self.assertEqual(registries.mounts(config, "ws"), [])


class SourceLocationTests(unittest.TestCase):
    def test_logins_are_read_where_the_tools_read_them(self):
        """A nested launch finds the copies its box names; a moved file on the host is followed too."""
        import os
        import subprocess
        import sys
        env = {**os.environ, "REGISTRY_AUTH_FILE": "/copies/auth.json",
               "HELM_REGISTRY_CONFIG": "/copies/helm-registry.json", "HELM_REPOSITORY_CONFIG": "/copies/repos.yaml"}
        shown = subprocess.run(
            [sys.executable, "-c", "from agent_box import paths; print(paths.CONTAINERS_AUTH_FILES, "
             "paths.HELM_REGISTRY_CONFIG, paths.HELM_REPOSITORY_CONFIG)"],
            cwd=Path(registries.__file__).parent.parent, env=env, capture_output=True, text=True, check=True).stdout
        self.assertEqual(shown.split(), ["(PosixPath('/copies/auth.json'),)", "/copies/helm-registry.json",
                                         "/copies/repos.yaml"])


class DiagnosticTests(IsolatedSources):
    def test_what_cannot_be_forwarded_is_reported_without_failing_the_launch(self):
        self.write(self.runtime_auth, {"auths": {"docker.io": {}}, "credsStore": "secretservice",
                                       "credHelpers": {"cr.yandex": "yc"}})
        self.write(self.helm_auth, "{not json")
        self.write(self.repositories, REPOSITORIES)
        problems = registries.sync(registry_config(["cr.yandex", "docker.io", "gone.example"], ["missing"]), "ws")
        self.assertEqual(len(problems), 5, problems)
        text = "\n".join(problems)
        self.assertIn(str(self.helm_auth), text)
        self.assertIn(f"Registry cr.yandex: the login in {self.runtime_auth} is kept by a credential helper", text)
        self.assertIn(f"Registry docker.io: the login in {self.runtime_auth} is kept by a credential helper", text)
        self.assertIn("Registry gone.example has no stored login", text)
        self.assertIn("Helm repository missing is not in", text)
        self.assertEqual(self.rendered("containers/auth.json"), {"auths": {}})

    def test_a_login_stored_for_one_tool_does_not_hide_the_others_helper(self):
        """Helm working says nothing about podman, whose auth file would stay silently empty."""
        self.write(self.runtime_auth, {"auths": {}, "credHelpers": {"cr.yandex": "yc"}})
        self.write(self.helm_auth, {"auths": {"cr.yandex": {"auth": "helm"}}})
        problems = registries.sync(registry_config(["cr.yandex"]), "ws")
        self.assertEqual(self.rendered("helm/registry/config.json"), {"auths": {"cr.yandex": {"auth": "helm"}}})
        self.assertEqual(self.rendered("containers/auth.json"), {"auths": {}})
        self.assertEqual(len(problems), 1)
        self.assertIn(str(self.runtime_auth), problems[0])

    def test_missing_sources_forward_nothing_and_say_so(self):
        problems = registries.sync(registry_config(["cr.yandex"], ["private"]), "ws")
        self.assertEqual([problem.split(" ", 2)[:2] for problem in problems],
                         [["Registry", "cr.yandex"], ["Helm", "repository"]])


class MenuTests(IsolatedSources):
    def test_choices_show_where_each_login_lives_and_keep_vanished_choices_visible(self):
        self.write(self.runtime_auth, {"auths": {"cr.yandex": {"auth": "SECRET-A"}}, "credHelpers": {"gcr.io": "gcloud"}})
        self.write(self.helm_auth, {"auths": {"cr.yandex": {"auth": "SECRET-B"}, "registry.b": {"auth": "SECRET-C"}}})
        self.write(self.repositories, REPOSITORIES)
        hosts, host_details, problems = registries.choices("hosts", ["old.example", "cr.yandex"])
        self.assertEqual(hosts, ["cr.yandex", "gcr.io", "registry.b", "old.example"])
        self.assertIn(str(self.runtime_auth), host_details[0])
        self.assertIn(str(self.helm_auth), host_details[0])
        self.assertIn("credential helper, not forwarded", host_details[1])
        self.assertIn("no longer found", host_details[3])
        names, name_details, _ = registries.choices("helm_repositories", [])
        self.assertEqual(names, ["private", "public"])
        self.assertIn("https://charts.example in", name_details[0])
        shown = "\n".join([*host_details, *name_details, *problems])
        for secret in ("SECRET", "secret@", "user:", 'p\\"a'):
            self.assertNotIn(secret, shown)

    def test_a_credential_store_host_is_listed_as_one(self):
        """The menu must show what launch will report, not call the host missing."""
        self.write(self.runtime_auth, {"auths": {"docker.io": {}}, "credsStore": "secretservice"})
        hosts, details, _ = registries.choices("hosts", ["docker.io"])
        self.assertEqual(hosts, ["docker.io"])
        self.assertIn("credential helper, not forwarded", details[0])

    def test_a_malformed_repository_url_leaves_the_menu_usable(self):
        self.write(self.repositories, "repositories:\n- name: odd\n  url: https://[charts.example\n- name: fine\n  url: https://f\n")
        names, details, _ = registries.choices("helm_repositories", [])
        self.assertEqual(names, ["fine", "odd"])
        self.assertIn("(unreadable URL)", details[1])

    def test_an_unreadable_source_is_named_rather_than_looking_empty(self):
        self.write(self.config_auth, "[]")
        _, _, problems = registries.choices("hosts", [])
        self.assertEqual(len(problems), 1)
        self.assertIn(str(self.config_auth), problems[0])


class BoxTests(IsolatedSources):
    def test_the_box_gets_paths_and_a_read_only_directory_never_a_credential(self):
        self.write(self.runtime_auth, {"auths": {"cr.yandex": {"auth": "SECRET"}}})
        config = registry_config(["cr.yandex"], ["private"])
        workspace = Workspace(Path("/project"), Path("/project"))
        state = runtime.workspace_runtime_state(workspace)
        args = runtime.container_lifetime_args(workspace, [], Path("/checkout"), config, runtime_state=state)
        root = registries.runtime_dir(state.root.name)
        for source, target in ((root / "containers", runtime.HOST_HOME / ".config/containers"),
                               (root / "helm", runtime.HOST_HOME / ".config/helm")):
            self.assertIn(f"type=bind,src={source},dst={target},ro=true", args)
        overrides = ("REGISTRY_AUTH_FILE", "HELM_REGISTRY_CONFIG", "HELM_REPOSITORY_CONFIG")
        self.assertFalse(any("SECRET" in arg or any(arg.startswith(f"--env={key}=") for key in overrides)
                             for arg in args))
        plain = runtime.container_lifetime_args(workspace, [], Path("/checkout"), Config(), runtime_state=state)
        self.assertFalse(any(str(root) in arg for arg in plain))

    def test_a_launch_refused_by_a_running_box_leaves_its_logins_alone(self):
        """--no-registries against a running box with logins must not delete them under it."""
        self.write(self.runtime_auth, {"auths": {"cr.yandex": {"auth": "runtime"}}})
        registries.sync(registry_config(["cr.yandex"]), "ws")
        spec = mock.Mock(creation_config=registry_config(enabled=False), runtime_state=mock.Mock(root=Path("/state/ws")))
        with mock.patch.object(runtime, "workspace_transition_lock", side_effect=lambda _workspace: nullcontext()), \
             mock.patch.object(runtime, "confirm_k3s"), \
             mock.patch.object(runtime, "ensure_workspace_container",
                               side_effect=runtime.AgentBoxError("incompatible")):
            with self.assertRaises(runtime.AgentBoxError):
                runtime.launch_in_workspace_container(spec, mock.Mock(), ["bash"], [])
        self.assertEqual(self.rendered("containers/auth.json"), {"auths": {"cr.yandex": {"auth": "runtime"}}})


class SessionSwitchTests(unittest.TestCase):
    def test_the_session_flag_overrides_the_saved_switch_both_ways(self):
        for argv, saved, expected in ((["--registries"], False, True), (["--no-registries"], True, False)):
            options, rest = launch_options.parse([*argv, "claude"])
            self.assertEqual(rest, ["claude"])
            config = registry_config(["cr.yandex"], enabled=saved)
            launch_options.apply(config, options.overrides)
            self.assertIs(config.credentials.registries.enabled, expected)
            self.assertEqual(config.credentials.registries.hosts, ["cr.yandex"])

    def test_turning_forwarding_on_with_nothing_chosen_says_what_is_missing(self):
        """The launch still does what was asked for, so the empty selection is named instead of refused."""
        config = registry_config(enabled=False)
        config.credentials.registries.hosts = []
        launch_options.apply(config, {"registries": True})
        [line] = launch_options.ineffective(config, {"registries": True})
        self.assertIn("--registries has nothing to forward", line)
        self.assertEqual(launch_options.ineffective(registry_config(), {"registries": False}), [])


if __name__ == "__main__":
    unittest.main()
