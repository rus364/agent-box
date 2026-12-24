"""The repository a box needs when it opens from a linked worktree."""
import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_box import cli, paths, project_config, runtime
from agent_box.config import Config, effective_config
from agent_box.errors import AgentBoxError
from agent_box.mounts import MountSpec, podman_bind_mounts
from agent_box.repo_binding import BINDING_FILE, Binding, binding_document
from agent_box.workspace import resolve_workspace
from test_runtime import IsolatedRuntimeTest


class LinkedWorktreeMountTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        for name in ("agent_tree_mounts", "tracker_mounts"):
            self.enterContext(mock.patch.object(runtime, name, return_value=[]))

    def git(self, *args, cwd, **variables):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", **variables}
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       cwd=cwd, env=env, check=True, capture_output=True)

    def repository(self, name="main", *, bare=False):
        main = self.root / name
        main.mkdir()
        self.git("init", "-q", cwd=main)
        self.git("commit", "-q", "--allow-empty", "-m", "base", cwd=main)
        if not bare:
            return main, main / ".git"
        shared = self.root / f"{name}.git"
        self.git("clone", "-q", "--bare", str(main), str(shared), cwd=self.root)
        return shared, shared

    def worktree(self, main, path, branch="task"):
        self.git("worktree", "add", "-q", "-b", branch, str(path), cwd=main)
        return path

    def managed_worktree(self, main):
        return self.worktree(main, main / ".agent-box/worktrees/1-task", "ab/1-task")

    def binds(self, cwd, *extra, override=""):
        """The box's mounts inside this test's directory, as ``{destination: read_only}``."""
        binds = runtime.workspace_binds(resolve_workspace(cwd, override), list(extra), runtime.PACKAGE_ROOT, Config())
        self.assertTrue(all(src == dst for dst, (src, _) in binds.items() if dst.is_relative_to(self.root)), binds)
        return {dst: read_only for dst, (_, read_only) in binds.items() if dst.is_relative_to(self.root)}

    def test_linked_worktree_gets_only_the_common_git_directory(self):
        """Without it Git and settings discovery fail; the other checkout's files must stay outside the box."""
        for name, bare, location in (("managed", False, "managed/.agent-box/worktrees/1-task"),
                                     ("sibling", False, "sibling-task"), ("bare", True, "bare-task")):
            with self.subTest(name=name):
                main, common = self.repository(name, bare=bare)
                worktree = self.worktree(main, self.root / location, "ab/1-task")
                for part in ("objects", "refs"):  # An interrupted init, which Git passes over.
                    (worktree / "sub/.git" / part).mkdir(parents=True)
                (worktree / "sub/.git/HEAD").touch()
                for cwd in (worktree, worktree / "sub"):
                    self.assertEqual(self.binds(cwd), {worktree: False, common: False})

    def test_mounted_file_supplies_settings_and_binding_until_a_local_edit(self):
        """Readers need the inherited document, and a session edit must preserve its other settings."""
        main, common = self.repository()
        worktree = self.managed_worktree(main)
        directory = worktree / "sub"
        directory.mkdir()
        main_file = main / BINDING_FILE
        binding = Binding("vikunja", "https://tracker.example", "12")
        document = binding_document(main, binding)
        document["workflow"] = {"merge_mode": "local", "worktrees": True}
        project_config.save(main_file, document, baseline=Config())
        original = main_file.read_bytes()
        (main / "host-only.txt").touch()
        self.enterContext(mock.patch("agent_box.config.CONFIG_FILE", self.root / "global.json"))
        host = effective_config(Config(), project_root=worktree)
        snapshot = self.root / "session"
        runtime.sync_tracker_runtime(host, snapshot, policy=True)

        mounts = self.binds(directory)
        self.assertEqual(mounts, {worktree: False, common: False, main_file: True})
        hidden = main.rename(self.root / "unmounted")
        for destination in mounts:
            destination.parent.mkdir(parents=True, exist_ok=True)
            (hidden / destination.relative_to(main)).rename(destination)
        self.assertFalse((main / "host-only.txt").exists())

        with (contextlib.chdir(directory), mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot / "config.json")})):
            description = cli.config_description("workflow.merge_mode")
            self.assertEqual(description["project_file"], str(main_file))
            self.assertEqual(description["fields"][0]["effective"], host.workflow.merge_mode)
            self.assertEqual(Binding.session(worktree), binding)

            with contextlib.redirect_stdout(io.StringIO()):
                cli.config_set(["--project", 'workflow.merge_mode="github"'])
            local_file = worktree / BINDING_FILE
            self.assertEqual(cli.config_description("workflow.merge_mode")["project_file"], str(local_file))
            edited = effective_config().workflow
            self.assertEqual(edited.merge_mode, "github")
            self.assertTrue(edited.worktrees)
            self.assertEqual(Binding.session(worktree), binding)
            self.assertEqual(main_file.read_bytes(), original)

    def test_only_an_uncovered_inherited_regular_file_adds_a_mount(self):
        """Local settings win, and existing mount choices and symlink refusals still apply."""
        main, common = self.repository()
        worktree = self.managed_worktree(main)
        ordinary = self.worktree(main, self.root / "ordinary", "ab/2-ordinary")
        main_file = main / BINDING_FILE
        local_file = worktree / BINDING_FILE
        project_config.save(main_file, {"workflow": {"merge_mode": "local"}}, baseline=Config())
        self.assertEqual(self.binds(worktree, MountSpec(main, False)), {main: False})
        self.assertEqual(self.binds(ordinary), {ordinary: False, common: False})

        project_config.save(local_file, {"workflow": {"merge_mode": "github"}}, baseline=Config())
        self.assertEqual(self.binds(worktree), {worktree: False, common: False})
        self.assertEqual(effective_config(Config(), project_root=worktree).workflow.merge_mode, "github")
        local_file.unlink()
        local_file.symlink_to("missing.json")
        self.assertEqual(self.binds(worktree), {worktree: False, common: False})
        local_file.unlink()

        target = main_file.rename(main / "settings.json")
        main_file.symlink_to(target)
        self.assertEqual(self.binds(worktree), {worktree: False, common: False})

    def test_a_repository_path_with_a_comma_still_opens(self):
        """Podman splits an unquoted --mount at commas, so the added mount would stop the launch."""
        main, common = self.repository('Projects, "shared"')
        binds = runtime.workspace_binds(resolve_workspace(self.worktree(main, self.root / "linked"), ""), [],
                                        runtime.PACKAGE_ROOT, Config())
        argv = runtime.mount_flags({common: binds[common]})
        self.assertEqual(argv, ["--mount", 'type=bind,"src={0}","dst={0}"'.format(str(common).replace('"', '""'))])
        self.assertEqual(podman_bind_mounts(argv), {str(common): (str(common), False)})

    def test_a_wider_workspace_still_gets_the_checkouts_repository(self):
        """--workspace can cover the checkout but not its repository, and Git would fail there."""
        main, common = self.repository()
        area = self.root / "area"
        area.mkdir()
        worktree = self.worktree(main, area / "linked")
        self.assertEqual(self.binds(worktree, override=str(area)), {area: False, common: False})
        (worktree / "sub").mkdir()  # Without the checkout's .git file the metadata is of no use.
        self.assertEqual(self.binds(worktree / "sub", override=str(worktree / "sub")), {worktree / "sub": False})

    def join_warnings(self, workspace, binds):
        box = mock.Mock(binds=binds, image="sha256:test")
        with (mock.patch.object(runtime.host_podman, "require"),
              mock.patch.object(runtime, "resolved_workspace", return_value=workspace),
              mock.patch.object(runtime, "launch_config", return_value=Config()),
              mock.patch.object(runtime, "existing_workspace_spec", return_value=box),
              mock.patch.object(runtime, "inspect_workspace_container", return_value={"State": {"Pid": os.getpid()}}),
              mock.patch.object(runtime.host_k3s, "inherit"),
              mock.patch.object(runtime, "protect_mounts"),
              mock.patch.object(runtime, "session_runtime", side_effect=SystemExit),
              mock.patch.object(runtime, "warn") as warn, self.assertRaises(SystemExit)):
            runtime.runtime_main(["shell"], runtime.PACKAGE_ROOT, apply_integrations=False)
        return [call.args[0] for call in warn.call_args_list]

    def test_joining_a_box_without_the_repository_says_why_git_fails(self):
        """A running box keeps its mounts, and Git's own error would not name the remedy."""
        main, common = self.repository()
        worktree = self.worktree(main, self.root / "linked")
        for present, source, warned in ((worktree, worktree, True), (common, common, False), (main, main, False),
                                        (main, self.root / "state", True)):
            with self.subTest(present=present.name, source=source.name):
                binds = {worktree: (worktree, False), present: (source, False)}
                messages = self.join_warnings(resolve_workspace(worktree, str(self.root)), binds)
                messages = [message for message in messages if str(common) in message]
                self.assertEqual(len(messages), warned)
                if warned:  # A plain stop would look for a box of this worktree alone.
                    self.assertIn(f"agent-box --workspace {self.root} stop", messages[0])

    def test_joining_after_project_settings_appear_recommends_a_restart(self):
        """A live box can still be joined after setup, but its inherited settings require a new mount."""
        main, common = self.repository()
        worktree = self.managed_worktree(main)
        workspace = resolve_workspace(worktree)
        binds = {path: (path, read_only) for path, read_only in self.binds(worktree).items()}
        main_file = main / BINDING_FILE
        document = binding_document(main, Binding("vikunja", "https://tracker.example", "12"))
        project_config.save(main_file, document, baseline=Config())

        self.assertIn(common, binds)
        messages = [message for message in self.join_warnings(workspace, binds) if str(main_file) in message]
        message, = messages
        self.assertIn("project settings and tracker binding", message)
        self.assertIn(f"agent-box --workspace {worktree} stop", message)
        for path, read_only in ((main_file, True), (main, False)):
            with self.subTest(covering=path):
                self.assertFalse(any(str(main_file) in message for message in
                                     self.join_warnings(workspace, {**binds, path: (path, read_only)})))
        with mock.patch("agent_box.mounts.os.path.samefile", return_value=False):  # The file was saved again since.
            message, = [message for message in self.join_warnings(workspace, {**binds, main_file: (main_file, True)})
                        if str(main_file) in message]
        self.assertIn(f"agent-box --workspace {worktree} stop", message)
        project_config.save(worktree / BINDING_FILE, document, baseline=Config())
        self.assertFalse(any(str(main_file) in message for message in self.join_warnings(workspace, binds)))

    def test_maintenance_in_a_box_keeps_the_worktrees_it_cannot_see(self):
        """Git would drop an old sibling's registration and with it the changes staged there."""
        main, common = self.repository()
        self.worktree(main, self.root / "sibling")
        os.rename(self.root / "sibling", self.root / "elsewhere")  # As if it were not mounted.
        for path in (common / "worktrees/sibling").iterdir():
            os.utime(path, (10**9, 10**9))
        # The owner's own rule and one from an included file must not outlive the copy.
        (self.root / "included").write_text("[gc]\n\tworktreePruneExpire = now\n")
        (self.root / ".gitconfig").write_text(
            f"[gc]\n\tworktreePruneExpire = now\n[include]\n\tpath = {self.root / 'included'}\n")
        config = Config()
        config.credentials.git.full_config = True
        with mock.patch.object(runtime, "HOST_HOME", self.root):
            runtime.seed_git_config(self.root / "git", config)
        env = {"GIT_CONFIG_GLOBAL": str(self.root / "git/config")}
        self.git("gc", "-q", cwd=main, **env)
        self.assertTrue((common / "worktrees/sibling/index").exists())
        self.git("gc", "-q", cwd=main)
        self.assertFalse((common / "worktrees/sibling").exists())

    def test_relative_worktree_links_are_followed(self):
        """Git can record both directions as relative paths, which still name the same repository."""
        main, common = self.repository()
        worktree = self.worktree(main, self.root / "linked")
        (worktree / ".git").write_text("gitdir: ../main/.git/worktrees/linked\n")
        (common / "worktrees/linked/gitdir").write_text("../../../../linked/.git\n")
        self.assertEqual(self.binds(worktree), {worktree: False, common: False})

    def test_inherited_git_variables_do_not_choose_the_mount(self):
        """A launching shell's GIT_DIR must not put another repository into the box."""
        main, common = self.repository()
        other, other_common = self.repository("other")
        worktree = self.worktree(main, self.root / "linked")
        workspace = resolve_workspace(worktree)
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other_common), "GIT_COMMON_DIR": str(other_common)}):
            binds = runtime.workspace_binds(workspace, [], runtime.PACKAGE_ROOT, Config())
        self.assertIn(common, binds)
        self.assertNotIn(other_common, binds)

    def test_present_mounts_stay_when_the_metadata_is_already_reachable(self):
        """A second or wider mount would change the box, or override the access the user chose."""
        main, common = self.repository()
        self.assertEqual(self.binds(main), {main: False})

        inside = self.worktree(main, main / "nested", "nested")
        self.assertEqual(self.binds(inside, MountSpec(main, False)), {main: False})

        linked = self.worktree(main, self.root / "linked")
        for target in (common, main):
            for read_only in (False, True):
                with self.subTest(target=target.name, read_only=read_only):
                    self.assertEqual(self.binds(linked, MountSpec(target, read_only)),
                                     {linked: False, target: read_only})

    def test_a_repository_in_an_agents_directory_stays_writable(self):
        """An agent home already carries it writable; the shared tree is read-only and would block commits."""
        for name in ("CODEX_HOME", "AGENTS_DIR"):
            with self.subTest(name), mock.patch.object(runtime, name, self.root / name):
                (self.root / name).mkdir()
                main, common = self.repository(f"{name}/repository")
                linked = self.worktree(main, self.root / f"linked-{name}")
                binds = runtime.workspace_binds(resolve_workspace(linked), [], runtime.PACKAGE_ROOT, Config())
                self.assertEqual(common in binds, name == "AGENTS_DIR")

    def test_unverified_git_file_adds_no_mount_and_does_not_stop_the_launch(self):
        """A .git file is project content: without the back-pointer it could mount any directory."""
        main, common = self.repository()
        worktree = self.worktree(main, self.root / "linked")
        admin = common / "worktrees/linked"
        foreign = self.root / "foreign"
        (foreign / "worktrees/entry").mkdir(parents=True)
        (foreign / "worktrees/entry/commondir").write_text("../..\n")
        copied = self.root / "copied"
        copied.mkdir()

        cases = {
            "a copy of another checkout's file": (copied, (worktree / ".git").read_text()),
            "a directory without a back-pointer": (copied, f"gitdir: {foreign / 'worktrees/entry'}\n"),
            "a directory that is not an entry": (copied, f"gitdir: {foreign}\n"),
            "a missing target": (copied, f"gitdir: {self.root / 'gone/worktrees/entry'}\n"),
            "no pointer": (copied, "not a Git file\n"),
            "binary content": (copied, b"gitdir: \0\xff\n"),
        }
        for name, (checkout, content) in cases.items():
            with self.subTest(name):
                (checkout / ".git").write_bytes(content.encode() if isinstance(content, str) else content)
                self.assertEqual(self.binds(checkout), {checkout: False})

        for name, commondir in (("no commondir", None), ("commondir elsewhere", f"{foreign}\n")):
            with self.subTest(name):
                (admin / "commondir").unlink()
                if commondir is not None:
                    (admin / "commondir").write_text(commondir)
                self.assertEqual(self.binds(worktree), {worktree: False})
                (admin / "commondir").write_text("../..\n")
        self.assertEqual(self.binds(worktree), {worktree: False, common: False})

    def test_private_host_state_still_refuses_the_added_mount(self):
        """An automatic mount must not be a way around the checks on explicit ones."""
        main, common = self.repository()
        worktree = self.worktree(main, self.root / "linked")
        with mock.patch.object(paths, "HOST_PRIVATE_STATE_ROOT", common / "private"):
            binds = runtime.workspace_binds(resolve_workspace(worktree), [], runtime.PACKAGE_ROOT, Config())
            with self.assertRaisesRegex(AgentBoxError, "overlaps private host state"):
                runtime.protect_mounts(binds)


if __name__ == "__main__":
    unittest.main()
