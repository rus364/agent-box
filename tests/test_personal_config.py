"""The owner can grant access to one project; its repository, other projects and agents cannot."""
import contextlib
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_box import cli, config as config_module, config_menu, paths, personal_config, project_config, runtime, upgrades, workflow_state
from agent_box.config import Config, TrackerConnection, effective_config, save_config
from agent_box.errors import AgentBoxError
from agent_box.launch_options import LaunchOptions
from agent_box.workspace import resolve_workspace
from test_config_menu import Screen, select
from test_workflow_session_storage import bind_checkout

GRANTS = {"credentials": {"github": {"token": True}, "kubernetes": {"enabled": True, "files": ["dev"]}},
          "host": {"personal_browser": {"enabled": True, "profiles": ["Profile 1"]}},
          "agents": {"default": "codex", "claude": {"bypass_permissions": True}},
          "box": {"network": {"mode": "host"}, "env": {"set": {"STAGE": "secret-value"}}}}


class PersonalConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.first, self.second = self.root / "first", self.root / "second"
        for project in (self.first, self.second):
            (project / "src").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", project], check=True)

        def die(message):
            raise AgentBoxError(message)

        environment = {key: value for key, value in os.environ.items() if key != "AGENT_BOX_RUNTIME_CONFIG"}
        for patcher in (patch.dict(os.environ, environment, clear=True),
                        patch.object(config_module, "CONFIG_FILE", self.root / "config" / "config.json"),
                        patch.object(runtime, "inside_box", return_value=False),
                        # A saved setting can apply integrations, and tests must not reach the real home.
                        patch.object(upgrades, "reconcile", return_value=[]),
                        patch.object(cli, "_inside_session", side_effect=lambda: "AGENT_BOX_RUNTIME_CONFIG" in os.environ),
                        patch.object(cli, "die", side_effect=die)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.first)

    def save(self, settings, project=None):
        personal_config.save(project or self.first, settings, baseline=Config())

    def run_set(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            cli.config_command(["set", *args])
        return output.getvalue()

    def move(self, directory):
        """Run the next command elsewhere, as the entry point does; True when it had to restart itself."""
        os.chdir(directory)
        with patch.object(personal_config.os, "execve") as restart:
            personal_config.leave_session()
            if not restart.called:
                return False
            environment = restart.call_args.args[2]
            os.environ.clear()
            os.environ.update(environment)
            restart.reset_mock()
            personal_config.leave_session()
            restart.assert_not_called()
        return True

    def session(self, config, *, container=False):
        """Enter the session a launch with ``config`` would render."""
        directory = self.root / f"session-{container}"
        runtime.sync_tracker_runtime(config, directory, policy=True, container=container)
        return patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(directory / "config.json")})

    def test_personal_settings_win_over_the_repository_and_flags_win_over_both(self):
        """The owner's explicit choice for a project is more specific than the file everyone shares."""
        save_config(Config())
        project_config.save(self.first / ".agent-box.json",
                            {"workflow": {"auto_push": False, "parallel_tasks": 5}, "box": {"browser": {"enabled": True}}})
        self.save({"workflow": {"parallel_tasks": 2}, "host": {"personal_browser": {"profiles": ["Work"]}}})
        os.chdir(self.first / "src")
        config = effective_config()
        self.assertEqual((config.workflow.parallel_tasks, config.workflow.auto_push), (2, False))
        self.assertTrue(config.box.browser.enabled)
        launched = runtime.launch_config(LaunchOptions(overrides={"personal-browser-profile": "Flag"}))
        self.assertEqual(launched.host.personal_browser.profiles, ["Flag"])

    def test_grants_reach_a_launch_of_their_project_only(self):
        """A credential or browser choice for one project must not follow the user into another."""
        self.save(GRANTS)
        config = runtime.launch_config()
        self.assertTrue(config.credentials.github.token)
        self.assertEqual(config.credentials.kubernetes.files, ["dev"])
        self.assertEqual(config.host.personal_browser.profiles, ["Profile 1"])
        self.assertEqual((config.agents.default, config.box.network.mode), ("codex", "host"))
        self.assertTrue(config.agents.claude.bypass_permissions)
        self.assertEqual(config.box.env.set["STAGE"], "secret-value")
        os.chdir(self.second)
        self.assertEqual(runtime.launch_config().to_dict(), Config().to_dict())

    def test_a_session_keeps_its_own_grants_and_drops_them_in_another_project(self):
        """A nested launch elsewhere starts from the global values, not from the project it was opened in."""
        saved = Config()
        saved.credentials.github.config = True
        save_config(saved)
        self.save({**GRANTS, "credentials": {"github": {"token": True, "config": False}}, "workflow": {"parallel_tasks": 7}})
        with self.session(runtime.launch_config()):
            # A later edit must not reach a session that is already running.
            self.save({})
            here = effective_config()
            self.assertEqual((here.credentials.github.token, here.credentials.github.config), (True, False))
            self.assertEqual((here.agents.default, here.workflow.parallel_tasks), ("codex", 7))
            self.assertFalse(effective_config(include_project=False).credentials.github.token)
            self.save({"workflow": {"parallel_tasks": 1}}, self.second)
            os.chdir(self.second)
            there = runtime.launch_config()
            self.assertEqual((there.credentials.github.token, there.credentials.github.config), (False, True))
            self.assertEqual((there.agents.default, there.box.network.mode), ("claude", "default"))
            self.assertFalse(there.agents.claude.bypass_permissions)
            self.assertEqual(there.workflow.parallel_tasks, 1)

    def test_a_box_uses_only_its_session_copy(self):
        """The host's file is not mounted, and a same-named path inside the box is not the owner's choice."""
        self.save(GRANTS)
        with self.session(runtime.launch_config(), container=True) as _, patch.object(runtime, "inside_box", return_value=True):
            snapshot = Path(os.environ["AGENT_BOX_RUNTIME_CONFIG"]).read_text()
            self.assertNotIn("secret-value", snapshot)
            self.assertNotIn("Profile 1", snapshot)
            self.save({"workflow": {"parallel_tasks": 9}}, self.second)
            self.assertTrue(effective_config().credentials.github.token)
            os.chdir(self.second)
            self.assertEqual(effective_config().workflow.parallel_tasks, Config().workflow.parallel_tasks)
            self.assertFalse(effective_config().credentials.github.token)

    def test_the_tracker_can_be_enabled_for_one_project_with_the_global_account(self):
        """The session needs the saved token although the global switch is off."""
        saved = Config()
        saved.tracker.provider = "vikunja"
        saved.tracker.connections["vikunja"] = TrackerConnection("https://tracker.example", "token")
        save_config(saved)
        personal_config.save(self.first, {"tracker": {"enabled": True}}, baseline=saved)
        with self.session(runtime.launch_config()):
            config = effective_config()
            self.assertTrue(config.tracker.enabled)
            self.assertEqual(config_module.session_account(config).connection("vikunja").token, "token")
            os.chdir(self.second)
            self.assertFalse(effective_config().tracker.enabled)

    def test_notifications_can_be_silenced_for_a_project_and_restored_by_a_flag(self):
        """Hooks read the global file, so the project's choice has to travel like --no-notify."""
        saved = Config()
        saved.host.notifications.enabled = True
        saved.host.notifications.telegram_token, saved.host.notifications.telegram_chat_id = "token", "1"
        save_config(saved)
        personal_config.save(self.first, {"host": {"notifications": {"enabled": False}}}, baseline=saved)
        silenced = runtime.launch_config()
        self.assertEqual((silenced.host.notifications.enabled, silenced._launch["notify"]), (False, False))
        self.assertTrue(runtime.launch_config(LaunchOptions(overrides={"notify": True})).host.notifications.enabled)
        with self.assertRaisesRegex(AgentBoxError, "only turn notifications off"):
            self.save({"host": {"notifications": {"enabled": True}}})

    def test_a_disabled_proxy_stays_disabled_for_a_nested_host_launch(self):
        """That launch reads the saved proxy again because a session snapshot omits it."""
        saved = Config()
        saved.agents.proxy.enabled, saved.agents.proxy.url = True, "http://proxy.example:8080"
        save_config(saved)
        personal_config.save(self.first, {"agents": {"proxy": {"enabled": False}}}, baseline=saved)
        with self.session(runtime.launch_config()):
            # The session keeps its choice when the file changes, although it never holds the address.
            personal_config.save(self.first, {}, baseline=saved)
            with self.session(runtime.launch_config()):
                self.assertEqual(runtime.agent_proxy_environment(runtime.launch_config(), {}), {})
                # Requests about quota, models and logins start from the session without its project.
                self.assertEqual(runtime.agent_proxy_environment(runtime.runtime_config_base(), {}), {})
            self.assertNotIn("proxy.example", Path(os.environ["AGENT_BOX_RUNTIME_CONFIG"]).read_text())
            os.chdir(self.second)
            self.assertTrue(runtime.agent_proxy_environment(runtime.launch_config(), {}))
            self.assertTrue(runtime.agent_proxy_environment(runtime.runtime_config_base(), {}))

    def test_one_projects_proxy_login_never_reaches_the_next_project(self):
        """A project that forwards HTTPS_PROXY means its own shell's value, not another project's account."""
        saved = Config()
        saved.agents.proxy.url, saved.agents.proxy.username, saved.agents.proxy.password = "http://proxy.example:8080", "a", "b"
        save_config(saved)
        personal_config.save(self.first, {"agents": {"proxy": {"enabled": True}}}, baseline=saved)
        personal_config.save(self.second, {"box": {"env": {"forward": ["HTTPS_PROXY"]}}}, baseline=saved)
        launched = runtime.launch_config()
        with self.session(launched):
            os.environ.update(runtime.agent_proxy_environment(launched, {}))
            self.assertIn("a:b@", os.environ["HTTPS_PROXY"])
            self.assertFalse(self.move(self.first / "src"))
            self.assertTrue(self.move(self.second))
            self.assertFalse(any("proxy.example" in value for value in os.environ.values()))
            self.assertEqual(runtime.agent_proxy_environment(runtime.launch_config(), {}), {})

    def test_an_external_api_session_cannot_bring_back_the_first_projects_key(self):
        """Such a session keeps the variables it replaced in a file for the agents it starts."""
        from agent_box.external_launch import BASELINE_ENV, builtin_environment
        self.save({"box": {"env": {"set": {"ANTHROPIC_API_KEY": "first-key"}}}})
        baseline = self.root / "baseline.json"
        baseline.write_text(json.dumps({"ANTHROPIC_API_KEY": "first-key", "ANTHROPIC_BASE_URL": None}))
        with self.session(runtime.launch_config()):
            os.environ.update({BASELINE_ENV: str(baseline), "ANTHROPIC_BASE_URL": "https://external.example"})
            self.assertFalse(self.move(self.first / "src"))
            self.assertTrue(self.move(self.second))
            self.assertFalse(builtin_environment(os.environ).keys() & {"ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"})

    def test_workflow_storage_of_one_project_never_reaches_the_next_project(self):
        """The next project's directories count only while no earlier launch named the path for it."""
        saved = Config()
        saved.workflow.enabled = saved.tracker.enabled = True
        bind_checkout(self.first)
        chosen, own = str(self.root / "chosen"), str(self.root / "own")
        for assigned, shell, shared, kept in (
                ({"XDG_DATA_HOME": chosen}, None, None, None), ({"AGENT_BOX_STATE_DIR": chosen}, own, None, own),
                ({"AGENT_BOX_WORKFLOW_STATE": chosen}, own, None, own), ({"AGENT_BOX_STATE_DIR": chosen}, None, own, own),
                ({}, None, own, own), ({}, own, None, own),
                ({}, None, None, None), ({"AGENT_BOX_STATE_DIR": "../chosen"}, None, None, None)):
            with self.subTest(assigned=assigned, shell=shell, shared=shared), patch.dict(os.environ):
                os.chdir(self.first)
                os.environ.pop("AGENT_BOX_STATE_DIR", None)
                os.environ.pop("AGENT_BOX_WORKFLOW_STATE", None)
                if shell:
                    os.environ["AGENT_BOX_WORKFLOW_STATE"] = shell
                saved.box.env.set = {"AGENT_BOX_WORKFLOW_STATE": shared} if shared else {}
                save_config(saved)
                self.save({"box": {"env": {"set": assigned}}} if assigned else {})
                with patch.object(runtime.shutil, "which", return_value="/usr/bin/codex"), \
                        patch.object(runtime, "tmux_enabled", return_value=False), \
                        patch.object(runtime, "prepare_repository_guidance"), \
                        patch.object(runtime.subprocess, "call", return_value=0) as call:
                    self.assertEqual(runtime.host_main("codex", []), 0)
                exported = call.call_args.kwargs["env"]
                self.assertTrue(exported[workflow_state.HANDOFF_DIR_ENV])
                os.environ.update(exported)
                relative = chosen + "/workflow" if "../chosen" in assigned.values() else None
                self.assertEqual(os.environ.get("AGENT_BOX_WORKFLOW_STATE"),
                                 relative or assigned.get("AGENT_BOX_WORKFLOW_STATE", kept))
                self.move(self.second)
                self.assertEqual(os.environ.get("AGENT_BOX_WORKFLOW_STATE"), kept)

    def test_a_replaced_place_stays_out_of_a_box_and_returns_on_the_host(self):
        """A box cannot open another project, so the value it replaced would only be exposed there."""
        os.environ.update({"MODEL_PATH": "/private/model", "AGENT_BOX_WORKFLOW_STATE": "/private/workflow"})
        self.save({"box": {"env": {"set": {"MODEL_PATH": "/first/fixture"}}}})
        launched = runtime.launch_config()
        personal_config.record_environment(launched, ("AGENT_BOX_WORKFLOW_STATE",))  # As Antigravity does.
        with self.session(launched, container=True):
            self.assertNotIn("/private/", Path(os.environ["AGENT_BOX_RUNTIME_CONFIG"]).read_text())
        with self.session(launched):
            os.environ.update({"MODEL_PATH": "/first/fixture", "AGENT_BOX_WORKFLOW_STATE": "/profile/workflow"})
            self.assertTrue(self.move(self.second))
            self.assertEqual((os.environ["MODEL_PATH"], os.environ["AGENT_BOX_WORKFLOW_STATE"]),
                             ("/private/model", "/private/workflow"))

    def test_the_login_of_one_projects_cluster_never_reaches_the_next_project(self):
        """The launch adds it by itself, so no setting names it; the shell's own choice must come back."""
        os.environ["KUBECONFIG"] = "/home/user/.kube/own"
        self.save({"box": {"k3s": {"enabled": True}}})
        config = runtime.launch_config()
        personal_config.record_environment(config, ("KUBECONFIG", "AGENT_BOX_HOST_CLUSTER"))
        with self.session(config):
            os.environ.update(KUBECONFIG="/state/first/admin", AGENT_BOX_HOST_CLUSTER="lease")
            again = runtime.launch_config()
            personal_config.record_environment(again, ("KUBECONFIG", "AGENT_BOX_HOST_CLUSTER"))
            with self.session(again):
                self.assertFalse(self.move(self.first / "src"))
                self.assertEqual(os.environ["KUBECONFIG"], "/state/first/admin")
                self.assertTrue(self.move(self.second))
                self.assertEqual(os.environ["KUBECONFIG"], "/home/user/.kube/own")
                self.assertNotIn("AGENT_BOX_HOST_CLUSTER", os.environ)

    def test_an_account_chosen_for_one_project_never_returns_under_another_name(self):
        """MiniMax keeps the directory in its own variable and every nested command restores it."""
        from agent_box import mcode
        for name in mcode.ACCOUNT_ENV:
            os.environ.pop(name, None)
        for name in ("MINIMAX_DATA_DIR", "MAVIS_DATA_DIR"):
            with self.subTest(name=name):
                os.chdir(self.first)
                self.save({"box": {"env": {"set": {name: "/first/account"}}}})
                with self.session(runtime.launch_config()):
                    os.environ.update({mcode.BROKER: "socket", mcode.SAVED_DATA: "/first/account", mcode.SAVED_REGION: "cn",
                                       mcode.DATA_ENV: "/first/account"})
                    self.assertTrue(self.move(self.second))
                    mcode.restore_account(os.environ)
                    self.assertFalse(mcode.ACCOUNT_ENV & os.environ.keys())
        # An account of the owner's own shell is not the project's to remove.
        self.save({"workflow": {"parallel_tasks": 2}})
        os.chdir(self.first)
        with self.session(runtime.launch_config()):
            os.environ.update({mcode.BROKER: "socket", mcode.SAVED_DATA: "/own/account"})
            self.move(self.second)
            mcode.restore_account(os.environ)
            self.assertEqual(os.environ[mcode.DATA_ENV], "/own/account")

    def test_requests_without_a_project_use_the_proxy_choice_of_the_one_they_serve(self):
        """Quota and model requests read no project settings, yet the proxy is off for this project."""
        saved = Config()
        saved.agents.proxy.enabled, saved.agents.proxy.url = True, "http://proxy.example:8080"
        save_config(saved)

        def proxied():
            return bool(runtime.provider_transport_environment(runtime.runtime_config_base(), {}).get("HTTPS_PROXY"))

        self.assertTrue(proxied())
        personal_config.save(self.second, {"agents": {"proxy": {"enabled": False}}}, baseline=saved)
        self.assertTrue(proxied())
        with self.session(runtime.launch_config()):
            self.move(self.second)
            self.assertFalse(proxied())
        os.chdir(self.second)
        self.assertFalse(proxied())

    def test_requests_in_a_box_use_the_proxy_only_its_project_turned_on(self):
        """The box knows that the proxy is on but gets its address from the launch, not from the settings."""
        saved = Config()
        saved.agents.proxy.url = "http://proxy.example:8080"
        save_config(saved)
        personal_config.save(self.first, {"agents": {"proxy": {"enabled": True}}}, baseline=saved)
        launched = runtime.launch_config()
        handoff = runtime.agent_proxy_environment(launched, {})
        with self.session(launched, container=True), patch.object(runtime, "inside_box", return_value=True):
            for directory in (self.first, self.second):
                os.chdir(directory)
                environment = runtime.provider_transport_environment(runtime.runtime_config_base(), handoff)
                self.assertIn("proxy.example", environment["HTTPS_PROXY"])

    def test_a_nested_host_launch_keeps_the_projects_browser_choice(self):
        """It starts on the same desktop, so the owner should not have to repeat the choice as a flag."""
        saved = Config()
        saved.host.personal_browser.enabled, saved.host.personal_browser.profiles = True, ["Global"]
        save_config(saved)
        self.save({"host": {"personal_browser": {"profiles": ["Work"]}}})
        self.save({"host": {"personal_browser": {"enabled": False}}}, self.second)
        with self.session(runtime.launch_config()):
            browser = runtime.launch_config().host.personal_browser
            self.assertEqual((browser.enabled, browser.profiles), (True, ["Work"]))
            flagged = runtime.launch_config(LaunchOptions(overrides={"personal-browser": False})).host.personal_browser
            self.assertFalse(flagged.enabled)
            os.chdir(self.second)
            self.assertFalse(runtime.launch_config().host.personal_browser.enabled)
        os.chdir(self.first)
        with self.session(runtime.launch_config(), container=True), patch.object(runtime, "inside_box", return_value=True):
            self.assertFalse(runtime.launch_config().host.personal_browser.enabled)

    def test_project_overrides_control_new_personal_browser_launches(self):
        """Projects can opt in or out independently and workspace snapshots carry no host browser settings."""
        saved = Config()
        saved.host.personal_browser.enabled = True
        save_config(saved)
        setting = "host.personal_browser.auto_connect"
        output = self.run_set("--personal", "--dry-run", setting + "=true")
        self.assertIn('"auto_connect": true', output)
        self.assertFalse(personal_config.file_for(self.first).exists())
        self.run_set("--personal", setting + "=true")
        self.assertTrue(runtime.launch_config().host.personal_browser.auto_connect)
        os.chdir(self.second)
        self.assertFalse(runtime.launch_config().host.personal_browser.auto_connect)
        self.run_set("--personal", setting + "=false")
        saved.host.personal_browser.auto_connect = True
        save_config(saved)
        for project, expected in ((self.first, True), (self.second, False)):
            os.chdir(project)
            launched = runtime.launch_config()
            self.assertIs(launched.host.personal_browser.auto_connect, expected)
            for container in (False, True):
                with self.session(launched, container=container), patch.object(runtime, "inside_box", return_value=container):
                    snapshot = Path(os.environ["AGENT_BOX_RUNTIME_CONFIG"]).read_text()
                    self.assertNotIn('"personal_browser"', snapshot)
                    browser = runtime.launch_config().host.personal_browser
                    self.assertIs(browser.auto_connect, False if container else expected)
        self.run_set("--personal", "--reset", setting)
        self.assertTrue(runtime.launch_config().host.personal_browser.auto_connect)

    def test_a_tracker_on_another_server_is_refused_before_saving(self):
        """Launches would refuse the mismatch later, after the owner has left the settings."""
        saved = Config()
        saved.tracker.connections["vikunja"] = TrackerConnection("https://one.example", "token")
        project = {"tracker": {"provider": "vikunja", "project": "1", "connections": {"vikunja": {"url": "https://two.example"}}}}
        with self.assertRaisesRegex(AgentBoxError, "different tracker server"):
            personal_config.validate({"tracker": {"enabled": True}}, "draft", baseline=saved, project=project)
        personal_config.validate({"workflow": {"parallel_tasks": 2}}, "draft", baseline=saved, project=project)
        project["tracker"]["connections"]["vikunja"]["url"] = "https://one.example"
        personal_config.validate({"tracker": {"enabled": True}}, "draft", baseline=saved, project=project)

    def test_a_managed_worker_of_any_provider_bypasses_the_proxy_its_project_turned_off(self):
        """Built-in providers must not send the project's code through a proxy its owner excluded."""
        from agent_box import provider_runner
        saved = Config()
        saved.agents.proxy.enabled, saved.agents.proxy.url = True, "http://proxy.example:8080"
        save_config(saved)
        personal_config.save(self.first, {"agents": {"proxy": {"enabled": False}}}, baseline=saved)
        seen = []

        def transport(config, inherited, root):
            seen.append(runtime.agent_proxy_environment(config, {}, root))
            raise AgentBoxError("stop before the provider")

        def run(root):
            with patch.object(runtime, "provider_transport_environment", side_effect=transport), \
                    self.assertRaises(provider_runner.ProviderFailure):
                provider_runner._run_once({"provider": "codex", "model": "fixture", **api}, "scout", root, "brief", timeout=1,
                                          read_paths=(), diagnostics=None, on_completed=None, streams=None,
                                          on_sync_checkpoint=None, work_fds=(), repair=False)

        # The task's checkout decides, also when the command starts in another one.
        for directory, api, nested in itertools.product((self.first, self.second), ({}, {"api_provider": "named"}), (False, True)):
            os.chdir(directory)
            with self.subTest(directory=directory, api=api, nested=nested):
                with self.session(runtime.launch_config()) if nested else contextlib.nullcontext():
                    seen.clear()
                    run(self.first)
                    run(self.second)
                    self.assertEqual(seen[0], {})
                    self.assertIn("proxy.example", seen[1]["HTTPS_PROXY"])

    def test_a_nested_launch_sends_notifications_past_the_proxy_its_project_bypasses(self):
        """The session's own launch honored that choice, so the next one must not route them elsewhere."""
        saved = Config()
        saved.agents.proxy.enabled, saved.agents.proxy.url = True, "http://proxy.example:8080"
        saved.host.notifications.enabled = True
        saved.host.notifications.telegram_token, saved.host.notifications.telegram_chat_id = "token", "1"
        save_config(saved)
        personal_config.save(self.first, {"agents": {"proxy": {"no_proxy": "api.telegram.org"}}}, baseline=saved)
        with self.session(runtime.launch_config()), patch.object(runtime, "notification_invocation", return_value=True):
            self.assertEqual(runtime.session_notifications(runtime.launch_config(), "codex", [])[1], "")
            os.chdir(self.second)
            self.assertIn("proxy.example", runtime.session_notifications(runtime.launch_config(), "codex", [])[1])

    def test_a_command_in_another_project_restarts_before_it_reads_any_settings(self):
        """In a process that already resolved its paths, the first project's variables would choose the second's settings."""
        home = self.root / "xdg"
        environment = {**os.environ, "XDG_CONFIG_HOME": str(home), "NO_COLOR": "1"}
        environment.pop("AGENT_BOX_CONFIG_DIR", None)
        with patch.dict(os.environ, environment, clear=True), \
             patch.object(config_module, "CONFIG_FILE", home / "agent-box/config.json"):
            self.save({"box": {"env": {"set": {"XDG_CONFIG_HOME": str(self.root / "wrong"), "STAGE": "first"}}}})
            self.save({"workflow": {"parallel_tasks": 7}}, self.second)
            with self.session(runtime.launch_config()):
                os.environ.update(XDG_CONFIG_HOME=str(self.root / "wrong"), STAGE="first")
                result = subprocess.run([sys.executable, "-m", "agent_box", "config", "describe", "workflow.parallel_tasks"],
                                        cwd=self.second, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["fields"][0]["effective"], 7)

    def test_a_project_opened_from_another_ones_session_starts_from_saved_host_settings(self):
        """Dropped accounts, published ports, variables and silence all belong to the project that chose them."""
        saved = Config()
        saved.tracker.enabled, saved.tracker.provider = True, "vikunja"
        saved.tracker.connections["vikunja"] = TrackerConnection("https://tracker.example", "token")
        saved.host.notifications.enabled = True
        saved.host.notifications.telegram_token, saved.host.notifications.telegram_chat_id = "token", "1"
        save_config(saved)
        personal_config.save(self.first, {
            "tracker": {"enabled": False}, "host": {"notifications": {"enabled": False}},
            "box": {"network": {"ports": ["0.0.0.0:8080:80"]},
                    "env": {"set": {"STAGE": "first", "PATH": "/first", "XDG_CONFIG_HOME": "/first", "TMPDIR": "/first",
                                "AGENT_BOX_STATE_DIR": "/first"}}}}, baseline=saved)
        os.environ["TMPDIR"] = "/before"
        os.environ.setdefault("AGENT_BOX_STATE_DIR", str(self.first / "state"))
        before = {name: os.environ[name] for name in ("PATH", "XDG_CONFIG_HOME", "TMPDIR", "AGENT_BOX_STATE_DIR")}
        launched = runtime.launch_config(LaunchOptions(overrides={"api-keys": True}))
        self.assertEqual(launched.box.network.ports, ["0.0.0.0:8080:80"])
        with self.session(launched):
            os.environ.update({"STAGE": "first", "PATH": "/first", "XDG_CONFIG_HOME": "/first", "TMPDIR": "/first",
                               "AGENT_BOX_NOTIFY_OFF": "1", "AGENT_BOX_STATE_DIR": "/first"})
            self.assertFalse(self.move(self.first))
            again = runtime.launch_config()
            self.assertEqual((again.tracker.enabled, again._launch["notify"]), (False, False))
            self.assertEqual(os.environ["STAGE"], "first")
            self.assertEqual(again._project_base._personal["environment"], launched._project_base._personal["environment"])
            self.assertTrue(again._project_base._personal["silenced"])
            self.assertFalse(self.move(self.first / "src"), "a PATH without Git must not hide the project")
            self.assertTrue(self.move(self.second))
            there = runtime.launch_config()
            self.assertEqual(config_module.session_account(there).connection("vikunja").token, "token")
            self.assertTrue(there.tracker.enabled)
            self.assertEqual(there.box.network.ports, [])
            self.assertEqual(there._launch, {"api-keys": True})
            for name in ("STAGE", "AGENT_BOX_NOTIFY_OFF"):
                self.assertNotIn(name, os.environ)
            self.assertEqual({name: os.environ[name] for name in before}, before)

    def test_a_session_of_a_project_without_personal_settings_also_starts_the_next_one_afresh(self):
        """Its snapshot omits the account of a tracker that is off globally, which the next project turns on."""
        saved = Config()
        saved.tracker.provider = "vikunja"
        saved.tracker.connections["vikunja"] = TrackerConnection("https://tracker.example", "token")
        save_config(saved)
        older = runtime.launch_config()
        personal_config.save(self.second, {"tracker": {"enabled": True}}, baseline=saved)
        for launched in (older, runtime.launch_config()):
            os.chdir(self.first)
            with self.subTest(older=launched is older), self.session(launched):
                os.chdir(self.second)
                account = config_module.session_account(runtime.launch_config())
                self.assertEqual(account.connection("vikunja").token, "token")

    def test_a_nested_launch_of_the_same_project_keeps_its_variables_and_git_choice(self):
        """Names and switches are no secrets, and without them the new box silently misses what the owner chose."""
        self.save({"box": {"env": {"forward": ["DEPLOY_TOKEN"], "set": {"KEY": "secret-value"}}},
                   "credentials": {"git": {"full_config": True}}})
        with self.session(runtime.launch_config()):
            self.assertNotIn("secret-value", Path(os.environ["AGENT_BOX_RUNTIME_CONFIG"]).read_text())
            nested = runtime.launch_config()
            # The host agent runs with the variable, so its name is enough to hand the value on.
            passed = {"DEPLOY_TOKEN": "x", "KEY": "secret-value"}
            self.assertEqual(runtime.forwarded_user_values(nested, passed), passed)
            self.assertNotIn("--env=KEY=secret-value", runtime.user_env(nested, environment=passed))
            self.assertTrue(nested.credentials.git.full_config)
            os.chdir(self.second)
            self.assertEqual(runtime.launch_config().box.env.forward, [])

    def test_a_nested_launch_keeps_global_switches_beside_the_projects_own(self):
        """Changing one switch of a group must not reset its neighbours, or describe them as unknown."""
        saved = Config()
        saved.credentials.git.full_config = saved.agents.host_env.transport = True
        save_config(saved)
        self.save({"credentials": {"git": {"identity": False}}, "agents": {"host_env": {"api_keys": True}},
                   "box": {"env": {"forward": ["DEPLOY_TOKEN"]}}})
        with self.session(runtime.launch_config()):
            nested = runtime.launch_config()
            self.assertEqual((nested.credentials.git.full_config, nested.credentials.git.identity), (True, False))
            self.assertEqual((nested.agents.host_env.api_keys, nested.agents.host_env.transport), (True, True))
            fields = {field["path"]: field for field in cli.config_description()["fields"]}
            for path in ("credentials.git.identity", "agents.host_env.api_keys", "box.env.forward"):
                self.assertEqual(fields[path]["source"], "personal", path)

    def test_the_first_personal_file_does_not_change_running_sessions(self):
        """A session that did not record its project would take that file for another project's."""
        saved = Config()
        saved.tracker.enabled = True
        save_config(saved)
        with self.session(runtime.launch_config()):
            self.save({"tracker": {"enabled": False}})
            self.assertTrue(effective_config().tracker.enabled)
            self.assertTrue(runtime.launch_config().tracker.enabled)
        self.assertFalse(effective_config().tracker.enabled)

    def test_a_checkout_that_names_another_worktree_gets_no_grants(self):
        """Its metadata is written by whoever made the checkout, not by the owner of the other project."""
        self.save(GRANTS)
        subprocess.run(["git", "-C", self.second, "config", "core.worktree", self.first], check=True)
        os.chdir(self.second)
        self.assertFalse(effective_config().credentials.github.token)
        self.assertEqual(resolve_workspace().host_root, self.second)

    def test_a_redirected_git_command_cannot_lend_another_projects_grants(self):
        """Git answers for the project its environment names, wherever the launch happens."""
        self.save(GRANTS)
        outside, nested = self.root / "outside", self.first / "vendor"
        outside.mkdir()
        subprocess.run(["git", "init", "-q", nested], check=True)
        redirected = {"GIT_DIR": str(self.first / ".git"), "GIT_WORK_TREE": str(self.first)}
        with patch.dict(os.environ, redirected):
            for directory, granted in ((self.second, False), (outside, False), (nested, False), (self.first / "src", True)):
                os.chdir(directory)
                with self.subTest(directory=directory):
                    self.assertEqual(effective_config().credentials.github.token, granted)
                    # The box must belong to the project whose grants it receives.
                    self.assertEqual(resolve_workspace().host_root == self.first, granted)

    def test_repeated_launches_in_one_project_still_let_the_next_project_go(self):
        """The session copy of these settings is empty, which once dropped the record of what to undo."""
        self.save({"host": {"notifications": {"enabled": False}}, "box": {"env": {"set": {"STAGE": "first"}}}})
        for flags, silent in (({}, False), ({"notify": False}, True)):
            os.chdir(self.first)
            with self.subTest(flags=flags), self.session(runtime.launch_config()):
                os.environ.update({"STAGE": "first", "AGENT_BOX_NOTIFY_OFF": "1"})
                again = runtime.launch_config(LaunchOptions(overrides=flags))
                with self.session(again):
                    self.assertTrue(self.move(self.second))
                    there = runtime.launch_config()
                    self.assertNotIn("STAGE", os.environ)
                    self.assertEqual(there._launch.get("notify") is False, silent)

    def test_an_explicit_no_notify_still_covers_every_project_of_the_session(self):
        """The flag is about the session, unlike the project's own choice."""
        self.save({"host": {"notifications": {"enabled": False}}})
        with self.session(runtime.launch_config(LaunchOptions(overrides={"notify": False}))):
            os.environ["AGENT_BOX_NOTIFY_OFF"] = "1"
            self.move(self.second)
            self.assertFalse(runtime.launch_config()._launch["notify"])
            self.assertIn("AGENT_BOX_NOTIFY_OFF", os.environ)

    def test_one_projects_workflow_choice_never_removes_integrations_others_use(self):
        """Skills and profiles live in shared homes, so they follow every project, not the current one."""
        skills = self.root / "skills"
        with patch.object(runtime, "AGENT_SKILLS_DIR", skills), patch.object(runtime, "CODEX_HOME", self.root / "codex"), \
             patch.object(runtime, "CLAUDE_HOME", self.root / "claude"), \
             patch.object(runtime, "NOTIFY_CREDENTIALS", self.root / "notify"), \
             patch.object(runtime, "TRACKER_RUNTIME_DIR", self.root / "tracker"):
            self.save({"tracker": {"enabled": True}, "workflow": {"enabled": True}}, self.second)
            runtime.apply_config(Config())
            self.assertTrue((skills / "ab-work").is_dir())
            self.save({"workflow": {"enabled": False}})
            with self.session(runtime.launch_config(), container=True):
                runtime.apply_config(effective_config(), session=True)
            self.assertTrue((skills / "ab-work").is_dir())
            # Tier 2 is this project's; a session of the first one was rendered without it.
            tier = {"2": [{"provider": "claude", "model": "second", "effort": "high"}]}
            profile = self.root / "claude" / "agents" / "ab-worker-2.md"
            self.save({"workflow": {"enabled": True, "parallel_tasks": 2}})
            stale = runtime.launch_config()
            host = Config()
            host.workflow.enabled, host.workflow.worker.tiers = True, tier
            runtime.apply_config(host)
            self.assertTrue(profile.is_file())
            with self.session(stale, container=True):
                runtime.apply_config(effective_config(), session=True)
            self.assertTrue(profile.is_file())

            self.save({"workflow": {"enabled": False}})
            path = personal_config.file_for(self.second)
            saved = path.read_text()
            path.unlink()
            for damage in (lambda: path.write_text("{"), lambda: os.mkfifo(path), lambda: path.symlink_to(self.root / "gone")):
                damage()
                report = "\n".join(runtime.apply_config(Config()))
                self.assertIn("keeping installed skills and profiles", report)
                self.assertTrue((skills / "ab-work").is_dir() and profile.is_file())
                path.unlink()
            path.write_text(saved)
            listed = os.listdir

            def unreadable(where="."):
                if where == personal_config.directory():
                    raise PermissionError("denied")
                return listed(where)

            with patch.object(os, "listdir", side_effect=unreadable):
                runtime.apply_config(Config())
            self.assertTrue((skills / "ab-work").is_dir() and profile.is_file())
            self.save({}, self.second)
            runtime.apply_config(Config())
            self.assertFalse((skills / "ab-work").exists() or profile.exists())

    def test_one_projects_tool_brings_its_skill_but_a_repository_cannot(self):
        """The skill lands in the home every project shares, which a checkout must not change."""
        skills = self.root / "skills"
        saved = Config()
        saved.box.tools.groups["kubernetes"] = False
        project_config.save(self.first / ".agent-box.json", {"box": {"tools": {"aws": True}, "k3s": {"enabled": True}}})
        with patch.object(runtime, "AGENT_SKILLS_DIR", skills), patch.object(runtime, "CODEX_HOME", self.root / "codex"), \
             patch.object(runtime, "CLAUDE_HOME", self.root / "claude"), \
             patch.object(runtime, "NOTIFY_CREDENTIALS", self.root / "notify"), \
             patch.object(runtime, "TRACKER_RUNTIME_DIR", self.root / "tracker"):
            def applied(config=saved, **kwargs):
                runtime.apply_config(config, **kwargs)
                return {path.name for path in skills.iterdir()} - {"ab-setup"}  # It comes with any saved settings.

            save_config(saved)
            os.chdir(self.first)
            self.assertEqual(applied(effective_config()), set())
            self.save({"box": {"tools": {"yc": True}}}, self.second)
            self.save({"box": {"k3s": {"enabled": True}, "tools": {"aws": False}}})
            self.assertEqual(applied(), {"ab-yandex-cloud", "ab-kubernetes"})
            os.chdir(self.first)
            with self.session(runtime.launch_config(), container=True):
                self.assertEqual(applied(effective_config(), session=True), {"ab-yandex-cloud", "ab-kubernetes"})
            self.save({}, self.second)
            self.assertEqual(applied(), {"ab-kubernetes"})
            freehand = self.root / "freehand"
            freehand.mkdir()
            with patch.object(paths, "FREEHAND_HOME", freehand):
                for damaged in (False, True):
                    with self.subTest(damaged=damaged):
                        saved.host.tool_skills = True
                        self.assertEqual(applied(), {"ab-kubernetes"})
                        self.assertTrue((freehand / "skills/ab-kubernetes").is_dir())
                        if damaged:  # No project's file can turn the switch back on, so an unreadable one changes nothing.
                            personal_config.file_for(self.second).write_text("{")
                            (skills / "ab-aws").symlink_to(self.root / "own")  # The owner's link stays as it is.
                        saved.host.tool_skills = False
                        self.assertEqual(applied(), {"ab-aws"} if damaged else set())
                        self.assertFalse((freehand / "skills/ab-kubernetes").exists())

    def test_saving_a_tool_installs_its_skill_at_once(self):
        """Launches do not install skills, so a saved choice would otherwise wait for an unrelated `config apply`."""
        with patch.object(upgrades, "reconcile", return_value=[]) as reconcile:
            # The first settings bring ab-setup, whatever they turn on.
            for change, installs in (("box.audio=true", True), ("box.audio=false", False), ("box.tools.aws=true", True),
                                     ("box.audio=true", False), ("box.k3s.enabled=true", True),
                                     ("box.k3s.enabled=true", False), ("box.tools.aws=false", True)):
                with self.subTest(change=change):
                    reconcile.reset_mock()
                    self.run_set("--personal", change)
                    self.assertEqual(reconcile.called, installs)

    def test_every_worktree_of_a_repository_shares_its_settings_but_a_pointer_does_not(self):
        """The owner sees one project; a directory whose .git file merely names it must not get its grants."""
        self.save(GRANTS)
        git = ["git", "-c", "user.email=a@example.com", "-c", "user.name=a", "-C"]
        subprocess.run([*git, str(self.first), "commit", "-q", "--allow-empty", "-m", "first"], check=True)
        linked = self.root / "linked"
        subprocess.run([*git, str(self.first), "worktree", "add", "-q", str(linked)], check=True)
        (linked / "src").mkdir()
        bare, checkouts = self.root / "bare.git", [self.root / "one", self.root / "two"]
        subprocess.run(["git", "clone", "-q", "--bare", str(self.first), str(bare)], check=True)
        for checkout in checkouts:
            subprocess.run([*git, str(bare), "worktree", "add", "-q", str(checkout)], check=True)
        self.assertEqual({personal_config.project_root(checkout) for checkout in checkouts}, {bare})
        for pointer, granted in ((None, True), (self.first / ".git", False), (self.first / ".git/worktrees/linked", False)):
            with self.subTest(pointer=pointer):
                directory = linked / "src"
                if pointer:
                    directory = self.root / f"claimed-{pointer.name}"
                    directory.mkdir()
                    (directory / ".git").write_text(f"gitdir: {pointer}\n")
                os.chdir(directory)
                self.assertEqual(effective_config().credentials.github.token, granted)

    def test_a_task_worktree_finds_its_settings_despite_an_inherited_git_directory(self):
        """Falling back to its own path would silently drop what the owner turned off."""
        git = ["git", "-C", str(self.first), "-c", "user.email=a@example.com", "-c", "user.name=a"]
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "first"], check=True)
        worktree = self.first / ".agent-box/worktrees/5-task"
        subprocess.run([*git, "worktree", "add", "-q", "-b", "ab/5-task", str(worktree)], check=True)
        os.chdir(worktree)
        self.assertEqual(personal_config.project_root(), self.first)
        (self.second / ".agent-box.json").write_text(json.dumps({"version": 2, "workflow": {"merge_mode": "local"}}))
        with patch.dict(os.environ, {"GIT_DIR": str(self.second / ".git"), "GIT_WORK_TREE": str(self.second)}):
            self.assertEqual(personal_config.project_root(), self.first)
            # Both layers must describe one project, or their combination can be one that nobody chose.
            self.assertEqual(project_config.effective_path(), self.first / ".agent-box.json")

    def test_a_redirected_command_takes_its_settings_with_its_binding(self):
        """Tracker access that the owner gave one project must not open the board of another."""
        from agent_box.tracker import cli as tracker_cli
        saved = Config()
        saved.tracker.connections["vikunja"] = TrackerConnection("http://tracker.local", "token")
        save_config(saved)
        self.save({"tracker": {"enabled": True}})
        for root, project in ((self.first, "1"), (self.second, "2")):
            project_config.save(root / ".agent-box.json", {"tracker": {
                "provider": "vikunja", "project": project, "connections": {"vikunja": {"url": "http://tracker.local"}}}})
        os.chdir(self.first)
        self.assertEqual(tracker_cli.context()[1].project, "1")
        self.save({"tracker": {"enabled": True}, "box": {"env": {"set": {"TOKEN": "first"}}}})
        launched = runtime.launch_config()
        with patch.dict(os.environ, {"GIT_DIR": str(self.second / ".git"), "GIT_WORK_TREE": str(self.second)}):
            with self.assertRaisesRegex(AgentBoxError, "Tracker is disabled"):
                tracker_cli.context()
            # The other repository's tests must not run with this project's variables either.
            with self.session(launched), patch.dict(os.environ, {"TOKEN": "first"}):
                for arguments, restarted in (["config"], False), (["--", "workflow"], True):
                    with patch.object(sys, "argv", ["agent-box", *arguments]):
                        self.assertEqual(self.move(self.first), restarted)
                self.assertNotIn("TOKEN", os.environ)

    def test_an_empty_variable_reaches_a_box_opened_from_the_projects_session(self):
        """Empty and absent differ to many programs, as GIT_PAGER does to Git."""
        self.save({"box": {"env": {"set": {"GIT_PAGER": ""}, "forward": ["UNSET"]}}})
        for shared in {}, {"GIT_PAGER": ""}:
            base = Config()
            base.box.env.set = shared
            save_config(base)
            with self.subTest(shared), self.session(runtime.launch_config()):
                os.environ.update({"GIT_PAGER": "", "UNSET": ""})
                self.assertEqual(runtime.user_env(runtime.launch_config()), ["--env=GIT_PAGER"])

    def test_a_nested_checkout_naming_its_parent_as_worktree_keeps_its_own_settings(self):
        """Its own box would otherwise receive what the owner granted the parent."""
        nested = self.first / "vendor/nested"
        subprocess.run(["git", "init", "-q", str(nested)], check=True)
        subprocess.run(["git", "-C", nested, "config", "core.worktree", self.first], check=True)
        (nested / "src").mkdir()
        (self.first / "src/.git").mkdir(parents=True)  # Git skips an empty one, so it starts no project.
        for directory, root in ((nested, nested), (nested / "src", nested), (self.first / "src", self.first)):
            with self.subTest(directory=directory):
                os.chdir(directory)
                self.assertEqual(personal_config.project_root(), root)
                self.assertEqual(project_config.project_path().parent, root)

    def test_the_repository_file_still_cannot_name_any_granting_field(self):
        """Widening the owner's layer must not widen what a cloned project can ask for."""
        def leaves(rule, path=()):
            for key, value in rule.items():
                yield from leaves(value, (*path, key)) if isinstance(value, dict) else [(*path, key)]
        for path in leaves(personal_config.GRANT_FIELDS):
            with self.subTest(path=path):
                self.assertIsNone(project_config.project_field(path))
                self.assertIsNotNone(personal_config.personal_field(path))

    def test_global_secrets_accounts_and_shared_integrations_are_refused(self):
        """A second place for tokens, or a setting applied to files all projects share, would mislead."""
        for name, value in (("host.notifications.telegram_token", "x"), ("agents.proxy.url", "http://other"),
                            ("agents.external_apis", {}), ("tracker.connections", {}), ("tracker.project", "1"),
                            ("workflow.delegation_grant", True), ("workflow.reserve_percent", 1),
                            ("agents.claude.statusline", {}), ("host.herdr_desktop", False)):
            settings = value
            for part in reversed(name.split(".")):
                settings = {part: settings}
            with self.subTest(name=name), self.assertRaisesRegex(AgentBoxError, "not a personal project field"):
                self.save(settings)

    def test_invalid_values_and_conflicts_with_other_layers_are_refused_before_saving(self):
        """The next launch would otherwise fail, or silently fall back to a default."""
        for settings in ({"agents": {"default": "nope"}}, {"box": {"network": {"mode": "bridge"}}},
                         {"credentials": {"kubernetes": {"files": ["../x"]}}}, {"box": {"audio": "yes"}},
                         {"host": {"personal_browser": {"profiles": ["../x"]}}}):
            with self.subTest(settings=settings), self.assertRaises(AgentBoxError):
                self.save(settings)
        with self.assertRaisesRegex(AgentBoxError, "host network"):
            personal_config.save(self.first, {"box": {"network": {"mode": "host"}}}, baseline=Config(),
                                 project={"box": {"network": {"ports": ["8080:80"]}}})
        self.assertFalse(personal_config.file_for(self.first).exists())

    def test_no_box_can_mount_the_default_profiles_personal_files(self):
        """A box of another configuration directory could otherwise write grants for later launches."""
        default = self.root / "default/config.json"
        (default.parent / "projects").mkdir(parents=True)
        with patch.object(runtime.paths, "DEFAULT_HOST_CONFIG_FILE", default), \
                patch.object(runtime.herdr, "host_mount_boundaries", return_value=(set(), set())), \
                patch.object(runtime.herdr, "recovery_reservations", return_value={}), \
                patch.object(runtime, "active_mount_reservations", return_value=()):
            for source in (default.parent / "projects", default.parent / "projects/one.json"):
                with self.subTest(source=source), self.assertRaises(AgentBoxError):
                    runtime.protect_mounts({source: (source, False)})
            runtime.protect_mounts({self.first: (self.first, False)})

    def test_own_reviewers_are_accepted_beside_the_global_final_reviewer(self):
        """The final reviewer is chosen from the global lists, also when a project reviews with others."""
        saved = Config()
        saved.workflow.review.models = [{"provider": "codex", "model": "gpt-6.2-sol"}]
        saved.workflow.review.final_review, saved.workflow.review.final_reviewer = True, saved.workflow.review.models[0]
        saved = Config.from_dict(saved.to_dict())
        self.assertEqual(config_module.validate(saved), [])
        save_config(saved)
        own = {"workflow": {"review": {"models": [{"provider": "claude", "model": "opus"}]}}}
        personal_config.save(self.first, own, baseline=saved)
        self.assertEqual([item["provider"] for item in effective_config().workflow.review.models], ["claude"])
        saved.workflow.review.models = saved.workflow.review.models[:0]
        with self.assertRaisesRegex(AgentBoxError, "final_reviewer"):
            personal_config.save(self.first, own, baseline=saved)

    def test_settings_that_cannot_be_reached_stop_the_launch(self):
        """Inheriting instead would bring back what the owner turned off for this project."""
        self.save({"host": {"personal_browser": {"enabled": False}}})
        real = Path.lstat

        def denied(path):
            if path.parent == personal_config.directory():
                raise PermissionError(13, "Permission denied")
            return real(path)

        with patch.object(Path, "lstat", denied), self.assertRaisesRegex(AgentBoxError, "Permission denied"):
            runtime.launch_config()

    def test_damaged_foreign_or_newer_files_stop_and_are_never_overwritten(self):
        """Reading one as empty would drop the owner's restrictions, and saving would delete them."""
        self.save({"box": {"audio": True}})
        path = personal_config.file_for(self.first)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        document = json.loads(path.read_text())
        for content in ("{", json.dumps({**document, "version": 99}), json.dumps({**document, "path": "/other"}),
                        json.dumps({**document, "extra": 1}), '{"version": 1, "version": 1}'):
            path.write_text(content)
            with self.subTest(content=content):
                with self.assertRaises(AgentBoxError):
                    effective_config()
                with self.assertRaises(AgentBoxError):
                    self.run_set("--personal", "box.audio=false")
                self.assertEqual(path.read_text(), content)
        path.unlink()
        path.symlink_to(self.root / "elsewhere")
        for action in (effective_config, lambda: self.save({})):
            with self.assertRaisesRegex(AgentBoxError, "symlink"):
                action()

    def test_set_previews_saves_and_resets_without_printing_environment_values(self):
        """The preview goes to a terminal and scrollback; a literal value may be a secret."""
        self.assertIn("Dry run", self.run_set("--personal", "--dry-run", "box.audio=true"))
        self.assertFalse(personal_config.file_for(self.first).exists())
        output = self.run_set("--personal", "box.audio=true", 'box.env.set={"STAGE": "secret-value"}')
        self.assertIn('"audio": true', output)
        self.assertNotIn("secret-value", output)
        self.assertNotIn("other-value", self.run_set("--personal", 'box.env.set={"STAGE": "other-value"}'))
        self.run_set("--personal", "--reset", "box.env.set", "--reset", "box.audio")
        self.assertEqual(personal_config.load(self.first), {})
        self.assertFalse((self.first / ".agent-box.json").exists())

    def test_agents_can_read_but_not_change_personal_settings(self):
        """These fields grant access, so the agent that would receive it must not write them."""
        self.save({"credentials": {"github": {"token": True}}, "workflow": {"parallel_tasks": 7}})
        before = personal_config.file_for(self.first).read_bytes()
        with self.session(runtime.launch_config()):
            fields = {field["path"]: field for field in cli.config_description()["fields"]}
            for path in ("credentials.github.token", "workflow.parallel_tasks"):
                self.assertEqual(fields[path]["source"], "personal")
            self.assertFalse(fields["credentials.github.token"]["global"])
            for action in (lambda: self.run_set("--personal", "box.audio=true"), lambda: cli.config_command(["--personal"])):
                with self.assertRaisesRegex(AgentBoxError, "only you can change them"):
                    action()
        self.assertEqual(personal_config.file_for(self.first).read_bytes(), before)

    def test_describe_separates_repository_and_personal_eligibility(self):
        """An agent must know which scope to recommend, and never see a literal environment value."""
        self.save(GRANTS)
        description = cli.config_description()
        fields = {field["path"]: field for field in description["fields"]}
        self.assertNotIn("secret-value", json.dumps(description))
        self.assertEqual(description["personal_file"], str(personal_config.file_for(self.first)))
        for path, project, personal in (("host.personal_browser.enabled", False, True), ("workflow.auto_push", True, True),
                                        ("tracker.project", True, False), ("host.herdr_desktop", False, False)):
            with self.subTest(path=path):
                self.assertEqual((fields[path]["project_allowed"], fields[path]["personal_allowed"]), (project, personal))
        self.assertEqual(fields["host.personal_browser.profiles"]["personal"], ["Profile 1"])
        # A session reports host settings alike for its own project and one it moved to.
        for start in (self.first, self.second):
            os.chdir(start)
            with self.subTest(start=start), self.session(runtime.launch_config()):
                os.chdir(self.first)
                field = next(field for field in cli.config_description("host.personal_browser.profiles")["fields"])
                self.assertEqual((field["source"], "personal" in field), ("host-only", False))

    def edit(self, keys, project, personal, *, config=None):
        import curses
        screen = Screen(keys)
        with patch.object(config_menu.sys.stdin, "isatty", return_value=True), \
             patch.object(config_menu.sys.stdout, "isatty", return_value=True), \
             patch.object(curses, "wrapper", side_effect=lambda callback: callback(screen)), patch.object(curses, "curs_set"):
            return config_menu.edit(config or Config(), project=project, personal=personal), screen

    def test_the_menu_records_only_personal_choices_over_the_project_file(self):
        """Values inherited from the repository must keep following it."""
        import curses
        path = ("host", "personal_browser")
        keys = [*select("host"), "\n", *select("personal_browser", ("host",)), "\n", *select("enabled", path), " ",
                "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, screen = self.edit(keys, {"workflow": {"auto_push": False}}, {})
        self.assertEqual(result.personal, {"host": {"personal_browser": {"enabled": True}}})
        self.assertIsNone(result.project)
        drawn = "\n".join(screen.drawn)
        self.assertIn("agent-box config --personal", drawn)
        self.assertIn("[Not a personal setting]", drawn)

    def test_the_personal_menu_edits_the_projects_confirmation_setting(self):
        """The personal checkbox applies only to this project."""
        import curses
        path = ("host", "personal_browser")
        saved = Config()
        keys = [*select("host"), "\n", *select("personal_browser", ("host",)), "\n", *select("auto_connect", path), " ",
                "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, screen = self.edit(keys, {}, {}, config=saved)
        self.assertEqual(result.personal, {"host": {"personal_browser": {"auto_connect": True}}})
        self.assertIn("Connect without confirmation", "\n".join(screen.drawn))

    def test_copying_a_section_keeps_free_keyed_values(self):
        """Mirror and variable names are the user's own; dropping them would pin an empty set."""
        import curses
        project = {"box": {"k3s": {"registry_mirrors": {"docker.io": ["https://mirror.example"]}}}}
        path = ("box", "k3s")  # The menu shows its ports row under Network, one position less here.
        keys = [*select("box"), "\n", *select("k3s", ("box",)), "\n", *select("registry_mirrors", path), curses.KEY_UP, "g",
                "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, _ = self.edit(keys, project, {})
        self.assertEqual(result.personal, project)

    def test_copying_notifications_leaves_the_global_switch_inherited(self):
        """The layer can only silence a project, so a copied `true` would block saving."""
        import curses
        saved = Config()
        saved.host.notifications.enabled = True
        keys = [*select("host"), "\n", *select("notifications", ("host",)), "g", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, screen = self.edit(keys, {}, {}, config=saved)
        self.assertIn("Notifications follow the global setting", "\n".join(screen.drawn))
        self.assertFalse(result.personal.get("host", {}).get("notifications", {}).get("enabled"))


if __name__ == "__main__":
    unittest.main()
