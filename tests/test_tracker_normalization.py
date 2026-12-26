"""Incremental normalization skips marked tasks without hiding relation candidates."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_box import runtime
from agent_box.config import Config
from agent_box.repo_binding import Binding
from agent_box.tracker import cli
from agent_box.tracker.core import NORMALIZED_LABEL, TrackerError
from agent_box.tracker.vikunja import VikunjaAdapter
from tracker_fixtures import NormalizationClient



class NormalizationTests(unittest.TestCase):
    def setUp(self):
        self.client = NormalizationClient()
        self.binding = Binding('vikunja', self.client.url, '1', True)
        self.adapter = VikunjaAdapter(self.client.url, 'token', self.binding, self.client)
        self.context = patch.object(cli, 'context', return_value=(self.adapter, self.binding, None))
        self.context.start()
        self.addCleanup(self.context.stop)

    def run_cli(self, *args):
        return cli.dispatch(cli.parser().parse_args(args))

    def test_filtered_pages_preserve_scope_and_unfiltered_relation_discovery(self):
        """A marked middle page must not hide later candidates or leak full text."""
        rows = self.run_cli('search', '--exclude-label', NORMALIZED_LABEL)
        self.assertEqual([r['id'] for r in rows], ['5', '8'])
        self.assertNotIn('description', json.dumps(rows))
        self.assertNotIn('Do not output', json.dumps(rows))
        self.assertTrue(any('page=3' in r for r in self.client.reads))
        self.assertEqual([r['id'] for r in self.run_cli('search', 'Task 6')], ['6'])
        self.assertEqual([r['id'] for r in self.run_cli('search', '--project', '2', '--exclude-label', NORMALIZED_LABEL)], ['8'])
        self.assertEqual(self.client.writes, [])

    def test_nonrecursive_scope_does_not_include_child_candidates(self):
        """A nonrecursive binding must remain narrower than the whole project tree."""
        binding = Binding('vikunja', self.client.url, '1', False)
        with patch.object(cli, 'context', return_value=(self.adapter, binding, None)):
            rows = self.run_cli('search', '--exclude-label', NORMALIZED_LABEL)
        self.assertEqual([r['id'] for r in rows], ['5'])

    def test_search_filters_completed_by_default_without_hiding_unknown_or_later_pages(self):
        """Sync needs compact live candidates, including tasks whose board cannot establish readiness."""
        for row in self.client.tasks.values():
            row['description'] = 'docs/design.md#format'
        self.client.tasks[5]['done'] = True
        self.client.tasks[8]['buckets'] = []
        rows = self.run_cli('search', 'docs/design.md#format')
        self.assertEqual([r['id'] for r in rows], ['6', '8'])
        self.assertEqual(rows[1]['state'], 'Unknown')
        self.assertTrue(all('description' not in r for r in rows))
        from urllib.parse import parse_qs, urlsplit
        requests = [parse_qs(urlsplit(r).query) for r in self.client.reads if r.startswith('/tasks?')]
        self.assertTrue(all('done = false' in r['filter'][0] for r in requests))
        self.assertTrue(any(r['page'] == ['2'] for r in requests))
        self.assertEqual([r['id'] for r in self.run_cli('search', 'docs/design.md#format',
                                                     '--exclude-label', NORMALIZED_LABEL)], ['8'])
        self.assertEqual([r['id'] for r in self.run_cli('search', 'docs/design.md#format', '--include-done')], ['5', '6', '8'])
        self.assertEqual(self.client.writes, [])

    def test_ready_and_next_send_the_open_filter_on_every_vikunja_page(self):
        """Filtering completed tasks after pagination would still download the entire archive."""
        from urllib.parse import parse_qs, urlsplit

        self.client.tasks[5]["done"] = True
        self.client.tasks[8]["buckets"][0]["id"] = 201
        with patch.object(self.adapter, "identity", return_value={"id": 7}):
            self.assertEqual([row["id"] for row in self.run_cli("ready")], ["8"])
            self.assertEqual(self.run_cli("next")["id"], "8")
        requests = [parse_qs(urlsplit(path).query) for path in self.client.reads if path.startswith("/tasks?")]
        self.assertEqual(len(requests), 4)
        self.assertTrue(all("done = false" in request["filter"][0] for request in requests))

    def test_bad_tier_is_local_to_its_row_even_after_a_completed_write(self):
        """Routing and audit remain strict while other tasks and write receipts stay readable."""
        self.client.tasks[5]["labels"].extend([{"id": 3, "title": "ab:tier:1"}, {"id": 4, "title": "ab:tier:2"}])
        rows = self.run_cli("search")
        self.assertEqual([row["id"] for row in rows], ["5", "6", "8"])
        self.assertIsNone(rows[0]["tier"])
        self.assertIn("conflicting", rows[0]["tier_error"])
        self.assertNotIn("tier_error", rows[1])
        marked, = self.run_cli("normalized", "5")
        self.assertIn(NORMALIZED_LABEL, marked["labels"])
        self.assertEqual(marked["tier_error"], rows[0]["tier_error"])
        with self.assertRaises(TrackerError):
            _ = self.adapter.get("5").tier

    def test_tier_change_confirms_attachment_before_removal_and_checks_the_result(self):
        """An ignored add must keep the old tier, and an ignored delete must signal a conflict."""
        self.client.labels.extend([{"id": 3, "title": "ab:tier:1"}, {"id": 4, "title": "ab:tier:2"}])
        self.client.tasks[5]["labels"].append(self.client.labels[1])
        with patch.object(self.client, "post", return_value={}), self.assertRaises(TrackerError):
            self.run_cli("tier", "5", "2")
        self.assertEqual(self.adapter.get("5").tier, 1)
        with patch.object(self.client, "delete", return_value=None), self.assertRaises(TrackerError):
            self.run_cli("tier", "5", "2")
        self.assertEqual(self.run_cli("tier", "5", "2").labels, ["keep", "ab:tier:2"])

    def test_recursive_audit_includes_children_without_widening_the_binding(self):
        """A root-only binding can inspect readiness for recursive setup without authorizing writes."""
        self.binding.recursive = False
        with patch.object(cli, "effective_config", return_value=Config()):
            report = self.run_cli("audit", "--recursive")
        self.assertEqual({task["id"] for task in report["tasks"]}, {"5", "6", "8"})
        self.assertEqual({row["project"] for row in report["lifecycle"]}, {"1", "2"})
        self.assertFalse(self.binding.recursive)

    def test_partial_normalization_does_not_report_an_existing_marker_as_changed(self):
        """A no-op before an interruption needs no recovery."""
        post = self.client.post

        def interrupted(path, body):
            if path == "/tasks/8/labels":
                raise TrackerError("offline", "transport", True)
            return post(path, body)

        with (patch.object(self.client, "post", side_effect=interrupted),
              patch.object(self.client, "paginate", wraps=self.client.paginate) as pages,
              self.assertRaises(TrackerError) as caught):
            self.run_cli("normalized", "5", "005", "6", "8")
        # Both spellings need one preflight and one confirmation of the change.
        self.assertEqual(sum(path.startswith("/tasks/5?") for path in self.client.reads), 2)
        self.assertEqual(sum(call.args[0] == "/labels" for call in pages.call_args_list), 1)
        self.assertEqual(cli.error_detail(caught.exception)["batch"],
                         {"changed": ["5"], "unchanged": ["6"], "failed": "8", "untouched": []})

    def test_new_candidate_can_depend_on_marked_task_without_renormalizing_it(self):
        """Candidate filtering must not become a prohibition on legitimate old-task links."""
        before = copy.deepcopy(self.client.tasks[6])
        read = self.client.get

        def offline(path):
            if path == "/projects/1/views":
                raise TrackerError("board offline", "transport", True)
            return read(path)

        with patch.object(self.client, "get", side_effect=offline), self.assertRaisesRegex(TrackerError, "board offline"):
            self.run_cli("relation", "5", "blocked-by", "6")
        self.assertEqual(self.client.writes, [])
        self.client.reads.clear()
        changed = self.run_cli('relation', '5', 'blocked-by', '6')
        reads = [path.split("?")[0] for path in self.client.reads if path.startswith("/tasks/")]
        self.assertEqual(reads, ["/tasks/5", "/tasks/6", "/tasks/5"])
        self.assertEqual(changed.blockers, ['6'])
        after = self.client.tasks[6]
        self.assertEqual(after['description'], before['description'])
        self.assertEqual(after['labels'], before['labels'])

    def test_relation_cycles_use_the_same_endpoints_as_write_authorization(self):
        """Parent and dependency checks need one fresh pair even when refusing the inverse edge."""
        for kind, inverse in (("parent", "child"), ("blocks", "blocked-by")):
            with self.subTest(kind=kind):
                self.client.reads.clear()
                self.adapter.relate("6", kind, "8")
                reads = [path.split("?")[0] for path in self.client.reads if path.startswith("/tasks/")]
                self.assertCountEqual(reads, ["/tasks/6", "/tasks/8", "/tasks/6"])
                with self.assertRaisesRegex(TrackerError, "cycle"):
                    self.adapter.relate("6", inverse, "8")

    def test_mark_repeat_and_undo_preserve_backlog_and_other_labels(self):
        """The marker is processing state, not readiness or permission to replace labels."""
        before = copy.deepcopy(self.client.tasks[5])
        marked, = self.run_cli('normalized', '5')
        self.assertEqual(marked['state'], 'Backlog')
        self.assertEqual(self.adapter.get('5').description, before['description'])
        self.assertEqual(set(marked['labels']), {'keep', NORMALIZED_LABEL})
        writes = copy.deepcopy(self.client.writes)
        self.run_cli('normalized', '5')
        self.assertEqual(self.client.writes, writes)
        self.assertEqual([r['id'] for r in self.run_cli('search', '--exclude-label', NORMALIZED_LABEL)], ['8'])
        undone, = self.run_cli('normalized', '5', '--undo')
        self.assertEqual(undone['labels'], ['keep'])
        self.assertEqual(self.client.tasks[5], before)
        self.assertEqual([r['id'] for r in self.run_cli('search', '--exclude-label', NORMALIZED_LABEL)], ['5', '8'])
        self.run_cli('normalized', '5', '--undo')
        self.assertFalse(any(path.startswith('/labels/') for path, _ in self.client.writes))

    def test_failed_marker_attachment_leaves_candidate_and_retry_reuses_label(self):
        """A global label can exist after an interrupted write without marking the task."""
        post = self.client.post
        def fail(path, body):
            if path == '/tasks/5/labels':
                raise TrackerError('Interrupted', 'transport')
            return post(path, body)
        with patch.object(self.client, 'post', side_effect=fail):
            with self.assertRaises(TrackerError):
                self.run_cli('normalized', '5')
        self.assertIn('5', [r['id'] for r in self.run_cli('search', '--exclude-label', NORMALIZED_LABEL)])
        self.run_cli('normalized', '5')
        self.assertEqual(len([r for r in self.client.labels if r['title'] == NORMALIZED_LABEL]), 1)

    def test_ambiguous_global_marker_refuses_without_writes(self):
        """Choosing an arbitrary duplicate label would split future marker operations."""
        self.client.labels += [{'id': n, 'title': NORMALIZED_LABEL} for n in (10, 11)]
        with self.assertRaisesRegex(TrackerError, 'Ambiguous label'):
            self.run_cli('normalized', '5')
        self.assertEqual(self.client.writes, [])

    def test_staging_marker_refuses_source_and_external_tasks(self):
        """The new write command must obey the adoption boundary like text edits."""
        self.binding = Binding('vikunja', self.client.url, '2', True)
        with patch.object(cli, 'context', return_value=(self.adapter, self.binding, None)):
            for ident in ('5', '7'):
                with self.assertRaisesRegex(TrackerError, 'only change staging'):
                    self.run_cli('--adoption', '/unused/receipt', 'normalized', ident)
            self.run_cli('--adoption', '/unused/receipt', 'normalized', '8')
        self.assertNotIn(NORMALIZED_LABEL, self.adapter.get('5').labels)
        self.assertIn(NORMALIZED_LABEL, self.adapter.get('8').labels)

    def test_workflow_installs_new_skill_into_isolated_managed_tree(self):
        """Shipping the file alone must not leave enabled workflow users without the skill."""
        config = Config(); config.workflow.enabled = True
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'skills'
            shipped = Path(__file__).resolve().parents[1] / 'agent_box/skills'
            with patch.object(runtime, 'AGENT_SKILLS_DIR', target), \
                    patch.object(runtime, 'MANAGED_SKILLS_SOURCE', shipped):
                runtime.sync_managed_skills(config)
                self.assertEqual((target/'ab-normalize/SKILL.md').read_text(),
                                 (shipped/'ab-normalize/SKILL.md').read_text())
                config.workflow.enabled = False
                runtime.sync_managed_skills(config)
                self.assertFalse((target/'ab-normalize').exists())
