"""Sibling browser boundaries, independent of installed Podman."""
from pathlib import Path
import json
import signal
import tempfile
import tomllib
import unittest
from contextlib import contextmanager, nullcontext
from unittest.mock import Mock, patch

from agent_box import browser, config, config_menu, herdr, paths, runtime
from agent_box.errors import AgentBoxError
from agent_box.mounts import MountSpec
from agent_box.workspace import Workspace
from test_runtime import IsolatedRuntimeTest

DESKTOP = {"profiles": [{"id": "chrome:Default", "label": "Work", "argv": ["fixture"], "directory": ""}], "note": ""}


class BrowserPolicyTests(unittest.TestCase):
    def test_term_during_worker_cleanup_leaves_opener_and_container_cleanup_running(self):
        """The observer can signal a browser during cleanup after EOF or an earlier SIGTERM."""
        argv = ["podman", "run", "--name", "browser", "image"]
        for ended in (True, False):
            with self.subTest(ended=ended):
                finished = []

                def terminate():
                    install.call_args.args[1](signal.SIGTERM, None)

                @contextmanager
                def opener(actual, _desktop):
                    try:
                        yield actual
                    finally:
                        terminate()
                        finished.append("opener")

                def remove(_actual):
                    terminate()
                    finished.append("container")

                def wait(_command):
                    if ended:
                        return 0
                    terminate()
                    self.fail("SIGTERM must stop a live worker")

                with (patch.object(browser.signal, "signal") as install,
                      patch.object(browser.personal_browser, "opener", side_effect=opener),
                      patch.object(browser, "create_container", return_value=["fixture"]),
                      patch.object(browser, "remove_container", side_effect=remove),
                      patch.object(browser.subprocess, "call", side_effect=wait)):
                    if ended:
                        self.assertEqual(browser.run(argv, DESKTOP), 0)
                    else:
                        with self.assertRaises(SystemExit) as stopped:
                            browser.run(argv, DESKTOP)
                        self.assertEqual(stopped.exception.code, 0)
                self.assertEqual(finished, ["opener", "container"])

    def test_reused_native_command_cannot_remove_a_neighbours_container_on_failure(self):
        """Codex resume can overlap two launches of the same prepared MCP command."""
        for personal in (False, True):
            with self.subTest(personal=personal):
                prepared = browser.container_command('/state/session', '/project', '/project', [],
                                                     personal=personal)
                original = list(prepared)
                active = set()
                created = []
                started = []
                removed = []

                def name(argv):
                    return argv[argv.index('--name') + 1]

                def remove(argv):
                    removed.append(name(argv))
                    active.discard(name(argv))

                def launch(argv):
                    started.append(argv[-1])
                    if len(started) == 2:
                        raise OSError('second process failed to start')
                    active.add(argv[-1])
                    with self.assertRaisesRegex(OSError, 'second process failed'):
                        browser.run(prepared)
                    self.assertIn(argv[-1], active, 'failed neighbour removed the live browser')
                    return 0

                def create(argv, **_kwargs):
                    created.append(argv)
                    return Mock(returncode=0)

                with patch.object(browser.signal, 'signal'), \
                        patch.object(runtime, 'mount_admission_lock', return_value=nullcontext()), \
                        patch.object(browser.subprocess, 'run', side_effect=create), \
                        patch.object(browser.subprocess, 'call', side_effect=launch), \
                        patch.object(browser, 'remove_container', side_effect=remove):
                    self.assertEqual(browser.run(prepared), 0)
                self.assertEqual(prepared, original)
                self.assertEqual(started, [name(argv) for argv in created])
                self.assertNotEqual(started[0], started[1])
                self.assertEqual(removed, started[::-1])
                self.assertFalse(active)
                for argv in created:
                    self.assertEqual(argv[:2], ['podman', 'create'])
                    name_index = argv.index('--name') + 1
                    argv[name_index] = original[name_index]
                    self.assertEqual(argv[2:], original[2:])

    def test_edited_session_metadata_cannot_add_host_paths_to_browser(self):
        """An inherited mount needs both the user's selection and the actual bind."""
        mounts = [MountSpec(Path('/project/assets'), False)]
        container = {'Mounts': [{'Source': '/project', 'Destination': '/project', 'RW': True}],
                     'Config': {'Labels': {runtime.WORKSPACE_CONTAINER_EXTRA_MOUNTS_LABEL:
                                           runtime.explicit_mounts_hash(mounts)}}}
        policy = {'browser_mounts': [['/private', False]]}
        for actual in ([], [{'Source': '/private', 'Destination': '/private', 'RW': False}],
                       [{'Source': '/other', 'Destination': '/private', 'RW': True}]):
            with self.subTest(actual=actual):
                container['Mounts'] = actual
                with self.assertRaisesRegex(AgentBoxError, 'differ from the workspace'):
                    runtime.verified_browser_mounts(policy, container)
        container['Mounts'] = [{'Source': '/project', 'Destination': '/project', 'RW': True}]
        policy['browser_mounts'] = [['/project/assets', False]]
        self.assertEqual(runtime.verified_browser_mounts(policy, container),
                         [MountSpec(Path('/project/assets'), False)])

    def test_session_metadata_cannot_reclassify_credentials_as_explicit_mount(self):
        """Credential binds already in the workspace must not leak to the browser."""
        container = {'Mounts': [{'Source': '/user/.codex', 'Destination': '/user/.codex', 'RW': True}],
                     'Config': {'Labels': {runtime.WORKSPACE_CONTAINER_EXTRA_MOUNTS_LABEL:
                                           runtime.explicit_mounts_hash([])}}}
        self.assertEqual(runtime.verified_browser_mounts({}, container), [])
        with self.assertRaisesRegex(AgentBoxError, 'explicit workspace mounts'):
            runtime.verified_browser_mounts({'browser_mounts': [['/user/.codex', False]]}, container)

    def test_browser_menu_keeps_labels_short_and_dependencies_in_help(self):
        """Users must see the documented controls before opening their explanations."""
        self.assertEqual(config_menu.label_for('browser', ('box',)), 'Browser')
        self.assertEqual(config_menu.label_for('enabled', ('box', 'browser')), 'Enabled')
        self.assertIn('rootless Podman', config_menu.HELP['box.browser'])

    def test_workspace_follows_its_network_and_only_selected_files(self):
        """Moving out of the workspace must neither break localhost nor copy credentials."""
        args = browser.container_command(Path('/state/session'), '/project', '/project/sub',
                                         [MountSpec(Path('/uploads'), True)], container='workspace-1')
        self.assertIn('--network=container:workspace-1', args)
        self.assertIn('type=bind,src=/uploads,dst=/uploads,ro=true', args)
        self.assertIn('--isolated', args)
        self.assertIn('--pull=never', args)
        self.assertNotIn('--privileged', args)
        self.assertNotIn('/run/podman', ' '.join(args))
        self.assertNotIn('.codex', ' '.join(args))
        self.assertEqual(args[args.index('--workdir')+1], '/project/sub')

    def test_browser_tmp_is_private_unless_explicitly_mounted(self):
        """Both browser types and launch modes must rely only on selected host mounts."""
        self.enterContext(patch.object(herdr, 'core_sockets', return_value=set()))
        self.enterContext(patch.object(herdr, 'private_root', return_value=Path('/state/herdr-desktop')))
        self.enterContext(patch.object(paths, 'HOST_PRIVATE_STATE_ROOT', Path('/state/private-host-state')))
        self.enterContext(patch.object(paths, 'HOST_LOCK_ROOT', Path('/state/host-locks')))
        self.enterContext(patch.object(runtime, 'HOST_SESSIONS_ROOT', Path('/state/host-sessions')))
        self.enterContext(patch.object(runtime, 'CONFIG_ROOT', Path('/state/config')))
        self.enterContext(patch.object(paths, 'CONFIG_FILE', Path('/state/config/config.json')))
        self.enterContext(patch.object(runtime, 'NOTIFY_CREDENTIALS', Path('/state/runtime/notify.json')))
        self.enterContext(patch.object(paths, 'herdr_core_dirs', return_value={Path('/state/herdr-core')}))
        self.enterContext(patch.object(paths, 'herdr_app_dir', return_value=Path('/state/herdr-app')))
        self.enterContext(patch.object(paths, 'default_herdr_app_dir', return_value=Path('/state/herdr-app')))
        # The suite's temporary home lives under /tmp; a real home never does.
        self.enterContext(patch.object(paths, 'FREEHAND_HOME', Path('/state/home/.freehand')))
        for container in ('', 'workspace'):
            for personal in (False, True):
                with self.subTest(container=container, personal=personal):
                    args = browser.container_command('/state/session', '/project', '/project', [],
                                                     container=container, personal=personal)
                    self.assertNotIn('type=bind,src=/tmp,dst=/tmp,ro=false', args)
                    for read_only in (False, True):
                        args = browser.container_command(
                            '/state/session', '/project', '/project', [MountSpec(Path('/tmp'), read_only)],
                            container=container, personal=personal)
                        self.assertIn(f'type=bind,src=/tmp,dst=/tmp,ro={str(read_only).lower()}', args)

    def test_native_host_retains_localhost_and_session_private_output(self):
        """Host browser URLs and returned filenames must retain their usual meaning."""
        args = browser.container_command(Path('/state/a'), '/project', '/project', [])
        self.assertIn('--network=host', args)
        self.assertEqual(args[-2:], ['--output-dir', '/state/a/output'])
        self.assertIn('--userns=keep-id:uid=1000,gid=1000', args)

    def test_direct_runner_checks_for_new_core_listeners_before_starting(self):
        """A previously prepared command cannot open a newly reachable host socket."""
        with patch.object(herdr, 'core_sockets', return_value=set()):
            args = browser.container_command('/state/session', '/project', '/project', [])
        with (patch.object(herdr, 'core_sockets', return_value={Path('/project/late-core.sock')}),
              patch.object(browser.signal, 'signal'), patch.object(browser, 'remove_container'),
              patch.object(runtime, 'mount_admission_lock', return_value=nullcontext()),
              patch.object(browser.subprocess, 'run') as create,
              patch.object(browser.subprocess, 'call') as start):
            self.assertEqual(browser.run(args), 1)
        create.assert_not_called()
        start.assert_not_called()

    def test_broker_rechecks_each_browser_start(self):
        """A rejected MCP client must leave a later safe start available."""
        with patch.object(herdr, 'core_sockets', return_value=set()):
            args = browser.container_command('/state/session', '/project', '/project', [], container='workspace')
        late_socket = Path('/project/late-core.sock')
        with (patch.object(herdr, 'core_sockets', side_effect=[{late_socket}, set()]),
              patch.object(browser.os, 'chdir'), patch.object(browser.os, 'chmod'),
              patch.object(browser.socket, 'socket') as socket_factory,
              patch.object(browser, 'owner_alive', side_effect=[True, True, False]),
              patch.object(browser.signal, 'signal'), patch.object(browser, 'remove_container'),
              patch.object(runtime, 'mount_admission_lock', return_value=nullcontext()),
              patch.object(browser.subprocess, 'run', return_value=Mock(returncode=0)) as create,
              patch.object(browser.subprocess, 'Popen', return_value=Mock(poll=Mock(return_value=0))) as start):
            listener = socket_factory.return_value.__enter__.return_value
            rejected, accepted = Mock(), Mock()
            rejected.__enter__ = Mock(return_value=rejected)
            rejected.__exit__ = Mock(return_value=False)
            accepted.__enter__ = Mock(return_value=accepted)
            accepted.__exit__ = Mock(return_value=False)
            listener.accept.side_effect = [(rejected, None), (accepted, None)]
            with tempfile.TemporaryDirectory() as directory:
                browser.serve(directory, args, {})
        create.assert_called_once_with(['podman', 'create', *args[2:]], stdin=browser.subprocess.DEVNULL,
                                       capture_output=True, text=True)
        start.assert_called_once_with(['podman', 'start', '--attach', '--interactive', args[args.index('--name') + 1]],
                                      stdin=accepted, stdout=accepted)

    def test_image_storage_error_is_not_treated_as_permission_to_pull(self):
        """An unavailable Podman store must not trigger an unrelated network operation."""
        with patch.object(browser.host_podman, 'require'), patch.object(browser.subprocess, 'run',
                return_value=Mock(returncode=125, stderr='storage inaccessible')) as run:
            with self.assertRaisesRegex(AgentBoxError, 'storage inaccessible'):
                browser.ensure_image()
        self.assertEqual(run.call_count, 1)

    def test_broker_owner_survives_launcher_exit_only_while_its_tmux_session_exists(self):
        """Detaching a terminal must preserve browsing; a dead agent must release it."""
        owner = dict(pid=123, identity='12345', container='workspace', session='codex-1')
        with patch.object(browser, 'process_identity', return_value=''), \
             patch.object(runtime, 'tmux_session_exists', return_value=True) as exists:
            self.assertTrue(browser.owner_alive(owner))
            exists.assert_called_once_with('workspace', 'codex-1')
            exists.return_value = False
            self.assertFalse(browser.owner_alive(owner))

    def test_stop_filters_both_workspace_and_launch_mode(self):
        """Stopping host sessions must not kill an ordinary workspace browser."""
        with patch.object(browser.subprocess, 'run', return_value=Mock(returncode=0, stdout='abc\n')) as run:
            browser.stop('project-1', 'host')
        args = run.call_args_list[0].args[0]
        self.assertIn('label=io.agent-box.browser.workspace=project-1', args)
        self.assertIn('label=io.agent-box.browser.mode=host', args)
        self.assertEqual(run.call_args_list[1].args[0][-1], 'abc')



class HostBrowserTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        self.root = Path(self._state_tmp.name)

    def test_host_agents_receive_per_invocation_browser_without_rewriting_user_files(self):
        """Native host mode must expose the same named MCP capability as a workspace."""
        project = self.root / 'project'
        project.mkdir()
        workspace = Workspace(project, project)
        host_sessions = self.root / 'sessions'
        output_root = runtime.host_browser_output_root(runtime.STATE_ROOT, runtime.workspace_identity(workspace))
        names = {runtime.BROWSER_MCP_SERVER_NAME, runtime.personal_browser.SERVER}
        for agent in ('claude', 'codex'):
            with self.subTest(agent=agent):
                cfg = config.Config()
                cfg.host.herdr_desktop = False
                cfg.box.browser.enabled = True
                cfg.host.personal_browser.enabled = True
                with patch.object(runtime, 'launch_config', return_value=cfg), \
                     patch.object(runtime, 'resolved_workspace', return_value=workspace), \
                     patch.object(runtime.shutil, 'which', return_value='/bin/'+agent), \
                     patch.object(runtime, 'HOST_SESSIONS_ROOT', host_sessions), \
                     patch.object(browser, 'ensure_image'), \
                     patch.object(runtime.personal_browser, 'prepare', return_value=(DESKTOP, 'test profile')), \
                     patch.object(runtime, 'tmux_enabled', return_value=False), \
                     patch.object(runtime.subprocess, 'call', return_value=0) as call:
                    runtime.host_main(agent, ['sample prompt'])
                argv = call.call_args.args[0]
                if agent == 'codex':
                    overrides = '\n'.join(arg for arg in argv if any(arg.startswith(f'mcp_servers.{name}=') for name in names))
                    servers = tomllib.loads(overrides)['mcp_servers']
                else:
                    self.assertLess(argv.index('sample prompt'), argv.index('--mcp-config'))
                    servers = {}
                    for index, option in enumerate(argv):
                        if option == '--mcp-config':
                            servers.update(json.loads(Path(argv[index + 1]).read_bytes())['mcpServers'])
                self.assertEqual(set(servers), names)
                for name, server in servers.items():
                    args = server['args']
                    command = json.loads(args[args.index('_browser') + 2])
                    output = Path(command[-1])
                    self.assertEqual(output.parent, output_root)
                    self.assertTrue(output.is_dir())
                    self.assertIn(f'type=bind,src={output},dst={output},ro=false', command)
                    self.assertNotIn(str(host_sessions), ' '.join(command))
                    self.assertEqual('--extension' in command, name == runtime.personal_browser.SERVER)

    def test_disabled_host_browser_performs_no_container_work(self):
        """Host-only users must not require Podman unless the browser is enabled."""
        with patch.object(runtime, 'launch_config', return_value=config.Config()), \
             patch.object(runtime, 'resolved_workspace', return_value=Workspace(self.root, self.root)), \
             patch.object(runtime.shutil, 'which', return_value='/bin/codex'), \
             patch.object(runtime, 'tmux_enabled', return_value=False), \
             patch.object(browser, 'prepare') as prepare, \
             patch.object(runtime.subprocess, 'call', return_value=0):
            runtime.host_main('codex', [])
        prepare.assert_not_called()
