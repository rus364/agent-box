"""An ordinary launch can bypass native permissions only in the selected mode."""
import json
import os
import tempfile
from pathlib import Path
from unittest import mock

from agent_box import (config as config_module, external_launch, personal_config, project_config,
                       provider_runner, remote_control, runtime)
from agent_box.config import Config, effective_config, load_config, save_config
from agent_box.errors import AgentBoxError
from agent_box.workspace import Workspace
from test_runtime import IsolatedRuntimeTest


FLAGS = {
    "codex": "--dangerously-bypass-approvals-and-sandbox",
    "claude": "--dangerously-skip-permissions",
    "agy": "--dangerously-skip-permissions",
}
AGENTS = (*FLAGS, "mcode")


def enabled_config():
    config = Config()
    for agent in AGENTS:
        settings = getattr(config.agents, agent)
        settings.bypass_permissions = settings.host_bypass_permissions = True
    return config


class PermissionModesTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        root = Path(self._state_tmp.name) / "checkout"
        root.mkdir()
        self.workspace = Workspace(root, root)
        self.minimax = root.parent / "minimax"
        self.enterContext(mock.patch.dict(os.environ, MINIMAX_DATA_DIR=str(self.minimax)))

    def test_missing_settings_never_grant_bypass_and_opt_ins_round_trip(self):
        """Each provider needs an independent opt-in, including in minimal current config."""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "config.json"
            path.write_text('{"version":' + str(config_module.VERSION) + '}')
            original = path.read_bytes()
            saved = load_config(path)
            for agent in AGENTS:
                self.assertFalse(getattr(saved.agents, agent).bypass_permissions)
                self.assertFalse(getattr(saved.agents, agent).host_bypass_permissions)
            self.assertEqual(path.read_bytes(), original)
            for agent in AGENTS:
                for field in ("bypass_permissions", "host_bypass_permissions"):
                    config = Config()
                    setattr(getattr(config.agents, agent), field, True)
                    save_config(config, path)
                    self.assertEqual(json.loads(path.read_text())["agents"], {agent: {field: True}})
                    loaded = load_config(path, for_apply=True)
                    self.assertEqual(loaded.to_dict(), config.to_dict())
                    self.assertEqual(loaded.agents, config.agents)

    def test_new_grants_are_global_only_and_reject_string_booleans(self):
        """Neither personal nor repository settings may enable a host bypass."""
        for agent in AGENTS:
            keys = ["host_bypass_permissions", "bypass_permissions"] if agent == "mcode" else ["host_bypass_permissions"]
            for key in keys:
                with self.subTest(agent=agent, key=key):
                    data = {"agents": {agent: {key: True}}}
                    for validate in (project_config.validate, personal_config.validate):
                        with self.assertRaisesRegex(AgentBoxError, "project field"):
                            validate(data, "fixture")
                    data["agents"][agent][key] = "true"
                    self.assertFalse(getattr(getattr(Config.from_dict(data).agents, agent), key))
                    with self.assertRaisesRegex(AgentBoxError, key):
                        config_module._config_for_apply(data)

    def test_only_real_host_snapshots_carry_host_grants(self):
        """A box can start another box but cannot grant access to the host."""
        with tempfile.TemporaryDirectory() as temp:
            config = Config()
            for agent in AGENTS:
                settings = getattr(config.agents, agent)
                settings.bypass_permissions = agent in ("claude", "mcode")
                settings.host_bypass_permissions = True
            for container, nested in ((True, False), (False, False), (False, True)):
                with mock.patch.object(runtime, "inside_box", return_value=nested):
                    runtime.sync_tracker_runtime(config, Path(temp), policy=True, container=container)
                snapshot = Path(temp) / "config.json"
                rendered = json.loads(snapshot.read_text())["agents"]
                with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}), \
                     mock.patch.object(config_module, "load_config", side_effect=AssertionError("host read")):
                    loaded = effective_config(include_project=False)
                for agent in AGENTS:
                    self.assertEqual(getattr(loaded.agents, agent).bypass_permissions, agent in ("claude", "mcode"))
                    self.assertEqual("host_bypass_permissions" in rendered[agent], not (container or nested))
                    self.assertEqual(getattr(loaded.agents, agent).host_bypass_permissions, not (container or nested))

    def container_command(self, agent, config, args=(), *, external=False):
        with mock.patch.object(runtime.host_podman, "require"), \
             mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace), \
             mock.patch.object(runtime, "launch_config", return_value=config), \
             mock.patch.object(runtime, "ensure_workspace_image", return_value="sha256:fixture"), \
             mock.patch.object(runtime, "tmux_enabled", return_value=False), \
             mock.patch.object(runtime, "codex_runtime_overrides", return_value=[]), \
             mock.patch.object(runtime.sys.stdin, "isatty", return_value=True), \
             mock.patch.object(runtime.sys.stdout, "isatty", return_value=True), \
             mock.patch.object(runtime, "launch_in_workspace_container", return_value=0) as launch, \
             self.assertRaises(SystemExit) as result:
            runtime.runtime_main([agent, *args], runtime.PACKAGE_ROOT, api_provider="fixture" if external else "")
        self.assertEqual(result.exception.code, 0)
        return launch.call_args.args[2]

    def host_command(self, agent, config, args=(), *, external=False):
        with (mock.patch.object(runtime.shutil, "which", side_effect=lambda name, **kw: f"/usr/bin/{name}"),
              mock.patch.object(runtime, "resolved_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "launch_config", return_value=config),
              mock.patch.object(runtime, "tmux_enabled", return_value=False),
              mock.patch.object(runtime.host_k3s, "reserve", return_value=None),
              mock.patch.object(runtime.sys.stdin, "isatty", return_value=True),
              mock.patch.object(runtime.sys.stdout, "isatty", return_value=True),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as call):
            self.assertEqual(runtime.host_main(agent, list(args), api_provider="fixture" if external else ""), 0)
        return call.call_args.args[0]

    def test_each_mode_adds_only_its_own_flag_before_remote_control_routing(self):
        """RC, ordinary and default-agent launches honor independent grants."""
        for agent, flag in FLAGS.items():
            for host in (False, True):
                for remote in (False, True):
                    with self.subTest(agent=agent, host=host, remote=remote):
                        config = Config()
                        config.agents.default = agent
                        settings = getattr(config.agents, agent)
                        settings.bypass_permissions = not host
                        settings.host_bypass_permissions = host
                        settings.remote_control = remote
                        boxed = self.container_command(agent, config)
                        hosted = self.host_command(None, config)
                        self.assertEqual(flag in boxed, not host)
                        self.assertEqual(flag in hosted, host)
                        for command in (boxed, hosted):
                            self.assertEqual("_session" in command, remote)

    def test_claude_applies_permission_settings_only_to_session_commands(self):
        """Claude dispatches some management commands differently after a model option."""
        config = enabled_config()
        for args in (["plugin", "marketplace", "update", "example"], ["mcp", "list"],
                     ["--model", "opus", "mcp", "list"], ["daemon", "status"], ["--init-only"],
                     ["--bg", "--exec", "pytest -x"], ["--model", "opus", "--version"]):
            with self.subTest(args=args):
                self.assertEqual(self.container_command("claude", config, args), ["claude", *args])
                self.assertEqual(self.host_command("claude", config, args), ["/usr/bin/claude", *args])
        for args in (["import", "--dry-run", "codex"], ["--model", "opus", "daemon", "status"],
                     ["--model", "opus", "review this change"]):
            with self.subTest(args=args):
                self.assertEqual(self.container_command("claude", config, args), ["claude", FLAGS["claude"], *args])
                self.assertEqual(self.host_command("claude", config, args), ["/usr/bin/claude", FLAGS["claude"], *args])

    def test_explicit_flags_survive_resume_exactly_once_with_either_default(self):
        """Off cannot drop a user flag, and On cannot duplicate it."""
        for agent, flag in FLAGS.items():
            args = [flag, *(('resume', 'fixture') if agent == 'codex' else ('--resume', 'fixture'))]
            executable = runtime.agy.BINARY if agent == "agy" else agent
            for config in (Config(), enabled_config()):
                with self.subTest(agent=agent):
                    self.assertEqual(self.container_command(agent, config, args), [executable, *args])
                    self.assertEqual(self.host_command(agent, config, args), [f"/usr/bin/{agent}", *args])

    def test_explicit_policies_and_non_session_commands_are_untouched(self):
        """Policy overrides can follow a subcommand, use short spellings or live in native settings."""
        config = enabled_config()
        cases = {
            "codex": [
                ["-m", "test", "login"], ["mcp", "list"], ["exec", "--help"], ["-V"], ["help", "exec"],
                ["app-server"], ["mcp-server"], ["app"], ["sandbox", "linux", "true"],
                ["--config", "model='x'", "features", "list"], ["--effort", "high", "login"],
                ["--full-auto"], ["--yolo"], ["--remote=unix:///fixture"], ["-p", "restricted"],
                ["--sandbox=read-only"], ["-s", "read-only"], ["exec", "-sread-only", "prompt"],
                ["--ask-for-approval", "untrusted"], ["-aon-request"], ["-a=never"],
                ["exec", "--config", '"approval_policy"="on-request"'], ["--config=sandbox_mode=read-only"],
                ["-cdefault_permissions='restricted'"], ["-c", 'permissions.test.extends=":read-only"'],
                ["-c", "'permissions'.team@work.extends=':read-only'", "exec", "task"],
                ["exec", r'--config="sandbox\u005fmode"=read-only', "task"],
                ["exec", "--output-schema", "-schema.json", "-sread-only", "task"],
                ["exec", "--output-schema=schema.json", "--sandbox", "read-only", "task"],
            ],
            "claude": [
                ["-V"], ["--safe-mode", "-p", "task"], ["--permission-mode=plan"], ["--permission-mode", "default"],
                ["--allow-dangerously-skip-permissions"], ["--allowedTools", "Read"], ["--disallowed-tools=Bash"],
                ["--settings", "profile.json"], ["--permission-prompt-tool", "mcp__custom"],
            ],
            "agy": [
                ["--help"], ["login"], ["acp", "--login"], ["conversations", "list"], ["--sandbox"],
                ["-sandbox=false"], ["--mode", "plan"], ["-dangerously-skip-permissions=false"],
                ["--settings=profile.json"], ["--settings", '{"permissions":{"deny":["command(*)"]}}'],
            ],
            "mcode": [
                [], ["--profile", "exec"], ["--session", "exec"], ["--", "exec"], ["exec", "--help"],
                ["login"], ["acp"], ["app-server", "status"], ["provider", "list"], ["--continue"],
                ["exec", "--permission", "smart", "prompt"], ["exec", "--permission=off"],
                ["exec", "review", "--permission", "full"], ["exec", "--permission"],
            ],
        }
        for agent, commands in cases.items():
            for args in commands:
                with self.subTest(agent=agent, args=args):
                    for host in (True, False):
                        self.assertEqual(runtime.permission_args(agent, args, config, host=host), args)

    def test_batch_and_resume_grants_preserve_prompt_text_and_native_settings(self):
        """Only the argv changes, even when a literal prompt resembles a policy option."""
        config = enabled_config()
        profiles = {runtime.CODEX_HOME / "config.toml": 'sandbox_mode="read-only"',
                    runtime.CLAUDE_HOME / "settings.json": '{"permissions":{"defaultMode":"plan"}}',
                    runtime.paths.agy_settings_path(): '{"permissions":{"allow":[]}}',
                    self.minimax / "config.yaml": "permissionMode: default"}
        for path, contents in profiles.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents)
        cases = (
            ("codex", ["-c", "model='exec'", "exec", "--", "--sandbox"], 3),
            ("codex", ["-c", "plugins.computer-use@openai-bundled.enabled=false", "exec", "task"], 3),
            ("codex", ["--config", '"plugins.test".enabled=false', "exec", "task"], 3),
            ("codex", ["exec", "--output-schema", "-schema.json", "task"], 1),
            ("codex", ["exec", "-o", "-answer.txt", "task"], 1),
            ("codex", ["review", "--title", "-proposal"], 0),
            ("codex", ["e", "resume", "--last"], 1),
            ("codex", ["resume", "fixture"], 0),
            ("claude", ["-p", "--", "--safe-mode"], 0),
            ("claude", ["--resume", "fixture"], 0),
            ("agy", ["-p", "--sandbox"], 0),
            ("agy", ["--conversation", "fixture"], 0),
        )
        for agent, args, offset in cases:
            with self.subTest(agent=agent, args=args):
                expected = [*args[:offset], FLAGS[agent], *args[offset:]]
                self.assertEqual(self.host_command(agent, config, args)[1:], expected)
                self.assertEqual(self.container_command(agent, config, args)[1:], expected)
        for path, contents in profiles.items():
            self.assertEqual(path.read_text(), contents)

    def test_minimax_grant_follows_exec_and_never_changes_interactive_permissions(self):
        """Profile names and prompt text can collide with both the command and its permission flag."""
        for host in (False, True):
            config = Config()
            config.agents.mcode.host_bypass_permissions = host
            config.agents.mcode.bypass_permissions = not host
            for launch, binary, enabled in ((self.host_command, "/usr/bin/mcode", host),
                                            (self.container_command, runtime.mcode.BINARY, not host)):
                grant = ["--permission", "full"] if enabled else []
                for args, expected in (
                    (["exec", "task"], ["exec", *grant, "task"]),
                    (["--profile", "exec", "exec", "--", "--permission=smart"],
                     ["--profile", "exec", "exec", *grant, "--", "--permission=smart"]),
                    (["exec", "review"], ["exec", *grant, "review"]),
                    (["exec", "--permission=off", "task"], ["exec", "--permission=off", "task"]),
                    (["exec", "--permission", "smart"], ["exec", "--permission", "smart"]),
                    (["exec", "--version"], ["exec", "--version"]),
                    (["--continue"], ["--continue"]),
                ):
                    with self.subTest(binary=binary, host=host, args=args):
                        command = launch("mcode", config, args)
                        self.assertEqual(command[command.index(binary) + 1:], expected)

    def test_codex_remote_new_threads_have_no_injected_permission_override_when_off(self):
        """The default RC TUI must be eligible for upstream resume's no-override path."""
        for enabled in (False, True):
            config = Config()
            config.agents.codex.bypass_permissions = enabled
            with mock.patch.object(runtime, "codex_runtime_overrides", return_value=[]):
                server, client, _ = remote_control.codex_commands(runtime.codex_command([], config))
            self.assertEqual(FLAGS['codex'] in client, enabled)
            self.assertEqual('approval_policy="never"' in server, enabled)
            self.assertEqual('sandbox_mode="danger-full-access"' in server, enabled)
            if not enabled:
                self.assertEqual(server, ['codex', 'app-server'])

    def test_nested_host_and_managed_roles_never_inherit_an_ordinary_bypass(self):
        """A nested --host stays inside its box, and roles keep their assigned policy."""
        config = enabled_config()
        config._agy_state_mounted = True
        for agent in AGENTS:
            args = ["exec", "task"] if agent in {"codex", "mcode"} else ["-p", "task"]
            for keeper in (self.workspace.cwd / "missing", runtime.PACKAGE_ROOT / "keeper.sh"):
                with (self.subTest(agent=agent, keeper=keeper), mock.patch.object(runtime, "inside_box", return_value=True),
                      mock.patch.object(runtime, "KEEPER_PATH", keeper),
                      mock.patch.object(runtime.mcode, "check_image"), mock.patch.object(runtime.agy, "check_image"),
                      mock.patch.object(runtime.mcode, "profile_mounted", return_value=True),
                      mock.patch.object(runtime.agy, "state_mounted", return_value=True)):
                    command = self.host_command(agent, config, args)
                    self.assertEqual(command[-len(args):], args)
                    self.assertNotIn(FLAGS.get(agent, "--permission"), command)
            with self.subTest(agent=agent), mock.patch.dict(os.environ, AGENT_BOX_MANAGED_ROLE="worker"):
                for launch in (self.host_command, self.container_command):
                    self.assertNotIn(FLAGS.get(agent, "--permission"), launch(agent, config, args))

    def test_worker_shell_never_inherits_the_ordinary_host_bypass_with_or_without_memory(self):
        """A command-capable worker can start another CLI using the coordinator's settings."""
        config = Config()
        config.agents.codex.host_bypass_permissions = True
        route = dict(provider="codex", model="fixture", effort="default")
        args = ["exec", "task"]
        explicit = ["exec", "--sandbox", "read-only", "task"]

        def launch(command, **kwargs):
            self.assertEqual(command[command.index("--sandbox") + 1], "workspace-write")
            self.assertEqual(kwargs["env"]["AGENT_BOX_MANAGED_ROLE"], "worker")
            Path(command[command.index("-o") + 1]).write_text("Done")
            return mock.Mock(returncode=0)

        for enabled in (False, True):
            config.agents.funes = enabled
            with (self.subTest(funes=enabled), mock.patch.object(config_module, "effective_config", return_value=config),
                  mock.patch.object(provider_runner.subprocess, "Popen", side_effect=launch) as child):
                self.assertEqual(provider_runner.run(route, "worker", self.workspace.cwd, "brief"), "Done")
                with mock.patch.dict(os.environ, child.call_args.kwargs["env"], clear=True):
                    self.assertEqual(runtime.permission_args("codex", args, config, host=True), args)
                    self.assertEqual(runtime.permission_args("codex", explicit, config, host=True), explicit)
                self.assertEqual(runtime.permission_args("codex", args, config, host=True), ["exec", FLAGS["codex"], "task"])
                self.assertEqual(runtime.permission_args("codex", explicit, config, host=True), explicit)

    def test_freehand_has_no_permission_switch_or_added_flags(self):
        """Freehand always uses the permissions of its execution environment."""
        config = enabled_config()
        config.box.tools.groups["freehand"] = True
        self.assertNotIn("freehand", config.agents.to_dict())
        args = ["-p", "task"]
        with mock.patch.object(runtime, "warn"):
            self.assertEqual(self.host_command("freehand", config, args), ["/usr/bin/freehand", *args])
            self.assertEqual(self.container_command("freehand", config, args), [runtime.freehand.BINARY, *args])

    def test_named_api_preserves_the_selected_permission_policy(self):
        """Exercise the actual external wrapper, including its own Codex config and MiniMax profile."""
        config = Config.from_dict({"agents": {"external_apis": {"fixture": {
            "enabled": True, "api_key": "fixture", "models": {"example": {}},
            **{name: {"url": "https://example.invalid", "default_model": "example"} for name in AGENTS},
        }}}})
        for agent in AGENTS:
            args = ["exec", "task"] if agent in {"codex", "mcode"} else ["-p", "task"]
            settings = getattr(config.agents, agent)
            for launch in (self.host_command, self.container_command):
                for enabled in (False, True):
                    settings.host_bypass_permissions = enabled
                    settings.bypass_permissions = not enabled
                    with (self.subTest(agent=agent, launch=launch.__name__, enabled=enabled),
                          tempfile.TemporaryDirectory() as temp):
                        wrapped = launch(agent, config, args, external=True)
                        command = wrapped[wrapped.index("_external") + 3:]
                        prepared, _ = external_launch.prepare(command, "fixture", agent, config, temp, {})
                        expected = enabled if launch == self.host_command else not enabled
                        self.assertEqual(FLAGS.get(agent, "--permission") in prepared, expected)
                        if expected and agent == "mcode":
                            self.assertEqual(prepared[prepared.index("--permission") + 1], "full")
        config.agents.codex.host_bypass_permissions = True
        config.agents.external_apis["fixture"].codex.config["sandbox_mode"] = "read-only"
        self.assertNotIn(FLAGS["codex"], self.host_command("codex", config, external=True))
        for agent in ("codex", "claude"):
            settings = getattr(config.agents, agent)
            settings.host_bypass_permissions = settings.bypass_permissions = True
            route = {"provider": agent, "model": "example", "effort": "default", "api_provider": "fixture"}
            with self.subTest(managed=agent), tempfile.TemporaryDirectory() as temp:
                command = provider_runner.build_command(route, "reviewer", self.workspace.cwd, None)
                prepared, _ = external_launch.prepare(command, "fixture", agent, config, temp, {}, model="example")
                self.assertNotIn(FLAGS[agent], prepared)
                self.assertIn("--sandbox" if agent == "codex" else "--permission-mode", prepared)
