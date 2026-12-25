"""The shared proxy belongs to each agent launch, including detached sessions."""
from contextlib import nullcontext
from dataclasses import replace
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from unittest import mock

from agent_box import cli, config_menu, paths, project_config, runtime
from agent_box.config import AGENT_PROXY_ACTIVE, AGENT_PROXY_FILE
from agent_box.config import AgentProxyConfig, Config, load_config, migrate_config, save_config
from agent_box.errors import AgentBoxError, HerdrStateUnavailable
from agent_box.launch_options import LaunchOptions
from agent_box.workspace import Workspace
from test_runtime import IsolatedRuntimeTest


class AgentProxyTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        self.proxy = AgentProxyConfig(True, 'http://[2001:db8::1]:8082', 'test@user', 'p@ss:/ word')
        self.config = Config()
        self.config.agents.proxy = self.proxy
        self.root = Path(self._state_tmp.name)
        # The fixture project contains the fixture state; keep host CLI homes
        # outside it so their overlap refusals do not preempt these checks.
        external_home = tempfile.TemporaryDirectory()
        self.addCleanup(external_home.cleanup)
        external = Path(external_home.name)
        for attr, value in (
            ("FREEHAND_HOME", external / ".freehand"),
            ("CONTAINER_AGY_ROOT", external / ".gemini"),
            ("MCODE_PROFILES_HOME", external),
        ):
            patcher = mock.patch.object(paths, attr, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.workspace = Workspace(self.root, self.root)
        shared = Config()
        shared._box_policy = None
        self.existing = runtime.WorkspaceContainerSpec(
            name=runtime.workspace_container_name(self.workspace), workspace_id=runtime.workspace_identity(self.workspace),
            base_config_hash="", extra_mounts_hash="", mounts_explicit=False, create_argv=[],
            creation_config=shared, runtime_state=runtime.workspace_runtime_state(self.workspace), image=runtime.IMAGE,
        )

    def test_global_settings_round_trip_without_publishing_credentials(self):
        """Config display, project overrides and runtime snapshots must stay safe."""
        path = self.root / 'config.json'
        save_config(self.config, path)
        loaded = load_config(path)
        self.assertEqual(loaded.agents.proxy, self.proxy)
        self.assertFalse(Config().agents.proxy.enabled)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertIsNone(project_config.project_field(('agents', 'proxy')))
        for field in ('username', 'password'):
            self.assertTrue(config_menu.secret(('agents', 'proxy', field)))
        shown = str(list(cli._show_rows(loaded.to_dict())))
        snapshot = self.root / 'rendered'
        runtime.sync_tracker_runtime(loaded, snapshot, policy=True)
        rendered = json.loads((snapshot / 'config.json').read_text())
        self.assertNotIn('proxy', rendered['agents'])
        self.assertNotIn(self.proxy.username, shown)
        self.assertNotIn(self.proxy.password, shown)

    def test_inline_credentials_are_rejected_and_masked_even_when_disabled(self):
        """The menu and CLI output must keep a mistaken paste private."""
        self.proxy.url = 'http://inline-user:inline-password@proxy.example'
        with self.assertRaisesRegex(AgentBoxError, 'Enter credentials separately') as error:
            self.proxy.environment()
        self.assertNotIn('inline-password', str(error.exception))
        self.proxy.enabled = False
        self.assertEqual(self.proxy.environment(), {})
        self.assertTrue(config_menu.validate(self.config))
        values = self.config.to_dict()
        self.assertNotIn('inline-password', str(list(cli._show_rows(values))))
        proposal = {'set': {'agents.proxy.url': 'http://proxy.example'}, 'reset': []}
        valid = Config.from_dict(values)
        valid.agents.proxy.url = 'http://proxy.example'
        self.assertNotIn('inline-password', str(cli._change_lines(values, valid.to_dict(), proposal)))
        path = self.root / 'config.json'
        path.write_text(json.dumps(values))
        migrate_config(path)
        with (mock.patch('agent_box.config.CONFIG_FILE', path),
              mock.patch.object(project_config, 'load', return_value={})):
            fields = cli.config_description('agents.proxy')['fields']
        endpoint = next(field for field in fields if field['path'] == 'agents.proxy.url')
        self.assertEqual(endpoint['global'], '<redacted>')
        self.assertEqual(endpoint['effective'], '<redacted>')

    def test_native_agents_receive_matching_values_by_process(self):
        """Native agent launches must override conflicting inherited proxy settings."""
        with (mock.patch.object(runtime, 'resolve_workspace', return_value=self.workspace),
              mock.patch.object(runtime, 'launch_config', return_value=self.config),
              mock.patch.object(runtime.shutil, 'which', side_effect=lambda name, *, path=None: f'/bin/{name}'),
              mock.patch.object(runtime, 'tmux_enabled', return_value=False),
              mock.patch.dict(os.environ, {'HTTPS_PROXY': 'http://old:80', 'NO_PROXY': '*'}),
              mock.patch.object(runtime.subprocess, 'call', return_value=0) as launch):
            for agent in ('codex', 'claude', 'agy'):
                with self.subTest(agent=agent):
                    self.assertEqual(runtime.host_main(agent, ['--version']), 0)
                    env = launch.call_args.kwargs['env']
                    self.assertEqual({env[key] for key in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy')},
                                     {'http://test%40user:p%40ss%3A%2F%20word@[2001:db8::1]:8082'})
                    self.assertEqual(env['NO_PROXY'], env['no_proxy'])
                    self.assertEqual(env['NO_PROXY'], 'localhost,127.0.0.1,::1')
                    self.assertNotIn('p%40ss', str(launch.call_args.args))

    def test_native_child_uses_saved_proxy_instead_of_its_host_parent_snapshot(self):
        """A changed or disabled proxy applies to a new agent within an existing host session."""
        parent = AgentProxyConfig(True, 'http://old.example:8080').environment()
        with (mock.patch.object(runtime, 'resolve_workspace', return_value=self.workspace),
              mock.patch.object(runtime, 'launch_config', return_value=Config()),
              mock.patch.object(runtime, 'load_config', return_value=self.config),
              mock.patch.object(runtime.shutil, 'which', side_effect=lambda name: f'/bin/{name}'),
              mock.patch.object(runtime, 'tmux_enabled', return_value=False),
              mock.patch.dict(os.environ, {**parent, 'AGENT_BOX_RUNTIME_CONFIG': '/host/snapshot.json'}),
              mock.patch.object(runtime.subprocess, 'call', return_value=0) as launch):
            for enabled in (True, False):
                self.proxy.enabled = enabled
                self.assertEqual(runtime.host_main('codex', ['--version']), 0)
                env = launch.call_args.kwargs['env']
                self.assertEqual(env.get('HTTPS_PROXY'), self.proxy.environment().get('HTTPS_PROXY'))
                self.assertEqual(env.get(AGENT_PROXY_ACTIVE), '1' if enabled else None)

    def test_herdr_pane_gets_its_proxy_without_seeding_the_shared_tmux_server(self):
        """An ordinary shell may join this box after the first Herdr provider creates tmux."""
        def launch(spec, workspace, *, prepare_invocation, **kwargs):
            command, forwarded, _, handoff = prepare_invocation()
            self.assertTrue(all(item.startswith("TERM=") for item in forwarded))
            self.assertIsNone(handoff)
            self.assertNotIn(self.proxy.environment()["HTTPS_PROXY"], command)
            self.assertEqual(registration.call_args.kwargs["route_env"]["HTTPS_PROXY"], self.proxy.environment()["HTTPS_PROXY"])
            return 0

        with (mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "launch_config", return_value=self.config),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "existing_workspace_spec", return_value=self.existing),
              mock.patch.object(runtime, "desktop_launch", return_value=True),
              mock.patch.object(runtime, "protect_mounts"),
              mock.patch.object(runtime, "remote_control_invocation", return_value=True),
              mock.patch.object(runtime, "tmux_enabled", return_value=True),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.herdr, "start_record") as registration,
              mock.patch.object(runtime.herdr, "recorded_exit", return_value=0),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0),
              mock.patch.object(runtime, "launch_in_workspace_container", side_effect=launch),
              self.assertRaises(SystemExit) as result):
            runtime.runtime_main(["claude"], runtime.PACKAGE_ROOT)
        self.assertEqual(result.exception.code, 0)

    def test_herdr_retry_and_direct_codex_use_no_desktop_code_from_the_box_bundle(self):
        """A rejected helper package cannot reenter through status-only or direct Codex."""
        self.config.workflow.enabled = False
        self.config.box.env.set["PATH"] = "/fixture/bin:/usr/bin"
        self.existing = replace(self.existing, admitted_id="admitted")
        commands = []

        def launch(spec, workspace, command=None, *args, prepare_invocation=None, **kwargs):
            if prepare_invocation is not None:
                command, _, _, _ = prepare_invocation()
            commands.append(command)
            return 0

        with (mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "launch_config", return_value=self.config),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "existing_workspace_spec", return_value=self.existing),
              mock.patch.object(runtime, "desktop_launch", return_value=123),
              mock.patch.object(runtime, "protect_mounts"),
              mock.patch.object(runtime, "tmux_enabled", side_effect=lambda _agent, enabled: enabled),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.herdr, "start_record", side_effect=HerdrStateUnavailable("writable helper")) as record,
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0),
              mock.patch.object(runtime, "launch_in_workspace_container", side_effect=launch),
              mock.patch.object(runtime.herdr.subprocess, "run", return_value=mock.Mock(
                  returncode=0, stdout=b"  --no-daemon  Use a local process\n")) as probe):
            for tmux in (True, False):
                with self.subTest(tmux=tmux), self.assertRaises(SystemExit) as exited:
                    runtime.runtime_main(["codex"], runtime.PACKAGE_ROOT, LaunchOptions(tmux=tmux))
                self.assertEqual(exited.exception.code, 0)
        record.assert_called_once()
        self.assertIn("new-session", commands[0])
        self.assertFalse(any(isinstance(arg, str) and arg.startswith("_herdr") for arg in commands[0]))
        self.assertEqual(commands[1], ["codex", "--no-daemon"])
        help_calls = [call.args[0] for call in probe.call_args_list if call.args[0][:2] == ["podman", "exec"]]
        self.assertEqual(len(help_calls), 2)
        for argv in help_calls:
            self.assertEqual(argv[-4:], ["--env=PATH=/fixture/bin:/usr/bin", "admitted", "codex", "--help"])

    def test_direct_desktop_codex_checks_local_daemon_support_in_existing_wrappers(self):
        """Both external Codex and Remote Control fallback honor the verified direct terminal."""
        self.config.workflow.enabled = False
        self.config.agents.codex.remote_control = True
        commands = []

        def launch(spec, workspace, command=None, *args, prepare_invocation=None, **kwargs):
            if prepare_invocation is not None:
                command, _, _, _ = prepare_invocation()
            commands.append(command)
            return 0

        with (mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "launch_config", return_value=self.config),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "existing_workspace_spec", return_value=self.existing),
              mock.patch.object(runtime, "protect_mounts"),
              mock.patch.object(runtime, "interactive_terminal", return_value=True),
              mock.patch.object(runtime, "tmux_enabled", return_value=False),
              mock.patch("agent_box.external_launch.selected_model"),
              mock.patch.object(runtime, "launch_in_workspace_container", side_effect=launch)):
            for desktop in (False, True):
                for api, flag in (("", "--no-daemon-fallback"), ("fixture", "--codex-no-daemon")):
                    with (self.subTest(desktop=desktop, api=api),
                          mock.patch.object(runtime, "desktop_launch", return_value=123 if desktop else None),
                          self.assertRaises(SystemExit) as exited):
                        runtime.runtime_main(["codex"], runtime.PACKAGE_ROOT, LaunchOptions(tmux=False), api_provider=api)
                    self.assertEqual(exited.exception.code, 0)
                    self.assertEqual(flag in commands[-1], desktop)

    def test_noninteractive_box_launch_rejects_a_bind_containing_a_core_socket(self):
        """Socket isolation applies before boxed execution, including shell and disabled Desktop launches."""
        self.config.host.herdr_desktop = False
        endpoint = self.workspace.host_root / "core.sock"
        (self.workspace.host_root / "herdr-core").mkdir()
        binds = {self.workspace.host_root: (self.workspace.host_root, True)}
        self.existing = replace(self.existing, binds=binds)
        with (mock.patch.object(runtime.herdr.paths, "HOST_RUNTIME_DIR", self.workspace.host_root),
              mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "launch_config", return_value=self.config),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "tmux_enabled", return_value=False),
              mock.patch.object(runtime, "ensure_workspace_image"),
              mock.patch.object(runtime.runtime_bundle, "prepare"),
              mock.patch.object(runtime, "workspace_binds", return_value=binds),
              mock.patch.object(runtime, "prepare_k3s") as prepare_k3s,
              mock.patch.object(runtime, "launch_in_workspace_container") as launch):
            for existing, args in ((None, ["codex", "exec"]), (self.existing, ["shell"])):
                with (self.subTest(existing=existing is not None),
                      mock.patch.dict(os.environ, {"HC_TERMINAL_SOCKET": "" if existing is None else str(endpoint)}),
                      mock.patch.object(runtime, "existing_workspace_spec", return_value=existing),
                      self.assertRaisesRegex(AgentBoxError, "overlaps private host state")):
                    runtime.runtime_main(args, runtime.PACKAGE_ROOT)
            prepare_k3s.assert_not_called()
            launch.assert_not_called()

    def test_ordinary_project_can_launch_beside_future_desktop_paths_without_sharing_them(self):
        """An ordinary launch must preserve project access without reserving future host state inside a bind."""
        self.config.host.herdr_desktop = False
        self.config.box.persistent_cache = True
        home = self.workspace.host_root
        project = home / "project"
        project.mkdir()
        host_sessions = home / "host-sessions"
        (host_sessions / "ordinary-session").mkdir(parents=True)
        with (mock.patch.object(runtime.herdr, "core_sockets", return_value=set()),
              mock.patch.object(runtime.herdr.paths, "herdr_core_dirs", return_value={home / ".config/herdr-core"}),
              mock.patch.object(runtime.herdr.paths, "herdr_app_dir", return_value=home / ".config/herdr-app"),
              mock.patch.object(runtime.herdr.paths, "default_herdr_app_dir", return_value=home / ".config/herdr-app"),
              mock.patch.object(runtime.herdr.paths, "HOST_PRIVATE_STATE_ROOT", home / ".local/state/agent-box-private"),
              mock.patch.object(runtime, "HOST_SESSIONS_ROOT", host_sessions),
              mock.patch.object(runtime, "XDG_CACHE_HOME", home / ".cache"),
              mock.patch.object(runtime, "resolve_workspace", side_effect=[self.workspace, Workspace(project, project)]),
              mock.patch.object(runtime, "launch_config", return_value=self.config),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "existing_workspace_spec", return_value=None),
              mock.patch.object(runtime, "tmux_enabled", return_value=False),
              mock.patch.object(runtime, "ensure_workspace_image", return_value=runtime.IMAGE),
              mock.patch.object(runtime, "prepare_k3s"),
              mock.patch.object(runtime, "launch_in_workspace_container", return_value=0) as launch):
            with self.assertRaisesRegex(AgentBoxError, "overlaps private host state"):
                runtime.runtime_main(["codex", "--version"], runtime.PACKAGE_ROOT)
            launch.assert_not_called()
            with self.assertRaises(SystemExit) as result:
                runtime.runtime_main(["codex", "--version"], runtime.PACKAGE_ROOT)
        self.assertEqual(result.exception.code, 0)
        self.assertEqual(launch.call_args.args[0].binds[project], (project, False))

    def test_workspace_and_nested_agents_forward_the_selected_proxy_by_name(self):
        """An inherited proxy is complete even when the snapshot has no proxy settings."""
        profiles = runtime.mcode_state_root(runtime.STATE_ROOT, runtime.workspace_identity(self.workspace))
        default_home = paths.mcode_profile_home("default")
        self.existing.binds[default_home] = (profiles / "default", False)
        self.existing.binds[default_home / "auth"] = (default_home / "auth", False)
        agy_state = paths.agy_state_root(runtime.STATE_ROOT, runtime.workspace_identity(self.workspace))
        self.existing.binds[paths.CONTAINER_AGY_ROOT] = (agy_state, False)
        self.config.box.env.set.update({'HTTPS_PROXY': 'http://old:80', 'NO_PROXY': '*'})
        proxy = self.proxy.environment()
        with (mock.patch.object(runtime, 'resolve_workspace', return_value=self.workspace),
              mock.patch.object(runtime, 'load_config', return_value=self.config),
              mock.patch.object(project_config, 'load', return_value={}),
              mock.patch.object(runtime.host_podman, 'require'),
              mock.patch.object(runtime, 'existing_workspace_spec', return_value=self.existing),
              mock.patch.object(runtime, 'tmux_enabled', return_value=False),
              mock.patch.object(runtime, 'launch_in_workspace_container', return_value=0) as launch):
            for agent, inherited in (('claude', False), ('codex', False), ('codex', True), ('mcode', False),
                                     ('mcode', True), ('agy', False), ('agy', True), ('shell', False)):
                self.proxy.enabled = not inherited
                source = {**proxy, 'NO_PROXY': '*', 'HTTP_PROXY': 'http://old:80'} if inherited else {}
                with (self.subTest(agent=agent, inherited=inherited),
                      mock.patch.dict(os.environ, source),
                      self.assertRaises(SystemExit) as exit_code):
                    runtime.runtime_main([agent], runtime.PACKAGE_ROOT)
                self.assertEqual(exit_code.exception.code, 0)
                args, env = launch.call_args.args[3:]
                if agent == 'shell':
                    self.assertIn('NO_PROXY', args)
                    self.assertEqual(env['NO_PROXY'], '*')
                    self.assertIn(AGENT_PROXY_FILE, args)
                    self.assertNotIn(self.proxy.password, str(args))
                    self.assertNotIn(proxy['https_proxy'], env.values())
                    shell = {AGENT_PROXY_FILE: env[AGENT_PROXY_FILE]}
                    secret_file, values = launch.call_args.kwargs['shell_proxy']
                    self.assertEqual(paths.CONTAINER_LAUNCH_ENV / secret_file.name, Path(env[AGENT_PROXY_FILE]))
                    shell[AGENT_PROXY_FILE] = str(secret_file)
                    runtime.write_session_environment(secret_file, values)
                    self.assertEqual(stat.S_IMODE(secret_file.stat().st_mode), 0o600)
                    self.assertEqual(AgentProxyConfig().environment(shell), proxy)
                    runtime.retire_workspace_launch_files(runtime.workspace_runtime_state(self.workspace))
                    with self.assertRaisesRegex(AgentBoxError, 'Cannot read workspace agent proxy credentials'):
                        AgentProxyConfig().environment(shell)
                    self.assertNotIn('http_proxy', args)
                else:
                    for name, value in proxy.items():
                        self.assertEqual([arg for arg in args if arg.partition('=')[0] == name], [name])
                        self.assertEqual(env[name], value)

    def test_nested_shell_preserves_only_explicitly_forwarded_proxy_values(self):
        """A shell can opt in by name without sharing the credentials with container setup."""
        self.config.box.env.forward.append('HTTPS_PROXY')
        selected = self.proxy.environment()
        with mock.patch.dict(os.environ, selected), runtime.separate_agent_proxy() as inherited:
            args, env = runtime.invocation_env(self.config, 'shell', inherited_proxy=inherited)
            self.assertNotIn('HTTPS_PROXY', os.environ)
        self.assertIn('HTTPS_PROXY', args)
        self.assertEqual(env['HTTPS_PROXY'], selected['HTTPS_PROXY'])
        for name in selected.keys() - {'HTTPS_PROXY'}:
            self.assertNotIn(name, env)

    def test_shell_credentials_are_removed_while_configuring_the_workspace(self):
        """The shell's agent settings must not be present when Podman creates infrastructure."""
        bootstrap = {AGENT_PROXY_FILE: str(self.root / 'launch.env.json')}
        with mock.patch.dict(os.environ, bootstrap):
            with runtime.separate_agent_proxy() as inherited:
                self.assertEqual(inherited, bootstrap)
                self.assertFalse(bootstrap.keys() & os.environ.keys())
            self.assertEqual({key: os.environ[key] for key in bootstrap}, bootstrap)

    def test_shared_server_never_receives_client_credentials(self):
        """Switching CLI or withdrawing a grant should not require a box restart."""
        self.proxy.enabled = False
        self.config.box.env.forward = ["CUSTOM_API_KEY"]
        with (mock.patch.object(runtime, "resolve_workspace", return_value=self.workspace),
              mock.patch.object(runtime, "load_config", return_value=self.config),
              mock.patch.object(project_config, "load", return_value={}),
              mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "existing_workspace_spec", return_value=self.existing),
              mock.patch.object(runtime, "tmux_enabled", return_value=True),
              mock.patch.object(runtime, "announce_existing_sessions"),
              mock.patch.object(runtime.TmuxSession, "finish", return_value=0),
              mock.patch.object(runtime, "github_env", return_value=["--env=GH_TOKEN"]) as github,
              mock.patch.object(runtime, "launch_in_workspace_container", return_value=0) as launch):
            for agent, grant in (("shell", True), ("codex", False), ("claude", True), ("claude", False)):
                github.return_value = ["--env=GH_TOKEN"] if grant else []
                with (self.subTest(agent=agent, grant=grant), self.assertRaises(SystemExit),
                      mock.patch.dict(os.environ, GH_TOKEN="secret-git", CUSTOM_API_KEY="secret-key" if grant else "")):
                    runtime.runtime_main([agent], runtime.PACKAGE_ROOT)
                _, _, command, flags, _ = launch.call_args.args
                self.assertTrue(all(item.startswith("TERM=") for item in flags))
                self.assertNotIn("secret-", str(command))
                settings = launch.call_args.kwargs["pane_env"][2]
                self.assertEqual(settings.get("GH_TOKEN"), "secret-git" if grant else None)
                self.assertEqual(settings.get("CUSTOM_API_KEY"), "secret-key" if grant else None)

    def test_workspace_tmux_replaces_stale_proxy_and_consumes_the_private_file(self):
        """A disabled proxy must restore this client’s selection, even in an existing server."""
        legacy = 'http://old-user:old-secret@old:80'
        self.config.box.env.set['HTTPS_PROXY'] = legacy

        def launch(spec, workspace, command, invocation, env, **kwargs):
            self.assertNotIn('HTTPS_PROXY', invocation)
            self.assertNotIn('old-secret', str(invocation))
            self.assertEqual(env['HTTPS_PROXY'], legacy)
            idx = command.index('--overlay')
            path = kwargs['pane_env'][0]
            self.assertEqual(Path(command[idx + 1]), paths.CONTAINER_LAUNCH_ENV / path.name)
            self.assertFalse(path.exists())
            runtime.write_session_environment(path, kwargs['pane_env'][2])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertNotIn(self.proxy.password, str(command))
            if self.proxy.enabled:
                self.assertNotEqual(env.get('HTTPS_PROXY'), self.proxy.environment()['HTTPS_PROXY'])
            pane_env = {**os.environ, 'HTTPS_PROXY': 'http://old:80', 'KEEP_ME': 'unchanged'}
            received = subprocess.check_output([
                sys.executable, str(runtime.HOST_SESSION_RUNNER), '--overlay', str(path),
                sys.executable, '-c', 'import json, os; print(json.dumps(dict(os.environ)))',
            ], env=pane_env, text=True)
            received = json.loads(received)
            for name, value in self.proxy.environment().items():
                self.assertEqual(received[name], value)
            if not self.proxy.enabled:
                self.assertEqual(received["HTTPS_PROXY"], legacy)
            self.assertEqual(received['KEEP_ME'], 'unchanged')
            self.assertFalse(path.exists())
            return 0

        with (mock.patch.object(runtime, 'resolve_workspace', return_value=self.workspace),
              mock.patch.object(runtime, 'load_config', return_value=self.config),
              mock.patch.object(project_config, 'load', return_value={}),
              mock.patch.object(runtime.host_podman, 'require'),
              mock.patch.object(runtime, 'existing_workspace_spec', return_value=self.existing),
              mock.patch.object(runtime, 'tmux_enabled', return_value=True),
              mock.patch.object(runtime, 'tmux_session_exists', return_value=False),
              mock.patch.object(runtime, 'announce_existing_sessions'),
              mock.patch.object(runtime, 'launch_in_workspace_container', side_effect=launch) as invoke):
            for enabled in (True, False):
                self.proxy.enabled = enabled
                with self.assertRaises(SystemExit) as exit_code:
                    runtime.runtime_main(['claude'], runtime.PACKAGE_ROOT)
                self.assertEqual(exit_code.exception.code, 0)
        self.assertEqual(invoke.call_count, 2)

    def test_workspace_tmux_shell_selects_or_clears_proxy_for_each_new_pane(self):
        """A reused tmux server cannot pin a shell to an older proxy selection."""
        old_path = self.root / 'old-proxy.env.json'
        server_env = {**os.environ, AGENT_PROXY_FILE: str(old_path), AGENT_PROXY_ACTIVE: '1',
                      'KEEP_ME': 'unchanged'}
        retired = []

        def launch(spec, workspace, command, invocation, env, **kwargs):
            self.assertIn('--overlay', command)
            self.assertNotIn(AGENT_PROXY_FILE, kwargs['pane_env'][2])
            self.assertNotIn(AGENT_PROXY_FILE, invocation)
            settings = kwargs.get('shell_proxy')
            if settings is not None:
                runtime.write_session_environment(*settings)
                retired.append(settings[0])
            env_setup = command[command.index('env'):command.index('--login') - 1]
            received = json.loads(subprocess.check_output([
                *env_setup, sys.executable, '-c', 'import json, os; print(json.dumps(dict(os.environ)))',
            ], env=server_env, text=True))
            self.assertNotIn(AGENT_PROXY_ACTIVE, received)
            self.assertEqual(received['KEEP_ME'], 'unchanged')
            self.assertNotIn(self.proxy.environment().get('HTTPS_PROXY'), received.values())
            if settings:
                self.assertEqual(Path(received[AGENT_PROXY_FILE]), paths.CONTAINER_LAUNCH_ENV / settings[0].name)
                received[AGENT_PROXY_FILE] = str(settings[0])
            self.assertEqual(AgentProxyConfig().environment(received), self.proxy.environment())
            return 0

        with (mock.patch.object(runtime, 'resolve_workspace', return_value=self.workspace),
              mock.patch.object(runtime, 'load_config', return_value=self.config),
              mock.patch.object(project_config, 'load', return_value={}),
              mock.patch.object(runtime.host_podman, 'require'),
              mock.patch.object(runtime, 'existing_workspace_spec', return_value=self.existing),
              mock.patch.object(runtime, 'tmux_enabled', return_value=True),
              mock.patch.object(runtime, 'tmux_session_exists', return_value=False),
              mock.patch.object(runtime, 'announce_existing_sessions'),
              mock.patch.object(runtime, 'launch_in_workspace_container', side_effect=launch)):
            for endpoint in ('http://one.example:8082', 'http://two.example:8082', ''):
                self.proxy.enabled, self.proxy.url = bool(endpoint), endpoint
                with self.subTest(endpoint=endpoint), self.assertRaises(SystemExit) as result:
                    runtime.runtime_main(['shell'], runtime.PACKAGE_ROOT)
                self.assertEqual(result.exception.code, 0)
        self.assertEqual(len(set(retired)), 2)

    def test_workspace_admission_failure_never_publishes_pane_credentials(self):
        """A failed broker reattach leaves the running box without a new secret file."""
        self.config.box.links.enabled = True
        spec = mock.Mock(admitted_id='running', creation_config=self.config, setup_agy=False, requires_agy_profile=False)
        spec.name = 'box'
        spec.runtime_state.root = self.root
        session = runtime.TmuxSession('codex-123', self.root / 'codex-123.status')
        path = runtime.session_environment_path(session, self.root / 'launch-env')

        def busy(*args):
            self.assertFalse(path.exists())
            raise OSError('broker busy')

        with (mock.patch.object(runtime, 'workspace_transition_lock', return_value=nullcontext()),
              mock.patch.object(runtime.host_k3s, 'verify'),
              mock.patch.object(runtime.host_k3s, 'record_box'),
              mock.patch.object(runtime, 'ensure_workspace_container'),
              mock.patch.object(runtime.links, 'reattach', side_effect=busy),
              mock.patch.object(runtime, 'cleanup_workspace_container_if_idle', return_value=False),
              mock.patch.object(runtime, 'release_k3s'),
              mock.patch.object(runtime, 'release_nested_podman'),
              mock.patch.object(runtime.subprocess, 'Popen') as spawn,
              self.assertRaisesRegex(AgentBoxError, 'broker busy')):
            runtime.launch_in_workspace_container(spec, self.workspace, ['tmux'], [],
                                                  pane_env=(path, session, self.proxy.environment()))
        spawn.assert_not_called()
        self.assertFalse(path.exists())

    def test_workspace_spawn_failure_removes_unconsumed_pane_credentials(self):
        """A Podman spawn error means no detached pane can consume the handoff."""
        spec = mock.Mock(admitted_id='running', creation_config=self.config, setup_agy=False, requires_agy_profile=False)
        spec.name = 'box'
        spec.runtime_state.root = self.root
        session = runtime.TmuxSession('codex-123', self.root / 'codex-123.status')
        path = runtime.session_environment_path(session, self.root / 'launch-env')

        def fail(*args, **kwargs):
            self.assertEqual(json.loads(path.read_text()), self.proxy.environment())
            raise FileNotFoundError('podman missing')

        with (mock.patch.object(runtime, 'workspace_transition_lock', return_value=nullcontext()),
              mock.patch.object(runtime.host_k3s, 'verify'),
              mock.patch.object(runtime.host_k3s, 'record_box'),
              mock.patch.object(runtime, 'ensure_workspace_container'),
              mock.patch.object(runtime.registries, 'sync', return_value=[]),
              mock.patch.object(runtime.kubeconfigs, 'sync', return_value=[]),
              mock.patch.object(runtime.cloud, 'sync', return_value=[]),
              mock.patch.object(runtime, 'cleanup_workspace_container_if_idle', return_value=False) as cleanup,
              mock.patch.object(runtime, 'release_k3s'),
              mock.patch.object(runtime, 'release_nested_podman'),
              mock.patch.object(runtime.subprocess, 'Popen', side_effect=fail),
              self.assertRaisesRegex(FileNotFoundError, 'podman missing')):
            runtime.launch_in_workspace_container(spec, self.workspace, ['tmux'], [],
                                                  pane_env=(path, session, self.proxy.environment()))
        cleanup.assert_called_once_with(spec.name, spec.runtime_state)
        self.assertFalse(path.exists())

    def test_interrupted_workspace_checks_exec_and_pane_before_retiring_credentials(self):
        """A Podman exec still starting a pane needs its handoff after the launcher is interrupted."""
        spec = mock.Mock(admitted_id='running', creation_config=self.config, setup_agy=False, requires_agy_profile=False)
        spec.name = 'box'
        spec.runtime_state.root = self.root
        session = runtime.TmuxSession('codex-123', self.root / 'codex-123.status')
        path = runtime.session_environment_path(session, self.root / 'launch-env')
        cases = ((0, {}, [], False), (0, {}, [session.name], True), (130, {}, [], True),
                 (None, {}, [], True), (130, None, [], False))
        for rc, container, sessions, keep in cases:
            process = mock.Mock()
            process.poll.side_effect = [None, rc]
            process.wait.side_effect = KeyboardInterrupt
            with (self.subTest(rc=rc, sessions=sessions),
                  mock.patch.object(runtime, 'workspace_transition_lock', side_effect=lambda _ws: nullcontext()),
                  mock.patch.object(runtime.host_k3s, 'verify'),
                  mock.patch.object(runtime.host_k3s, 'record_box'),
                  mock.patch.object(runtime, 'ensure_workspace_container'),
                  mock.patch.object(runtime.registries, 'sync', return_value=[]),
                  mock.patch.object(runtime.kubeconfigs, 'sync', return_value=[]),
                  mock.patch.object(runtime.cloud, 'sync', return_value=[]),
                  mock.patch.object(runtime, 'container_has_workloads', return_value=True),
                  mock.patch.object(runtime, 'inspect_workspace_container', return_value=container),
                  mock.patch.object(runtime, 'tmux_sessions', return_value=sessions) as list_panes,
                  mock.patch.object(runtime.subprocess, 'Popen', return_value=process),
                  self.assertRaises(KeyboardInterrupt)):
                runtime.launch_in_workspace_container(spec, self.workspace, ['tmux'], [],
                                                      pane_env=(path, session, self.proxy.environment()))
            if rc != 0:
                list_panes.assert_not_called()
            self.assertEqual(path.exists(), keep)
            path.unlink(missing_ok=True)

    def test_failed_workspace_exec_removes_handoff_after_confirmed_container_removal(self):
        """The idle cleanup can confirm removal after an ambiguous Podman client exit."""
        spec = mock.Mock(admitted_id='running', creation_config=self.config, setup_agy=False, requires_agy_profile=False)
        spec.name = 'box'
        spec.runtime_state = runtime.workspace_runtime_state(self.workspace)
        session = runtime.TmuxSession('codex-123', self.root / 'codex-123.status')
        path = runtime.session_environment_path(session, spec.runtime_state.launch_env)
        shell_path = spec.runtime_state.launch_env / ('a' * 32 + '.env.json')
        process = mock.Mock()
        process.poll.return_value = process.wait.return_value = 125
        with (mock.patch.object(runtime, 'workspace_transition_lock', side_effect=lambda _ws: nullcontext()),
              mock.patch.object(runtime.host_k3s, 'verify'),
              mock.patch.object(runtime.host_k3s, 'record_box'),
              mock.patch.object(runtime, 'ensure_workspace_container'),
              mock.patch.object(runtime.registries, 'sync', return_value=[]),
              mock.patch.object(runtime.kubeconfigs, 'sync', return_value=[]),
              mock.patch.object(runtime.cloud, 'sync', return_value=[]),
              mock.patch.object(runtime, 'inspect_workspace_container', return_value={'State': {'Status': 'running'}}),
              mock.patch.object(runtime, 'container_has_workloads', return_value=False),
              mock.patch.object(runtime, 'remove_workspace_container_then_confirm_absent') as remove,
              mock.patch.object(runtime, 'release_k3s'),
              mock.patch.object(runtime, 'release_nested_podman'),
              mock.patch.object(runtime.subprocess, 'Popen', return_value=process)):
            result = runtime.launch_in_workspace_container(spec, self.workspace, ['tmux'], [],
                                                           pane_env=(path, session, self.proxy.environment()),
                                                           shell_proxy=(shell_path, self.proxy.environment()))
        self.assertEqual(result, 125)
        remove.assert_called_once_with('box', workspace_id=spec.runtime_state.root.name)
        self.assertFalse(path.exists())
        self.assertFalse(shell_path.exists())

    def test_attaching_and_exiting_the_last_shell_retires_workspace_credentials(self):
        """An attached shell may be the last workload after the original launcher detached."""
        state = runtime.workspace_runtime_state(self.workspace)
        path = state.launch_env / ('a' * 32 + '.env.json')
        runtime.write_session_environment(path, self.proxy.environment())
        process = mock.Mock()
        process.wait.return_value = 0
        with (mock.patch.object(runtime, 'resolve_workspace', return_value=self.workspace),
              mock.patch.object(runtime.host_podman, 'require'),
              mock.patch.object(runtime.sys.stdin, 'isatty', return_value=True),
              mock.patch.object(runtime.sys.stdout, 'isatty', return_value=True),
              mock.patch.object(runtime, 'running_workspace_container', return_value='box'),
              mock.patch.object(runtime, 'tmux_sessions', return_value=['shell-123']),
              mock.patch.object(runtime, 'workspace_transition_lock', side_effect=lambda _ws: nullcontext()),
              mock.patch.object(runtime.links, 'reattach'),
              mock.patch.object(runtime, 'inspect_workspace_container', side_effect=[{'Id': 'box', 'State': {'Status': 'running'}}, None, None]),
              mock.patch.object(runtime, 'release_k3s'),
              mock.patch.object(runtime, 'release_nested_podman'),
              mock.patch.object(runtime.subprocess, 'Popen', return_value=process)):
            self.assertEqual(runtime.attach_main([]), 0)
        self.assertFalse(path.exists())

    def test_confirmed_stop_retires_credentials_before_browser_cleanup(self):
        """The removal of secrets must survive a failure in an unrelated integration."""
        state = runtime.workspace_runtime_state(self.workspace)
        path = state.launch_env / ('a' * 32 + '.env.json')
        runtime.write_session_environment(path, self.proxy.environment())
        pending = runtime.session_environment_path("mcode", state.launch_env)
        runtime.write_session_environment(pending, {"KEY": "test"})
        with (mock.patch.object(runtime, 'resolve_workspace', return_value=self.workspace),
              mock.patch.object(runtime.host_podman, 'require'),
              mock.patch.object(runtime, 'workspace_transition_lock', return_value=nullcontext()),
              mock.patch.object(runtime, 'inspect_workspace_container', return_value={'State': {'Status': 'stopped'}}),
              mock.patch.object(runtime, 'remove_workspace_container_then_confirm_absent') as remove,
              mock.patch.object(runtime, 'remove_browser_sessions', side_effect=AgentBoxError('browser busy')),
              mock.patch.object(runtime, 'remove_nested_podman_volume', return_value=False),
              mock.patch.object(runtime.host_k3s, 'refuse_owners'), mock.patch.object(runtime.host_k3s, 'load', return_value=None),
              mock.patch.object(runtime.links, 'stop') as links,
              mock.patch.object(runtime, 'warn') as warn):
            self.assertEqual(runtime.stop_main([]), 1)
        self.assertTrue(any("browser busy" in call.args[0] for call in warn.call_args_list))
        links.assert_called_once()
        remove.assert_called_once()
        self.assertFalse(path.exists())
        self.assertFalse(pending.exists())

    def test_setup_subprocesses_cannot_inherit_the_selected_proxy(self):
        """Podman may copy ambient proxy variables into container metadata."""
        proxy = self.proxy.environment()
        with mock.patch.dict(os.environ, {**proxy, 'USER_SETTING': 'keep'}):
            with runtime.separate_agent_proxy() as inherited:
                self.assertEqual(inherited, proxy)
                for name in proxy:
                    self.assertNotIn(name, os.environ)
                self.assertEqual(os.environ['USER_SETTING'], 'keep')
            self.assertEqual({name: os.environ[name] for name in proxy}, proxy)

    def test_recovery_after_exit_unlinks_abandoned_handoffs_and_keeps_live_writers(self):
        """A PID can be reused, and another launcher may be starting a new container."""
        abandoned, shell, launching, unrelated = [self.root / name for name in (
            'codex-111.111.123.env.json', 'shell-333.333.789.env.json',
            'claude-222.222.456.env.json', 'other-333.333.789.env.json')]
        for path in (abandoned, shell, launching, unrelated):
            path.write_text('private')
        with mock.patch.object(runtime.browser, 'process_identity', side_effect={111: '1234', 222: '456'}.get):
            runtime.retire_session_environments(self.root)
        self.assertFalse(abandoned.exists())
        self.assertFalse(shell.exists())
        self.assertTrue(all(path.exists() for path in (launching, unrelated)))

    def test_host_stop_removes_the_stopped_panes_current_handoff(self):
        """An explicit stop must clean even an environment file owned by a live launcher."""
        session = runtime.TmuxSession('codex-123456789abc', self.root / 'codex-123456789abc.status')
        env_file = runtime.session_environment_path(session, self.root)
        runtime.write_session_environment(env_file, self.proxy.environment())
        with (mock.patch.object(runtime.shutil, 'which', return_value='/usr/bin/tmux'),
              mock.patch.object(runtime, 'tmux_sessions', return_value=[session.name]),
              mock.patch.object(runtime.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0))):
            self.assertEqual(runtime.stop_host_sessions(self.root), [session.name])
        self.assertFalse(env_file.exists())

    def test_failed_pane_listing_keeps_a_detached_handoff(self):
        """Podman's temporary failure is not evidence that a pane exited."""
        session = runtime.TmuxSession('codex-123', self.root / 'codex-123.status')
        env_file = runtime.session_environment_path(session, self.root)
        runtime.write_session_environment(env_file, self.proxy.environment())
        with (mock.patch.object(runtime, 'inspect_workspace_container', return_value={}),
              mock.patch.object(runtime, 'tmux_sessions', side_effect=AgentBoxError('temporary failure'))):
            runtime.retire_finished_handoff(env_file, session, 'box')
        self.assertTrue(env_file.exists())
        with (mock.patch.object(runtime, 'inspect_workspace_container', return_value={}),
              mock.patch.object(runtime, 'tmux_sessions', return_value=[])):
            runtime.retire_finished_handoff(env_file, session, 'box')
        self.assertFalse(env_file.exists())

    def test_host_spawn_failure_removes_unconsumed_environment(self):
        """If the working directory vanishes before spawn, no pane can read the file."""
        with (mock.patch.object(runtime, 'HOST_SESSIONS_ROOT', self.root),
              mock.patch.object(runtime, 'tmux_sessions', return_value=[]),
              mock.patch.object(runtime.subprocess, 'call', side_effect=FileNotFoundError('cwd gone')),
              self.assertRaises(FileNotFoundError)):
            runtime.host_tmux_launch(self.workspace, 'codex', ['/bin/false'],
                                     self.proxy.environment(), '/usr/bin/tmux')
        directory = paths.private_host_launch_root() / runtime.workspace_identity(self.workspace)
        self.assertFalse(list(directory.glob('*.env.json')))

    def test_host_interruption_retires_only_a_confirmed_unused_handoff(self):
        """Ctrl+C can arrive before or after tmux creates the pane."""
        name = 'codex-123456789abc'
        for sessions, keep in (([], False), ([name], True), (AgentBoxError('unknown state'), True)):
            with (self.subTest(sessions=sessions),
                  mock.patch.object(runtime, 'HOST_SESSIONS_ROOT', self.root),
                  mock.patch.object(runtime.uuid, 'uuid4', return_value=mock.Mock(hex='123456789abc')),
                  mock.patch.object(runtime, 'tmux_sessions', side_effect=[[], sessions]),
                  mock.patch.object(runtime.subprocess, 'call', side_effect=KeyboardInterrupt),
                  self.assertRaises(KeyboardInterrupt)):
                runtime.host_tmux_launch(self.workspace, 'codex', ['/bin/false'],
                                         self.proxy.environment(), '/usr/bin/tmux')
            directory = paths.private_host_launch_root() / runtime.workspace_identity(self.workspace)
            handoffs = list(directory.glob('*.env.json'))
            self.assertEqual(len(handoffs), int(keep))
            for path in handoffs:
                path.unlink()
