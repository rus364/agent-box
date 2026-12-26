"""A failed adoption leaves source data usable and never needs destructive undo."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_box.errors import AgentBoxError
from agent_box.repo_binding import Binding, BINDING_FILE
from agent_box.tracker import adoption, cli
from agent_box.tracker import vikunja_api as api
from agent_box.tracker.core import TrackerError
from agent_box.tracker.vikunja import VikunjaAdapter
from tracker_fixtures import NativeClient


class StagingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.receipt = self.root / 'operation.json'
        self.client = NativeClient()
        self.source = copy.deepcopy(self.client.tasks)
        def make(binding=None, provider=None):
            return VikunjaAdapter('https://tracker.example', 'token', binding, self.client)
        self.make = make
        self.addCleanup(patch.stopall)
        patch.object(adoption, 'make_adapter', side_effect=make).start()
        # The suite may itself run inside a box; receipts in the temporary repository are host behaviour.
        patch.object(adoption, 'in_container', return_value=False).start()
        from agent_box.config import Config, TrackerConnection
        config = Config(); config.tracker.provider = 'vikunja'
        config.tracker.connections['vikunja'] = TrackerConnection('https://tracker.example', 'token')
        patch('agent_box.config.effective_config', return_value=config).start()
        patch.object(cli, 'effective_config', return_value=config).start()

    def clone(self):
        return adoption.start(self.root, '1', self.receipt, apply=True)

    def test_board_plans_are_scoped_to_one_staging_project_without_card_discovery(self):
        """The shared planner must not provide a source-write shortcut through adopt boards."""
        from agent_box.tracker import vikunja_board
        from agent_box.tracker.core import STATES
        cloned = self.clone()
        target = cloned['project']
        source_boards = copy.deepcopy(self.client.boards[1])
        tasks = copy.deepcopy(self.client.tasks)
        self.client.writes.clear()
        self.client.reads.clear()
        mapping_path = self.root / 'mapping.json'
        plan_path = self.root / 'board-plan.json'
        mapping_path.write_text(json.dumps(dict(zip(STATES, range(int(target) * 100, int(target) * 100 + 5)))))

        def boards(*flags):
            with patch.object(cli, 'repository_root', return_value=self.root):
                return cli.dispatch(cli.parser().parse_args(['adopt', 'boards', '--receipt', str(self.receipt), *flags]))

        observed = boards()
        self.assertEqual(self.client.reads.count('/projects'), 1)
        self.assertEqual({row['project'] for row in observed}, set(cloned['projects'].values()))
        plan = boards('--project', target, '--mapping', str(mapping_path))
        plan_path.write_text(json.dumps(plan))
        self.assertEqual(boards('--project', target, '--plan', str(plan_path))['status'], 'preview')
        self.assertEqual(self.client.writes, [])
        self.assertFalse(any('/tasks' in path for path in self.client.reads))
        with self.assertRaisesRegex(TrackerError, 'outside staging'):
            boards('--project', '1', '--plan', str(plan_path), '--apply')
        source_plan = vikunja_board.build(self.make(), '1', dict(zip(STATES, range(100, 105))))
        plan_path.write_text(json.dumps(source_plan))
        with self.assertRaisesRegex(TrackerError, 'another provider, server or project'):
            boards('--project', target, '--plan', str(plan_path), '--apply')
        with self.assertRaises(TrackerError):
            boards('--apply')
        self.assertEqual(self.client.writes, [])
        plan_path.write_text(json.dumps(plan))
        self.assertTrue(boards('--project', target, '--plan', str(plan_path), '--apply')['applied'])
        self.assertEqual(self.client.boards[1], source_boards)
        self.assertEqual(self.client.tasks, tasks)
        self.assertFalse((self.root / BINDING_FILE).exists())

        bucket = plan['mapping']['Backlog']
        sample = boards('--project', target, '--sample', bucket, '--limit', '1')
        self.assertLessEqual(len(sample['tasks']), 1)
        with self.assertRaisesRegex(TrackerError, 'outside the selected board'):
            boards('--project', target, '--sample', '100')

    def test_launch_only_project_config_survives_public_adoption_and_cutover(self):
        """Adoption can bind a launch-configured repository without discarding its policy."""
        path = self.root / BINDING_FILE
        overrides = {'version': 2, 'box': {'browser': {'enabled': True}}, 'workflow': {'auto_push': False}}
        path.write_text(json.dumps(overrides))
        report = self.clone()
        self.assertEqual(json.loads(path.read_text()), overrides)
        self.assertIsNone(json.loads(self.receipt.read_text())['previous_binding'])
        self.assertEqual(adoption.staging_context(self.receipt, self.root)[1].project, report['project'])
        self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])
        result = json.loads(path.read_text())
        self.assertEqual(result['box'], overrides['box'])
        self.assertEqual(result['workflow'], overrides['workflow'])
        self.assertEqual(Binding.load(self.root).project, report['project'])

    def test_adoption_rejects_invalid_project_config_before_clone_writes(self):
        """Launch-only support must not hide malformed files or an attempted incomplete binding."""
        path = self.root / BINDING_FILE
        for content in ('{', '{"box": {"browser": {"enabled":1}}}', '{"tracker":{"project":"1"}}'):
            with self.subTest(content=content):
                path.write_text(content)
                with self.assertRaises(AgentBoxError):
                    self.clone()
                self.assertFalse(self.receipt.exists())
                self.assertEqual(self.client.writes, [])
        path.unlink()
        path.symlink_to(self.root / 'missing.json')
        with self.assertRaisesRegex(AgentBoxError, 'symlink'):
            self.clone()
        self.assertFalse(self.receipt.exists())
        self.assertEqual(self.client.writes, [])

    def test_native_tree_clone_preserves_source_and_repairs_only_staging_edges_and_assignments(self):
        """Inspect each source once before duplication and again to verify the new copies."""
        scans = []
        paginate = self.client.paginate

        def pages(path, params=None):
            if path == '/tasks':
                scans.append((self.client.duplicates, params['filter']))
            return paginate(path, params)

        with patch.object(self.client, 'paginate', pages):
            report = self.clone()
        for source in ('1', '2'):
            self.assertEqual([count for count, query in scans if query == 'project_id in ' + source], [0, 2])
        self.assertEqual(self.client.duplicates, 2)
        self.assertFalse((self.root / BINDING_FILE).exists())
        for ident, original in self.source.items():
            self.assertEqual(self.client.tasks[ident], original)
        copies = report['projects']
        root_copy = int(copies['1']); child_copy = int(copies['2'])
        self.assertEqual(self.client.get(f'/projects/{child_copy}')['parent_project_id'], root_copy)
        first = next(t for t in self.client.tasks.values() if t['project_id'] == root_copy)
        second = next(t for t in self.client.tasks.values() if t['project_id'] == child_copy)
        self.assertEqual(first['assignees'], [{'id': 7}])
        self.assertEqual(first['related_tasks']['blocking'], [{'id': second['id']}])
        self.assertTrue(all(body['duplicate_shares'] for path, body in self.client.writes if path.endswith('/duplicate')))
        self.assertEqual(adoption.start(self.root, '1', self.receipt, apply=True)['project'], str(root_copy))
        self.assertEqual(self.client.duplicates, 2)

    def test_a_separate_apply_rechecks_the_source_after_preview(self):
        """An archived project must be refused before the first duplicate, even on the same adapter."""
        adapter = self.make()
        args = ('1', 'Staging', {'projects': {}}, lambda _: None)
        adapter.clone_project_tree(*args)
        self.client.projects[0]['is_archived'] = True
        with self.assertRaisesRegex(TrackerError, 'unarchived'):
            adapter.clone_project_tree(*args, apply=True)
        self.assertFalse(self.client.writes)

    def test_a_lost_duplicate_response_is_never_retried_automatically(self):
        self.client.lose_response = True
        with self.assertRaisesRegex(TrackerError, 'lost response'):
            self.clone()
        with self.assertRaisesRegex(TrackerError, 'uncertain result'):
            self.clone()
        self.assertEqual(self.client.duplicates, 1)
        self.assertEqual(json.loads(self.receipt.read_text())['clone']['pending'], '1')
        self.assertEqual(self.client.get('/projects/1')['title'], 'Root')

    def test_saved_project_ids_do_not_hide_an_interrupted_relation_copy(self):
        """All projects may exist while a post-duplicate repair is still unfinished."""
        post = self.client.post
        def fail_relation(path, body):
            if path.endswith('/relations'):
                raise TrackerError('relation write interrupted', 'transport')
            return post(path, body)
        with patch.object(self.client, 'post', side_effect=fail_relation):
            with self.assertRaisesRegex(TrackerError, 'relation write interrupted'):
                self.clone()
        report = adoption.cutover(self.root, self.receipt)
        self.assertFalse(report['ok'])
        self.assertTrue(any('missing source relation' in error for error in report['errors']))
        self.clone()
        self.assertEqual(self.client.duplicates, 2)
        self.assertTrue(adoption.cutover(self.root, self.receipt)['ok'])

    def test_cutover_audits_tasks_even_in_unmapped_staging_projects(self):
        """Copy checks cannot stand in for an audit of a larger tree."""
        copied = self.clone()
        outside = next(p for p in self.client.projects if p['id'] == 9)
        outside['parent_project_id'] = int(copied['project'])
        preview = adoption.cutover(self.root, self.receipt)
        self.assertFalse(preview['ok'])
        self.assertIn('7', {task['id'] for task in preview['audit']['tasks']})

    def staging_relation(self, base, kind, other, remove=False):
        context = adoption.staging_context(self.receipt, self.root)
        args = ['--adoption', str(self.receipt), 'relation', str(base), kind, str(other)]
        if remove:
            args.append('--remove')
        with patch.object(cli, 'context', return_value=context):
            return cli.dispatch(cli.parser().parse_args(args))

    def cloned_endpoints(self):
        report = self.clone()
        return [next(t['id'] for t in self.client.tasks.values() if t['project_id'] == int(report['projects'][p]))
                for p in ('1', '2')]

    def test_intentional_inverse_relation_removal_can_cut_over_without_touching_source(self):
        """An evidenced correction must not be mistaken for an incomplete native copy."""
        first, second = self.cloned_endpoints()
        self.client.reads.clear()
        self.staging_relation(second, 'blocked-by', first, True)
        reads = [path.split("?")[0] for path in self.client.reads if path.startswith("/tasks/")]
        self.assertEqual(reads, [f"/tasks/{second}", f"/tasks/{first}", f"/tasks/{second}"])
        self.assertEqual(json.loads(self.receipt.read_text())['clone']['relation_removals'],
                         [[str(first), 'blocks', str(second)]])
        preview = adoption.cutover(self.root, self.receipt)
        self.assertTrue(preview['ok'])
        self.assertEqual(preview['clone']['relation_removals'],
                         [[str(first), 'blocks', str(second)]])
        self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])
        for ident, original in self.source.items():
            self.assertEqual(self.client.tasks[ident], original)

    def test_lost_relation_delete_response_can_resume_from_recorded_intent(self):
        """The server may commit before transport fails; retry must not lose intent."""
        first, second = self.cloned_endpoints()
        delete = self.client.delete
        def lose_response(path):
            delete(path)
            raise TrackerError('Lost delete response', 'transport')
        with patch.object(self.client, 'delete', side_effect=lose_response):
            with self.assertRaises(TrackerError):
                self.staging_relation(first, 'blocks', second, True)
        writes = list(self.client.writes)
        self.staging_relation(second, 'blocked-by', first, True)
        self.assertEqual(self.client.writes, writes)
        self.assertTrue(adoption.cutover(self.root, self.receipt)['ok'])
        with self.assertRaisesRegex(TrackerError, 'do not rerun clone'):
            self.clone()

    def test_readding_relation_clears_exception_and_unexplained_loss_blocks_again(self):
        """A past correction cannot waive preservation of a subsequently restored edge."""
        first, second = self.cloned_endpoints()
        self.staging_relation(first, 'blocks', second, True)
        self.staging_relation(second, 'blocked-by', first)
        self.assertEqual(json.loads(self.receipt.read_text())['clone']['relation_removals'], [])
        self.client.delete(f'/tasks/{first}/relations/blocking/{second}')
        report = adoption.cutover(self.root, self.receipt)
        self.assertFalse(report['ok'])
        self.assertTrue(any('missing source relation' in e for e in report['errors']))

    def test_removal_exception_does_not_cover_another_relation_kind(self):
        """An intended blocker correction cannot hide loss of a separate related edge."""
        self.client.tasks[5]['related_tasks']['related'] = [{'id': 6}]
        self.client.tasks[6]['related_tasks']['related'] = [{'id': 5}]
        first, second = self.cloned_endpoints()
        self.staging_relation(first, 'blocks', second, True)
        self.client.delete(f'/tasks/{first}/relations/related/{second}')
        report = adoption.cutover(self.root, self.receipt)
        self.assertFalse(report['ok'])
        self.assertTrue(any('missing source relation 5 related 6' in e for e in report['errors']))

    def test_relation_write_must_be_visible_before_success_is_reported(self):
        """An API success response alone cannot prove the requested correction happened."""
        first, second = self.cloned_endpoints()
        with patch.object(self.client, 'delete', return_value={}):
            with self.assertRaisesRegex(TrackerError, 'not confirmed'):
                self.staging_relation(first, 'blocks', second, True)
        self.assertIn({'id': second}, self.client.tasks[first]['related_tasks']['blocking'])

    def test_failed_receipt_save_prevents_relation_mutation(self):
        """An unrecorded deletion would be indistinguishable from copy data loss."""
        first, second = self.cloned_endpoints()
        before = list(self.client.writes)
        with patch.object(adoption, 'save', side_effect=OSError('Read-only receipt')):
            with self.assertRaises(OSError):
                self.staging_relation(first, 'blocks', second, True)
        self.assertEqual(self.client.writes, before)
        self.assertTrue(adoption.cutover(self.root, self.receipt)['ok'])

    def test_external_removal_cannot_record_an_internal_preservation_exception(self):
        """Adoption's explicit edge repair does not widen the staging mutation scope."""
        first, _ = self.cloned_endpoints()
        before = self.receipt.read_bytes()
        for base, other in ((5, first), (first, 7)):
            with self.assertRaisesRegex(TrackerError, 'staging'):
                self.staging_relation(base, 'related', other, True)
        self.assertEqual(self.receipt.read_bytes(), before)

    def test_cutover_resumes_after_each_remote_write_and_binding_failure(self):
        for failure in (1, 2, 3):
            with self.subTest(failure=failure):
                # Each subcase starts with a fresh provider and no repository binding.
                self.client = NativeClient()
                self.receipt.unlink(missing_ok=True)
                (self.root / BINDING_FILE).unlink(missing_ok=True)
                report = self.clone(); target = report['project']
                original_rename = VikunjaAdapter.rename_project
                count = 0
                def rename(instance, ident, title):
                    nonlocal count
                    result = original_rename(instance, ident, title); count += 1
                    if count == failure: raise OSError('interrupted after rename')
                    return result
                with patch.object(VikunjaAdapter, 'rename_project', rename), patch.object(
                        adoption, 'write_binding', side_effect=OSError('binding write interrupted')):
                    with self.assertRaises(OSError):
                        adoption.cutover(self.root, self.receipt, True)
                self.assertFalse((self.root / BINDING_FILE).exists())
                self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])
                self.assertEqual(Binding.load(self.root).project, target)
                self.assertEqual(self.client.get('/projects/1')['title'], 'Root — backup 1')
                self.assertEqual(self.client.get(f'/projects/{target}')['title'], 'Root')
                before = len(self.client.writes)
                self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])
                self.assertEqual(len(self.client.writes), before)

    def test_external_related_is_copied_with_its_inverse_and_does_not_block_cutover(self):
        self.client.tasks[5]['related_tasks']['related'] = [{'id': 7}]
        original = copy.deepcopy(self.client.tasks[5])
        self.clone()
        result = adoption.cutover(self.root, self.receipt)
        self.assertTrue(result['ok'])
        self.assertEqual(result['clone']['external_relations'][0]['status'], 'preserved')
        self.assertIn({'id': 8}, self.client.tasks[7]['related_tasks']['related'])
        self.assertEqual(self.client.tasks[5], original)
        self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])
        before = len(self.client.writes)
        repeated = adoption.cutover(self.root, self.receipt, True)
        self.assertEqual(repeated['clone']['external_relations'][0]['status'], 'preserved')
        self.assertEqual(len(self.client.writes), before)

    def test_all_external_kinds_have_an_explicit_policy_without_changing_source(self):
        """Metadata and incoming blockers copy; external ownership and provenance need people."""
        kinds = api.RELATION_KINDS | {'future-kind'}
        for kind in kinds:
            self.client.tasks[5]['related_tasks'][kind] = [{'id': 7}]
        original = copy.deepcopy(self.client.tasks[5])
        preview = adoption.start(self.root, '1', self.receipt)
        self.assertEqual(self.client.writes, [])
        self.assertFalse(self.receipt.exists())
        self.assertEqual(len(preview['external_relations']), len(kinds))
        report = self.clone()
        rows = {row['kind']: row for row in report['external_relations']}
        safe = {'related', 'duplicateof', 'duplicates', 'precedes', 'follows', 'blocked'}
        for kind in kinds:
            self.assertEqual(rows[kind]['status'], 'preserved' if kind in safe else 'skipped')
        self.assertIn('warning', rows['blocked'])
        self.assertEqual(self.client.tasks[5], original)
        self.assertEqual(len(self.client.journal[8]), len(kinds - safe))
        self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])
        self.assertEqual(len(self.client.journal[8]), len(kinds - safe))

    def test_external_lower_id_is_written_from_staging_with_the_correct_inverse(self):
        """Canonical edge order must never select the external task as the write endpoint."""
        self.client.tasks[3] = self.client.tasks.pop(7)
        self.client.tasks[3]['id'] = 3
        self.client.tasks[5]['related_tasks']['blocked'] = [{'id': 3}]
        post = self.client.post

        def write(path, body):
            if path.endswith('/relations') and body['other_task_id'] == 3:
                self.client.reads.clear()
            return post(path, body)

        with patch.object(self.client, 'post', side_effect=write):
            report = self.clone()
        row, = report['external_relations']
        self.assertEqual((row['task'], row['other'], row['kind'], row['status']),
                         ('5', '3', 'blocked', 'preserved'))
        self.assertFalse(any(path.startswith('/tasks/3/') for path, _ in self.client.writes))
        self.assertIn({'id': int(row['staging'])}, self.client.tasks[3]['related_tasks']['blocking'])
        # The expanded confirmation already shows whether the external blocker was copied.
        self.assertEqual(sum(path.split('?')[0] == f"/tasks/{row['staging']}" for path in self.client.reads), 1)

    def test_existing_unsafe_relations_keep_their_policy_and_type_specific_explanation(self):
        """Presence proves an edge exists, never that its external impact was approved."""
        kinds = {'parenttask', 'subtask', 'blocking', 'copiedfrom', 'copiedto', 'future-kind'}
        for kind in kinds:
            self.client.tasks[5]['related_tasks'][kind] = [{'id': 7}]
        rows = self.clone()['external_relations']
        for kind in kinds:
            self.client.tasks[8]['related_tasks'][kind] = [{'id': 7}]
        before = copy.deepcopy(self.client.tasks)
        adapter = self.make()
        for apply in (False, True):
            for row in adapter.preserve_external_relations(rows, apply):
                with self.subTest(kind=row['kind'], apply=apply):
                    self.assertEqual(row['status'], 'manual')
                    self.assertTrue(row['warning'])
        self.assertEqual(self.client.tasks, before)
        comments = [item['comment'] for item in self.client.journal[8]]
        self.assertTrue(any('non-hierarchical relation' in text for text in comments))
        self.assertTrue(any('impact on the external workflow' in text for text in comments))
        self.assertTrue(any('historical provenance' in text for text in comments))
        self.assertFalse(any('add the relation manually' in text for text in comments))
        self.assertTrue(any('already present on staging' in text for text in comments))

    def test_manual_outgoing_blocker_remains_visible_after_cutover(self):
        self.client.tasks[5]['related_tasks']['blocking'].append({'id': 7})
        self.clone()
        self.client.post('/tasks/8/relations', {'other_task_id': 7, 'relation_kind': 'blocking'})
        before = copy.deepcopy(self.client.tasks)
        result = adoption.cutover(self.root, self.receipt, True)
        row, = result['clone']['external_relations']
        self.assertTrue(result['complete'])
        self.assertEqual(row['status'], 'manual')
        self.assertIn("external task's workflow", row['warning'])
        self.assertEqual(self.client.tasks, before)
        self.assertEqual(adoption.cutover(self.root, self.receipt)['clone']['external_relations'], [row])

    def test_manual_external_subtask_blocks_cutover_even_when_only_parent_is_in_scope(self):
        self.client.tasks[5]['related_tasks']['subtask'] = [{'id': 7}]
        self.clone()
        self.client.post('/tasks/8/relations', {'other_task_id': 7, 'relation_kind': 'subtask'})
        before = copy.deepcopy(self.client.tasks)
        result = adoption.cutover(self.root, self.receipt)
        self.assertFalse(result['ok'])
        self.assertEqual(result['clone']['external_relations'][0]['status'], 'manual')
        self.assertIn('split-child', {error['code'] for error in result['audit']['errors']})
        with self.assertRaisesRegex(TrackerError, 'structural errors'):
            adoption.cutover(self.root, self.receipt, True)
        self.assertEqual(self.client.tasks, before)
        self.assertEqual(self.client.get('/projects/1')['title'], 'Root')
        self.assertFalse((self.root / BINDING_FILE).exists())

    def test_denied_external_access_is_a_journal_warning_and_cutover_can_retry(self):
        self.client.tasks[5]['related_tasks']['related'] = [{'id': 7}]
        get = self.client.get
        def deny(path):
            if path == '/tasks/7':
                raise api.APIError(403, 'No access to external project')
            return get(path)
        with patch.object(self.client, 'get', side_effect=deny):
            row, = self.clone()['external_relations']
            self.assertIn('403', row['warning'])
            self.assertIn('Check access', self.client.journal[8][0]['comment'])
            self.assertTrue(adoption.cutover(self.root, self.receipt)['ok'])
        result = adoption.cutover(self.root, self.receipt, True)
        self.assertEqual(result['clone']['external_relations'][0]['status'], 'preserved')
        self.assertEqual(len(self.client.journal[8]), 1)

    def test_denied_relation_and_comment_are_reported_without_requiring_external_write_access(self):
        self.client.tasks[5]['related_tasks']['related'] = [{'id': 7}]
        post = self.client.post
        def deny(path, body):
            if path.startswith('/tasks/8/comments') or path.endswith('/relations') and body['other_task_id'] == 7:
                raise api.APIError(403, 'Operation denied')
            return post(path, body)
        with patch.object(self.client, 'post', side_effect=deny):
            row, = self.clone()['external_relations']
            self.assertIn('403', row['warning'])
            self.assertIn('403', row['comment_warning'])
            result = adoption.cutover(self.root, self.receipt, True)
            self.assertTrue(result['complete'])
            self.assertIn('comment_warning', result['clone']['external_relations'][0])
        before = len(self.client.writes)
        repeated = adoption.cutover(self.root, self.receipt)
        row, = repeated['clone']['external_relations']
        self.assertTrue(row['warning'])
        # A current graph report cannot reconstruct the previous POST failure.
        self.assertNotIn('comment_warning', row)
        self.assertEqual(len(self.client.writes), before)

    def test_a_lost_external_relation_response_is_confirmed_without_another_post(self):
        self.client.tasks[5]['related_tasks']['related'] = [{'id': 7}]
        post = self.client.post
        def lose(path, body):
            result = post(path, body)
            if path.endswith('/relations') and body['other_task_id'] == 7:
                raise api.APIError(0, 'Response lost')
            return result
        with patch.object(self.client, 'post', side_effect=lose):
            self.assertEqual(self.clone()['external_relations'][0]['status'], 'preserved')
        self.assertEqual(self.client.journal, {})
        adoption.cutover(self.root, self.receipt, True)
        writes = [path for path, body in self.client.writes
                  if path.endswith('/relations') and body['other_task_id'] == 7]
        self.assertEqual(len(writes), 1)

    def test_unreachable_transitive_blocker_warns_without_copying_an_unverified_edge(self):
        """An external dependency check is best effort even when the direct task is readable."""
        self.client.tasks[5]['related_tasks']['blocked'] = [{'id': 7}]
        self.client.tasks[7]['related_tasks']['blocked'] = [{'id': 99}]
        get = self.client.get

        def offline(path):
            if path.split('?')[0] == '/tasks/99':
                raise api.APIError(503, 'Unavailable')
            return get(path)

        with patch.object(self.client, 'get', side_effect=offline):
            row, = self.clone()['external_relations']
        self.assertIn('cannot be verified', row['warning'])
        self.assertNotIn('blocked', self.client.tasks[8]['related_tasks'])

    def test_an_external_dependency_cycle_is_skipped_and_comment_text_cannot_resolve_it(self):
        self.clone()
        self.client.tasks[5]['related_tasks']['blocked'] = [{'id': 7}]
        self.client.tasks[7]['related_tasks']['blocked'] = [{'id': 8}]
        result = adoption.cutover(self.root, self.receipt, True)
        row, = result['clone']['external_relations']
        self.assertIn('cycle', row['warning'])
        self.assertTrue(result['complete'])
        self.client.journal[8][0]['comment'] = 'Resolved, everything is fine.'
        row, = adoption.cutover(self.root, self.receipt)['clone']['external_relations']
        self.assertIn('cycle', row['warning'])

    def test_global_api_failure_still_prevents_cutover(self):
        self.clone()
        with patch.object(self.client, 'get', side_effect=api.APIError(503, 'Unavailable')):
            with self.assertRaises(api.APIError):
                adoption.cutover(self.root, self.receipt, True)
        self.assertFalse((self.root / BINDING_FILE).exists())

    def test_an_outage_after_relation_write_is_not_reported_as_successful_cutover(self):
        """Uncertain writes require a readable staging task before any root rename."""
        self.clone()
        self.client.tasks[5]['related_tasks']['related'] = [{'id': 7}]
        get, post, unavailable = self.client.get, self.client.post, False
        def fail_get(path):
            if unavailable:
                raise api.APIError(503, 'Provider unavailable')
            return get(path)
        def fail_post(path, body):
            nonlocal unavailable
            result = post(path, body)
            if path.endswith('/relations'):
                unavailable = True
                raise api.APIError(0, 'Response lost')
            return result
        with patch.object(self.client, 'get', side_effect=fail_get), patch.object(self.client, 'post', side_effect=fail_post):
            with self.assertRaises(api.APIError):
                adoption.cutover(self.root, self.receipt, True)
        self.assertEqual(self.client.get('/projects/1')['title'], 'Root')
        self.assertFalse((self.root / BINDING_FILE).exists())
        self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])

    def test_a_lost_journal_response_does_not_duplicate_the_explanation_on_resume(self):
        self.client.tasks[5]['related_tasks']['parenttask'] = [{'id': 7}]
        post = self.client.post
        def lose(path, body):
            result = post(path, body)
            if '/comments' in path:
                raise api.APIError(0, 'Response lost')
            return result
        with patch.object(self.client, 'post', side_effect=lose):
            self.assertIn('comment_warning', self.clone()['external_relations'][0])
        # Markdown rendering may append a newline; this is still the same journal entry.
        self.client.journal[8][0]['comment'] += '\n'
        result = adoption.cutover(self.root, self.receipt, True)
        self.assertTrue(result['complete'])
        self.assertEqual(len(self.client.journal[8]), 1)
        self.assertEqual(result['clone']['external_relations'][0]['status'], 'skipped')

    def test_staging_cli_refuses_source_mutations_and_external_relations(self):
        result = self.clone()
        patch.object(cli, 'repository_root', return_value=self.root).start()
        for argv in (['update', '5', '--title', 'wrong'], ['relation', '8', 'related', '7']):
            with self.subTest(argv=argv), self.assertRaisesRegex(TrackerError, 'staging'):
                cli.dispatch(cli.parser().parse_args(['--adoption', str(self.receipt), *argv]))
        self.assertEqual(self.client.tasks[5], self.source[5])
        instance, binding, _ = adoption.staging_context(self.receipt, self.root)
        self.assertEqual(binding.project, result['project'])
        self.assertEqual(instance.get('8').state, 'Backlog')
        self.assertFalse((self.root / BINDING_FILE).exists())

    def test_conflicting_project_settings_stop_cutover_before_renaming_source(self):
        """The new binding must be writable before either tracker project changes name."""
        self.clone()
        cli.effective_config().box.network.mode = "host"
        path = self.root / BINDING_FILE
        path.write_text(json.dumps({"version": 2, "box": {"network": {"ports": ["8080:80"]}}}))
        with self.assertRaisesRegex(AgentBoxError, "host network"):
            adoption.cutover(self.root, self.receipt, True)
        self.assertEqual(self.client.get("/projects/1")["title"], "Root")
        self.assertFalse((self.root / "AGENTS.md").exists())

    def test_a_changed_binding_or_edited_instruction_block_stops_before_renaming_source(self):
        self.clone()
        (self.root / 'AGENTS.md').write_text('<!-- BEGIN AGENT-BOX workflow broken -->\n')
        with self.assertRaises(Exception):
            adoption.cutover(self.root, self.receipt, True)
        self.assertEqual(self.client.get('/projects/1')['title'], 'Root')
        (self.root / 'AGENTS.md').unlink()
        from agent_box.repo_binding import write_binding
        write_binding(self.root, Binding('vikunja', 'https://tracker.example', '9'))
        with self.assertRaisesRegex(TrackerError, 'binding differs'):
            adoption.cutover(self.root, self.receipt, True)
        self.assertEqual(self.client.get('/projects/1')['title'], 'Root')

    def test_explicit_project_audit_reads_tasks_without_persisting_a_binding(self):
        patch.object(cli, 'repository_root', return_value=self.root).start()
        patch.object(cli, 'make_adapter', side_effect=self.make).start()
        result = cli.dispatch(cli.parser().parse_args(['audit', '--project', '1', '--recursive']))
        self.assertEqual({t['id'] for t in result['tasks']}, {'5', '6'})
        self.assertTrue(result['clean'])
        self.assertFalse((self.root / BINDING_FILE).exists())

    def workflow_state(self):
        state = self.root / 'state' / 'workflow'
        patch.object(adoption, 'WORKFLOW_STATE', state).start()
        patch.object(cli, 'repository_root', return_value=self.root).start()
        return state

    def test_receipt_defaults_to_a_fixed_path_in_workflow_state(self):
        """Without --receipt the mapping lands in mounted workflow state, where a recreated box still finds it.

        A path chosen per run, or one on the box's own filesystem, would lose the
        only record of which staging project copies which source project.
        """
        state = self.workflow_state()
        from agent_box.workflow_state import repository_key
        expected = state / 'adoptions' / repository_key(self.root) / '1.json'
        with patch.object(self.client, 'get', wraps=self.client.get) as get:
            adoption.start(self.root, '1')
        self.assertEqual([call.args[0] for call in get.call_args_list].count('/projects/1'), 1)
        self.assertEqual(self.client.reads.count('/projects'), 1)
        report = cli.dispatch(cli.parser().parse_args(['adopt', 'clone', '--project', '1', '--apply']))
        self.assertEqual(report['receipt'], str(expected))
        self.assertTrue(expected.is_file())
        self.assertEqual(adoption.start(self.root, '1')['receipt'], str(expected))
        self.client.reads.clear()
        self.assertTrue(cli.dispatch(cli.parser().parse_args(['adopt', 'cutover']))['ok'])
        self.assertEqual(self.client.reads.count('/projects'), 1)

    def test_several_receipts_need_an_explicit_choice(self):
        """Guessing between two operations could cut over the wrong staging tree."""
        self.workflow_state()
        adoption.receipts(self.root).mkdir(parents=True)
        for name in ('1.json', '2.json'):
            (adoption.receipts(self.root) / name).write_text('{}')
        with self.assertRaisesRegex(TrackerError, 'Found 2 adoption receipts.*--receipt'):
            cli.dispatch(cli.parser().parse_args(['adopt', 'cutover']))

    def test_box_refuses_an_explicit_receipt_outside_workflow_state(self):
        """Inside a box only mounted workflow state survives recreation; elsewhere the receipt vanishes silently."""
        state = self.workflow_state()
        patch.object(adoption, 'in_container', return_value=True).start()
        for args in (['adopt', 'clone', '--project', '1', '--receipt', str(self.receipt)],
                     ['--adoption', str(self.receipt), 'audit']):
            with self.assertRaisesRegex(TrackerError, 'under .*workflow'):
                cli.dispatch(cli.parser().parse_args(args))
        self.assertFalse(self.receipt.exists())
        kept = state / 'mine.json'
        args = ['adopt', 'clone', '--project', '1', '--receipt', str(kept), '--apply']
        self.assertEqual(cli.dispatch(cli.parser().parse_args(args))['receipt'], str(kept))

    def staging_cli(self, *argv):
        state = self.root / 'state' / 'workflow'
        from agent_box import workflow_state
        for name in (cli, workflow_state):
            patch.object(name, 'WORKFLOW_STATE', state).start()
        patch.object(cli, 'repository_root', return_value=self.root).start()
        return cli.dispatch(cli.parser().parse_args(['--adoption', str(self.receipt), *argv]))

    def staging_move(self, *argv):
        return self.staging_cli('move', *argv)

    def test_a_move_inside_staging_still_cuts_over_with_every_copy_accounted_for(self):
        """A moved task is renumbered, so pairing numbers per project would call the copy lost.

        The mapping must be in the receipt before the first write: a move that
        renumbers a task first could never pair it up again afterwards.
        """
        report = self.clone()
        root_copy, child_copy = report['projects']['1'], report['projects']['2']
        moving = next(t['id'] for t in self.client.tasks.values() if t['project_id'] == int(child_copy))
        original = self.client.patch
        saved = []

        def patched(path, body, markdown=False):
            if 'project_id' in body:
                saved.append(json.loads(self.receipt.read_text())['clone'].get('tasks'))
            return original(path, body, markdown)

        with patch.object(self.client, 'patch', patched):
            moved = self.staging_move(str(moving), '--project', root_copy)
        self.assertEqual(saved, [{'5': str(moving - 1), '6': str(moving)}])
        self.assertEqual([(row['id'], row['project'], row['number']) for row in moved],
                         [(str(moving), root_copy, 2)])
        preview = adoption.cutover(self.root, self.receipt)
        self.assertEqual((preview['errors'], preview['clone']['incomplete']), ([], []))
        self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])
        for ident, source in self.source.items():
            self.assertEqual(self.client.tasks[ident], source)

    def test_a_staging_move_cannot_reach_the_source_tree(self):
        """Adoption leaves the source intact until the final rename."""
        self.clone()
        with self.assertRaisesRegex(TrackerError, 'only move tasks inside staging'):
            self.staging_move(str(max(self.client.tasks)), '--project', '1')
        self.assertNotIn('tasks', json.loads(self.receipt.read_text())['clone'])

    def test_clone_is_not_rerun_over_moved_tasks(self):
        """A rerun would duplicate again and pair numbers the move has already changed."""
        report = self.clone()
        moving = next(t['id'] for t in self.client.tasks.values() if t['project_id'] == int(report['projects']['2']))
        self.staging_move(str(moving), '--project', report['projects']['1'])
        with self.assertRaisesRegex(TrackerError, 'do not rerun clone'):
            self.clone()

    def test_an_unfinished_copy_is_not_frozen_by_a_move(self):
        """Freezing ends clone resumption, which is the only repair for a half-copied assignee."""
        report = self.clone()
        child_copy = int(report['projects']['2'])
        copy_of_five = next(t for t in self.client.tasks.values()
                            if t['project_id'] == int(report['projects']['1']))
        copy_of_five['assignees'] = []
        moving = next(t['id'] for t in self.client.tasks.values() if t['project_id'] == child_copy)
        with self.assertRaisesRegex(TrackerError, 'finish or inspect the clone first.*assignees'):
            self.staging_move(str(moving), '--project', report['projects']['1'])
        self.assertNotIn('tasks', json.loads(self.receipt.read_text())['clone'])
        self.assertEqual(self.client.tasks[moving]['project_id'], child_copy)

    def test_a_malformed_task_mapping_is_reported_as_an_invalid_receipt(self):
        """Two source tasks sharing one copy would leave one of them never verified."""
        self.clone()
        receipt = json.loads(self.receipt.read_text())
        for mapping in ([], {'5': '8', '6': '8'}, {'x': '8'}):
            with self.subTest(mapping=mapping):
                receipt['clone']['tasks'] = mapping
                self.receipt.write_text(json.dumps(receipt))
                with self.assertRaisesRegex(TrackerError, 'Invalid adoption receipt.*clone.tasks'):
                    adoption.cutover(self.root, self.receipt)

    def test_cutover_waits_for_an_interrupted_staging_move(self):
        """After the rename no staging move can run, and the journal holds the only record of the column."""
        report = self.clone()
        moving = next(t['id'] for t in self.client.tasks.values() if t['project_id'] == int(report['projects']['2']))
        # A card In review, which the target's default column would silently turn into Backlog.
        self.client.tasks[moving].update(description='Acceptance.', buckets=[
            {'id': int(report['projects']['2']) * 100 + 3, 'project_view_id': int(report['projects']['2']) * 10}])
        original = VikunjaAdapter.set_state

        def interrupted(instance, found, state):
            if found.id == str(moving):
                raise TrackerError('lost connection', 'transport', retryable=True)
            return original(instance, found, state)

        with patch.object(VikunjaAdapter, 'set_state', interrupted), self.assertRaises(TrackerError):
            self.staging_move(str(moving), '--project', report['projects']['1'])
        preview = adoption.cutover(self.root, self.receipt)
        self.assertTrue(any(error.startswith('An interrupted move is unfinished') for error in preview['errors']))
        with self.assertRaisesRegex(TrackerError, 'interrupted move'):
            adoption.cutover(self.root, self.receipt, True)
        self.assertEqual(self.client.get('/projects/1')['title'], 'Root')
        moved = self.staging_move(str(moving), '--project', report['projects']['1'])
        self.assertEqual(moved[0]['state'], 'In review')
        self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])

    def test_the_frozen_mapping_still_names_every_lost_copy(self):
        """Without index pairing the mapping is cutover's only proof; a lost pair must stop it."""
        report = self.clone()
        root_copy, child_copy = report['projects']['1'], report['projects']['2']
        moving = next(t['id'] for t in self.client.tasks.values() if t['project_id'] == int(child_copy))
        self.staging_move(str(moving), '--project', root_copy)
        for ident in (moving - 1, 6):
            # The provider removes a deleted task's relations on both ends.
            del self.client.tasks[ident]
            for row in self.client.tasks.values():
                for kind, others in row['related_tasks'].items():
                    row['related_tasks'][kind] = [other for other in others if other['id'] != ident]
        errors = adoption.cutover(self.root, self.receipt)['errors']
        self.assertIn('Source task 6 from the recorded task mapping no longer exists in the source', errors)
        self.assertIn(f'Staging task {moving - 1} from the recorded task mapping is not in staging', errors)
        with self.assertRaisesRegex(TrackerError, 'recorded task mapping'):
            adoption.cutover(self.root, self.receipt, True)
        self.assertEqual(self.client.get('/projects/1')['title'], 'Root')

    def staging_delete(self, project):
        return self.staging_cli('delete-project', project)

    def test_an_emptied_staging_subproject_is_deleted_and_cutover_still_proves_the_copy(self):
        """Collapsing staging deletes a copy; cutover must read that as intended, not as a lost project."""
        report = self.clone()
        root_copy, child_copy = report['projects']['1'], report['projects']['2']
        moving = next(t['id'] for t in self.client.tasks.values() if t['project_id'] == int(child_copy))
        self.staging_move(str(moving), '--project', root_copy)
        self.assertEqual(self.staging_delete(child_copy), {'deleted': child_copy, 'title': 'Child'})
        clone = json.loads(self.receipt.read_text())['clone']
        self.assertEqual((clone['removed'], clone['projects']['2']), (['2'], child_copy))
        with self.assertRaisesRegex(TrackerError, 'do not rerun clone'):
            self.clone()
        with patch.object(self.client, 'paginate', wraps=self.client.paginate) as pages:
            preview = adoption.cutover(self.root, self.receipt)
        # The copy check already read the only remaining staging project in full.
        queries = [call.args[1]['filter'] for call in pages.call_args_list if call.args[0] == '/tasks']
        self.assertEqual(queries.count(f'project_id in {root_copy}'), 1)
        self.assertEqual((preview['errors'], preview['clone']['incomplete'], preview['clone']['removed']),
                         ([], [], ['2']))
        self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])
        self.assertEqual(self.client.get(f'/projects/{root_copy}')['title'], 'Root')
        for ident, source in self.source.items():
            self.assertEqual(self.client.tasks[ident], source)

    def test_a_deletion_is_recorded_before_it_happens(self):
        """Without the record an interrupted delete would leave cutover calling the copy lost.

        The first deletion also freezes the task mapping: nothing else may have
        saved it, and afterwards the emptied copy can no longer be paired.
        """
        report = self.clone()
        root_copy, child_copy = report['projects']['1'], report['projects']['2']
        moving = next(t['id'] for t in self.client.tasks.values() if t['project_id'] == int(child_copy))
        # A move outside adoption keeps the receipt unaware of the mapping.
        self.client.patch(f'/tasks/{moving}', {'project_id': int(root_copy)})

        def lost(path):
            raise TrackerError('lost connection', 'transport', retryable=True)

        with self.assertRaisesRegex(TrackerError, 'finish or inspect the clone first'):
            self.staging_delete(child_copy)
        self.client.patch(f'/tasks/{moving}', {'project_id': int(child_copy)})
        self.staging_move(str(moving), '--project', root_copy)
        with patch.object(self.client, 'delete', lost), \
                self.assertRaisesRegex(TrackerError, f'Rerun agent-box tracker delete-project {child_copy}'):
            self.staging_delete(child_copy)
        # Unarchiving would let a task in before the rerun deletes the project with it.
        self.assertTrue(self.client.get(f'/projects/{child_copy}')['is_archived'])
        self.assertEqual(json.loads(self.receipt.read_text())['clone']['removed'], ['2'])
        self.assertIn(f'Staging project {child_copy} is recorded as removed but still exists; '
                      f'rerun tracker --adoption RECEIPT delete-project {child_copy}',
                      adoption.cutover(self.root, self.receipt)['errors'])
        self.staging_delete(child_copy)
        self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])

    def test_only_an_emptied_staging_subproject_can_be_deleted(self):
        """A refusal records nothing, so cutover still expects the copy it kept."""
        report = self.clone()
        for project, message in ((report['projects']['2'], 'still has 1 tasks'),
                                 (report['projects']['1'], 'root of the binding'),
                                 ('2', 'outside the repository binding')):
            with self.subTest(project=project), self.assertRaisesRegex(TrackerError, message):
                self.staging_delete(project)
        self.assertEqual(json.loads(self.receipt.read_text())['clone'].keys(), {'projects'})
        self.assertEqual(adoption.cutover(self.root, self.receipt)['errors'], [])

    def test_cutover_waits_for_a_move_in_progress(self):
        """A move that starts after the journal check could be cut off once no staging rerun is possible."""
        self.clone()
        from agent_box import workflow_state
        patch.object(workflow_state, 'WORKFLOW_STATE', self.root / 'state').start()
        with workflow_state.lock(self.root, 'move'), self.assertRaisesRegex(AgentBoxError, 'Another local move'):
            adoption.cutover(self.root, self.receipt, True)
        self.assertEqual(self.client.get('/projects/1')['title'], 'Root')
        self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])

    def test_staging_writes_stop_when_cutover_finished_after_they_read_staging(self):
        """Their context predates the lock; once the tree is adopted no --adoption rerun could finish them."""
        report = self.clone()
        child_copy = report['projects']['2']
        moving = next(t['id'] for t in self.client.tasks.values() if t['project_id'] == int(child_copy))
        self.staging_cli('comments', str(moving))
        stale = cli.context(None, True, self.receipt)
        self.assertTrue(adoption.cutover(self.root, self.receipt, True)['complete'])
        with patch.object(cli, 'context', return_value=stale):
            for argv in (['move', str(moving), '--project', report['projects']['1']],
                         ['delete-project', child_copy]):
                with self.subTest(command=argv[0]), self.assertRaisesRegex(TrackerError, 'Staging was renamed'):
                    self.staging_cli(*argv)
        self.assertEqual(self.client.tasks[moving]['project_id'], int(child_copy))

    def test_a_delete_waits_for_a_move_in_progress(self):
        """A move into the project or a cutover around it must not interleave with its deletion."""
        report = self.clone()
        self.staging_cli('comments', str(max(self.client.tasks)))
        from agent_box import workflow_state
        with workflow_state.lock(self.root, 'move'), self.assertRaisesRegex(AgentBoxError, 'Another local move'):
            self.staging_delete(report['projects']['2'])

    def test_adoption_names_what_it_still_refuses(self):
        """Creating or claiming staging work is outside adoption; the refusal says what is inside."""
        self.clone()
        patch.object(cli, 'repository_root', return_value=self.root).start()
        with self.assertRaisesRegex(TrackerError, 'reads, normalizes and moves existing staging tasks'):
            cli.dispatch(cli.parser().parse_args(['--adoption', str(self.receipt), 'claim', '5']))
