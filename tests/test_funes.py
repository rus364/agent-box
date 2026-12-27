"""Synthetic CLI homes only. The fixture binaries record the exact local Funes boundary."""
import contextlib
import fcntl
import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest import mock

from agent_box import agy_settings, atomicio, cli, config, funes, mounts, paths, personal_config, project_config, runtime
from agent_box.funes import _install
from agent_box.errors import AgentBoxError, FunesRefreshError
from agent_box.workspace import Workspace
from test_runtime import IsolatedRuntimeTest


class MemoryTests(IsolatedRuntimeTest):
    def setUp(self):
        super().setUp()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = self.root / "local"
        self.enterContext(mock.patch.multiple(paths, HOST_PRIVATE_STATE_ROOT=self.root / "private", DEFAULT_FUNES_HOME=self.home,
                                              STATE_ROOT=runtime.STATE_ROOT, FUNES_HOME=self.home,
                                              CLAUDE_HOME=runtime.CLAUDE_HOME, CODEX_HOME=runtime.CODEX_HOME))
        self.settings = config.Config()
        self.settings.agents.funes = True
        self.enterContext(mock.patch.object(config, "load_config", return_value=self.settings))
        self.enterContext(mock.patch.object(funes.platform, "machine", return_value="x86_64"))
        self.enterContext(mock.patch.object(funes, "_install", side_effect=self.fake_asset))
        self.private = paths.funes_root()
        self.reader = self.private / "read"
        self.log = self.root / "calls"

    def fake_asset(self, path, url, digest):
        """Each fake accepts only the interface of the corresponding official program."""
        path.write_text(f"""#!/usr/bin/python3
import json, os, sys
from pathlib import Path
env = dict(os.environ)
args = sys.argv[1:]
home = Path(env["FUNES_HOME"])
name = Path(sys.argv[0]).name
with open({str(self.log)!r}, 'a') as f:
    f.write(json.dumps([name, args, env]) + '\\n')
if name != "funes":
    Path(args[-1]).write_text(Path(args[-2]).read_text())
elif args[0] == "index":
    assert any(Path(args[-1]).glob('*.funes.jsonl'))
    (home / 'memory/chunks.lance').mkdir(exist_ok=True)
    (Path(env["HF_HOME"]) / 'hub').mkdir(parents=True, exist_ok=True)
elif args[0] in ("recall", "get", "sessions"):
    assert args[1:3] == ["--memory", "local"]
    if args[0] == "recall" and args[3:5] == ["--candidates", "1"]:
        (Path(env["HF_HOME"]) / 'hub').mkdir(parents=True, exist_ok=True)
else:
    raise AssertionError()
""")
        path.chmod(0o700)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def prepare(self):
        with mock.patch.object(shutil, "which", return_value="/usr/bin/jq"):
            return funes.reconcile(True)

    def add(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("тест")
        return path

    def box_scope(self, project, snapshot):
        from agent_box import role_tools

        with (contextlib.chdir(project), mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}, clear=True)):
            session = config.effective_config(include_project=False)
            protected, _, git, _ = role_tools.project_scope(project, {}, session, os.defpath,
                                                             roots=(project,), history=True)
        return protected, git

    def check_box_exclusions(self, project, snapshot, head, entries, neighbors=("work.md",)):
        from agent_box import role_tools

        protected, git = self.box_scope(project, snapshot)
        for name in entries:
            for tool in ("inspect_path", "save_file"):
                with self.subTest(name=name, source=tool), self.assertRaises(role_tools.ScopeRejection):
                    role_tools.file_tool(project, [], tool, dict(path=name, text="changed"), ["."], protected)
            with self.subTest(name=name, source="Git"), self.assertRaises(role_tools.ScopeRejection):
                role_tools.history(project, {"entry": name}, git, review_head=head, protected=protected)
        for name in neighbors:
            role_tools.file_tool(project, [], "save_file", dict(path=name, text="updated"), ["."], protected)
            self.assertIn("updated", role_tools.file_tool(project, [], "inspect_path", dict(path=name), protected=protected))
            self.assertIn("public work", role_tools.history(project, {"entry": name}, git,
                                                           review_head=head, protected=protected))

    def box_sessions(self, *, mounts=(), overlays=None):
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=self.settings))
        self.enterContext(mock.patch.object(project_config, "load", return_value={}))
        self.enterContext(mock.patch.object(personal_config, "current", return_value=({}, [])))
        self.enterContext(mock.patch.object(runtime, "ensure_workspace_image", return_value="fixture"))

        def launch(existing=None):
            with (mock.patch.object(runtime, "existing_workspace_spec", return_value=existing),
                  mock.patch.object(runtime, "launch_in_workspace_container", return_value=0) as start,
                  self.assertRaises(SystemExit) as result):
                options = runtime.LaunchOptions(tmux=False, mounts=[] if existing else list(mounts))
                runtime.runtime_main(["claude"], runtime.PACKAGE_ROOT, options)
            self.assertEqual(result.exception.code, 0)
            spec, _, _, flags, _ = start.call_args.args
            target = Path(next(s.split("=", 1)[1] for s in flags if s.startswith("AGENT_BOX_RUNTIME_CONFIG=")))
            mount = runtime.CONTAINER_POLICY_RUNTIME_DIR
            return spec, spec.binds[mount][0] / target.relative_to(mount)

        spec, fresh = launch()
        with mock.patch.object(runtime, "image_tool_groups", return_value=None):
            creation = config.apply_box_policy(config.Config(), runtime.workspace_box_policy(spec))
        binds = spec.binds | (overlays or {})
        _, joined = launch(replace(spec, creation_config=creation, admitted_id="running", binds=binds))
        return spec, fresh, joined

    def test_disabled_default_and_project_settings_cannot_expose_transcripts(self):
        self.assertFalse(config.Config().agents.funes)
        self.assertFalse(config.Config.from_dict({"agents": {"funes": "true"}}).agents.funes)
        self.assertTrue(config.Config.from_dict(self.settings.to_dict()).agents.funes)
        for validate in (personal_config.validate, project_config.validate):
            with self.assertRaises(AgentBoxError):
                validate({"agents": {"funes": True}}, "test")
        self.settings.agents.funes = False
        self.assertEqual(funes.reconcile(False), [])
        funes.refresh()
        with self.assertRaisesRegex(AgentBoxError, "off"):
            funes.main(["recall", "topic"])
        self.assertFalse(self.private.exists())
        self.assertFalse(self.home.exists())
        funes._install.assert_not_called()

    def test_scoped_tools_protect_the_selected_home_after_the_shell_changes(self):
        from agent_box import role_tools
        project = self.root / "project"
        selected, current, default, rendered = (project / name for name in ("selected", "current", "default", "rendered"))
        with mock.patch.object(paths, "FUNES_HOME", selected):
            self.prepare()
        saved = self.add(selected / "memory/chunks.lance/saved")
        self.settings._private_paths = (str(rendered),)
        with mock.patch.multiple(paths, DEFAULT_FUNES_HOME=default, FUNES_HOME=current):
            for env in ({}, {"FUNES_HOME": str(project / "override")}):
                protected, *_ = role_tools.project_scope(project, env, self.settings, os.defpath, roots=(project,))
                self.assertTrue({str(selected), str(current), str(default), str(rendered), *env.values()} <= set(protected))
                with self.assertRaises(role_tools.ScopeRejection):
                    role_tools.file_tool(project, [], "inspect_path", {"path": str(saved)}, protected=protected)
            # A scope rooted at the home itself must still exclude the index.
            protected, *_ = role_tools.project_scope(selected, {}, self.settings, os.defpath, roots=(selected,))
            with self.assertRaises(role_tools.ScopeRejection):
                role_tools.file_tool(selected, [], "inspect_path", {"path": str(saved)}, protected=protected)
            with (mock.patch.object(runtime, "inside_box", return_value=True),
                  mock.patch.object(paths, "funes_root", side_effect=AssertionError("host selection in box"))):
                self.assertIn(rendered, role_tools.private_locations({}, self.settings, project))
        self.assertEqual(saved.read_text(), "тест")
        self.assertFalse(current.exists())
        self.assertNotIn(str(selected), (self.reader / "active").read_text())

    def test_scoped_tools_keep_prior_stores_private_after_switch_and_opt_out(self):
        from agent_box import role_tools
        project = self.root / "checkout"
        first, second = project / "first", project / "second"
        public = self.add(project / "public.txt")
        for home in (first, second):
            with mock.patch.object(paths, "FUNES_HOME", home):
                self.prepare()
            self.add(home / "memory/chunks.lance/turns")
        for enabled in (True, False):
            self.settings.agents.funes = enabled
            if not enabled:
                funes.reconcile(False)
                self.assertFalse(funes.mounts())
            protected, *_ = role_tools.project_scope(project, {}, self.settings, os.defpath, roots=(project,))
            for home in (first, second):
                turns = home / "memory/chunks.lance/turns"
                with self.assertRaises(role_tools.ScopeRejection):
                    role_tools.file_tool(project, [], "inspect_path", {"path": str(turns)}, protected=protected)
                self.assertEqual(turns.read_text(), "тест")
            role_tools.file_tool(project, [], "inspect_path", {"path": str(public)}, protected=protected)
            runtime.sync_tracker_runtime(self.settings, self.root / "box", policy=True, container=True)
            snapshot = (self.root / "box/config.json").read_text()
            for path in (first, second, self.private):
                self.assertNotIn(str(path), snapshot)
            self.assertNotIn("standalone.json", [item.name for item in self.reader.iterdir()])

    def test_box_scopes_follow_visible_retained_homes_after_opt_out_on_creation_and_join(self):
        """A joined box can expose a different subset of the retained homes at different paths."""
        from agent_box import role_tools
        project = self.launch_workspace()
        local = project / "history"
        external = self.root / "external"
        hidden = project / "overlaid"
        unrelated = self.root / "elsewhere"
        turns = "memory/chunks.lance/turns"
        self.add(self.home / turns)
        for home in (local, external, hidden, unrelated):
            with mock.patch.object(paths, "FUNES_HOME", home):
                self.prepare()
            self.add(home / turns)
        self.settings.agents.funes = False
        funes.reconcile(False)
        public = self.add(project / "history-notes")
        alias = project / "mounted"
        default = project / "other-index"
        self.add(alias / turns)
        self.add(default / turns)
        spec, fresh, joined = self.box_sessions(overlays={
            alias: (external, True), hidden: (None, False), default / "memory": (self.home / "memory", True)})

        def check(snapshot, homes, neighbors):
            text = snapshot.read_text()
            for path in (external, unrelated, self.home, self.private):
                self.assertNotIn(str(path), text)
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}, clear=True):
                session = config.effective_config(include_project=False)
                protected, *_ = role_tools.project_scope(project, {}, session, os.defpath, roots=(project,))
            for home in homes:
                for tool in ("inspect_path", "save_file"):
                    with self.subTest(home=home, tool=tool), self.assertRaises(role_tools.ScopeRejection):
                        role_tools.file_tool(project, [], tool, dict(path=home / turns, text="changed"), ["."], protected)
                self.assertEqual((home / turns).read_text(), "тест")
            for neighbor in neighbors:
                self.assertNotIn(str(neighbor), text)
                role_tools.file_tool(project, [], "inspect_path", dict(path=neighbor / turns), protected=protected)
            role_tools.file_tool(project, [], "save_file", dict(path=public, text="ordinary"), ["."], protected)
            self.assertIn("ordinary", role_tools.file_tool(project, [], "inspect_path", dict(path=public), protected=protected))
            return session

        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.object(paths, "funes_root", side_effect=AssertionError("host selection in box"))):
            check(fresh, [local, hidden], [alias, default])
            outer = check(joined, [local, alias, default], [hidden])
            check(runtime.session_runtime(outer, container=False), [local, alias, default], [hidden])
            child = runtime.session_runtime(outer, runtime_state=spec.runtime_state,
                                            binds={project: (project, False), alias: (None, False)})
            check(child, [local, default], [alias, hidden])

    def test_box_scopes_exclude_other_worktrees_private_names_even_after_deletion(self):
        """A box with only one checkout can read the whole family's Git history."""
        from agent_box import git_workflow as gw, role_tools
        from workflow_fixtures import repository

        main = repository(self.root / "work", remote=False)
        linked = self.root / "area/linked"
        sibling = self.root / "sibling"
        nested = main / paths.MANAGED_WORKTREES / "1-task"
        entries = ("history/memory/chunks.lance/entry", "archive/memory/chunks.lance/old")
        for entry in entries:
            self.add(main / entry)
        (main / "credential").write_text("private login")
        (main / "Login").write_text("private override")
        (main / "token").write_text("private token")
        (main / "work.md").write_text("public work")
        gw.git(main, "add", ".")
        gw.git(main, "commit", "-m", "fixture")
        head = gw.head_sha(main)
        for checkout in (linked, sibling, nested):
            gw.git(main, "worktree", "add", "--detach", checkout, head)
        unrelated = self.root / "unrelated"
        for home in (main / "history", sibling / "archive", unrelated):
            with mock.patch.object(paths, "FUNES_HOME", home):
                self.prepare()
        self.settings.agents.funes = False
        funes.reconcile(False)
        self.settings._private_paths = (str(main / "credential"), str(nested / "token"),
                                        str(sibling / "login"), str(unrelated / "work.md"))
        gw.git(sibling, "rm", "-r", "archive", "Login")
        gw.git(nested, "rm", "token")

        def check(project, workspace=None):
            workspace = workspace or Workspace(project, project)
            mount = workspace.host_root
            binds = {mount: (mount, False)}
            if project != main:
                binds[main / ".git"] = (main / ".git", False)
            with contextlib.chdir(workspace.cwd):
                state = runtime.workspace_runtime_state(workspace)
                snapshot = runtime.session_runtime(self.settings, runtime_state=state, binds=binds)
            rendered = snapshot.read_text()
            for name in (str(unrelated), str(sibling), "standalone.json"):
                self.assertNotIn(name, rendered)
            protected, git = self.box_scope(project, snapshot)
            for name in (*entries, "credential", "Login", "token"):
                with self.subTest(checkout=project, name=name, source="live"), self.assertRaises(role_tools.ScopeRejection):
                    role_tools.file_tool(project, [], "inspect_path", {"path": name}, protected=protected)
                with self.subTest(checkout=project, name=name, source="Git"), self.assertRaises(role_tools.ScopeRejection):
                    role_tools.history(project, {"entry": name}, git, review_head=head, protected=protected)
            self.assertIn("public work", role_tools.file_tool(project, [], "inspect_path", {"path": "work.md"},
                                                             protected=protected))
            diff = role_tools.history(project, {"commit": head}, git, protected=protected)
            self.assertIn("public work", diff)
            self.assertNotIn("private login", diff)
            self.assertNotIn("private override", diff)
            self.assertNotIn("private token", diff)
            self.assertNotIn("chunks.lance", diff)

        for checkout in (linked, main, nested):
            check(checkout)
        check(linked, Workspace(linked.parent, linked))
        # A shell can enter the repository after the snapshot has been rendered.
        check(main, Workspace(main.parent, main.parent))

    def test_box_scopes_protect_the_only_retained_home_after_its_checkout_moves(self):
        """The missing sibling's registration still identifies private files in the mounted checkout."""
        from agent_box import git_workflow as gw
        from workflow_fixtures import repository

        main = repository(self.root / "code", remote=False)
        self.launch_workspace(main)
        entry = "history/memory/chunks.lance/entry"
        self.add(main / entry)
        (main / "work.md").write_text("public work")
        gw.git(main, "add", ".")
        gw.git(main, "commit", "-m", "fixture")
        head = gw.head_sha(main)
        sibling, linked = self.root / "sibling", self.root / "area/linked"
        for checkout in (sibling, linked):
            gw.git(main, "worktree", "add", "--detach", checkout, head)
        with mock.patch.object(paths, "FUNES_HOME", sibling / "history"):
            self.prepare()
        self.settings.agents.funes = False
        funes.reconcile(False)
        sibling.rename(self.root / "moved")

        spec, fresh, joined = self.box_sessions(mounts=[str(main.parent)])
        self.assertIn(main.parent, spec.binds)
        self.assertNotIn(main, spec.binds)
        for snapshot in (fresh, joined):
            with self.subTest(snapshot=snapshot):
                self.assertNotIn(str(sibling), snapshot.read_text())
                self.check_box_exclusions(main, snapshot, head, [entry])

        subdir = main / "src"
        subdir.mkdir()
        # A shell may enter the linked checkout later from the wider workspace.
        for project, workspace in ((main, Workspace(main, main)), (main, Workspace(main.parent, subdir)),
                                   (linked, Workspace(linked.parent, linked.parent))):
            with self.subTest(workspace=workspace):
                binds = {workspace.host_root: (workspace.host_root, False)}
                if project == linked:
                    binds[main / ".git"] = (main / ".git", False)
                directory = self.root / "session"
                with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("launch-time Git probe")):
                    runtime.sync_tracker_runtime(self.settings, directory, policy=True, binds=binds, workspace=workspace)
                snapshot = directory / "config.json"
                self.assertNotIn(str(sibling), snapshot.read_text())
                self.check_box_exclusions(project, snapshot, head, [entry])

    def test_box_snapshot_works_when_only_the_coordinators_path_has_git(self):
        """A linked checkout with a private sibling needs Git only when the role opens it."""
        from agent_box import git_workflow as gw, role_tools
        from workflow_fixtures import repository

        main = repository(self.root, remote=False)
        linked, sibling = self.root / "linked", self.root / "sibling"
        for checkout in (linked, sibling):
            gw.git(main, "worktree", "add", "--detach", checkout)
        self.settings._private_paths = (str(sibling / "credential"),)
        binds = {path: (path, False) for path in (linked, main / ".git")}
        alias = self.root / "remapped"
        binds[alias] = (main, True)
        tools = self.root / "tools"
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git"))
        directory = self.root / "session"
        with (mock.patch.object(os, "defpath", str(self.root / "missing")),
              mock.patch.dict(os.environ, PATH=str(tools))):
            with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("launch-time Git probe")):
                runtime.sync_tracker_runtime(self.settings, directory, policy=True, binds=binds)
            snapshot = directory / "config.json"
            self.assertNotIn("funes_unverified", snapshot.read_text())
            with (mock.patch.object(runtime, "inside_box", return_value=True),
                  mock.patch.dict(os.environ, AGENT_BOX_RUNTIME_CONFIG=str(snapshot))):
                session = config.effective_config(include_project=False)
                search = role_tools.git_path(directory, os.environ)
                protected, *_ = role_tools.project_scope(linked, {}, session, search, roots=(linked,))
        self.assertIn(str(alias / "credential"), session._private_paths)
        self.assertNotIn(str(main / "credential"), session._private_paths)
        self.assertNotIn(str(sibling), snapshot.read_text())
        self.assertIn(str(linked / "credential"), protected)

    def test_worktree_lookup_failure_defers_scoped_tools_without_stopping_an_ordinary_launch(self):
        from agent_box import git_workflow as gw, role_tools
        from workflow_fixtures import repository

        main = repository(self.root, remote=False)
        linked = self.root / "linked"
        gw.git(main, "worktree", "add", "--detach", linked)
        binds = {path: (path, False) for path in (linked, main / ".git")}
        self.settings.agents.funes = False
        with mock.patch.object(gw, "_linked_worktree_gitdirs", side_effect=OSError("private detail")) as probe:
            runtime.sync_tracker_runtime(self.settings, self.root / "ordinary", policy=True, binds=binds)
            probe.assert_not_called()
            self.settings._private_paths = (str(main / "credential"),)
            runtime.sync_tracker_runtime(self.settings, self.root / "session", policy=True, binds=binds)
        snapshot = self.root / "session/config.json"
        self.assertNotIn("private detail", snapshot.read_text())
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)})):
            session = config.effective_config(include_project=False)
            self.assertFalse(session.agents.funes)
            with self.assertRaisesRegex(AgentBoxError, "worktree.*relaunch"):
                role_tools.project_scope(linked, {}, session, os.defpath, roots=(linked,))

    def test_mounted_private_names_fold_source_components_and_keep_destination_spelling(self):
        source = self.root / "Repo"
        target = self.root / "Box"
        locations = {self.root / "repo/History", self.root / "repo/hidden/store", self.root / "repo-notes",
                     self.root / "other"}
        binds = {target: (source, False), target / "hidden": (None, False),
                 target / "Index": (source / "history/memory", True)}
        self.assertEqual(set(paths.mounted_private_paths(locations, binds)),
                         {str(target / "History"), str(target / "Index")})

    def test_an_unrelated_mount_with_a_stale_git_pointer_does_not_disable_scoped_tools(self):
        project, other = self.root / "project", self.root / "other"
        other.mkdir()
        (other / ".git").write_text("gitdir: missing\n")
        binds = {path: (path, False) for path in (project, other)}
        self.assertEqual(set(paths.mounted_private_paths({project / "history"}, binds)), {str(project / "history")})

    def test_a_mounted_bare_repository_identifies_a_missing_sibling_in_a_remapped_checkout(self):
        """The shared Git directory of a linked checkout need not be named .git."""
        from agent_box import git_workflow as gw
        from workflow_fixtures import repository

        main = repository(self.root, remote=False)
        common = self.root / "shared.git"
        gw.git(main, "clone", "--bare", main, common)
        linked, sibling = self.root / "linked", self.root / "sibling"
        for checkout in (linked, sibling):
            gw.git(common, "worktree", "add", "--detach", checkout)
        sibling.rename(self.root / "moved")
        target = self.root / "mounted"
        binds = {target: (linked, False), common: (common, False)}
        self.assertEqual(set(paths.mounted_private_paths({sibling / "history"}, binds)), {str(target / "history")})

    def test_unreadable_retained_homes_defer_only_scoped_access_in_a_box(self):
        from agent_box import provider_runner, role_tools
        from workflow_fixtures import repository

        project = repository(self.root, remote=False)
        self.prepare()
        funes.reconcile(False)
        self.settings.agents.funes = False
        (self.private / "standalone.json").write_text("invalid")
        state = runtime.workspace_runtime_state(Workspace(project, project))
        snapshot = runtime.session_runtime(self.settings, runtime_state=state, binds={project: (project, False)})
        self.assertNotIn(str(self.private), snapshot.read_text())
        route = dict(provider="codex", model="fixture", effort="high", assignment={"writes": ["."]})
        self.enterContext(mock.patch.object(provider_runner, "WORKFLOW_STATE", self.root / "state"))
        start = self.enterContext(mock.patch.object(subprocess, "Popen"))
        with self.assertRaisesRegex(provider_runner.ProviderFailure, "Funes.*relaunch") as host:
            provider_runner.run(route, "worker", project, "brief")
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)})):
            session = config.effective_config(include_project=False)
            self.assertFalse(session.agents.funes)
            with self.assertRaisesRegex(AgentBoxError, "Funes.*relaunch"):
                role_tools.project_scope(project, {}, session, os.defpath, roots=(project,))
            with self.assertRaisesRegex(provider_runner.ProviderFailure, "Funes.*relaunch") as caught:
                provider_runner.run(route, "worker", project, "brief")
            failure = caught.exception
            self.assertEqual((failure.stage, failure.category), ("preflight", "configuration"))
            self.assertEqual(str(failure), host.exception.diagnostic["reason"])
            self.assertEqual(failure.diagnostic["reason"], str(failure))
            self.assertNotIn(str(self.private), json.dumps(failure.diagnostic))
            with (mock.patch.object(role_tools, "server", side_effect=AgentBoxError("private provider detail")),
                  self.assertRaisesRegex(provider_runner.ProviderFailure, "Cannot prepare private managed") as other):
                provider_runner.run(route, "worker", project, "brief")
            self.assertNotIn("private provider detail", json.dumps(other.exception.diagnostic))
        start.assert_not_called()

    def test_wrong_checksum_retains_the_previous_program_and_can_retry(self):
        program = self.add(self.root / "program")
        original = program.read_text()
        body = b"verified"
        digest = hashlib.sha256(body).hexdigest()
        with mock.patch.object(funes.urllib.request, "urlopen", side_effect=[io.BytesIO(b"wrong"), io.BytesIO(body)]) as fetch:
            with self.assertRaisesRegex(AgentBoxError, "checksum"):
                _install(program, "https://example.invalid", digest)
            self.assertEqual(program.read_text(), original)
            _install(program, "https://example.invalid", digest)
            self.assertEqual(program.read_bytes(), body)
            self.assertEqual(program.stat().st_mode & 0o777, 0o700)
            _install(program, "https://example.invalid", digest)
            self.assertEqual(fetch.call_count, 2)

    def test_missing_jq_or_failed_download_can_retry_without_a_partial_mount(self):
        with mock.patch.object(shutil, "which", return_value=None), self.assertRaisesRegex(FunesRefreshError, "jq"):
            funes.reconcile(True)
        with mock.patch.object(funes, "_install", side_effect=OSError("offline")):
            with self.assertRaisesRegex(FunesRefreshError, "offline.*config apply"):
                self.prepare()
        self.assertFalse(funes.mounts())
        self.prepare()
        self.assertEqual(len(funes.mounts()), 2)

    def test_incremental_import_only_from_supported_homes_and_both_antigravity_locations(self):
        self.prepare()
        codex = self.add(paths.CODEX_HOME / "sessions/2026/01/01/rollout-abc.jsonl")
        self.add(paths.CLAUDE_HOME / "projects/work/c.jsonl")
        agy = paths.agy_state_root(paths.STATE_ROOT, "a" * 16)
        for root in (paths.CONTAINER_AGY_ROOT, agy):
            self.add(root / "antigravity-cli/brain/session/.system_generated/logs/transcript_full.jsonl")
        self.add(paths.FREEHAND_HOME / "sessions/s.jsonl")
        self.add(self.root / ".minimax/sessions/s.jsonl")
        self.add(self.root / "private-role/.gemini/antigravity-cli/brain/b/.system_generated/logs/transcript_full.jsonl")
        outsider = self.add(self.root / "unrelated/rollout-unrelated.jsonl")
        (codex.parent / "rollout-link.jsonl").symlink_to(outsider)
        (codex.parent / "moved").symlink_to(outsider.parent)
        with mock.patch.dict(os.environ, {"HF_TOKEN": "private", "FUNES_MEMORY": "org/data",
                                          "FUNES_HOME": "/wrong", "FUNES_JQ": "/wrong", "HF_HOME": "/wrong"}):
            funes.refresh()
        first = self.calls()
        self.assertCountEqual([row[0] for row in first], ["codex", "claude", "agy", "agy", "funes"])
        for name, args, env in first:
            self.assertNotIn("HF_TOKEN", env)
            self.assertNotIn("FUNES_MEMORY", env)
            self.assertNotIn("FUNES_JQ", env)
            self.assertEqual(env["FUNES_NO_TELEMETRY"], "1")
            self.assertEqual(env["HF_HUB_DISABLE_IMPLICIT_TOKEN"], "1")
            self.assertEqual(env["FUNES_HOME"], str(self.home))
            self.assertEqual(env["HF_HOME"], str(self.reader / "hf"))
            self.assertEqual(env["HOME"], str(self.reader))
            if name == "agy":
                self.assertEqual(args[:2], ["--session-id", "session"])
        self.assertEqual(first[-1][1][:-1], ["index", "--multilingual", "--no-thinking", "--yes"])
        funes.refresh()
        self.assertEqual(self.calls(), first)
        codex.write_text("другой тест")
        funes.refresh()
        self.assertEqual([row[0] for row in self.calls()[len(first):]], ["codex", "funes"])
        self.assertNotIn("--multilingual", self.calls()[-1][1])

    def test_failed_index_is_retried_and_disable_keeps_data_but_stops_old_sessions(self):
        self.prepare()
        source = self.add(paths.CLAUDE_HOME / "projects/sample/c.jsonl")
        execute = subprocess.run

        def busy(command, **kwargs):
            if command[1] == "index":
                raise subprocess.CalledProcessError(1, command)
            return execute(command, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=busy):
            funes.refresh()
        self.assertIn("failed", (self.reader / "status").read_text())
        funes.refresh()
        self.assertEqual([row[0] for row in self.calls()], ["claude", "claude", "funes"])
        mounted = funes.mounts()
        self.settings.agents.funes = False
        funes.reconcile(False)
        source.write_text("new session")
        funes.refresh()
        self.assertEqual(len(self.calls()), 3)
        self.assertIn("agent-box stop", " ".join(funes.launch(False, "claude", binds=mounted)))
        self.assertTrue((self.home / "memory/chunks.lance").exists())
        self.assertFalse(funes.mounts())
        self.assertTrue(source.exists())

    def test_a_failed_converter_cannot_import_partial_turns_with_a_healthy_neighbor(self):
        self.prepare()
        bad = self.add(paths.CLAUDE_HOME / "projects/work/bad.jsonl")
        good = self.add(bad.with_name("good.jsonl"))
        good.write_text("healthy")
        imports = []
        execute = subprocess.run

        def convert(command, **kwargs):
            if command[0] == str(self.private / "claude") and command[-2].name == bad.name:
                command[-1].write_text("partial")
                raise subprocess.CalledProcessError(1, command)
            if command[1] == "index":
                imports.extend(path.read_text() for path in command[-1].iterdir())
            return execute(command, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=convert):
            funes.refresh()
        self.assertEqual(imports, ["healthy"])
        self.assertIn("claude", (self.reader / "status").read_text())
        funes.refresh()
        self.assertEqual([Path(args[-2]).name for name, args, _ in self.calls() if name == "claude"],
                         [good.name, bad.name])

    def test_unreadable_directories_report_partial_refresh_and_retry_only_missed_transcripts(self):
        self.prepare()
        self.add(paths.CLAUDE_HOME / "projects/blocked/one.jsonl")
        self.add(paths.CLAUDE_HOME / "projects/open/two.jsonl")
        self.add(paths.CODEX_HOME / "sessions/rollout-missed.jsonl")
        original = os.open

        def deny(path, *args, **kwargs):
            if path in ("blocked", paths.CODEX_HOME.name):
                raise PermissionError("transcript directory")
            return original(path, *args, **kwargs)

        with mock.patch.object(os, "open", side_effect=deny):
            funes.refresh()
        status = (self.reader / "status").read_text()
        self.assertIn("claude, codex", status)
        self.assertIn("file access", status)
        self.assertIn("retries", status)
        self.assertEqual([row[0] for row in self.calls()], ["claude", "funes"])
        funes.refresh()
        self.assertIn("Refresh complete", (self.reader / "status").read_text())
        self.assertEqual([Path(args[-2]).name for name, args, _ in self.calls() if name != "funes"],
                         ["two.jsonl", "rollout-missed.jsonl", "one.jsonl"])

    def test_unlistable_workspace_state_keeps_host_imports_and_retries_only_the_missed_workspace(self):
        """Listing workspace profiles can fail before the first transcript walk."""
        if os.geteuid() == 0:
            self.skipTest("root can list a directory regardless of its mode")
        self.prepare()
        self.add(paths.CODEX_HOME / "sessions/rollout-host.jsonl")
        self.add(paths.CLAUDE_HOME / "projects/work/host.jsonl")
        workspace = paths.agy_state_root(paths.STATE_ROOT, "a" * 16)
        for root, session in ((paths.CONTAINER_AGY_ROOT, "host"), (workspace, "workspace")):
            self.add(root / f"antigravity-cli/brain/{session}/.system_generated/logs/transcript_full.jsonl")
        workspace.parent.chmod(0o100)
        try:
            funes.refresh()
        finally:
            workspace.parent.chmod(0o700)
        status = (self.reader / "status").read_text()
        self.assertIn("workspace", status)
        self.assertIn("retries", status)
        first = self.calls()
        self.assertEqual([name for name, *_ in first], ["codex", "claude", "agy", "funes"])
        self.assertEqual(first[2][1][:2], ["--session-id", "host"])
        self.assertEqual(first[3][1][0], "index")
        funes.refresh()
        retry = self.calls()[len(first):]
        self.assertEqual([name for name, *_ in retry], ["agy", "funes"])
        self.assertEqual(retry[0][1][:2], ["--session-id", "workspace"])
        self.assertIn("Refresh complete", (self.reader / "status").read_text())

    def test_linked_homes_and_transcript_directories_report_skips_and_import_healthy_neighbors(self):
        self.prepare()
        outside = self.root / "outside"
        self.add(outside / "sessions/rollout-outside.jsonl")
        self.add(outside / "other.jsonl")
        linked = self.root / "linked"
        linked.symlink_to(outside)
        self.add(paths.CLAUDE_HOME / "projects/work/healthy.jsonl")
        redirect = paths.CLAUDE_HOME / "projects/redirect"
        redirect.symlink_to(outside)
        with mock.patch.object(paths, "CODEX_HOME", linked):
            funes.refresh()
        self.assertEqual([row[0] for row in self.calls()], ["claude", "funes"])
        status = (self.reader / "status").read_text()
        self.assertIn("claude, codex", status)
        self.assertIn("Symbolic links", status)
        self.assertNotIn("agy", status)
        redirect.unlink()
        sessions = paths.CODEX_HOME / "sessions"
        self.add(sessions / "rollout-real.jsonl")
        (sessions / "linked").symlink_to(outside)
        funes.refresh()
        self.assertIn("codex", (self.reader / "status").read_text())
        self.assertEqual([Path(args[-2]).name for name, args, _ in self.calls() if name == "codex"],
                         ["rollout-real.jsonl"])
        (sessions / "linked").unlink()
        funes.refresh()
        self.assertIn("Refresh complete", (self.reader / "status").read_text())

    def test_hard_linked_transcript_is_reported_and_only_an_independent_copy_is_imported(self):
        self.prepare()
        sessions = paths.CODEX_HOME / "sessions"
        good = self.add(sessions / "rollout-good.jsonl")
        original = self.add(self.root / "outside")
        linked = sessions / "rollout-linked.jsonl"
        linked.hardlink_to(original)
        funes.refresh()
        status = (self.reader / "status").read_text()
        self.assertIn("codex", status)
        self.assertIn("hard links are skipped", status)
        self.assertIn("independent", status)
        self.assertEqual([Path(args[-2]).name for name, args, _ in self.calls() if name == "codex"], [good.name])
        linked.unlink()
        shutil.copyfile(original, linked)
        funes.refresh()
        self.assertIn("Refresh complete", (self.reader / "status").read_text())
        self.assertEqual([Path(args[-2]).name for name, args, _ in self.calls() if name == "codex"],
                         [good.name, linked.name])

    def test_revoking_during_index_blocks_more_work_and_store_switch_until_the_writer_exits(self):
        self.add(self.home / "memory/chunks.lance/saved")
        self.prepare()
        self.add(paths.CLAUDE_HOME / "projects/sample/c.jsonl")
        replacement = self.root / "replacement"
        execute = subprocess.run

        def revoke(command, **kwargs):
            if command[1] == "index":
                with self.assertRaisesRegex(FunesRefreshError, "still running"):
                    funes.reconcile(False)
                self.assertFalse(funes.mounts())
                with mock.patch.object(paths, "FUNES_HOME", replacement):
                    with self.assertRaisesRegex(FunesRefreshError, "still running"):
                        self.prepare()
                self.assertFalse(replacement.exists())
            return execute(command, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=revoke):
            funes.refresh()
        # Even a delayed helper with a still-enabled configuration cannot
        # start another import or prime the old store after revocation.
        funes.refresh()
        self.assertEqual([row[0] for row in self.calls()], ["claude", "funes"])
        self.assertFalse(list(self.private.glob("indexed-*")))
        with mock.patch.object(paths, "FUNES_HOME", replacement):
            self.prepare()
        self.assertEqual(funes._home(self.reader), replacement)
        self.assertFalse((self.reader / "status").exists())

    def test_existing_local_memory_keeps_its_model_and_plugins(self):
        self.add(self.home / "memory/chunks.lance/saved")
        plugin = self.add(self.home / "agents/claude.json")
        self.prepare()
        self.add(paths.CLAUDE_HOME / "projects/sample/c.jsonl")
        funes.refresh()
        index, = [args for name, args, _ in self.calls() if name == "funes" and args[0] == "index"]
        self.assertNotIn("--multilingual", index)
        self.assertEqual(plugin.read_text(), "тест")
        self.add(self.home / "bound")
        self.assertFalse(funes.mounts())
        with self.assertRaisesRegex(AgentBoxError, "config apply.*host terminal outside agent-box"):
            funes.main(["sessions"])

    def test_bound_and_legacy_homes_remain_untouched(self):
        for filename in ("bound", "store/data"):
            marker = self.add(self.home / filename)
            self.assertIn("separate local memory", " ".join(self.prepare()))
            self.assertEqual(funes._home(self.reader), self.private / "local")
            self.assertEqual(marker.read_text(), "тест")
            self.assertFalse((self.home / "memory").exists())
            marker.unlink()

    def test_box_scopes_protect_the_current_bound_home_when_setup_selects_separate_storage(self):
        """The host's FUNES_HOME can be absent in a box that sees its files at a different path."""
        from agent_box import role_tools

        source, project = self.root / "repo", self.root / "mounted"
        home = source / "history"
        marker = self.add(home / "bound")
        entry = self.add(home / "memory/chunks.lance/entry")
        self.add(source / "work.md")
        shutil.copytree(source, project)
        directory = self.root / "session"
        with mock.patch.object(paths, "FUNES_HOME", home):
            self.prepare()
            self.assertEqual(funes._home(self.reader), self.private / "local")
            runtime.sync_tracker_runtime(self.settings, directory, policy=True, binds={project: (source, True)})
        snapshot = directory / "config.json"
        self.assertNotIn(str(source), snapshot.read_text())
        protected, _ = self.box_scope(project, snapshot)
        for path in (marker, entry):
            with self.assertRaises(role_tools.ScopeRejection):
                role_tools.file_tool(project, [], "inspect_path", {"path": path.relative_to(source)}, protected=protected)
            self.assertEqual(path.read_text(), "тест")
        self.assertIn(str(project / "history/memory"), protected)
        role_tools.file_tool(project, [], "inspect_path", {"path": "work.md"}, protected=protected)
        self.assertFalse(self.calls())

    def test_checkout_used_as_a_funes_home_keeps_only_its_sensitive_entries_private(self):
        """The checkout itself cannot be excluded from the review or a worker's write grant."""
        from agent_box import git_workflow as gw, workflow
        from workflow_fixtures import repository

        source = repository(self.root, remote=False)
        entries = ("bound", "memory/chunks.lance/entry", "pushed/test", "store/old", "state.json", "index-coverage.json")
        fixed = ("agents/claude.json", "agents/claude/manifest.json", "install-id")
        with mock.patch.object(paths, "FUNES_HOME", source):
            self.prepare()
            for name in entries:
                self.add(source / name).write_text("private " + name)
            for name in ("work.md", *fixed):
                self.add(source / name).write_text("public work " + name)
            gw.git(source, "add", ".")
            gw.git(source, "commit", "-m", "fixture")
            head = gw.head_sha(source)
            self.prepare()
            self.assertEqual(funes._home(self.reader), self.private / "local")

        self.settings.agents.funes = False
        funes.reconcile(False)
        project = self.root / "mounted"
        shutil.copytree(source, project)
        directory = self.root / "session"

        def check(excluded, neighbors):
            private = workflow.private_inputs(source, self.settings)
            for name in excluded:
                self.assertTrue(workflow.private_input(source / name, private), name)
            for name in neighbors:
                self.assertFalse(workflow.private_input(source / name, private), name)
            runtime.sync_tracker_runtime(self.settings, directory, policy=True, binds={project: (source, False)})
            snapshot = directory / "config.json"
            self.assertNotIn(str(source), snapshot.read_text())
            self.check_box_exclusions(project, snapshot, head, excluded, neighbors)

        with mock.patch.multiple(paths, DEFAULT_FUNES_HOME=source, FUNES_HOME=source):
            check((*entries, *fixed), ("work.md",))
        check(entries, ("work.md", *fixed))

    def test_existing_store_without_transcripts_primes_the_model_for_offline_boxes(self):
        self.add(self.home / "memory/chunks.lance/existing")
        self.prepare()
        with (self.private / "refresh.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            funes.refresh()
        self.assertEqual(self.calls(), [])
        funes.refresh()
        self.assertEqual(self.calls()[0][1][:3], ["recall", "--memory", "local"])
        self.assertIn("Refresh complete", (self.reader / "status").read_text())
        funes.refresh()
        self.assertEqual(len(self.calls()), 1)

    def test_restored_dataset_reimports_unchanged_transcripts_and_primes_its_own_model_once(self):
        self.prepare()
        self.add(paths.CLAUDE_HOME / "projects/work/same.jsonl")
        funes.refresh()
        first = len(self.calls())
        dataset = self.home / "memory/chunks.lance"
        dataset.rename(self.root / "previous")
        self.add(dataset / "restored")
        funes.refresh()
        imported = self.calls()[first:]
        self.assertEqual([name for name, _, _ in imported], ["claude", "funes", "funes"])
        self.assertEqual([args[0] for _, args, _ in imported[1:]], ["index", "recall"])
        self.assertNotIn("--multilingual", imported[1][1])
        funes.refresh()
        self.assertEqual(self.calls()[first:], imported)

    def test_switch_to_existing_store_primes_its_model_even_if_all_imports_are_duplicates(self):
        self.prepare()
        self.add(paths.CLAUDE_HOME / "projects/work/a.jsonl")
        funes.refresh()
        self.add(self.reader / "hf/hub/other-model")
        existing = self.root / "different"
        self.add(existing / "memory/chunks.lance/existing")
        with mock.patch.object(paths, "FUNES_HOME", existing):
            self.prepare()
        execute = subprocess.run

        def offline(command, **kwargs):
            if command[1] == "recall":
                raise subprocess.CalledProcessError(1, command)
            return execute(command, **kwargs)

        with mock.patch.object(subprocess, "run", side_effect=offline):
            funes.refresh()
        self.assertIn("retries", (self.reader / "status").read_text())
        funes.refresh()
        self.assertEqual([args[0] for name, args, env in self.calls()
                          if name == "funes" and env["FUNES_HOME"] == str(existing)],
                         ["index", "index", "recall"])
        count = len(self.calls())
        funes.refresh()
        self.assertEqual(len(self.calls()), count)
        # The first store still has its import receipt, but this cache
        # might now hold only the other model.
        self.prepare()
        funes.refresh()
        self.assertEqual([args[0] for _, args, _ in self.calls()[count:]], ["recall"])

    def test_a_rendered_host_environment_cannot_select_a_new_memory(self):
        self.prepare()
        redirected = self.root / "project"
        with (mock.patch.object(paths, "FUNES_HOME", redirected),
              mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": "session"})):
            self.prepare()
        self.assertFalse(redirected.exists())
        self.assertEqual(funes._home(self.reader), self.home)
        with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": "session"}):
            funes.reconcile(False)
        self.assertFalse(funes.mounts())

    def test_switch_retires_the_old_selection_before_waiting_for_a_writer(self):
        self.prepare()
        other = self.root / "other"
        with mock.patch.object(paths, "FUNES_HOME", other):
            with (self.private / "refresh.lock").open("r") as writer:
                fcntl.flock(writer, fcntl.LOCK_EX)
                with self.assertRaisesRegex(FunesRefreshError, "still running"):
                    self.prepare()
                self.assertFalse(funes.mounts())
                self.assertFalse(other.exists())
            self.prepare()
        self.assertEqual(funes._home(self.reader), other)

    def test_opt_out_revokes_access_even_if_the_retained_home_cannot_be_recorded(self):
        selected = self.root / "selected"
        with mock.patch.object(paths, "FUNES_HOME", selected):
            self.prepare()
        saved = self.add(selected / "memory/chunks.lance/turns")
        with (mock.patch.object(funes, "atomic_write_json", side_effect=OSError("full")),
              self.assertRaisesRegex(FunesRefreshError, "full")):
            funes.reconcile(False)
        self.assertFalse(funes.mounts())
        funes.refresh()
        self.assertEqual(self.calls(), [])
        self.assertIn(selected, funes.standalone_homes(self.private))
        funes.reconcile(False)
        self.assertIn(selected, funes.standalone_homes(self.private))
        self.assertEqual(saved.read_text(), "тест")

    def test_only_the_read_only_index_and_reader_cross_into_the_box(self):
        self.prepare()
        workspace = Workspace(self.root / "workspace", self.root / "workspace")
        binds = runtime.workspace_binds(workspace, [], runtime.PACKAGE_ROOT, self.settings)
        selected = funes.mounts()
        self.assertEqual(set(selected.values()), {(self.reader, True), (self.home / "memory", True)})
        self.assertTrue(selected.items() <= binds.items())
        self.assertNotIn(self.home, [src for src, mode in binds.values()])
        self.assertNotIn(self.private, [src for src, mode in binds.values()])
        boundaries = dict(protected_sources=(paths.HOST_PRIVATE_STATE_ROOT,), reserved_destinations=())
        mounts.check_mount_boundaries(selected, **boundaries)
        for bad in ({paths.CONTAINER_FUNES: (self.reader, False)}, {paths.CONTAINER_FUNES: (self.private, True)},
                    {paths.CONTAINER_FUNES / "funes": (self.root, False)}):
            with self.assertRaises(mounts.MountError):
                mounts.check_mount_boundaries(selected | bad, **boundaries)
        self.assertIn("agent-box stop", " ".join(funes.launch(True, None, binds={})))
        self.assertFalse(funes.launch(True, None, binds=selected))
        self.settings.agents.funes = False
        self.assertFalse(selected.keys() & runtime.workspace_binds(workspace, [], runtime.PACKAGE_ROOT, self.settings).keys())

    def test_provider_homes_keep_their_own_memory_separate_from_the_shared_index(self):
        for provider in ("CODEX_HOME", "CLAUDE_HOME", "FREEHAND_HOME", "CONTAINER_AGY_ROOT"):
            writable = self.root / provider
            personal = writable / "personal"
            original = self.add(personal / "memory/chunks.lance/saved")
            link = self.root / (provider + "-link")
            link.symlink_to(writable)
            with (self.subTest(provider=provider),
                  mock.patch.multiple(paths, FUNES_HOME=personal, **{provider: link})):
                self.assertIn("write access", " ".join(self.prepare()))
                self.assertEqual(funes._home(self.reader), self.private / "local")
                self.assertEqual(original.read_text(), "тест")

    def test_writable_aliases_cannot_bypass_read_only_memory_but_unrelated_mounts_still_work(self):
        self.prepare()
        memory = self.home / "memory"
        dataset = memory / "chunks.lance"
        dataset.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(memory)
        workspace = Workspace(self.root / "project", self.root / "project")
        selected = funes.mounts()
        boundaries = dict(protected_sources=(paths.HOST_PRIVATE_STATE_ROOT,), reserved_destinations=())
        for source in (self.home, memory, dataset, alias):
            with self.subTest(source=source):
                with self.assertRaisesRegex(mounts.MountError, "Writable mount.*Funes"):
                    mounts.check_mount_boundaries(selected | {"/alias": (str(source), False)}, **boundaries)
                with self.assertRaisesRegex(AgentBoxError, "Writable mount.*Funes"):
                    runtime.workspace_binds(workspace, [mounts.MountSpec(source, False)], runtime.PACKAGE_ROOT, self.settings)
        with self.assertRaisesRegex(AgentBoxError, "Writable mount.*Funes"):
            runtime.workspace_binds(Workspace(self.home, self.home), [], runtime.PACKAGE_ROOT, self.settings)
        with (mock.patch.object(runtime, "CODEX_HOME", alias),
              self.assertRaisesRegex(AgentBoxError, "Writable mount.*Funes")):
            runtime.workspace_binds(workspace, [], runtime.PACKAGE_ROOT, self.settings)
        mounts.check_mount_boundaries(selected | {"/alias": (str(alias), True)}, **boundaries)
        mounts.check_mount_boundaries(selected | {"/other": (str(self.root / "local-backup"), False)}, **boundaries)
        self.settings.agents.funes = False
        independent = runtime.workspace_binds(workspace, [mounts.MountSpec(self.home, False)],
                                              runtime.PACKAGE_ROOT, self.settings)
        self.assertEqual(independent[self.home], (self.home, False))
        self.assertFalse(selected.keys() & independent.keys())

    def test_nested_boxes_direct_reads_to_the_outer_workspace_but_host_mode_keeps_its_mounts(self):
        self.prepare()
        self.add(self.home / "memory/chunks.lance/saved")
        workspace = Workspace(self.root / "project", self.root / "project")
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.multiple(paths, CONTAINER_FUNES=self.reader, CONTAINER_FUNES_HOME=self.home)):
            self.assertEqual(funes.launch(True, "codex"), [])
            runtime.sync_tracker_runtime(self.settings, self.root / "host", policy=True, container=False)
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(self.root / "host/config.json")}):
                self.assertEqual(funes.main(["sessions"]), 0)
            binds = runtime.workspace_binds(workspace, [], runtime.PACKAGE_ROOT, self.settings)
            self.assertNotIn(paths.CONTAINER_FUNES, binds)
            self.assertIn("outer workspace", " ".join(funes.launch(True, "claude", binds=binds)))
            runtime.sync_tracker_runtime(self.settings, self.root / "nested", policy=True, container=True)
            with (mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(self.root / "nested/config.json")}),
                  self.assertRaisesRegex(AgentBoxError, "Nested boxes.*outer workspace")):
                funes.main(["status"])

    def test_host_and_box_read_commands_never_accept_remote_or_write_options(self):
        self.prepare()
        self.add(self.home / "memory/chunks.lance/saved")
        for box in (False, True):
            with (mock.patch.object(runtime, "inside_box", return_value=box),
                  mock.patch.multiple(paths, CONTAINER_FUNES=self.reader, CONTAINER_FUNES_HOME=self.home)):
                funes.main(["recall", "прошлое", "решение"])
                funes.main(["get", "session", "--from", "2", "--to", "4"])
                funes.main(["sessions"])
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    funes.main(["status"])
                self.assertIn("Local Funes", output.getvalue())
                self.assertEqual([args[0] for name, args, env in self.calls()[-3:]], ["recall", "get", "sessions"])
                for name, args, env in self.calls():
                    self.assertEqual(args[1:3], ["--memory", "local"])
        with contextlib.redirect_stderr(io.StringIO()):
            for argv in (["push"], ["bind", "org/data"], ["recall", "q", "--memory", "org/data"]):
                with self.assertRaises(SystemExit):
                    funes.main(argv)
        with mock.patch.dict(os.environ, {"AGENT_BOX_MANAGED_ROLE": "worker"}), self.assertRaisesRegex(AgentBoxError, "managed"):
            funes.main(["sessions"])

    def test_old_box_refuses_the_new_status_and_reads_until_its_memory_mount_changes(self):
        self.prepare()
        self.add(self.home / "memory/chunks.lance/saved")
        other = self.root / "other"
        self.add(other / "memory/chunks.lance/restored")
        with mock.patch.object(paths, "FUNES_HOME", other):
            self.prepare()
        self.add(self.reader / "status")
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.multiple(paths, CONTAINER_FUNES=self.reader, CONTAINER_FUNES_HOME=self.home),
              contextlib.redirect_stdout(io.StringIO()) as output):
            for command in (["sessions"], ["status"]):
                with self.assertRaisesRegex(AgentBoxError, "agent-box stop on the host and relaunch"):
                    funes.main(command)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(self.calls(), [])
            # A second spelling of the same mounted directory must still work.
            alias = self.root / "box"
            alias.symlink_to(other)
            with mock.patch.object(paths, "CONTAINER_FUNES_HOME", alias):
                self.assertEqual(funes.main(["sessions"]), 0)
                self.assertEqual(funes.main(["status"]), 0)
        self.assertEqual(list((other / "memory").iterdir()), [other / "memory/chunks.lance"])

    def test_unexecutable_or_missing_reader_reports_how_to_repair_setup(self):
        self.prepare()
        self.add(self.home / "memory/chunks.lance/saved")
        reader = self.reader / "funes"
        reader.chmod(0o600)
        with self.assertRaisesRegex(AgentBoxError, "execute permissions.*config apply"):
            funes.main(["sessions"])
        reader.unlink()
        with (mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.multiple(paths, CONTAINER_FUNES=self.reader, CONTAINER_FUNES_HOME=self.home),
              self.assertRaisesRegex(AgentBoxError, "Cannot run.*config apply")):
            funes.main(["sessions"])

    def test_launch_does_not_wait_for_conversion_or_start_it_from_a_snapshot(self):
        self.prepare()
        with mock.patch.object(subprocess, "Popen") as start:
            self.assertEqual(funes.launch(True, "claude"), [])
            command, = start.call_args.args
            self.assertEqual(command[-1], "_funes-refresh")
            self.assertTrue(start.call_args.kwargs["start_new_session"])
            self.assertEqual(start.call_args.kwargs["env"]["AGENT_BOX_STATE_DIR"], str(paths.STATE_ROOT))
            self.assertNotIn("HF_TOKEN", start.call_args.kwargs["env"])
            start.return_value.wait.assert_not_called()
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": "snapshot"}):
                funes.launch(True, "agy")
            with mock.patch.object(runtime, "inside_box", return_value=True):
                funes.launch(True, "codex")
            funes.launch(False, "mcode")
            self.assertEqual(start.call_count, 1)

    def launch_workspace(self, project=None):
        if project is None:
            project = self.root / "project"
            project.mkdir()
        workspace = Workspace(project, project)
        self.prepare()
        self.enterContext(mock.patch.object(runtime.host_podman, "require"))
        self.enterContext(mock.patch.object(runtime, "resolved_workspace", return_value=workspace))
        self.enterContext(mock.patch.object(runtime, "linked_common_directory", return_value=None))
        self.enterContext(mock.patch.object(runtime, "ensure_refresh_token"))
        self.enterContext(mock.patch.object(runtime, "ensure_state_dirs"))
        self.enterContext(mock.patch.object(runtime.runtime_bundle, "prepare", return_value=runtime.PACKAGE_ROOT))
        self.enterContext(mock.patch.object(shutil, "which", side_effect=lambda name, **kwargs: "/bin/" + name))
        return project

    def refresh_with(self, environment):
        """Replay the detached helper's path selection in the isolated fixture."""
        with (mock.patch.dict(os.environ, environment, clear=True),
              mock.patch.multiple(paths, CODEX_HOME=paths.env_path("CODEX_HOME", paths.CODEX_HOME, environment),
                                  CLAUDE_HOME=paths.env_path("CLAUDE_CONFIG_DIR", paths.CLAUDE_HOME, environment))):
            funes.refresh()

    def test_host_reader_and_role_exclusions_follow_launcher_state_despite_per_session_overrides(self):
        from agent_box import role_tools
        project = self.launch_workspace()
        selected = project / "history"
        with mock.patch.object(paths, "FUNES_HOME", selected):
            self.prepare()
        self.add(selected / "memory/chunks.lance/saved")
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=self.settings))
        self.enterContext(mock.patch.object(project_config, "load", return_value={}))
        self.enterContext(mock.patch.object(personal_config, "project_root", return_value=project))
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("AGENT_BOX_STATE_DIR", None)
        for name, personal in (("AGENT_BOX_STATE_DIR", False), ("AGENT_BOX_STATE_DIR", True), ("XDG_DATA_HOME", True)):
            override = {name: str(self.root / name), "USER_CHOICE": "preserved"}
            settings = {"box": {"env": {"set": override}}} if personal else {}
            options = runtime.LaunchOptions(env=[] if personal else list(override.items()), tmux=False)
            with (self.subTest(name=name, personal=personal),
                  mock.patch.object(personal_config, "load", return_value=settings),
                  mock.patch.object(funes, "subprocess", wraps=subprocess) as process,
                  mock.patch.object(subprocess, "call", return_value=0) as launch):
                process.Popen.return_value = None
                self.assertEqual(runtime.host_main("codex", [], options), 0)
                helper = process.Popen.call_args.kwargs["env"]
                self.assertEqual(helper["AGENT_BOX_STATE_DIR"], str(paths.STATE_ROOT))
                env = launch.call_args.kwargs["env"]
                self.assertTrue(override.items() <= env.items())
                alternate = paths.state_roots(env)[1]
                self.assertNotEqual(alternate, paths.STATE_ROOT)
                with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(paths, "STATE_ROOT", alternate):
                    self.assertEqual(funes.main(["sessions"]), 0)
                    self.assertEqual(self.calls()[-1][2]["FUNES_HOME"], str(selected))
                    session = config.effective_config()
                    self.assertIn(selected, role_tools.private_locations(env, session, project))
                    self.assertIn((self.reader, True), funes.mounts(session).values())
                    runtime.sync_tracker_runtime(session, self.root / "nested-host", policy=True, container=False)
                    nested = self.root / "nested-host/config.json"
                    with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(nested)}):
                        self.assertEqual(funes.main(["sessions"]), 0)
                        self.assertEqual(self.calls()[-1][2]["FUNES_HOME"], str(selected))
                    runtime.sync_tracker_runtime(session, self.root / "box", policy=True, container=True)
                    snapshot = (self.root / "box/config.json").read_text()
                    self.assertNotIn(self.private.parent.name, snapshot)
                    self.assertNotIn(str(selected), snapshot)
                    with mock.patch.dict(os.environ, {"AGENT_BOX_MANAGED_ROLE": "worker"}):
                        with self.assertRaisesRegex(AgentBoxError, "managed"):
                            funes.main(["sessions"])

    def test_host_and_box_launch_overrides_refresh_the_accounts_the_cli_uses(self):
        project = self.launch_workspace()
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=self.settings))
        self.enterContext(mock.patch.object(project_config, "load", return_value={}))
        self.enterContext(mock.patch.object(personal_config, "current", return_value=({}, [])))
        self.add(paths.CODEX_HOME / "sessions/rollout-wrong.jsonl")
        self.add(paths.CLAUDE_HOME / "projects/work/wrong.jsonl")
        for box in (False, True):
            codex, claude = project / f"codex-{box}", project / f"claude-{box}"
            self.add(codex / "sessions/rollout-chosen.jsonl")
            self.add(claude / "projects/work/chosen.jsonl")
            options = runtime.LaunchOptions(env=[("CODEX_HOME", str(codex)), ("CLAUDE_CONFIG_DIR", None),
                                                 ("OTHER_TOKEN", "unrelated")])
            with (mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(claude), "HF_TOKEN": "private"}),
                  mock.patch.object(funes, "subprocess", wraps=subprocess) as process,
                  self.assertRaisesRegex(RuntimeError, "refresh started")):
                process.Popen.side_effect = RuntimeError("refresh started")
                if box:
                    runtime.runtime_main(["claude"], runtime.PACKAGE_ROOT, options)
                else:
                    runtime.host_main("codex", [], options)
            env = process.Popen.call_args.kwargs["env"]
            self.assertEqual(env["CODEX_HOME"], str(codex))
            self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(claude))
            self.assertNotIn("OTHER_TOKEN", env)
            self.assertNotIn("HF_TOKEN", env)
            self.refresh_with(env)
        self.assertEqual([Path(args[-2]).name for name, args, _ in self.calls() if name != "funes"],
                         ["rollout-chosen.jsonl", "chosen.jsonl"] * 2)

    def test_unmapped_or_shadowed_box_history_never_falls_back_to_a_host_account(self):
        self.prepare()
        other = self.root / "other"
        self.add(other / "sessions/rollout-private.jsonl")
        self.add(paths.CODEX_HOME / "sessions/rollout-wrong.jsonl")
        self.add(self.root / "backing/claude/projects/work/real.jsonl")
        box = self.root / "box"
        binds = funes.mounts() | {box: (self.root / "backing", False)}
        for profile, extra in ((other, {}), (box / "../other", {}), (box / "local", {box / "local": (None, False)}),
                               (box / "account", {box / "account/sessions": (other, False)})):
            profiles = {"CODEX_HOME": profile, "CLAUDE_CONFIG_DIR": box / "claude"}
            with mock.patch.object(subprocess, "Popen") as start:
                report = funes.launch(True, "codex", binds=binds | extra, profiles=profiles)
            self.assertIn("skipped CODEX_HOME", " ".join(report))
            self.assertNotIn("CLAUDE_CONFIG_DIR", " ".join(report))
            self.refresh_with(start.call_args.kwargs["env"])
        self.assertEqual([Path(args[-2]).name for name, args, _ in self.calls() if name != "funes"], ["real.jsonl"])

    def running_box(self):
        """Let /proc/self/root see the same reader and memory as the simulated box."""
        self.enterContext(mock.patch.multiple(paths, CONTAINER_FUNES=self.reader, CONTAINER_FUNES_HOME=self.home))
        return {"State": {"Pid": os.getpid()}}

    def test_running_box_checks_pinned_profile_and_history_mounts_without_losing_other_sources(self):
        self.prepare()
        running = self.running_box()
        account = self.root / "account"
        old = self.root / "pinned"
        self.add(account / "nested/sessions/rollout-original.jsonl")
        account.rename(old)
        self.add(account / "nested/sessions/rollout-replacement.jsonl")
        self.add(paths.CLAUDE_HOME / "projects/work/good.jsonl")
        work = paths.agy_state_root(paths.STATE_ROOT, "a" * 16)
        for root in (work, paths.agy_state_root(paths.STATE_ROOT, "b" * 16)):
            self.add(root / "antigravity-cli/brain" / root.name / ".system_generated/logs/transcript_full.jsonl")
        profiles = {"CODEX_HOME": old / "nested", "CLAUDE_CONFIG_DIR": paths.CLAUDE_HOME}
        binds = funes.mounts() | {old: (account, False), paths.CLAUDE_HOME: (paths.CLAUDE_HOME, False),
                                 paths.CONTAINER_AGY_ROOT: (work, False)}
        with mock.patch.object(subprocess, "Popen") as start:
            report = funes.launch(True, "claude", binds=binds, profiles=profiles, running=running)
        self.assertIn("skipped CODEX_HOME", " ".join(report))
        self.assertIn("Antigravity", " ".join(report))
        self.assertIn("agent-box stop", " ".join(report))
        self.refresh_with(start.call_args.kwargs["env"])
        self.assertEqual([name for name, *_ in self.calls()], ["claude", "agy", "funes"])
        self.assertEqual(self.calls()[1][1][1], "b" * 16)
        # A nested bind still pins its old object even when its path maps identically.
        profiles["CODEX_HOME"] = account / "nested"
        child = account / "nested/sessions"
        binds = funes.mounts() | {account: (account, False), child: (child, False),
                                 paths.CLAUDE_HOME: (paths.CLAUDE_HOME, False)}
        samefile = os.path.samefile
        with (mock.patch.object(os.path, "samefile", side_effect=lambda src, dest: src != child and samefile(src, dest)),
              mock.patch.object(subprocess, "Popen") as start):
            report = funes.launch(True, "codex", binds=binds, profiles=profiles, running=running)
        self.assertIn("skipped CODEX_HOME", " ".join(report))
        self.assertEqual(start.call_args.kwargs["env"]["CODEX_HOME"], "")
        with mock.patch.object(subprocess, "Popen") as start:
            report = funes.launch(True, "claude", binds=binds, profiles=profiles, running={})
            self.assertIn("skipped CLAUDE_CONFIG_DIR", " ".join(report))
            self.assertEqual(start.call_args.kwargs["env"]["CLAUDE_CONFIG_DIR"], "")
            self.assertEqual(funes.launch(True, "codex", binds=binds, profiles=profiles), [])
            self.assertEqual(start.call_args.kwargs["env"]["CODEX_HOME"], str(account / "nested"))

    def test_detached_scan_rechecks_a_mount_replaced_after_launch(self):
        self.prepare()
        running = self.running_box()
        self.add(paths.CODEX_HOME / "sessions/rollout-before.jsonl")
        self.add(paths.CLAUDE_HOME / "projects/work/healthy.jsonl")
        binds = funes.mounts() | {p: (p, False) for p in (paths.CODEX_HOME, paths.CLAUDE_HOME)}
        with mock.patch.object(subprocess, "Popen") as start:
            self.assertEqual(funes.launch(True, "claude", binds=binds, running=running), [])
        paths.CODEX_HOME.rename(paths.CODEX_HOME.with_name("previous"))
        self.add(paths.CODEX_HOME / "sessions/rollout-replacement.jsonl")
        self.refresh_with(start.call_args.kwargs["env"])
        self.assertEqual([name for name, *_ in self.calls()], ["claude", "funes"])
        self.assertIn("agent-box stop", (self.reader / "status").read_text())

    def test_agy_funes_only_uses_the_session_snapshot_and_selected_local_reader(self):
        """The CLI must find this memory even if the agent's environment points at a different home."""
        project = self.launch_workspace()
        self.add(self.home / "memory/chunks.lance/turn")
        self.settings.box.env.set["FUNES_HOME"] = str(self.root / "unselected")
        args = ["--print", "--settings=prompt"]
        with (mock.patch.object(runtime, "launch_config", return_value=self.settings),
              mock.patch.object(runtime.host_k3s, "reserve", return_value=None),
              mock.patch.object(funes, "launch", return_value=[]),
              mock.patch.object(runtime.subprocess, "call", return_value=0) as launch):
            runtime.host_main("agy", args, runtime.LaunchOptions(tmux=False))
        command = launch.call_args.args[0]
        self.assertEqual(command[1], "--settings")
        self.assertEqual(command[3:], args)
        env = launch.call_args.kwargs["env"]
        snapshot = Path(env["AGENT_BOX_RUNTIME_CONFIG"])
        self.assertTrue(snapshot.is_relative_to(runtime.POLICY_RUNTIME_DIR))
        expected = [snapshot, self.private / "active", self.reader, self.home / "memory"]
        self.assertEqual(json.loads(Path(command[2]).read_text()),
                         {"permissions": {"allow": [f"read_file({path})" for path in expected]}})
        with (mock.patch.dict(os.environ, env, clear=True),
              mock.patch.object(cli.sys, "argv", ["agent-box", "funes", "recall", "topic"]),
              mock.patch.object(project_config, "load", return_value={}),
              mock.patch.object(personal_config, "project_root", return_value=project),
              mock.patch.object(config, "read_json", wraps=config.read_json) as read_config,
              mock.patch.object(atomicio, "read_owned_path", wraps=atomicio.read_owned_path) as read_selection,
              self.assertRaises(SystemExit) as exit_code):
            cli.main()
        self.assertEqual(exit_code.exception.code, 0)
        read_config.assert_called_once_with(snapshot)
        read_selection.assert_called_once_with(self.private / "active")
        name, arguments, environment = self.calls()[0]
        self.assertEqual((name, arguments[0]), ("funes", "recall"))
        self.assertEqual(environment["HOME"], str(self.reader))
        self.assertEqual(environment["FUNES_HOME"], str(self.home))

    def test_agy_box_reads_only_the_two_admitted_funes_destinations(self):
        """An absent, writable or stale mount must not authorize a different directory in the box."""
        self.launch_workspace()
        self.settings.agents.agy.workflow_permissions = True
        with (mock.patch.object(runtime, "launch_config", return_value=self.settings),
              mock.patch.object(runtime, "ensure_workspace_image", return_value="fixture"),
              mock.patch.object(funes, "launch", return_value=[]),
              mock.patch.object(runtime, "launch_in_workspace_container", return_value=0) as launch,
              self.assertRaises(SystemExit)):
            runtime.runtime_main(["agy", "-p", "search"], runtime.PACKAGE_ROOT, runtime.LaunchOptions(tmux=False))
        spec = launch.call_args.args[0]
        command, flags, _, _ = launch.call_args.kwargs["prepare_invocation"]()
        target = Path(next(item.split("=", 1)[1] for item in flags if item.startswith("AGENT_BOX_RUNTIME_CONFIG=")))
        mount = runtime.CONTAINER_POLICY_RUNTIME_DIR
        source, readonly = spec.binds[mount]
        self.assertTrue(readonly)
        snapshot = source / target.relative_to(mount)
        overlay = source / Path(command[2]).relative_to(mount)
        reader, memory = paths.CONTAINER_FUNES, paths.CONTAINER_FUNES_HOME / "memory"
        self.assertEqual(json.loads(overlay.read_text()), {"permissions": {
            "allow": [f"read_file({path})" for path in (target, reader, memory)]}})
        for replacement in (None, (self.home / "memory", False), (self.root / "old", True)):
            binds = spec.binds.copy()
            if replacement is None:
                del binds[memory]
            else:
                binds[memory] = replacement
            with self.subTest(replacement=replacement):
                self.assertEqual(agy_settings.session_permissions(self.settings, [], snapshot, spec=replace(spec, binds=binds),
                                                                  target=target, report=[]),
                                 {"allow": [f"read_file({target})"]})
        # The mount inspection can keep the original path even when the host replaces the directory.
        joined = replace(spec, admitted_id="fixture", mount_inspection={"State": {"Pid": os.getpid()}})
        report = []
        with mock.patch.object(os.path, "samefile", side_effect=lambda source, mounted: source != self.home / "memory"):
            self.assertEqual(agy_settings.session_permissions(self.settings, [], snapshot, spec=joined,
                                                              target=target, report=report),
                             {"allow": [f"read_file({target})"]})
        self.assertIn("Funes reads omitted", report[0])

    def test_agy_host_in_a_box_reports_unavailable_memory_before_the_sandbox_starts(self):
        """Without workflow access the sandbox cannot even read the snapshot for Funes recovery advice."""
        project = self.launch_workspace()
        self.running_box()
        self.settings._agy_state_mounted = True
        memory = self.home / "memory"
        mounts = [(paths.CONTAINER_AGY_ROOT, [b"rw"]), (self.reader, [b"ro"]), (memory, [b"ro"])]
        self.enterContext(mock.patch.object(runtime, "KEEPER_PATH", runtime.PACKAGE_ROOT / "keeper.sh"))
        self.enterContext(mock.patch.object(runtime.agy, "check_image"))
        self.enterContext(mock.patch.object(runtime.agy, "mount_entries", return_value=mounts))
        self.enterContext(mock.patch.object(project_config, "load", return_value={}))
        self.enterContext(mock.patch.object(personal_config, "project_root", return_value=project))
        self.enterContext(mock.patch.object(personal_config, "load", return_value={}))
        for case in ("current", "stale", "nested", "replaced"):
            self.settings._funes_nested = case == "nested"
            self.settings._funes_stale = case in ("stale", "nested")
            if case == "replaced":
                memory.rename(self.home / "old")
                memory.mkdir()
            for workflow in (False, True):
                self.settings.agents.agy.workflow_permissions = workflow
                state = runtime.workspace_runtime_state(Workspace(project, project))
                parent = runtime.session_runtime(self.settings, runtime_state=state)
                with (self.subTest(case=case, workflow=workflow),
                      mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(parent)}),
                      mock.patch.object(runtime, "inside_box", return_value=True),
                      contextlib.redirect_stderr(io.StringIO()) as log,
                      mock.patch.object(subprocess, "call", return_value=0) as launch):
                    self.assertEqual(runtime.host_main("agy", ["-p", "search"], runtime.LaunchOptions(tmux=False)), 0)
                    message = log.getvalue()
                    self.assertEqual("agent-box stop on the host" in message, case in ("stale", "replaced"), message)
                    self.assertEqual("outer workspace" in message, case == "nested", message)
                    if case == "current":
                        self.assertNotIn("Funes", message)
                    command = launch.call_args.args[0]
                    if case != "current" and not workflow:
                        self.assertNotIn("--settings", command)
                        continue
                    snapshot = launch.call_args.kwargs["env"]["AGENT_BOX_RUNTIME_CONFIG"]
                    expected = [snapshot, self.reader, memory] if case == "current" else [snapshot]
                    overlay = json.loads(Path(command[command.index("--settings") + 1]).read_text())
                    self.assertEqual(overlay["permissions"]["allow"], [f"read_file({path})" for path in expected])

    def test_named_agy_inside_a_box_keeps_only_read_only_current_memory(self):
        """The external wrapper sees the box namespace, including stale or absent mounts on a joined box."""
        from agent_box import external_launch
        from test_external_config import agy_config

        self.prepare()
        self.add(self.home / "memory/chunks.lance/saved")
        self.settings.agents.external_apis.update(agy_config().agents.external_apis)
        snapshot = runtime.session_runtime(self.settings, runtime_state=runtime.workspace_runtime_state(
            Workspace(self.root, self.root)))
        env = {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}
        memory = self.home / "memory"
        with (mock.patch.dict(os.environ, env, clear=True),
              mock.patch.object(runtime, "inside_box", return_value=True),
              mock.patch.multiple(paths, CONTAINER_FUNES=self.reader, CONTAINER_FUNES_HOME=self.home),
              mock.patch.object(paths, "funes_root", side_effect=AssertionError("host lookup in box")),
              mock.patch.object(runtime.agy, "mount_entries") as mounted):
            settings = config.effective_config(include_project=False)
            for mode, nested in ((b"ro", False), (b"rw", False), (b"ro", True)):
                with self.subTest(mode=mode, nested=nested):
                    settings._funes_nested = nested
                    mounted.return_value = [(self.reader, [b"ro"]), (memory, [mode])]
                    command, _ = external_launch.prepare(["agy"], "lab", "agy", settings, self.root, env)
                    overlay = json.loads(Path(command[command.index("--settings") + 1]).read_text())
                    if nested or mode == b"rw":
                        self.assertNotIn("permissions", overlay)
                    else:
                        self.assertEqual(overlay["permissions"], {
                            "allow": [f"read_file({path})" for path in (snapshot, self.reader, memory)]})
                        self.assertEqual(funes.main(["sessions"]), 0)

    def test_named_agy_reports_nested_memory_once_for_each_launch(self):
        """The box launcher warns before the API wrapper runs. A later --host needs its own notice."""
        from agent_box import external_launch
        from test_external_config import agy_config

        self.settings.agents.external_apis.update(agy_config().agents.external_apis)
        state = runtime.workspace_runtime_state(Workspace(self.root, self.root))
        with mock.patch.object(runtime, "inside_box", return_value=True):
            settings = self.settings
            for container in (True, False):
                notices = funes.launch(True, "agy", binds={} if container else None)
                snapshot = runtime.session_runtime(settings, container=container, runtime_state=state)
                env = {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}
                with (self.subTest(container=container), mock.patch.dict(os.environ, env, clear=True),
                      mock.patch.object(runtime, "warn", side_effect=notices.append)):
                    settings = config.effective_config(include_project=False)
                    command, _ = external_launch.prepare(["agy"], "lab", "agy", settings, self.root, env)
                    self.assertEqual(notices, [funes.NESTED_BOX])
                    overlay = json.loads(Path(command[command.index("--settings") + 1]).read_text())
                    self.assertNotIn("permissions", overlay)

    def test_named_agy_join_requires_the_host_sessions_selected_store(self):
        """Two valid stores can disagree even when the box reader matches its own memory."""
        from agent_box import external_launch
        from test_external_config import agy_config

        project = self.launch_workspace()
        self.settings.agents.external_apis.update(agy_config().agents.external_apis)
        self.add(self.home / "memory/chunks.lance/saved")
        self.enterContext(mock.patch.object(project_config, "load", return_value={}))
        self.enterContext(mock.patch.object(personal_config, "project_root", return_value=project))
        self.enterContext(mock.patch.object(personal_config, "load", return_value={}))
        running = self.running_box()
        memory = self.home / "memory"
        same = runtime.session_runtime(self.settings, container=False)
        other = self.root / "other"
        with mock.patch.multiple(paths, STATE_ROOT=self.root / "other-state", FUNES_HOME=other):
            self.prepare()
            self.add(other / "memory/chunks.lance/saved")
            retained = runtime.session_runtime(self.settings, container=False)
            with mock.patch.object(self.settings.agents.agy, "workflow_permissions", True):
                workflow = runtime.session_runtime(self.settings, container=False)
            selected = funes.mounts()
        spec = runtime.workspace_container_spec(Workspace(project, project), [], runtime.PACKAGE_ROOT, self.settings)
        with mock.patch.object(runtime, "image_tool_groups", return_value=None):
            creation = config.apply_box_policy(config.Config(), runtime.workspace_box_policy(spec))

        def join(parent, binds):
            joined = replace(spec, creation_config=creation, admitted_id="running", binds=binds,
                             mount_inspection=running)
            with (mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(parent)}),
                  mock.patch.object(runtime, "existing_workspace_spec", return_value=joined),
                  mock.patch.object(runtime, "launch_in_workspace_container", return_value=0) as launch,
                  mock.patch.object(runtime, "warn") as warn, self.assertRaises(SystemExit) as result):
                runtime.runtime_main(["agy", "-p", "search"], runtime.PACKAGE_ROOT, runtime.LaunchOptions(tmux=False),
                                     api_provider="lab")
            self.assertEqual(result.exception.code, 0)
            _, _, command, flags, _ = launch.call_args.args
            target = Path(next(flag.split("=", 1)[1] for flag in flags if flag.startswith("AGENT_BOX_RUNTIME_CONFIG=")))
            mount = runtime.CONTAINER_POLICY_RUNTIME_DIR
            snapshot = binds[mount][0] / target.relative_to(mount)
            for path in (self.home, other, paths.HOST_PRIVATE_STATE_ROOT):
                self.assertNotIn(str(path), snapshot.read_text())
            self.assertEqual("agent-box stop" in str(warn.call_args_list), parent != same)
            return snapshot, command[command.index("_external") + 1:]

        # Inspect can report the selected paths even after both bind sources were replaced.
        for case, parent, binds in (("other profile", retained, spec.binds), ("stale mounts", workflow, spec.binds | selected),
                                    ("matching", same, spec.binds)):
            snapshot, (name, cli_name, *native) = join(parent, binds)
            env = {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}
            with (self.subTest(case=case), mock.patch.dict(os.environ, env, clear=True),
                  mock.patch.object(runtime, "inside_box", return_value=True),
                  mock.patch.object(runtime.agy, "mount_entries", return_value=[(self.reader, [b"ro"]), (memory, [b"ro"])])):
                settings = config.effective_config(include_project=False)
                argv, _ = external_launch.prepare(native, name, cli_name, settings, self.root, env)
                overlay = json.loads(Path(argv[argv.index("--settings") + 1]).read_text())
                if parent == same:
                    self.assertEqual(overlay["permissions"]["allow"],
                                     [f"read_file({path})" for path in (snapshot, self.reader, memory)])
                    self.assertEqual(funes.main(["sessions"]), 0)
                else:
                    if parent == workflow:
                        self.assertEqual(overlay["permissions"], {"allow": [f"read_file({snapshot})"]})
                    else:
                        self.assertNotIn("permissions", overlay)
                    for verb in ("sessions", "status"):
                        with self.assertRaisesRegex(AgentBoxError, "agent-box stop"):
                            funes.main([verb])

    def test_agy_rejects_pattern_syntax_without_expanding_the_grant(self):
        """Unsafe memory paths leave workflow usable, but an unsafe snapshot cannot authorize either."""
        with mock.patch.object(paths, "FUNES_HOME", self.root / "history*"):
            self.prepare()
        snapshot = runtime.session_runtime(self.settings, container=False)
        report = []
        self.assertIsNone(agy_settings.session_settings(self.settings, [], snapshot, report=report))
        self.assertIn("Funes", report[0])
        self.assertIn(".git", report[0])
        self.settings.agents.agy.workflow_permissions = True
        self.assertEqual(agy_settings.session_permissions(self.settings, [], snapshot, report=[]),
                         {"allow": [f"read_file({snapshot})"]})
        pattern = self.add(self.root / "sessions*)/config.json")
        link = self.root / "config.json"
        link.symlink_to(snapshot)
        for path in (pattern, link, self.add(self.root / ".git/sessions/config.json")):
            report = []
            self.assertIsNone(agy_settings.session_settings(self.settings, [], path, report=report))
            self.assertIn("session reads omitted", report[0])
            self.assertIn(".git", report[0])

    def test_all_five_ordinary_launchers_request_refresh_with_normal_or_named_apis(self):
        """Stop before executing the model. Every path should reach the same host helper."""
        from agent_box import external_launch
        self.launch_workspace()
        self.settings.box.tools.groups["freehand"] = True
        self.enterContext(mock.patch.object(runtime, "launch_config", return_value=self.settings))
        self.enterContext(mock.patch.object(runtime, "freehand_arguments", return_value=[]))
        self.enterContext(mock.patch.object(runtime.agy, "executable", return_value="agy"))
        self.enterContext(mock.patch.object(external_launch, "selected_model"))
        start = self.enterContext(mock.patch.object(funes, "launch", side_effect=AgentBoxError("memory hook")))
        for agent in config.LAUNCH_AGENTS:
            for name in ("", "lab"):
                with self.subTest(agent=agent, connection=name):
                    with self.assertRaisesRegex(AgentBoxError, "memory hook"):
                        runtime.host_main(agent, [], api_provider=name)
                    self.assertEqual(start.call_args.args, (True, agent))
                    with self.assertRaisesRegex(AgentBoxError, "memory hook"):
                        runtime.runtime_main([agent], runtime.PACKAGE_ROOT, api_provider=name)
                    self.assertEqual(start.call_args.args, (True, agent))

    def test_freehand_launch_recognizes_a_personal_memory_skill_without_reapplying(self):
        """An existing skill should keep ordinary launches out of the first-use installer."""
        self.prepare()
        self.add(paths.FREEHAND_HOME / "skills/ab-memory/SKILL.md")
        with mock.patch.object(runtime, "apply_config") as apply, mock.patch.object(subprocess, "Popen"):
            self.assertEqual(funes.launch(True, "freehand"), [])
            apply.assert_not_called()

    def test_alternate_claude_home_gets_transient_discovery_on_host_and_in_boxes(self):
        project = self.launch_workspace()
        alternate = project / "alternate"
        options = runtime.LaunchOptions(env=[("CLAUDE_CONFIG_DIR", str(alternate))], tmux=False)
        self.enterContext(mock.patch.object(runtime, "load_config", return_value=self.settings))
        self.enterContext(mock.patch.object(project_config, "load", return_value={}))
        self.enterContext(mock.patch.object(personal_config, "current", return_value=({}, [])))
        self.enterContext(mock.patch.object(runtime, "ensure_workspace_image", return_value="fixture"))
        self.enterContext(mock.patch.object(funes, "launch", return_value=[]))
        prompt = "--append-system-prompt"

        def command(args, *, box=False):
            if box:
                with (mock.patch.object(runtime, "launch_in_workspace_container", return_value=0) as start,
                      self.assertRaises(SystemExit) as result):
                    runtime.runtime_main(["claude", *args], runtime.PACKAGE_ROOT, options)
                self.assertEqual(result.exception.code, 0)
                return start.call_args.args[2][1:]
            with mock.patch.object(subprocess, "call", return_value=0) as start:
                self.assertEqual(runtime.host_main("claude", args, options), 0)
            argv = start.call_args.args[0]
            self.assertEqual(start.call_args.kwargs["env"]["CLAUDE_CONFIG_DIR"], str(alternate))
            return argv[argv.index("/bin/claude") + 1:]

        for box in (False, True):
            args = ["-p", "--system-prompt", "chosen", "--", "--help"]
            received = command(args, box=box)
            self.assertEqual(received[:4], [*args[:3], prompt])
            self.assertIn("agent-box funes recall", received[4])
            self.assertEqual(received[5:], args[3:])
            custom = ["--append-system-prompt", "custom", "question"]
            received = command(custom, box=box)
            self.assertEqual(received.count(prompt), 1)
            self.assertTrue(received[1].startswith("custom\n\n"))
            self.assertIn("ab-memory", received[1])
            self.assertEqual(custom[1], "custom")
            for args in (["--version"], ["-V"], ["mcp", "list"], ["--safe-mode"], ["--bare", "-p", "query"]):
                self.assertEqual(command(args, box=box), args)
            with mock.patch.dict(os.environ, {"AGENT_BOX_MANAGED_ROLE": "worker"}):
                self.assertEqual(command([], box=box), [])
            with mock.patch.object(self.settings.host, "claude_skill_links", False):
                self.assertEqual(command([], box=box), [])
            with mock.patch.dict(self.settings.box.env.set, {"CLAUDE_CODE_SIMPLE": "1"}):
                self.assertEqual(command([], box=box), [])
            with mock.patch.object(self.settings.agents, "funes", False):
                self.assertEqual(command([], box=box), [])
        self.assertFalse(alternate.exists())

    def test_claude_preserves_existing_discovery_and_custom_prompt_forms(self):
        args = ["--append-system-prompt-file", "owner.txt", "--append-system-prompt=keep me"]
        profile = {"CLAUDE_CONFIG_DIR": paths.CLAUDE_HOME}
        self.add(paths.CLAUDE_HOME / "skills/ab-memory/SKILL.md")
        self.assertEqual(funes.claude_arguments(args.copy(), profile), args)
        alternate = {"CLAUDE_CONFIG_DIR": self.root / "alternate"}
        received = funes.claude_arguments(args.copy(), alternate)
        self.assertEqual(received[:2], args[:2])
        self.assertTrue(received[2].startswith(args[2]))
        self.assertIn("agent-box funes recall", received[2])
        self.assertEqual(len(received), 3)

    def test_returning_to_an_empty_default_claude_profile_gets_a_hint_until_the_skill_is_linked(self):
        """The package can be current even when apply last ran for an alternate profile."""
        self.add(runtime.AGENT_SKILLS_DIR / "ab-memory/SKILL.md")
        with mock.patch.object(runtime, "CLAUDE_HOME", self.root / "alternate"):
            runtime.claude_skill_links(self.settings)
        with mock.patch.object(paths, "DEFAULT_CLAUDE_HOME", paths.CLAUDE_HOME):
            profile = funes.profile_paths(self.root)
            args = funes.claude_arguments([], profile)
            self.assertEqual(args[0], "--append-system-prompt")
            self.assertIn("agent-box funes recall", args[1])
            self.assertFalse((paths.CLAUDE_HOME / "skills").exists())
            runtime.claude_skill_links(self.settings)
            self.assertEqual(funes.claude_arguments([], profile), [])

    def test_sessions_get_the_switch_and_no_host_memory_path_or_token(self):
        self.prepare()
        self.settings.host.claude_skill_links = False
        self.settings.host.notifications.telegram_token = "unrelated-token"
        for box in (True, False):
            directory = self.root / str(box)
            runtime.sync_tracker_runtime(self.settings, directory, policy=True, container=box)
            snapshot = directory / "config.json"
            self.assertNotIn(str(self.home), snapshot.read_text())
            self.assertNotIn("unrelated-token", snapshot.read_text())
            self.assertEqual("funes_profile" in json.loads(snapshot.read_text()), not box)
            with mock.patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}):
                settings = config.effective_config(include_project=False)
                self.assertTrue(settings.agents.funes)
                self.assertFalse(settings.host.claude_skill_links)
                invalid = json.loads(snapshot.read_text()) | {"funes_profile": "../other"}
                snapshot.write_text(json.dumps(invalid))
                with self.assertRaisesRegex(AgentBoxError, "snapshot"):
                    funes.main(["status"])
