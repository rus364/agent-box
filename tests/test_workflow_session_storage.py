"""Writable handoffs belong to one local coordinator checkout."""
from contextlib import ExitStack, chdir
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from agent_box import git_workflow, provider_runner, runtime, text_delivery, workflow, workflow_state
from agent_box.paths import MANAGED_WORKTREES
from agent_box.config import Config
from agent_box.errors import AgentBoxError
from agent_box.workspace import Workspace
from test_runtime import IsolatedRuntimeTest


BINDING = '{"version":2,"tracker":{"project":"1","provider":"github","connections":{"github":{"url":"https://api.github.com"}}}}'


def bind_checkout(root):
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".agent-box.json").write_text(BINDING)


def add_task_worktree(main, worktree, branch="ab/164-task"):
    worktree.parent.mkdir(parents=True, exist_ok=True)
    if git_workflow.head_sha(main) is None:
        git_workflow.git(main, "-c", "user.name=Test", "-c", "user.email=test@invalid",
                         "commit", "--allow-empty", "-qm", "Initial")
    git_workflow.git(main, "worktree", "add", "-qb", branch, worktree)
    (worktree / ".agent-box.json").write_text(BINDING)
    return worktree


def box_checkout(cwd, environ=None):
    from agent_box.repo_binding import git_dir, repository_root
    return (repository_root(cwd, environ=environ), git_dir(cwd, environ=environ), git_dir(cwd, common=True, environ=environ))


class WorkflowSessionStorageTests(IsolatedRuntimeTest):
    def test_separate_repositories_share_no_writable_records_and_locators_survive_session_exit(self):
        """Host and box agree on grants without opening another repository's state."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = root / "state"
            settings = Config()
            settings.workflow.enabled = True
            settings._session_container = False
            with patch.object(runtime, "WORKFLOW_STATE", state), patch.object(workflow_state, "WORKFLOW_STATE", state), \
                    patch.object(text_delivery, "WORKFLOW_TEXTS", state / "texts"):
                for checkout in ("one", "two"):
                    bind_checkout(root / checkout)
                directories = runtime.codex_workflow_storage(settings, [], root / "one", state)
                resume = ["resume", "12345678-abcd-1234-abcd-123456789012"]
                self.assertEqual(runtime.codex_workflow_storage(settings, resume, root / "one", state), [])
                previous = {"workflow_dirs": [str(p) for p in directories]}
                token = runtime.herdr._replacing.set(previous)
                try:
                    self.assertEqual(runtime.codex_workflow_storage(settings, resume, root / "one", state), directories)
                    mounted = Path("/box/workflow")
                    self.assertEqual(runtime.codex_workflow_storage(settings, resume, root / "one", state,
                                                                   destination=mounted),
                                     [mounted / p.relative_to(state) for p in directories])
                finally:
                    runtime.herdr._replacing.reset(token)
                second = runtime.codex_workflow_storage(settings, [], root / "two", state)
                self.assertTrue(directories)
                self.assertFalse(set(directories) & set(second))
                self.assertNotIn(state, directories)
                self.assertTrue(all(path.is_dir() for path in directories))
                with chdir(root / "one"), patch.dict(os.environ, {workflow_state.HANDOFF_DIR_ENV: str(directories[0])}):
                    item = text_delivery.publish("scoped handoff", settings)
                    with chdir(root / "two"):
                        other = text_delivery.publish("another handoff", settings)
                        self.assertFalse(any(path in Path(other["path"]).parents for path in directories))
                self.assertTrue(any(path in Path(item["path"]).parents for path in directories))
                self.assertEqual(text_delivery.locate(item["id"], settings), item)
                container = Path("/container/workflow")
                self.assertEqual(runtime.codex_workflow_storage(settings, [], root / "one", state, destination=container),
                                 [container / path.relative_to(state) for path in directories])

    def test_main_codex_grants_handoffs_and_locks_for_later_managed_worktrees(self):
        """A launch keeps its original grants as a task worktree appears, without exposing other checkouts."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            main = root / "main"
            bind_checkout(main)
            state = root / "state"
            config = Config()
            config._session_container = False
            config.workflow.enabled = config.workflow.worktrees = True
            grants = runtime.codex_workflow_storage(config, [], main, state)
            task = add_task_worktree(main, main / MANAGED_WORKTREES / "164-task")
            external = add_task_worktree(main, root / "external", "ab/165-user")
            other_branch = add_task_worktree(main, main / MANAGED_WORKTREES / "user", "custom")
            distinct_family = root / "another"
            bind_checkout(distinct_family)
            unrelated = add_task_worktree(distinct_family, distinct_family / MANAGED_WORKTREES / "164-task")
            sub = task / "sub"
            sub.mkdir()
            handoff = state / workflow_state.family_directory(main) / "worktrees" / workflow_state.repository_key(task)
            self.assertTrue(any(handoff.is_relative_to(grant) for grant in grants))
            self.assertFalse(handoff.exists())
            for checkout in (external, other_branch, unrelated):
                directory = state / workflow_state.checkout_directories(checkout)[0]
                self.assertFalse(any(directory.is_relative_to(grant) for grant in grants))

            original_open = os.open

            def scoped_open(path, flags, *args, **kwargs):
                if flags & os.O_ACCMODE != os.O_RDONLY and not any(Path(path).is_relative_to(grant) for grant in grants):
                    raise PermissionError("outside launch grants")
                return original_open(path, flags, *args, **kwargs)

            with (
                patch.object(workflow_state, "WORKFLOW_STATE", state),
                patch.object(text_delivery, "WORKFLOW_TEXTS", state / "texts"),
                patch.dict(os.environ, {workflow_state.HANDOFF_DIR_ENV: str(grants[0])}),
                chdir(sub),
            ):
                with patch.object(os, "open", side_effect=scoped_open):
                    with workflow_state.lock(task, "work", handoff=True):
                        with self.assertRaisesRegex(AgentBoxError, "Another local work"):
                            with workflow_state.lock(task, "work"):
                                self.fail("An unscoped writer bypassed the managed worktree lock")
                        item = text_delivery.publish("task handoff", config)
                    with workflow_state.scout_slot(task, 1):
                        pass
                self.assertTrue(Path(item["path"]).is_relative_to(handoff))
                with chdir(main), patch.dict(os.environ, {workflow_state.HANDOFF_DIR_ENV: ""}):
                    self.assertEqual(text_delivery.locate(item["id"], config), item)
                    with patch.object(text_delivery.time, "time", return_value=item["expires_at"] + 1):
                        text_delivery.prune_checkout_texts(state)
                self.assertFalse(Path(item["path"]).exists())

    def test_box_main_bind_covers_managed_handoffs_and_antigravity_git(self):
        """A main checkout mount covers the new worktree and its metadata, with child mount checks intact."""
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            main = root / "main"
            bind_checkout(main)
            state, destination = root / "state", root / "box-state"
            task = add_task_worktree(main, main / MANAGED_WORKTREES / "164-task")
            config = Config()
            config.workflow.enabled = config.workflow.worktrees = True
            binds = {main: (main, False), destination: (state, False)}
            git_paths = box_checkout(task)
            family = workflow_state.family_directory(main)
            spec = SimpleNamespace(name="box", binds=binds, admitted_id=None, workspace_id="workspace")
            with (
                patch.object(runtime, "CONTAINER_WORKFLOW_STATE", destination),
                patch.object(runtime, "running_box_checkout", return_value=box_checkout(main)),
            ):
                main_grants = runtime.box_workflow_storage(config, [], spec, main, os.environ)
                self.assertIn(destination / family, main_grants)
                self.assertEqual(runtime.workflow_mount_source(binds, task, git_paths), state)
                with patch.object(runtime, "running_box_checkout", return_value=git_paths):
                    box_grants = runtime.box_workflow_storage(config, [], spec, task, os.environ)
                host_grants = runtime.codex_workflow_storage(config, [], task, state)
                self.assertEqual(box_grants, [destination / grant.relative_to(state) for grant in host_grants])
                self.assertTrue(box_grants[0].is_relative_to(destination / family))
                self.assertNotEqual(box_grants[0], destination / family)

                binds[destination / family / "worktrees"] = (root / "unexpected", True)
                self.assertIsNone(runtime.workflow_mount_source(binds, main, box_checkout(main)))
                self.assertIsNone(runtime.workflow_mount_source(binds, task, git_paths))

            common = git_paths[-1]
            self.assertEqual(runtime.agy_workflow_git(config, task, os.environ)[0], common)
            container = {
                "Id": "a" * 64, "State": {"Status": "running"},
                "Mounts": [{"Destination": str(main), "Source": str(main), "Type": "bind", "RW": True}],
            }
            with (
                patch.object(runtime, "inspect_workspace_container", return_value=container),
                patch.object(runtime, "_container_belongs_to_workspace", return_value=True),
                patch.object(runtime, "verify_mounted_object"),
                patch.object(runtime, "running_box_checkout", return_value=git_paths),
                patch.object(runtime, "_agy_git_defaults", return_value={}),
            ):
                self.assertEqual(runtime.agy_workflow_git(config, task, os.environ, spec=spec), (common, {}))

    def test_new_box_uses_the_effective_workflow_bind_for_handoffs(self):
        """Explicit mounts take precedence over the configured source, including read-only binds."""
        from agent_box.mounts import MountSpec
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            checkout = root / "project"
            bind_checkout(checkout)
            workspace = Workspace(checkout, checkout)
            settings = Config()
            settings.workflow.enabled = True
            destination = root / "inside"
            destination.mkdir()
            with patch.object(runtime, "CONTAINER_WORKFLOW_STATE", destination):
                for mounts, expected in (([], runtime.WORKFLOW_STATE),
                                         ([MountSpec(destination, False)], destination),
                                         ([MountSpec(destination, True)], None),
                                         ([MountSpec(destination / "locks", True)], None),
                                         ([MountSpec(destination / "families", True)], None),
                                         ([MountSpec(destination / "review-inputs", True)], runtime.WORKFLOW_STATE),
                                         ([MountSpec(destination / "workspaces" / ("f" * 24), True)], runtime.WORKFLOW_STATE)):
                    with self.subTest(mounts=mounts):
                        spec = runtime.workspace_container_spec(workspace, mounts, runtime.PACKAGE_ROOT, settings, kvm=False)
                        source = runtime.workflow_mount_source(spec.binds, checkout, box_checkout(checkout))
                        self.assertEqual(source, expected)
                        dirs = runtime.codex_workflow_storage(settings, [], checkout, source,
                                                              destination=destination)
                        self.assertEqual(bool(dirs), expected is not None)
                        if expected is not None:
                            self.assertTrue(all((expected / path.relative_to(destination)).is_dir() for path in dirs))

    def test_git_environment_cannot_grant_a_checkout_outside_the_launch_directory(self):
        """A redirected Git command can report a valid bound checkout to an unrelated session."""
        from agent_box.workspace import resolve_workspace
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            checkout = root / "project"
            outside = root / "outside"
            outside.mkdir()
            (outside / ".agent-box.json").write_text(BINDING)
            bind_checkout(checkout)
            settings = Config()
            settings.workflow.enabled = True
            with patch.dict(os.environ, {"GIT_DIR": str(checkout / ".git"), "GIT_WORK_TREE": str(checkout)}):
                from agent_box.repo_binding import repository_root, Binding
                from agent_box import project_config
                self.assertEqual(repository_root(outside), checkout)
                self.assertEqual(project_config.project_path(outside), outside / ".agent-box.json")
                self.assertEqual(Binding.load(repository_root(outside)).project, "1")
                self.assertEqual(resolve_workspace(outside), Workspace(outside, outside))
                self.assertEqual(runtime.codex_workflow_storage(settings, [], outside, root / "state"), [])
                self.assertTrue(runtime.codex_workflow_storage(settings, [], checkout, root / "state"))
            with patch.dict(os.environ, {"GIT_DIR": str(checkout / ".git")}):
                self.assertEqual(runtime.codex_workflow_storage(settings, [], outside, root / "state"), [])

    def test_child_git_environment_selects_the_same_checkout_for_grants_and_workflow(self):
        """A host launch or box invocation can select its enclosing checkout without changing cwd."""
        from agent_box.repo_binding import repository_root
        with tempfile.TemporaryDirectory() as temp:
            parent = Path(temp) / "repo"
            child = parent / "nested"
            state = Path(temp) / "state"
            bind_checkout(parent)
            bind_checkout(child)
            config = Config()
            config.workflow.enabled = True
            config.box.env.set.update(GIT_DIR=str(parent / ".git"), GIT_WORK_TREE=str(parent))
            workspace = Workspace(child, child)
            with patch.object(runtime, "launch_config", return_value=config), \
                    patch.object(runtime, "resolved_workspace", return_value=workspace), \
                    patch.object(runtime, "session_runtime", return_value=Path(temp) / "session.json"), \
                    patch.object(runtime, "tmux_enabled", return_value=False), \
                    patch.object(runtime, "prepare_repository_guidance"), \
                    patch.object(runtime.shutil, "which", return_value="/usr/bin/codex"), \
                    patch.object(runtime.subprocess, "call", return_value=0) as call:
                config.box.env.set["AGENT_BOX_WORKFLOW_STATE"] = str(state)
                self.assertEqual(runtime.host_main("codex", []), 0)
            env = call.call_args.kwargs["env"]
            self.assertEqual(repository_root(child, environ=env), parent)
            key = workflow_state.repository_key(parent)
            self.assertEqual(env[workflow_state.HANDOFF_DIR_ENV], str(state / "workspaces" / key))
            git_env = runtime.box_git_environment(config)
            mounted = runtime.CONTAINER_WORKFLOW_STATE
            binds = {child: (child, False), mounted: (state, False)}
            self.assertIsNone(runtime.workflow_mount_source(binds, child, box_checkout(child, git_env)))
            binds[parent] = (parent, False)
            self.assertEqual(runtime.workflow_mount_source(binds, child, box_checkout(child, git_env)), state)
            self.assertEqual(runtime.codex_workflow_storage(config, [], child, state, environ=git_env)[0],
                             state / "workspaces" / key)

    def test_resumed_and_remote_box_sessions_preserve_configured_state_without_handoff_grants(self):
        """Resuming or connecting a remote client must preserve an explicitly selected local store."""
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp) / "project"
            bind_checkout(root)
            workspace = Workspace(root, root)
            state = root / "explicit-store"
            config = Config()
            config.workflow.enabled = True
            stack.enter_context(patch.object(runtime, "WORKFLOW_STATE", state))
            stack.enter_context(patch.object(runtime, "existing_workspace_spec", return_value=None))
            stack.enter_context(patch.object(runtime, "resolved_workspace", return_value=workspace))
            stack.enter_context(patch.object(runtime, "launch_config", return_value=config))
            stack.enter_context(patch.object(runtime.host_podman, "require"))
            for name in ("prepare_network", "prepare_k3s", "prepare_repository_guidance", "ensure_workspace_image"):
                stack.enter_context(patch.object(runtime, name, return_value="fixture"))
            stack.enter_context(patch.object(runtime, "tmux_enabled", return_value=False))
            launch = stack.enter_context(patch.object(runtime, "launch_in_workspace_container", return_value=0))
            probe = stack.enter_context(patch.object(runtime, "running_box_checkout", return_value=box_checkout(root)))
            flags = {"tracker": "https://api.github.com", "project": "one", "rounds": 17}
            for index, remote in enumerate((False, False, True)):
                config.tracker.enabled = config.workflow.enabled = True
                config.agents.codex.remote_control = remote
                config._launch = dict(flags)
                self.assertEqual(state.is_dir(), index > 0)
                args = ["codex"] if remote else ["codex", "resume", "--last"]
                with self.subTest(args=args, index=index), patch.object(runtime, "remote_control_invocation", return_value=remote), \
                        self.assertRaises(SystemExit) as exited:
                    runtime.runtime_main(args, runtime.PACKAGE_ROOT)
                self.assertEqual(exited.exception.code, 0)
                spec = launch.call_args.args[0]
                if remote:
                    command, environment, _, _ = launch.call_args.kwargs["prepare_invocation"]()
                    self.assertIn("_session", command)
                    self.assertNotIn("--local-handoffs", command)
                else:
                    _, _, command, environment, _ = launch.call_args.args
                    self.assertEqual(command[-2:], ["resume", "--last"])
                self.assertNotIn("--add-dir", command)
                self.assertIn(f"{workflow_state.HANDOFF_DIR_ENV}=", environment)
                self.assertEqual(spec.binds[runtime.CONTAINER_WORKFLOW_STATE], (state, False))
                self.assertEqual(spec.workflow_seed, state)
                runtime.prepare_container_lifetime_state(config, runtime_state=spec.runtime_state,
                                                         workflow_seed=spec.workflow_seed)
                self.assertTrue(config.tracker.enabled and config.workflow.enabled)
                self.assertEqual(config._launch, flags)
                self.assertEqual(list(state.iterdir()), [])
            probe.assert_called_once()

    def test_box_mount_destination_cannot_put_global_history_inside_the_checkout(self):
        """Relocating the host store alone cannot protect a workflow volume mounted inside the Git tree."""
        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp) / "project"
            bind_checkout(checkout)
            workspace = Workspace(checkout, checkout)
            state = Path(temp) / "external"
            destination = checkout / ".local" / "share" / "workflow"
            settings = Config()
            settings.workflow.enabled = True
            with patch.object(runtime, "CONTAINER_WORKFLOW_STATE", destination), patch.object(runtime, "WORKFLOW_STATE", state):
                for build in (runtime.workspace_container_spec, runtime.base_podman_args):
                    with self.subTest(build=build), self.assertRaisesRegex(AgentBoxError, "mount must be outside"):
                        build(workspace, [], runtime.PACKAGE_ROOT, settings)
                self.assertIsNone(runtime.workflow_mount_source({destination: (state, False), checkout: (checkout, False)}, checkout, box_checkout(checkout)))
            self.assertFalse(destination.exists())
            self.assertFalse(state.exists())

    def test_box_checkout_uses_the_running_git_and_forwards_settings_by_name(self):
        """Only the admitted box can say whether its private Git configuration trusts this worktree."""
        root = Path("/shared/project")
        env = {"GIT_CONFIG_GLOBAL": "/private/git/config", "GIT_CONFIG_VALUE_0": "private fixture"}
        success = subprocess.CompletedProcess([], 0, b"\n\0".join([b"true", os.fsencode(root), os.fsencode(root / ".git"),
                                                                   os.fsencode(root / ".git"), b""]), b"")
        refusal = subprocess.CompletedProcess([], 128, b"", b"dubious ownership")
        with patch.object(runtime.subprocess, "run", side_effect=[success, refusal]) as run:
            self.assertEqual(runtime.running_box_checkout("admitted", root, env), (root, root / ".git", root / ".git"))
            self.assertIsNone(runtime.running_box_checkout("admitted", root, env))
        command = run.call_args.args[0]
        self.assertEqual(command[:2], ["podman", "exec"])
        self.assertIn("admitted", command)
        self.assertIn("--env=GIT_CONFIG_VALUE_0", command)
        self.assertNotIn("private fixture", str(command))
        self.assertEqual(run.call_args.kwargs["env"], env)

    def test_host_and_box_grant_the_same_checkout_when_a_path_contains_line_separators(self):
        """Git path bytes, including literal line endings, belong to a single worktree identity."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / os.fsdecode(b"repo-\xff-") / "line\u2028break\r\n"
            bind_checkout(root)
            config = Config()
            config.workflow.enabled = True
            state = Path(temp) / "store"
            real_run = subprocess.run
            def in_box(argv, **kwargs):
                return real_run(argv[argv.index("fixture-box") + 1:], cwd=root, **kwargs)
            with patch.object(runtime.subprocess, "run", side_effect=in_box):
                checkout = runtime.running_box_checkout("fixture-box", root, os.environ)
            self.assertEqual(checkout, box_checkout(root))
            mounted = runtime.CONTAINER_WORKFLOW_STATE
            source = runtime.workflow_mount_source({root: (root, False), mounted: (state, False)}, root, checkout)
            host = runtime.codex_workflow_storage(config, [], root, state)
            box = runtime.codex_workflow_storage(config, [], root, source, destination=mounted, checkout=checkout[0])
            self.assertEqual(len(host), 2)
            self.assertEqual([state / path.relative_to(mounted) for path in box], host)

    def test_empty_forwarded_git_selector_is_absent_but_explicit_empty_is_preserved(self):
        """The grant probe must distinguish omitted and explicit empty values exactly as Podman does."""
        config = Config()
        config.box.env.forward.append("GIT_DIR")
        with patch.dict(os.environ, {"GIT_DIR": ""}):
            self.assertNotIn("GIT_DIR", runtime.box_git_environment(config))
            self.assertNotIn("--env=GIT_DIR", runtime.user_env(config))
            config.box.env.set["GIT_DIR"] = ""
            self.assertEqual(runtime.box_git_environment(config)["GIT_DIR"], "")
            self.assertIn("--env=GIT_DIR=", runtime.user_env(config))

    def test_box_cannot_grant_history_for_a_hidden_project_binding(self):
        """A subdirectory workspace may expose Git metadata while hiding the repository binding."""
        from agent_box.mounts import MountSpec
        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp)
            bind_checkout(checkout)
            sub = checkout / "sub"
            sub.mkdir()
            settings = Config()
            settings.workflow.enabled = True
            spec = runtime.workspace_container_spec(Workspace(sub, sub), [MountSpec(checkout / ".git", True)],
                                                    runtime.PACKAGE_ROOT, settings, kvm=False)
            self.assertIsNone(runtime.workflow_mount_source(spec.binds, sub, box_checkout(sub)))

    def test_linked_worktree_box_reaches_its_git_metadata_without_a_manual_mount(self):
        """Handoffs need the shared metadata, which the box gets without exposing the main checkout."""
        from agent_box.mounts import MountSpec
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            primary = root / "primary"
            linked = root / "linked"
            bind_checkout(primary)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@invalid",
                            "commit", "--allow-empty", "-qm", "Initial"], cwd=primary, check=True)
            subprocess.run(["git", "worktree", "add", "-q", "--detach", str(linked)], cwd=primary, check=True)
            (linked / ".agent-box.json").write_text(BINDING)
            workspace = Workspace(linked, linked)
            settings = Config()
            settings.workflow.enabled = True
            for mounts, read_only in (([], False), ([MountSpec(primary / ".git", True)], True)):
                with self.subTest(mounts=mounts):
                    spec = runtime.workspace_container_spec(workspace, mounts, runtime.PACKAGE_ROOT, settings, kvm=False)
                    self.assertEqual(spec.binds[primary / ".git"], (primary / ".git", read_only))
                    self.assertNotIn(primary, spec.binds)
                    source = runtime.workflow_mount_source(spec.binds, linked, box_checkout(linked))
                    self.assertIsNotNone(source)
                    grants = runtime.codex_workflow_storage(settings, [], linked, source)
                    primary_grants = runtime.codex_workflow_storage(settings, [], primary, source)
                    family = source / workflow_state.family_directory(primary)
                    self.assertEqual(set(grants) & set(primary_grants), {family})

    def test_box_mount_planning_survives_git_discovery_refusal(self):
        """Optional Codex handoffs cannot break an ordinary shell with a projected mount."""
        from agent_box.mounts import MountSpec
        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp)
            workspace = Workspace(checkout, checkout)
            mounts = [MountSpec(runtime.CONTAINER_WORKFLOW_STATE / "review-inputs", True)]
            settings = Config()
            settings.workflow.enabled = True
            with patch("agent_box.repo_binding.repository_root", side_effect=AgentBoxError("Git refused discovery")):
                spec = runtime.workspace_container_spec(workspace, mounts, runtime.PACKAGE_ROOT, settings, kvm=False)
                self.assertIsNone(runtime.workflow_mount_source(spec.binds, checkout, None))

    def test_shared_umask_does_not_disable_owned_handoffs_or_chmod_a_custom_root(self):
        """Previously created package directories can be tightened without claiming a shared custom root."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = root / "workflow"
            bind_checkout(root)
            inputs = state / "workspaces"
            inputs.mkdir(parents=True)
            for path in (state, inputs):
                path.chmod(0o775)
            with patch.object(workflow_state, "STATE_ROOT", root):
                directories = workflow_state.prepare_checkout(state, root)
                self.assertTrue(all((state / path).is_dir() for path in directories))
                self.assertTrue(all(path.stat().st_mode & 0o777 == 0o755 for path in (state, inputs)))
                custom = root / "shared"
                custom.mkdir()
                custom.chmod(0o775)
                with self.assertRaisesRegex(AgentBoxError, "Custom workflow storage"):
                    workflow_state.prepare_checkout(custom, root)
                alias = root / "linked-default"
                alias.symlink_to(custom, target_is_directory=True)
                checkout = root / "project"
                bind_checkout(checkout)
                settings = Config()
                settings.workflow.enabled = True
                self.assertFalse(runtime.codex_workflow_storage(settings, [], checkout, alias, default_state=alias))
                self.assertEqual(custom.stat().st_mode & 0o777, 0o775)

    def test_unbound_box_keeps_the_configured_store_until_a_session_binding_requests_handoffs(self):
        """A globally enabled workflow must not block normal Git checkouts that never receive its grants."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "project"
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            state = root / "explicit-store"
            config = Config()
            config.workflow.enabled = True
            config.tracker.provider = "github"
            workspace = Workspace(root, root)
            with patch.object(runtime, "WORKFLOW_STATE", state):
                spec = runtime.workspace_container_spec(workspace, [], runtime.PACKAGE_ROOT, config)
                self.assertEqual(spec.workflow_seed, state)
                runtime.prepare_container_lifetime_state(config, runtime_state=spec.runtime_state,
                                                         workflow_seed=spec.workflow_seed)
                with patch.object(runtime, "running_box_checkout", return_value=box_checkout(root)):
                    self.assertEqual(runtime.box_workflow_storage(config, [], spec, root, {}), [])
                self.assertEqual(list(state.iterdir()), [])
                config._launch = {"tracker": "https://api.github.com", "project": "one"}
                with self.assertRaisesRegex(AgentBoxError, "outside the checkout"):
                    runtime.workspace_container_spec(workspace, [], runtime.PACKAGE_ROOT, config)

    def test_new_box_refuses_checkout_local_storage_before_seed_or_create(self):
        """Persistent and disposable boxes must resolve the effective source before creating bind paths."""
        from agent_box.mounts import MountSpec
        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp) / "project"
            bind_checkout(checkout)
            workspace = Workspace(checkout, checkout)
            target = checkout / "workflow"
            alias = Path(temp) / "linked-checkout"
            alias.symlink_to(checkout, target_is_directory=True)
            settings = Config()
            settings.workflow.enabled = True
            destination = Path(temp) / "explicit"
            destination.mkdir()
            with patch.object(runtime, "WORKFLOW_STATE", alias / "workflow"), \
                    patch.object(runtime, "CONTAINER_WORKFLOW_STATE", destination), \
                    patch.object(runtime, "prepare_container_lifetime_state") as seed:
                for build in (runtime.workspace_container_spec, runtime.base_podman_args):
                    with self.subTest(build=build), self.assertRaisesRegex(AgentBoxError, "outside the checkout"):
                        build(workspace, [], runtime.PACKAGE_ROOT, settings)
                    seed.assert_not_called()
                override = runtime.workspace_container_spec(workspace, [MountSpec(destination, False)],
                                                           runtime.PACKAGE_ROOT, settings)
                self.assertEqual(runtime.workflow_mount_source(override.binds, checkout, box_checkout(checkout)), destination)
                self.assertIsNone(override.workflow_seed)
                self.assertFalse(target.exists())

    def test_repo_local_state_is_never_created_or_pruned_by_handoff_setup(self):
        """An explicit or symlinked state path must leave the worktree clean at launch."""
        with tempfile.TemporaryDirectory() as temp:
            checkout = Path(temp) / "project"
            bind_checkout(checkout)
            subprocess.run(["git", "add", ".agent-box.json"], cwd=checkout, check=True)
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@invalid",
                            "commit", "-qm", "Bind project"], cwd=checkout, check=True)
            state = checkout / "local" / "workflow"
            alias = Path(temp) / "alias"
            alias.symlink_to(checkout, target_is_directory=True)
            settings = Config()
            settings.workflow.enabled = True
            for source in (state, alias / "local" / "workflow", checkout):
                with self.subTest(source=source), patch.object(provider_runner, "prune_delegate_responses") as prune:
                    self.assertEqual(runtime.codex_workflow_storage(settings, [], checkout, source), [])
                    prune.assert_not_called()
            self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=checkout), b"")
            self.assertFalse(state.parent.exists())

    def test_host_launch_appends_roots_and_preserves_explicit_user_options(self):
        """The ordinary launcher must set both the storage mode and additive CLI directories."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "project"
            state = Path(temp) / "state"
            bind_checkout(root)
            settings = Config()
            settings.workflow.enabled = True
            state.mkdir(mode=0o700)
            alias = Path(temp) / "linked-state"
            alias.symlink_to(state, target_is_directory=True)
            settings.box.env.set["AGENT_BOX_WORKFLOW_STATE"] = str(alias)
            with patch.object(runtime, "WORKFLOW_STATE", root / "launcher-state"), \
                    patch.object(runtime, "resolved_workspace", return_value=Workspace(root, root)), \
                    patch.object(runtime, "launch_config", return_value=settings), \
                    patch.object(runtime, "session_runtime", return_value=root / "config.json"), \
                    patch.object(runtime, "tmux_enabled", return_value=False), \
                    patch.object(runtime, "prepare_repository_guidance"), \
                    patch.object(runtime.shutil, "which", return_value="/usr/bin/codex"), \
                    patch.object(runtime.subprocess, "call", return_value=0) as call:
                self.assertEqual(runtime.host_main("codex", ["--add-dir", str(root / "user")]), 0)
            argv = call.call_args.args[0]
            paths = {Path(argv[i + 1]) for i, arg in enumerate(argv) if arg == "--add-dir"}
            key = workflow_state.repository_key(root)
            self.assertEqual(paths, {state / "workspaces" / key, state / workflow_state.family_directory(root), root / "user"})
            self.assertEqual(call.call_args.kwargs["env"][workflow_state.HANDOFF_DIR_ENV], str(state / "workspaces" / key))
            self.assertEqual(call.call_args.kwargs["env"]["AGENT_BOX_WORKFLOW_STATE"], str(state))
            self.assertTrue(all(path.is_dir() for path in paths - {root / "user"}))
            self.assertFalse((root / "launcher-state").exists())

    def test_reused_box_tmux_applies_each_sessions_snapshot_and_storage_mode(self):
        """A new pane must receive the current mount paths even when the tmux server predates this session."""
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp) / "project"
            bind_checkout(root)
            config = Config()
            config.workflow.enabled = True
            for name, value in (("launch_config", config), ("resolved_workspace", Workspace(root, root)),
                                ("tracker_mounts", [(root, root, False)]),
                                ("ensure_workspace_image", "fixture"), ("tmux_enabled", True)):
                stack.enter_context(patch.object(runtime, name, return_value=value))
            from types import SimpleNamespace
            stack.enter_context(patch.object(runtime, "workspace_container_spec",
                                             return_value=SimpleNamespace(name="fixture", binds={
                                                 root: (root, False), Path("/mounted/workflow"): (Path(temp) / "workflow", False)})))
            stack.enter_context(patch.object(runtime, "replace", side_effect=lambda spec, **_: spec))
            for name in ("prepare_network", "prepare_k3s", "announce_existing_sessions"):
                stack.enter_context(patch.object(runtime, name))
            stack.enter_context(patch.object(runtime.host_podman, "require"))
            stack.enter_context(patch.object(runtime, "CONTAINER_WORKFLOW_STATE", Path("/mounted/workflow")))
            stack.enter_context(patch.object(runtime, "running_box_checkout", return_value=(root, root / ".git", root / ".git")))
            calls = []
            def launch(spec, workspace, command=None, invocation=None, process_env=None, *, pane_env=None, prepare_invocation=None, **_):
                if prepare_invocation:
                    command, invocation, _, pane_env = prepare_invocation()
                calls.append((command, invocation, pane_env))
                return 0
            stack.enter_context(patch.object(runtime, "launch_in_workspace_container", side_effect=launch))
            config.box.env.set.update(GIT_LITERAL_PATHSPECS="1", GIT_DIR=str(root / ".git"), GIT_WORK_TREE=str(root))
            for index, enabled in enumerate((False, True, False, True)):
                resume = index == 3
                config.workflow.enabled = enabled
                config.tracker.enabled = False
                snapshot = root / f"session-{index}.json"
                with patch.object(runtime, "session_runtime", return_value=snapshot), self.assertRaises(SystemExit) as exited:
                    runtime.runtime_main(["codex", "resume", "--last"] if resume else ["codex"], runtime.PACKAGE_ROOT)
                self.assertEqual(exited.exception.code, 0)
                command, invocation, pane_env = calls[-1]
                self.assertIn("new-session", command)
                if enabled:
                    self.assertIn("--overlay-git", command)
                    overlay = pane_env[2]
                    self.assertEqual(overlay["GIT_DIR"], str(root / ".git"))
                    self.assertEqual(overlay["GIT_WORK_TREE"], str(root))
                    self.assertEqual(overlay["GIT_LITERAL_PATHSPECS"], "1")
                    self.assertEqual(overlay["GIT_CONFIG_GLOBAL"], runtime.box_global_git_config())
                    self.assertNotIn("GIT_LITERAL_PATHSPECS", invocation)
                    self.assertNotIn("GIT_LITERAL_PATHSPECS=1", invocation)
                pane = {command[i + 1] for i, arg in enumerate(command) if arg == "-e"}
                key = workflow_state.repository_key(root)
                handoff = f"/mounted/workflow/workspaces/{key}" if enabled and not resume else ""
                expected = {f"AGENT_BOX_RUNTIME_CONFIG={snapshot}",
                            f"{workflow_state.HANDOFF_DIR_ENV}={handoff}"}
                if enabled:
                    expected.add("AGENT_BOX_WORKFLOW_STATE=/mounted/workflow")
                self.assertEqual(pane, expected)
                self.assertTrue(expected.isdisjoint(invocation))
                self.assertTrue(expected.issubset({f"{k}={v}" for k, v in pane_env[2].items()}))
                paths = {Path(command[i + 1]) for i, arg in enumerate(command) if arg == "--add-dir"}
                grants = {Path("/mounted/workflow") / path for path in workflow_state.checkout_directories(root)}
                self.assertEqual(paths, grants if enabled and not resume else set())

    def test_local_external_launch_and_option_values_are_not_session_selectors(self):
        """Only an actual remote connection, resume, or relocation must suppress handoffs."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "project"
            bind_checkout(root)
            settings = Config()
            settings.workflow.enabled = True
            settings.agents.codex.remote_control = True
            self.assertFalse(runtime.codex_workflow_storage(settings, ["--remote", "unix://peer"], root, Path(temp) / "state"))
            self.assertTrue(runtime.codex_workflow_storage(settings, [], root, Path(temp) / "state"))
            settings.agents.codex.remote_control = False
            for flags in (["-p", "resume"], ["--model", "fork"], ["--", "resume"], ["--profile=resume"]):
                with self.subTest(flags=flags):
                    self.assertTrue(runtime.codex_workflow_storage(settings, flags, root, Path(temp) / "state"))
            for flags in (["-p", "mine", "resume"], ["a prompt", "resume"], ["a prompt", "--cd=elsewhere"], ["migrate-nfs-db"]):
                with self.subTest(flags=flags):
                    self.assertFalse(runtime.codex_workflow_storage(settings, flags, root, Path(temp) / "state"))

    def test_ineligible_box_prunes_its_mounted_archive_after_the_host_default_changes(self):
        """A shadowed lock suppresses grants while expired replies still belong to the live box's store."""
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temp:
            area = Path(temp)
            root, mounted, other = (area / name for name in ("repo", "mounted", "other"))
            bind_checkout(root)
            config = Config()
            config.workflow.enabled = True
            destination = runtime.CONTAINER_WORKFLOW_STATE
            binds = {root: (root, False), destination: (mounted, False),
                     destination / "locks": (area / "shadow", True)}
            reports = []
            for store in (mounted, other):
                store.mkdir(mode=0o700)
                with patch.object(provider_runner, "WORKFLOW_STATE", store):
                    for key in ("", "a" * 24):
                        name = provider_runner.save_private("delegate-responses", ".md",
                                                            lambda path, _: path.write_text("expired"), checkout_key=key)
                        path = store / name
                        os.utime(path, (0, 0))
                        reports.append(path)
            with patch.object(runtime, "WORKFLOW_STATE", other), \
                    patch.object(runtime, "running_box_checkout", return_value=box_checkout(root)):
                self.assertEqual(runtime.box_workflow_storage(config, [], SimpleNamespace(name="box", binds=binds), root, {}), [])
            self.assertEqual([path.exists() for path in reports], [False, False, True, True])

    def test_launcher_prunes_expired_text_from_retired_checkouts(self):
        """An active checkout cannot maintain its neighbor's store; the launcher retires expired records."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = root / "workflow"
            settings = Config()
            settings.workflow.enabled = True
            settings._session_container = False
            for name in ("retired", "active"):
                bind_checkout(root / name)
                runtime.codex_workflow_storage(settings, [], root / name, state)
            with patch.object(text_delivery, "WORKFLOW_TEXTS", state / "texts"), \
                    patch.object(workflow_state, "WORKFLOW_STATE", state), \
                    patch.dict(os.environ, {workflow_state.HANDOFF_DIR_ENV: str(state / "workspaces" / workflow_state.repository_key(root / "retired"))}), chdir(root / "retired"):
                expired = text_delivery.publish("expired fixture", settings)
                page = Path(expired["path"])
                sentinel = page.parent.parent / "user-file"
                sentinel.touch()
                with chdir(root / "active"), patch.object(text_delivery.time, "time", return_value=expired["expires_at"] + 1):
                    text_delivery.prepare(settings)
                    self.assertTrue(page.exists())
                    runtime.codex_workflow_storage(settings, [], root / "active", state)
                self.assertFalse(page.exists())
                self.assertTrue(sentinel.exists())

    def test_unbound_launch_retires_expired_answers_without_evicting_another_checkouts_history(self):
        """Expired originals disappear even from retired checkouts; a live answer belongs to its own archive."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = root / "workflow"
            settings = Config()
            settings.workflow.enabled = True
            state.mkdir(mode=0o700)
            keys = ("", "1" * 24, "2" * 24)
            with patch.object(provider_runner, "WORKFLOW_STATE", state), \
                    patch.object(provider_runner, "DIAGNOSTIC_MAX_FILES", 2):
                def save(key, text):
                    result = provider_runner.save_private("delegate-responses", ".md",
                                                          lambda path, _: path.write_text(text), checkout_key=key)
                    return state / result
                expired_global = save(keys[0], "expired global")
                global_answer = save(keys[0], "global")
                os.utime(expired_global, (0, 0))
                retired = save(keys[1], "old")
                os.utime(retired, (0, 0))
                first, second, third = (save(keys[2], text) for text in ("one", "two", "three"))
                self.assertFalse(first.exists())
                self.assertTrue(global_answer.exists())
                self.assertTrue(retired.exists())
                sentinel = retired.parent / "notes.md"
                sentinel.write_text("unrelated")
                link = third.parent / ("f" * 32 + ".md")
                link.symlink_to(sentinel)
                state.chmod(0o775)
                alias = root / "storage-volume"
                alias.symlink_to(root, target_is_directory=True)
                with patch.object(runtime, "WORKFLOW_STATE", alias / "workflow"):
                    self.assertEqual(runtime.codex_workflow_storage(settings, [], root, None), [])
                    self.assertEqual(state.stat().st_mode & 0o777, 0o775)
                    self.assertTrue(expired_global.exists())
                    self.assertEqual(runtime.codex_workflow_storage(settings, [], root, None, default_state=state), [])
                self.assertEqual(state.stat().st_mode & 0o777, 0o755)
                self.assertFalse((state / "plan-sync").exists())
                self.assertFalse(expired_global.exists())
                self.assertEqual(global_answer.read_text(), "global")
                self.assertFalse(retired.exists())
                self.assertEqual([second.read_text(), third.read_text()], ["two", "three"])
                self.assertTrue(link.is_symlink())
                self.assertEqual(sentinel.read_text(), "unrelated")

    def test_raising_the_scout_limit_can_use_existing_readonly_locks(self):
        """Changing the project limit takes effect without a new launch or write grant."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = root / "workflow"
            bind_checkout(root)
            workflow_state.prepare_checkout(state, root)
            mkdir = Path.mkdir
            def scoped_mkdir(path, *args, **kwargs):
                if path == state / "locks":
                    raise PermissionError("protected locks")
                return mkdir(path, *args, **kwargs)
            with patch.object(workflow_state, "WORKFLOW_STATE", state), \
                    patch.object(workflow_state, "checkout_key", return_value=workflow_state.repository_key(root)), \
                    patch.object(Path, "mkdir", scoped_mkdir), \
                    workflow_state.scout_slot(root, 1):
                with self.assertRaisesRegex(AgentBoxError, "busy"):
                    with workflow_state.scout_slot(root, 1):
                        self.fail("concurrent scout exceeded the limit")
                with workflow_state.scout_slot(root, 2):
                    pass

    def test_readonly_checkout_handoff_locks_cannot_open_a_publication(self):
        """A transfer can coordinate through the existing work inode while landing still needs write access."""
        from types import SimpleNamespace
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            state = root / "state"
            bind_checkout(root)
            workflow_state.prepare_checkout(state, root)
            original_open = os.open
            def readonly_locks(path, flags, *args, **kwargs):
                if Path(path).parent == state / "locks" and flags & os.O_ACCMODE != os.O_RDONLY:
                    raise PermissionError("protected locks are read-only")
                return original_open(path, flags, *args, **kwargs)
            adapter = Mock()
            with patch.object(workflow_state, "WORKFLOW_STATE", state), \
                    patch.object(workflow_state, "checkout_key", return_value=workflow_state.repository_key(root)), \
                    patch.object(os, "open", side_effect=readonly_locks):
                with workflow_state.lock(root, "work", handoff=True):
                    pass
                with self.assertRaisesRegex(PermissionError, "protected locks"):
                    workflow.landing(SimpleNamespace(command="land", task="1", action="cleanup"), root, Config(), adapter)
                adapter.get.assert_not_called()

    def test_scoped_nfs_handoffs_share_checkout_and_family_reservations(self):
        """An NFS-style read-only checkout inode and a writable family grant both exclude peers."""
        import fcntl

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "checkout"
            state = Path(temp) / "workflow"
            bind_checkout(root)
            workspace, family = workflow_state.prepare_checkout(state, root)
            mounted = Path(temp) / "box-workflow"
            mounted.symlink_to(state, target_is_directory=True)
            flock, open_file = fcntl.flock, os.open

            def nfs_lock(fd, operation):
                if operation & fcntl.LOCK_EX and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
                    raise OSError("exclusive NFS lock on read-only descriptor")
                return flock(fd, operation)

            def restricted_open(path, flags, *args, **kwargs):
                if flags & os.O_ACCMODE != os.O_RDONLY:
                    path = Path(path).resolve()
                    if not (path.is_relative_to(state / workspace) or path.is_relative_to(state / family)):
                        raise PermissionError("outside the checkout and family grants")
                return open_file(path, flags, *args, **kwargs)

            with patch.object(fcntl, "flock", side_effect=nfs_lock), \
                    patch.object(workflow_state, "checkout_key", return_value=workflow_state.repository_key(root)):
                with workflow_state.lock(root, "work", state=state):
                    with patch.object(os, "open", side_effect=restricted_open):
                        with self.assertRaisesRegex(AgentBoxError, "Another local work operation"):
                            with workflow_state.lock(root, "work", state=mounted, handoff=True):
                                self.fail("scoped handoff bypassed the host work lock")
                with patch.object(os, "open", side_effect=restricted_open):
                    with workflow_state.lock(root, "work", state=mounted, handoff=True):
                        with patch.object(os, "open", open_file):
                            with self.assertRaisesRegex(AgentBoxError, "Another local work operation"):
                                with workflow_state.lock(root, "work", state=state):
                                    self.fail("host work bypassed the scoped handoff")
                with workflow_state.task_lock(root, "1", "plan sync", state=state):
                    with patch.object(os, "open", side_effect=restricted_open):
                        with self.assertRaisesRegex(AgentBoxError, r"task 1 \(plan sync\)"):
                            with workflow_state.task_lock(root, "1", "begin", state=mounted):
                                self.fail("scoped task lock bypassed the host")
                        with (workflow_state.task_lock(root, "2", "finish", state=mounted),
                              workflow_state.target_lock(root, "main", "2", "finish", state=mounted),
                              workflow_state.sync_record_lock(root, "2", state=mounted)):
                            pass

                # Inspection of a managed checkout must probe the same NFS inode as its writer.
                task = add_task_worktree(root, root / MANAGED_WORKTREES / "164-task")
                _, _, common = box_checkout(task)
                with workflow_state.lock(task, "work", state=state, operation="validate"):
                    # The simulated NFS rejects the note's directory lock; the live probe still reports a holder.
                    self.assertIsNotNone(workflow_state.work_lock_holder(task, common, state=mounted))
                self.assertIsNone(workflow_state.work_lock_holder(task, common, state=mounted))

    def test_only_a_bound_git_worktree_can_reuse_handoffs_at_the_same_path(self):
        """A copied binding alone must never reopen the checkout's handoffs or plan sync records."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            checkout = root / "project"
            state = root / "state"
            settings = Config()
            settings.workflow.enabled = True
            bind_checkout(checkout)
            directories = runtime.codex_workflow_storage(settings, [], checkout, state)
            self.assertEqual(len(directories), 2)
            for directory in directories:
                (directory / "existing").write_text("retained")
            checkout.rename(root / "retired")
            checkout.mkdir()
            (checkout / ".agent-box.json").write_text(BINDING)
            with patch.object(runtime, "warn") as warn:
                self.assertEqual(runtime.codex_workflow_storage(settings, [], checkout, state), [])
                warn.assert_not_called()
            bind_checkout(checkout)
            self.assertEqual(runtime.codex_workflow_storage(settings, [], checkout, state), directories)
            self.assertTrue(all((path / "existing").read_text() == "retained" for path in directories))

    def test_unbound_sessions_and_linked_storage_cannot_expand_access(self):
        """An unbound session gets ordinary rights and an existing symlink cannot become a grant."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "project"
            root.mkdir()
            state = Path(temp) / "state"
            settings = Config()
            settings.workflow.enabled = True
            with patch.object(runtime, "WORKFLOW_STATE", state):
                self.assertEqual(runtime.codex_workflow_storage(settings, [], root, state), [])
                bind_checkout(root)
                for flags in (["exec", "hello"], ["resume"], ["fork"], ["--cd", str(root)],
                              ["--remote=ws://peer"], ["--worktree"]):
                    with self.subTest(flags=flags):
                        self.assertEqual(runtime.codex_workflow_storage(settings, flags, root, state), [])
                self.assertFalse(state.exists())
                state.mkdir()
                (state / "workspaces").symlink_to(root)
                with patch.object(runtime, "warn") as warn:
                    self.assertEqual(runtime.codex_workflow_storage(settings, [], root, state), [])
                    warn.assert_called_once()
                self.assertFalse((state / "plan-sync").exists())
