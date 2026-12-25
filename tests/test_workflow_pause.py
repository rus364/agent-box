"""Stopping work preserves Git refs and never decides a task's lifecycle for its owner."""
from pathlib import Path
from unittest.mock import patch

from agent_box import branch_cleanup, git_workflow as gw, workflow, workflow_pause as pause
from agent_box.errors import AgentBoxError
from agent_box.tracker.core import Task
from workflow_fixtures import WorkflowCase, clone, origin_path, accepted_evidence


REAL_RESOLVE = workflow.resolve


class PauseTests(WorkflowCase):
    def setUp(self):
        super().setUp()
        resolver = patch.object(workflow, 'resolve', REAL_RESOLVE)
        resolver.start()
        self.addCleanup(resolver.stop)
        self.config.workflow.sync.policy = 'off'
        self.branch = gw.current_branch(self.root)
        gw.git(self.root, 'commit', '--allow-empty', '-m', 'unfinished work')
        self.head = gw.head_sha(self.root)
        self.origin = origin_path(self.directory.name)
        self.adapter.set_state.side_effect = self.set_state

    def set_state(self, task, state):
        task.state = state
        return task

    def stop(self, *flags, task='1'):
        return self.run_workflow('pause', task, '--reason', 'Independent network unavailable',
                                 '--resume-when', 'A working route can be tested', *flags)

    def test_local_pause_preserves_code_evidence_and_lifecycle(self):
        """Pausing is preservation, even when a dependency is open; it must not defer or block the task."""
        saved = accepted_evidence(self.root, self.task, review={'verdict': 'PASS'})
        self.task.blockers = ['unknown-external-task']
        for state in ('In progress', 'In review', 'Backlog'):
            self.task.state = state
            result = self.stop('--no-push')
            self.assertEqual(result['preservation'], 'local-only')
            self.assertEqual(result['state'], state)
            self.assertEqual(gw.current_branch(self.root), 'main')
            self.assertEqual(gw.local_branch_head(self.root, self.branch), self.head)
        self.assertEqual(workflow.read_evidence(self.root, self.task), saved)
        self.assertEqual(self.task.blockers, ['unknown-external-task'])
        self.assertEqual(self.task.assignees, ['1'])
        self.adapter.set_state.assert_not_called()
        self.adapter.update.assert_not_called()
        self.adapter.relate.assert_not_called()

    def test_inspect_after_pause_names_resume_from_the_base(self):
        """The checkpoint stays on its branch while the ordinary checkout returns to main."""
        self.stop('--no-push')
        self.assertIn('workflow resume 1', self.run_workflow('inspect', '1')['next_step'])
        self.assertEqual(self.run_workflow('resume', '1')['branch'], self.branch)

    def test_explicit_checkpoint_publishes_even_in_local_delivery_mode(self):
        """Checkpoint opt-in is independent of landed-base publication and ignores ambient mirror/tag pushes."""
        self.config.workflow.merge_mode = 'local'
        self.config.workflow.auto_push = False
        gw.git(self.root, 'config', 'remote.origin.mirror', 'true')
        gw.git(self.root, 'config', 'push.followTags', 'true')
        gw.git(self.root, 'tag', '-a', 'private', '-m', 'not part of checkpoint')
        result = self.stop('--push')
        self.assertEqual(result['preservation'], 'remote-verified')
        self.assertEqual(gw.remote_branches(self.root, self.branch)[self.branch], self.head)
        self.assertEqual(gw.git(self.origin, 'tag', '--list'), '')
        self.assertNotEqual(gw.local_branch_head(self.origin, 'main'), self.head)
        self.adapter.set_state.assert_not_called()

    def test_one_pause_can_disable_configured_checkpoint_publication(self):
        """The opt-out must win over persisted policy and not push unrelated unfinished code."""
        self.config.workflow.auto_push = True
        self.stop('--no-push')
        self.assertEqual(gw.remote_branches(self.root, self.branch), {})

    def test_configured_checkpoint_is_honoured_without_a_flag(self):
        """The auto-push policy must reach pause without requiring an explicit flag."""
        self.config.workflow.auto_push = True
        self.assertEqual(self.stop()['preservation'], 'remote-verified')

    def test_dirty_tree_stops_before_any_publication_or_journal(self):
        """Untracked and edited files cannot be silently left behind or committed by pause."""
        (self.root / 'unsaved').write_text('keep me')
        with self.assertRaisesRegex(AgentBoxError, 'clean working tree'):
            self.stop('--push')
        self.assertEqual(gw.current_branch(self.root), self.branch)
        self.assertEqual((self.root / 'unsaved').read_text(), 'keep me')
        self.assertEqual(gw.remote_branches(self.root, self.branch), {})
        self.adapter.comment.assert_not_called()

    def test_foreign_owner_and_ambiguous_branches_are_never_adopted(self):
        """Preserving a task does not authorize taking another person's work or guessing its branch."""
        self.task.assignees = ['someone-else']
        with self.assertRaisesRegex(AgentBoxError, 'assigned only'):
            self.stop('--push')
        self.task.assignees = ['1']
        gw.git(self.root, 'branch', 'ab/1-other')
        with self.assertRaisesRegex(AgentBoxError, 'Several local'):
            self.stop('--push')
        self.adapter.comment.assert_not_called()

    def test_unavailable_origin_refuses_push_but_allows_explicit_local_preservation(self):
        """Offline pause can retain existing local work, but must never report a remote backup."""
        gw.git(self.root, 'remote', 'set-url', 'origin', str(Path(self.directory.name) / 'missing.git'))
        with self.assertRaises(AgentBoxError):
            self.stop('--push')
        self.assertEqual(gw.current_branch(self.root), self.branch)
        result = self.stop('--no-push')
        self.assertEqual(result['preservation'], 'local-only')
        self.assertTrue(result['warnings'])
        self.assertEqual(gw.local_branch_head(self.root, self.branch), self.head)

    def test_default_pause_keeps_local_checkpoint_when_origin_is_unreachable(self):
        """A transport failure must not prevent the automatic pause from journaling local work."""
        self.config.workflow.auto_push = True
        gw.git(self.root, 'remote', 'set-url', 'origin', str(self.origin.with_name('unreachable.git')))
        result = self.stop()
        self.assertEqual(result['preservation'], 'local-only')
        self.assertTrue(any('origin could not be verified' in warning for warning in result['warnings']))
        self.assertEqual(gw.current_branch(self.root), 'main')
        self.adapter.comment.assert_called_once()

    def test_rejected_default_pause_push_keeps_local_checkpoint(self):
        """The same rejected push fails explicit publication and warns on automatic pause."""
        self.config.workflow.auto_push = True
        hook = self.origin / "hooks/pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        with self.assertRaisesRegex(AgentBoxError, "Origin rejected"):
            self.stop("--push")
        self.adapter.comment.assert_not_called()
        result = self.stop()
        self.assertEqual(result["preservation"], "local-only")
        self.assertTrue(any("Origin rejected" in warning for warning in result["warnings"]))
        self.assertEqual(gw.current_branch(self.root), "main")
        self.adapter.comment.assert_called_once()

    def test_rebased_checkpoint_can_resume_with_its_old_tracking_and_live_tips(self):
        """A rebase can resume and replace the previous checkout's own backup with a lease."""
        self.stop('--push')
        gw.git(self.root, 'fetch', 'origin')
        gw.git(self.root, 'commit', '--allow-empty', '-m', 'new base tip')
        gw.git(self.root, 'switch', self.branch)
        gw.git(self.root, 'rebase', 'main')
        rebased = gw.head_sha(self.root)
        self.assertNotEqual(rebased, self.head)
        gw.git(self.root, 'switch', 'main')

        resumed = self.run_workflow('resume', self.task.id)
        self.assertEqual(resumed['task_branch_head'], rebased)
        self.assertEqual(gw.local_branch_head(self.origin, self.branch), self.head)
        self.assertEqual(self.stop('--push')['preservation'], 'remote-verified')
        self.assertEqual(gw.local_branch_head(self.origin, self.branch), rebased)

    def test_resume_uses_live_checkpoint_when_begin_sees_a_stale_tracking_tip(self):
        """Live verification permits resume without changing the cached ref ordinary begin checks."""
        self.stop("--push")
        gw.git(self.root, "commit", "--allow-empty", "-m", "unrelated local base advance")
        stale = gw.head_sha(self.root)
        tracking = f"refs/remotes/origin/{self.branch}"
        gw.git(self.root, "update-ref", tracking, stale)

        with self.assertRaisesRegex(AgentBoxError, "have diverged"):
            self.run_workflow("begin", self.task.id, "--resume")
        result = self.run_workflow("resume", self.task.id)

        self.assertEqual((result["branch"], result["task_branch_head"]), (self.branch, self.head))
        self.assertEqual(gw.local_branch_head(self.origin, self.branch), self.head)
        self.assertEqual(gw.git(self.root, "rev-parse", tracking), stale)

    def test_remote_ahead_or_diverged_is_preserved_without_force(self):
        """An unseen commit from another checkout must stop publication, even if the task is ours."""
        other = clone(self.directory.name)
        gw.git(other, 'switch', '-c', self.branch)
        gw.git(other, 'commit', '--allow-empty', '-m', 'someone continued work')
        remote = gw.head_sha(other)
        gw.git(other, 'push', 'origin', self.branch)
        with self.assertRaisesRegex(AgentBoxError, 'ahead, diverged or not fetched'):
            self.stop('--push')
        self.assertEqual(gw.local_branch_head(self.origin, self.branch), remote)
        self.assertEqual(gw.local_branch_head(self.root, self.branch), self.head)
        self.assertEqual(gw.current_branch(self.root), self.branch)

    def test_push_with_unknown_outcome_can_be_retried_without_overwriting(self):
        """A lost push reply can leave a valid checkpoint; retry reads its real head instead of forcing."""
        push = gw.push_task_heads
        def lost_reply(root, *args, **kwargs):
            push(root, *args, **kwargs)
            raise AgentBoxError('lost push reply')
        with patch.object(gw, 'push_task_heads', side_effect=lost_reply):
            with self.assertRaisesRegex(AgentBoxError, 'push may have succeeded'):
                self.stop('--push')
        self.assertEqual(gw.current_branch(self.root), self.branch)
        self.assertEqual(gw.local_branch_head(self.origin, self.branch), self.head)
        self.assertEqual(self.stop('--push')['preservation'], 'remote-verified')
        self.adapter.set_state.assert_not_called()

    def test_journal_failure_after_switch_keeps_checkpoint_and_allows_retry(self):
        """Tracker failure must not erase work or undo a successful remote checkpoint."""
        self.adapter.comment.side_effect = AgentBoxError('tracker unavailable')
        with self.assertRaisesRegex(AgentBoxError, 'Remote checkpoint was verified'):
            self.stop('--push')
        self.assertEqual(gw.current_branch(self.root), 'main')
        self.assertEqual(gw.local_branch_head(self.origin, self.branch), self.head)
        self.adapter.comment.side_effect = None
        self.assertEqual(self.stop('--push')['preservation'], 'remote-verified')
        self.adapter.set_state.assert_not_called()

    def test_local_head_moving_during_push_stops_the_switch(self):
        """The remote snapshot is not permission to abandon a newer local commit."""
        real_verify = pause.verify_remote
        def moved(*args):
            real_verify(*args)
            gw.git(self.root, 'commit', '--allow-empty', '-m', 'concurrent new work')
        with patch.object(pause, 'verify_remote', side_effect=moved):
            with self.assertRaisesRegex(AgentBoxError, 'moved or disappeared'):
                self.stop('--push')
        self.assertEqual(gw.current_branch(self.root), self.branch)
        self.assertNotEqual(gw.local_branch_head(self.root, self.branch), self.head)
        self.adapter.comment.assert_not_called()

    def test_remote_checkpoint_must_match_after_a_successful_push(self):
        """A push exit code cannot certify a remote branch that changed before verification."""
        push = gw.push_task_heads
        def moved_remote(root, *args, **kwargs):
            push(root, *args, **kwargs)
            gw.git(self.origin, 'update-ref', 'refs/heads/' + self.branch,
                   gw.local_branch_head(self.origin, 'main'))
        with patch.object(gw, 'push_task_heads', side_effect=moved_remote):
            with self.assertRaisesRegex(AgentBoxError, 'checkpoint could not be verified'):
                self.stop('--push')
        self.assertEqual(gw.current_branch(self.root), self.branch)
        self.assertEqual(gw.local_branch_head(self.root, self.branch), self.head)

    def test_occupied_base_refuses_before_publishing(self):
        """Pause must not force another worktree off the base or push before discovering the conflict."""
        gw.git(self.root, 'worktree', 'add', str(Path(self.directory.name) / 'other'), 'main')
        with self.assertRaisesRegex(AgentBoxError, 'occupied'):
            self.stop('--push')
        self.assertEqual(gw.remote_branches(self.root, self.branch), {})
        self.assertEqual(gw.current_branch(self.root), self.branch)

    def test_existing_only_switch_does_not_fall_back_to_a_stale_tracking_ref(self):
        """A disappearing local head must not be replaced with an older cached remote head."""
        gw.git(self.root, 'update-ref', 'refs/remotes/origin/' + self.branch,
               gw.local_branch_head(self.root, 'main'))
        gw.git(self.root, 'switch', 'main')
        gw.git(self.root, 'branch', '-D', self.branch)
        with self.assertRaisesRegex(AgentBoxError, 'disappeared'):
            gw.switch_branch(self.root, self.branch, 'main', resume=True, existing_only=True)
        self.assertEqual(gw.task_branches(self.root, '1'), [])

    def test_paused_unmerged_work_survives_even_an_incorrect_done_cleanup(self):
        """The lifecycle field cannot authorize removing commits that main lacks."""
        self.stop('--no-push')
        self.task.state = 'Done'
        self.config.workflow.merge_mode = 'local'
        self.config.workflow.cleanup_local_branches = True
        result = branch_cleanup._cleanup_branch(self.root, self.config, self.task, retry='land 1 cleanup', base='main')
        self.assertEqual(result['local']['status'], 'error')
        self.assertEqual(gw.local_branch_head(self.root, self.branch), self.head)

    def test_return_to_base_keeps_an_ignored_user_file_the_base_tracks(self):
        """A resumed branch may ignore a path the base tracks; returning must not overwrite the user's copy."""
        gw.git(self.root, 'switch', 'main')
        (self.root / 'local.cfg').write_text('base default')
        gw.git(self.root, 'add', 'local.cfg')
        gw.git(self.root, 'commit', '-m', 'base config')
        gw.git(self.root, 'switch', self.branch)
        (self.root / '.gitignore').write_text('local.cfg\n')
        gw.git(self.root, 'add', '.gitignore')
        gw.git(self.root, 'commit', '-m', 'ignore local config')
        (self.root / 'local.cfg').write_text('mine')
        with self.assertRaisesRegex(AgentBoxError, 'local.cfg'):
            self.stop('--no-push')
        self.assertEqual((self.root / 'local.cfg').read_text(), 'mine')

    def test_unreadable_subtasks_only_warn_about_other_workers(self):
        """The worker scan is advisory; a tracker read failure must not block an otherwise safe checkpoint."""
        gw.git(self.root, 'worktree', 'add', str(Path(self.directory.name) / 'other'), '-b', 'explore', 'main')
        with patch.object(workflow, 'tree', side_effect=AgentBoxError('tracker unavailable')):
            result = self.stop('--no-push')
        self.assertEqual(result['preservation'], 'local-only')
        self.assertTrue(any('tracker unavailable' in warning for warning in result['warnings']))

    def test_resume_with_untracked_work_offers_a_separate_checkout(self):
        """A draft in the base checkout must survive recovery without blocking the isolated retry."""
        self.stop('--no-push')
        draft = self.root / 'draft'
        draft.write_text('keep')
        self.config.workflow.worktrees = True
        with self.assertRaisesRegex(AgentBoxError, 'draft.*workflow resume 1 --worktree'):
            self.run_workflow('resume', '1')
        result = self.run_workflow('resume', '1', '--worktree')
        self.assertEqual(result['branch'], self.branch)
        self.assertEqual(gw.current_branch(self.root), 'main')
        self.assertEqual(draft.read_text(), 'keep')

    def test_resume_keeps_the_same_branch_and_existing_acceptance(self):
        """An unchanged checkpoint retains its evidence; resume itself must not bless a changed scope."""
        saved = accepted_evidence(self.root, self.task, review={'verdict': 'PASS'})
        self.stop('--push')
        result = self.run_workflow('resume', '1')
        self.assertEqual(result['branch'], self.branch)
        self.assertEqual(gw.head_sha(self.root), self.head)
        self.assertEqual(workflow.read_evidence(self.root, self.task), saved)

    def test_local_child_resumes_online_without_a_recorded_default(self):
        """A fetched checkout can preserve an existing child against its actual parent branch."""
        self.config.workflow.merge_mode = "local"
        child = Task("2", "1", "Child", state="In progress", assignees=["1"], parent="1")
        self.task.children = ["2"]
        self.adapter.get.side_effect = {"1": self.task, "2": child}.__getitem__
        gw.git(self.root, "switch", "-c", "ab/2-child")
        gw.git(self.root, "commit", "--allow-empty", "-m", "child work")
        child_head = gw.head_sha(self.root)
        gw.git(self.root, "switch", "main")
        gw.git(self.root, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        result = self.run_workflow("resume", child.id)
        self.assertEqual((result["base"], result["integration_target"]), ("main", self.branch))
        self.assertEqual((result["branch"], gw.head_sha(self.root)), ("ab/2-child", child_head))
        self.assertEqual(gw._run(["git", "symbolic-ref", "-q", "refs/remotes/origin/HEAD"], self.root).stdout, "")

    def test_local_resume_prefers_the_recorded_base_when_the_live_default_changes(self):
        """Live branch discovery still protects task refs while the local checkout uses its selected base."""
        self.config.workflow.merge_mode = "local"
        self.stop("--no-push")
        gw.git(self.origin, "branch", "trunk", "main")
        gw.git(self.origin, "symbolic-ref", "HEAD", "refs/heads/trunk")
        result = self.run_workflow("resume", self.task.id)
        self.assertEqual((result["base"], result["branch"]), ("main", self.branch))

    def test_resume_adopts_a_live_remote_branch_in_a_fresh_clone(self):
        """A checkpoint is useful on another machine without a preexisting tracking ref."""
        self.stop('--push')
        other = clone(self.directory.name)
        gw.git(other, 'update-ref', '-d', 'refs/remotes/origin/' + self.branch)
        result = pause.resume(other, self.adapter, self.task)
        self.assertEqual(result['branch'], self.branch)
        self.assertEqual(gw.head_sha(other), self.head)

    def test_single_task_branch_clone_resumes_without_the_default_commit(self):
        """The default ref is needed to compare work, while either resume can use the existing task head."""
        gw.git(self.root, 'push', 'origin', self.branch)
        gw.git(self.root, 'switch', 'main')
        gw.git(self.root, 'commit', '--allow-empty', '-m', 'unfetched default work')
        default_tip = gw.head_sha(self.root)
        gw.git(self.root, 'push', 'origin', 'main')
        other = Path(self.directory.name) / 'single-task'
        gw.git(self.root, 'clone', '--single-branch', '--branch', self.branch, self.origin.as_uri(), other)
        refs = gw.git(other, 'show-ref')
        with patch.object(workflow, 'repository_root', return_value=other):
            preview = self.run_workflow('inspect', self.task.id)
            self.assertEqual((preview['base'], preview['integration_target']), ('main', 'main'))
            self.assertEqual(preview['task_branch_head'], self.head)
            self.assertIsNone(preview['integration_target_head'])
            self.assertIsNone(preview['scope'])
            self.assertIsNone(preview['branch_start'])
            self.assertFalse(preview['acceptance']['available'])
            self.assertIn('default branch main', preview['next_step'])
            self.assertIn('diff and acceptance', preview['next_step'])
            for args in (('begin', self.task.id, '--resume'), ('resume', self.task.id)):
                with self.subTest(args=args):
                    result = self.run_workflow(*args)
                    self.assertEqual(result['task_branch_head'], self.head)
                    self.assertIsNone(result['branch_start'])
        self.assertEqual(gw.git(other, 'show-ref'), refs)
        self.assertEqual(gw.branch_refs(other, 'main'), [])
        self.assertFalse(gw._has_commit(other, default_tip))

    def test_resume_never_recreates_a_lost_branch_from_main(self):
        """Missing work must be recovered explicitly, not replaced by an empty branch with a familiar name."""
        gw.git(self.root, 'switch', 'main')
        gw.git(self.root, 'branch', '-D', self.branch)
        with self.assertRaisesRegex(AgentBoxError, 'missing or ambiguous'):
            self.run_workflow('resume', '1')
        self.assertEqual(gw.task_branches(self.root, '1'), [])
        self.adapter.set_state.assert_not_called()

    def test_stale_tracking_ref_cannot_resurrect_a_deleted_checkpoint(self):
        """A cached origin ref is not proof that the expected remote work still exists."""
        self.stop('--push')
        gw.git(self.root, 'update-ref', 'refs/remotes/origin/' + self.branch, self.head)
        gw.git(self.root, 'branch', '-D', self.branch)
        gw.git(self.origin, 'update-ref', '-d', 'refs/heads/' + self.branch)
        with self.assertRaisesRegex(AgentBoxError, 'stale tracking'):
            self.run_workflow('resume', '1')
        self.assertEqual(gw.current_branch(self.root), 'main')

    def test_backlog_resume_starts_the_task_and_says_so(self):
        """Naming the task is the decision to continue it, so a separate move to Ready added nothing."""
        self.task.state = 'Backlog'
        self.assertIn('ask them first', self.stop('--no-push')['next'])
        self.adapter.update.side_effect = lambda task, fields: task
        result = self.run_workflow('resume', '1')
        self.assertEqual(self.task.state, 'In progress')
        self.assertEqual(gw.current_branch(self.root), self.branch)
        self.assertIn('Task 1 was started from Backlog', result['warnings'])

    def test_child_checkpoint_preserves_both_child_and_parent_refs(self):
        """A child checkpoint needs its parent's name as well as the objects in child history."""
        child = Task('2', '1', 'Child', parent='1', state='In progress', assignees=['1'])
        tasks = {'1': self.task, '2': child}
        self.adapter.get.side_effect = tasks.__getitem__
        gw.git(self.root, 'switch', '-c', 'ab/2-child')
        gw.git(self.root, 'commit', '--allow-empty', '-m', 'unfinished child')
        head = gw.head_sha(self.root)
        result = self.stop('--push', task='2')
        self.assertEqual(len(result['branches']), 2)
        self.assertEqual(gw.local_branch_head(self.origin, self.branch), self.head)
        self.assertEqual(gw.local_branch_head(self.origin, 'ab/2-child'), head)
        resumed = self.run_workflow('resume', '2')
        self.assertEqual(resumed['branch'], 'ab/2-child')
        self.assertEqual(gw.head_sha(self.root), head)



