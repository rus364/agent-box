"""Visible numbers must never select a global ID or a text-search accident."""
import io
import json
import os
import subprocess
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import unittest
from unittest.mock import patch

from agent_box import role_tools, workflow
from agent_box.config import Config
from agent_box.repo_binding import Binding
from agent_box.tracker import cli
from agent_box.tracker import vikunja_api as api
from agent_box.tracker.core import TrackerError
from agent_box.tracker.vikunja import VikunjaAdapter
from tracker_fixtures import NativeClient, task


class IndexClient(NativeClient):
    def get(self, path):
        parts = path.split('?')[0].strip('/').split('/')
        if len(parts) == 5 and parts[:1] == ['projects'] and parts[2:4] == ['tasks', 'by-index']:
            self.reads.append(path)
            for row in self.tasks.values():
                if row['project_id'] == int(parts[1]) and row['index'] == int(parts[4]):
                    return dict(row)
            raise api.APIError(404, 'This task does not exist', 4002)
        if len(parts) == 2 and parts[0] == 'tasks' and int(parts[1]) not in self.tasks:
            raise api.APIError(404, 'This task does not exist', 4002)
        return super().get(path)


class ResolutionTests(unittest.TestCase):
    def setUp(self):
        self.client = IndexClient()
        self.client.tasks = {
            319: task(319, 1, 10, 100, index=21, title="Reviewer problem"),
            21: task(21, 1, 10, 100, index=8, title="Other task", description="21:01 Reviewer problem"),
            322: task(322, 2, 20, 200, index=24, title="Resolution"),
            400: task(400, 9, 90, 900, index=21, title="Reviewer problem"),
        }
        self.binding = Binding('vikunja', self.client.url, '1', True)
        self.adapter = VikunjaAdapter(self.client.url, 'token', self.binding, self.client)

    def resolve(self, *arguments):
        with patch.object(cli, 'context', return_value=(self.adapter, self.binding, None)):
            return cli.dispatch(cli.parser().parse_args(['resolve', *arguments]))

    def get(self, reference, *options):
        with patch.object(cli, 'context', return_value=(self.adapter, self.binding, None)), \
             patch.object(self.adapter, 'comments', return_value=[]):
            return cli.dispatch(cli.parser().parse_args(['get', reference, *options]))

    def test_get_reads_a_user_reference_without_a_separate_resolve(self):
        """A copied number, title or URL reads its task; canonical IDs keep working."""
        for reference, expected in (('#21', '319'), ('24', '322'), ('Resolution', '322'),
                                    (self.client.url + '/tasks/319', '319'), ('319', '319'), ('400', '400')):
            with self.subTest(reference=reference):
                self.assertEqual(self.get(reference)['id'], expected)
        self.assertEqual(self.client.writes, [])

    def test_a_command_asks_for_the_user_and_the_projects_once(self):
        """The answers cannot change under one command, so repeating the requests only cost time."""
        with patch.object(self.client, 'get', return_value={'id': 7}) as get:
            self.assertEqual([self.adapter.identity()['id'] for _ in range(2)], [7, 7])
        get.assert_called_once_with('/user')
        # Task ID 21 is also the visible number of another task, so the scope is needed twice.
        with patch.object(self.adapter, 'projects', wraps=self.adapter.projects) as projects, \
                patch.object(self.adapter, 'project', wraps=self.adapter.project) as project, \
                self.assertRaisesRegex(TrackerError, 'Ambiguous task reference 21'):
            self.get('21')
        projects.assert_called_once_with()
        project.assert_not_called()

    def test_matching_number_and_id_share_one_detail_read_without_skipping_scope(self):
        """A matching number still needs collision checks in every bound project."""
        self.client.tasks[322]['index'] = 322
        for flags in ((), ('--context',)):
            with self.subTest(flags=flags):
                self.client.reads.clear()
                self.assertEqual(self.get('322', *flags)['id'], '322')
                reads = [path.split('?')[0] for path in self.client.reads]
                self.assertEqual(reads.count('/projects/1/tasks/by-index/322'), 1)
                self.assertEqual(reads.count('/projects/2/tasks/by-index/322'), 1)
                detail = '/tasks/322?format=markdown' + ('' if flags else '&expand=buckets&expand=subtasks')
                self.assertEqual(self.client.reads.count(detail), 1)

    def test_recursive_title_resolution_uses_one_project_list(self):
        """Scope, the search filter and any ambiguity message must name the same tree."""
        self.client.tasks[21]['title'] = 'Resolution'
        with self.assertRaisesRegex(TrackerError, 'Ambiguous.*Root.*Child'):
            self.resolve('Resolution')
        self.assertEqual(self.client.reads.count('/projects'), 1)

    def test_journal_rechecks_the_canonical_vikunja_task_before_posting(self):
        """An edit to ID 21 should prompt a check and the journal must stay off visible #21."""
        previous = self.adapter.get("21")
        self.client.tasks[21]["description"] = "newer"
        result = self.adapter.comment("21", "journal", expected=previous)
        self.assertIn("Confirm your edit", result["hint"])
        self.assertEqual(self.client.journal, {21: [{"id": 1, "comment": "journal"}]})

    def test_get_without_comments_preserves_reference_resolution_and_revision_without_fetching_history(self):
        """Reading a sync candidate must not load its whole journal just to obtain the description."""
        with patch.object(cli, 'context', return_value=(self.adapter, self.binding, None)), \
                patch.object(self.adapter, 'comments', return_value=[{'comment': 'History'}]) as comments:
            result = cli.dispatch(cli.parser().parse_args(['get', '#21', '--no-comments']))
            self.assertEqual(result['id'], '319')
            self.assertIn('description', result)
            self.assertIn('revision', result)
            self.assertNotIn('comments', result)
            comments.assert_not_called()
            result = cli.dispatch(cli.parser().parse_args(['get', '#21']))
            self.assertEqual(result['comments'], [{'comment': 'History'}])
            comments.assert_called_once_with('319')

    def test_context_follows_canonical_links_once_across_pages_including_done_tasks(self):
        """Visible #21 is not ID 21; the completed parent's constraint must survive that collision."""
        self.client.tasks[319]['related_tasks'] = {
            'parenttask': [{'id': 21}], 'blocked': [{'id': 322}, {'id': 21}],
            'duplicateof': [{'id': 21}], 'blocking': [{'id': 400}], 'duplicates': [{'id': 400}],
            'subtask': [{'id': 500}], 'related': [{'id': 21}, {'id': 319}, {'id': 400}],
        }
        evidence = 'Retain the behavior in docs/policy.md#Exceptions.'
        self.client.tasks[21].update(done=True, description=evidence, related_tasks={'parenttask': [{'id': 800}, {'id': 900}]})
        self.client.tasks[400]['done'] = True
        self.assertNotIn('context', self.get('#21'))
        with patch.object(self.adapter, 'context_neighbor', wraps=self.adapter.context_neighbor) as read:
            first = self.get('#21', '--context', '--no-comments')
            self.assertNotIn('comments', first)
            context = first['context']
            self.assertEqual((context['total'], context['next_page']), (4, 2))
            parent, blocker, missing = context['tasks']
            self.assertEqual((parent['id'], parent['relations'], parent['state'], parent['description']),
                             ('21', ['parent', 'duplicate', 'blocked-by', 'related'], 'Done', evidence))
            self.assertEqual(blocker['id'], '322')
            self.assertEqual(missing['id'], '500')
            self.assertIn('404', missing['error'])
            self.assertEqual([call.args[0] for call in read.call_args_list], ['319', '21', '322', '500'])
        tail = self.get('#21', '--context-page', '2')['context']
        self.assertEqual([row['id'] for row in tail['tasks']], ['400'])
        self.assertEqual(tail['tasks'][0]['relations'], ['blocks', 'related', 'duplicated-by'])
        self.assertIsNone(tail['next_page'])
        self.assertEqual(self.client.writes, [])

    def test_context_preserves_vikunja_evidence_when_the_neighbor_board_is_unavailable(self):
        """The linked task and its URL are still useful when its board status is unavailable."""
        with patch.object(self.adapter, 'lifecycle', side_effect=TrackerError('bucket service unavailable')):
            task = self.adapter.context_neighbor('21')
            self.assertEqual((task.number, task.state, task.description), (8, 'Unknown', '21:01 Reviewer problem'))
            self.assertIn('bucket service unavailable', task.state_reason)
            with self.assertRaises(TrackerError):
                self.adapter.get('21')

    def test_sync_can_read_linked_evidence_without_board_but_cannot_update_it(self):
        """A linked description alone proves neither membership in the tree nor editability."""
        self.client.tasks[319]["related_tasks"] = {"related": [{"id": 21}]}
        with patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="319", AGENT_BOX_SYNC_SOURCE="319"), \
                patch.object(self.adapter, "lifecycle", side_effect=TrackerError("board unavailable")), \
                patch.object(cli, "context", return_value=(self.adapter, self.binding, None)):
            result = self.get("21", "--canonical-id", "--no-comments")
            self.assertEqual((result["state"], result["description"]), ("Unknown", "21:01 Reviewer problem"))
            with self.assertRaises(TrackerError):
                self.get("400", "--no-comments")
            with self.assertRaises(TrackerError):
                cli.dispatch(cli.parser().parse_args(["update", "21", "--description-file", "-", "--revision", "r"]))
        self.assertFalse(self.client.writes)

    def test_sync_linked_evidence_can_be_verified_by_the_parent_alone(self):
        """An unavailable source neither vetoes a parent link nor authorizes unrelated reads."""
        def relations(origin, links):
            if origin == "319":
                raise TrackerError("source unavailable")
            links.add("related", "400")

        with (patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="21", AGENT_BOX_SYNC_SOURCE="319"),
              patch.object(self.adapter, "context_relations", side_effect=relations)):
            self.assertEqual(self.get(self.client.url + "/tasks/400", "--no-comments")["id"], "400")
            with self.assertRaisesRegex(TrackerError, "incomplete links"):
                self.get("322", "--no-comments")

    def test_sync_search_reuses_shared_ancestors_only_within_one_search(self):
        """A common parent can cost a full issue and journal read per child on Jira."""
        from agent_box.tracker.core import Task
        children = [Task(str(i), "1", "child", parent="319") for i in range(500, 650)]
        with patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="319"), \
                patch.object(cli, "context", return_value=(self.adapter, self.binding, None)), \
                patch.object(self.adapter, "search", return_value=children), \
                patch.object(self.adapter, "get", wraps=self.adapter.get) as read:
            args = cli.parser().parse_args(["search", "child"])
            self.assertEqual(len(cli.dispatch(args)), 150)
            read.assert_called_once_with("319")
            self.client.tasks[319]["related_tasks"] = {"parenttask": [{"id": 21}]}
            self.assertEqual(cli.dispatch(args), [])
            self.assertEqual(read.call_count, 3)

    def test_context_keeps_vikunja_text_when_optional_bucket_expansion_fails(self):
        """A bucket permission error must not remove an open neighbor's readable requirements."""
        raw = dict(self.client.tasks[21])
        raw.pop('buckets')
        with patch.object(self.client, 'get', side_effect=[raw, TrackerError('buckets forbidden')]):
            task = self.adapter.context_neighbor('21')
        self.assertEqual((task.state, task.description), ('Unknown', '21:01 Reviewer problem'))
        self.assertIn('buckets forbidden', task.state_reason)

    def test_unreadable_root_journal_preserves_resolved_context_only(self):
        """The supplemental journal and linked descriptions can fail independently."""
        with patch.object(cli, 'context', return_value=(self.adapter, self.binding, None)), \
             patch.object(self.adapter, 'comments', side_effect=TrackerError('journal unavailable', 'transport', True)):
            result = cli.dispatch(cli.parser().parse_args(['get', '#21', '--context']))
            self.assertEqual(result['id'], '319')
            self.assertEqual(result['comments_error']['retryable'], True)
            self.assertNotIn('comments', result)
            self.assertEqual(result['context']['total'], 0)
            with self.assertRaisesRegex(TrackerError, 'journal unavailable'):
                cli.dispatch(cli.parser().parse_args(['get', '#21']))

    def test_context_empty_and_invalid_pages_distinguish_absent_work_from_a_bad_cursor(self):
        """An isolated task has a complete first page; an invalid page cannot imply no relations."""
        self.assertEqual(self.get('#21', '--context')['context'],
                         {'page': 1, 'total': 0, 'next_page': None, 'tasks': []})
        for page in ('0', '-1', '2'):
            with self.subTest(page=page), self.assertRaisesRegex(TrackerError, 'No context page'):
                self.get('#21', '--context-page', page)

    def inspect(self, reference):
        config = Config()
        config.workflow.enabled = True
        with patch.object(workflow, 'effective_config', return_value=config), \
             patch.object(workflow, 'repository_root'), \
             patch.object(Binding, 'session', return_value=self.binding), \
             patch.object(workflow, 'make_adapter', return_value=self.adapter), \
             patch.object(workflow, 'inspect', side_effect=lambda root, binding, adapter, task, config, authors: task.id):
            return workflow.dispatch(workflow.parser().parse_args(['inspect', reference]))

    def test_workflow_inspect_accepts_the_same_references_as_get(self):
        """Read-only workflow diagnostics must understand a copied task link or UI number."""
        for reference, expected in (('#21', '319'), ('24', '322'), ('Resolution', '322'),
                                    (self.client.url + '/tasks/319', '319'), ('319', '319'), ('400', '400')):
            with self.subTest(reference=reference):
                self.assertEqual(self.inspect(reference), expected)
        self.assertEqual(self.client.writes, [])

    def test_workflow_inspect_preserves_reference_ambiguity_and_scope_refusals(self):
        """Convenient reads cannot guess conflicting IDs or redirect an outside URL."""
        for reference in ('21', 'Reviewer', self.client.url + '/tasks/400',
                          'https://elsewhere.example/tasks/319'):
            with self.subTest(reference=reference), self.assertRaises(TrackerError):
                self.inspect(reference)
        self.client.tasks[322]['index'] = 21
        with self.assertRaisesRegex(TrackerError, 'Ambiguous'):
            self.inspect('#21')
        self.assertEqual(self.client.writes, [])

    def test_recording_workflow_results_still_uses_canonical_ids(self):
        """A read convenience must not retarget a mutating command to a visible number."""
        config = Config()
        config.workflow.enabled = True
        root = Path('/unused')
        with patch.object(workflow, 'effective_config', return_value=config), \
             patch.object(workflow, 'repository_root', return_value=root), \
             patch.object(workflow, 'task_checkout', return_value=root), \
             patch.object(Binding, 'session', return_value=self.binding), \
             patch.object(workflow, 'make_adapter', return_value=self.adapter), \
             patch.object(workflow, 'native_result') as native_result:
            native_result.side_effect = lambda args, root, binding, adapter, config, task: {'task': task.id}
            args = workflow.parser().parse_args(['review', '21', '--result', '/unused/report'])
            self.assertEqual(workflow.dispatch(args), {'task': '21'})

    def test_get_refuses_a_number_that_is_one_tasks_id_and_anothers_visible_number(self):
        """Silently choosing either reading of 21 would show the wrong requirements."""
        with self.assertRaises(TrackerError) as caught:
            self.get('21')
        message = str(caught.exception)
        for fragment in ('canonical ID 21', 'ID 319', '"#21"', 'URL'):
            self.assertIn(fragment, message)
        self.assertEqual(caught.exception.category, 'conflict')
        with self.assertRaisesRegex(TrackerError, 'No exact'):
            self.get('999')

    def test_managed_sync_verifies_by_canonical_id_without_reading_unrelated_tasks(self):
        """ID 21 must verify its own update while out-of-scope descriptions and journals stay private."""
        def read(*argv):
            return cli.dispatch(cli.parser().parse_args(argv))
        with (patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="", AGENT_BOX_SYNC_SOURCE="21"),
              patch.object(cli, "context", return_value=(self.adapter, self.binding, None)),
              patch.object(self.adapter, "comments", return_value=["note"]) as comments,
              patch.object(self.adapter, "context_relations") as relations):
            self.assertEqual(read("get", "21", "--canonical-id", "--no-comments")["id"], "21")
            self.assertEqual(read("get", self.client.url + "/tasks/21", "--no-comments")["id"], "21")
            for ref, expected in (("#21", "319"), ("Resolution", "322"), ("24", "322")):
                self.assertEqual(read("get", ref, "--no-comments")["id"], expected)
            with self.assertRaisesRegex(TrackerError, "Ambiguous"):
                read("get", "21", "--no-comments")
            for argv in (("get", "400"), ("comments", "400"), ("get", "21", "--context"),
                         ("search", "--project", "3"), ("search", "--recursive")):
                with self.subTest(argv=argv), self.assertRaises(TrackerError):
                    read(*argv)
            comments.assert_not_called()
            relations.side_effect = lambda ref, links: links.add("related", "400")
            self.assertEqual(read("get", "400")["comments"], ["note"])
            comments.assert_called_once_with("400")
            self.assertEqual(read("get", self.client.url + "/tasks/400", "--no-comments")["id"], "400")
            self.assertEqual(read("get", "  " + self.client.url + "/tasks/400\t", "--no-comments")["id"], "400")
            with self.assertRaises(TrackerError):
                read("get", "https://elsewhere.example/tasks/400")
            with patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="21"):
                with self.assertRaisesRegex(TrackerError, "scope"):
                    read("get", "319")
                self.assertNotIn("319", [t["id"] for t in read("search", "Reviewer")])

    def test_sync_ambiguity_only_discloses_ids_authorized_for_explicit_reads(self):
        """A title collision must not reveal tasks outside the assigned tree or pick a winner."""
        self.client.tasks[322]["title"] = "Reviewer problem"
        def ambiguity(ref):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(cli.main(["get", ref, "--no-comments"]), 2)
            self.assertEqual(out.getvalue(), "")
            return json.loads(err.getvalue())

        with patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="319", AGENT_BOX_SYNC_SOURCE="319"), \
                patch.object(cli, "context", return_value=(self.adapter, self.binding, None)):
            detail = ambiguity("Reviewer problem")
            self.assertEqual(detail["ambiguous_ids"], ["319"])
            self.assertNotIn("322", str(detail))
            self.assertEqual(ambiguity("21")["ambiguous_ids"], ["319"])
            self.client.tasks[319]["related_tasks"] = {"related": [{"id": 322}]}
            self.assertEqual(set(ambiguity("Reviewer problem")["ambiguous_ids"]), {"319", "322"})
            with patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="21", AGENT_BOX_SYNC_SOURCE="21"):
                hidden = ambiguity("Reviewer problem")
                self.assertTrue(hidden["outside_sync_scope"])
                self.assertNotIn("319", str(hidden))
                self.assertNotIn("322", str(hidden))
                with patch.object(self.adapter, "get", side_effect=TrackerError("board unavailable")):
                    self.assertNotIn("outside_sync_scope", ambiguity("Reviewer problem"))
        self.assertFalse(self.client.writes)

    def test_sync_filters_cross_project_id_collisions_after_considering_direct_links(self):
        """A readable linked ID must not silently turn into a local card with the same number."""
        self.client.tasks[21].update(project_id=9, title="Other project evidence")
        self.assertEqual(self.get("21", "--no-comments")["id"], "319")
        self.assertEqual(self.get("21", "--context", "--no-comments")["id"], "319")
        self.assertEqual(self.inspect("21"), "319")

        def alternatives():
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["get", "21", "--no-comments"]), 2)
            self.assertNotIn("Other project evidence", err.getvalue())
            return set(json.loads(err.getvalue())["ambiguous_ids"])

        with patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="", AGENT_BOX_SYNC_SOURCE="319"), \
                patch.object(cli, "context", return_value=(self.adapter, self.binding, None)):
            self.assertEqual(alternatives(), {"319"})
            self.client.tasks[319]["related_tasks"] = {"related": [{"id": 21}]}
            self.assertEqual(alternatives(), {"319", "21"})
            self.assertEqual(self.get("21", "--canonical-id", "--no-comments")["id"], "21")
            self.assertEqual(self.get("#21", "--no-comments")["id"], "319")
            self.client.tasks[322]["index"] = 21
            self.assertEqual(alternatives(), {"319", "322", "21"})
            with patch.dict(os.environ, AGENT_BOX_SYNC_PARENT="319"):
                self.assertEqual(alternatives(), {"319", "21"})
        self.assertFalse(self.client.writes)

    def test_sync_only_excuses_confirmed_read_scope_refusals(self):
        """Unknown tree membership or incomplete links still require a successful reread."""
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(cli, "context", return_value=(self.adapter, self.binding, None)),
              patch.object(self.adapter, "comments") as comments,
              patch.object(role_tools.subprocess, "run", side_effect=self.launch_tracker)):
            root = Path(tmp)
            settings = dict(launcher=["agent-box"], environment={}, assignment={"parent": "319", "source": "319"},
                            failed=str(root / "failed"))

            def probe(action):
                return role_tools.tracker(root, settings, dict(action=action, task="322", canonical_id=True))

            for action in ("get", "comments"):
                self.assertEqual(probe(action), "Tracker read is outside the assigned scope")
            self.assertFalse(list(root.glob("pending-read-*")))
            self.assertFalse((root / "tracker-read").exists())
            self.assertEqual(role_tools.read_diagnostics(root), [
                dict(tool="tracker", code="tracker_read_outside_scope", action=action,
                     message="Tracker read is outside the assigned scope") for action in ("get", "comments")])
            with patch.object(self.adapter, "get", side_effect=TrackerError("board unavailable")):
                self.assertIn("Retry", probe("get"))
            with patch.object(self.adapter, "context_relations", side_effect=TrackerError("links unavailable")):
                self.assertIn("Retry", probe("comments"))
            self.assertEqual(probe("get"), "Tracker read is outside the assigned scope")
            self.assertEqual(len(list(root.glob("pending-read-*"))), 2)
            comments.assert_not_called()

    @staticmethod
    def launch_tracker(cmd, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, kwargs["env"]), redirect_stdout(out), redirect_stderr(err):
            status = cli.main(cmd[2:])
        return subprocess.CompletedProcess(cmd, status, out.getvalue(), err.getvalue())

    def test_sync_retries_an_ambiguous_reference_only_with_matching_evidence(self):
        """A scoped URL or explicit ID must recover the read without dropping journal requirements."""
        with (tempfile.TemporaryDirectory() as tmp,
              patch.object(cli, "context", return_value=(self.adapter, self.binding, None)),
              patch.object(self.adapter, "comments", return_value=["note"]),
              patch.object(role_tools.subprocess, "run", side_effect=self.launch_tracker)):
            root = Path(tmp)
            settings = dict(launcher=["agent-box"], environment={}, assignment={"parent": "", "source": "21"},
                            failed=str(root / "failed"))

            def read(task, **options):
                return role_tools.tracker(root, settings, dict(action="get", task=task, **options))

            linked = self.client.url + "/tasks/400"
            self.assertEqual(read("  " + linked + "\t"), "Tracker read is outside the assigned scope")
            self.assertFalse(list(root.glob("pending-read-*")))
            self.client.tasks[21]["related_tasks"] = {"related": [{"id": 400}]}
            self.assertEqual(json.loads(read(linked))["id"], "400")
            self.assertFalse(list(root.glob("pending-read-*")))
            retry = read("21", comments=True)
            self.assertIn("Ambiguous", retry)
            self.assertIn("comments=true", retry)
            self.assertIn("canonical_id=true", retry)
            self.assertEqual(json.loads(read("Resolution", comments=True))["id"], "322")
            self.assertEqual(json.loads(read("#21"))["id"], "319")
            self.assertTrue(list(root.glob("pending-read-*")))
            self.assertFalse((root / "tracker-read").exists())
            self.assertEqual(json.loads(read(self.client.url + "/tasks/21", comments=True, retry_for="21"))["id"], "21")
            self.assertFalse(list(root.glob("pending-read-*")))
            self.assertTrue((root / "tracker-read").exists())
            self.client.tasks[322]["index"] = 21
            retry = read("#21")
            self.assertIn("Ambiguous", retry)
            self.assertIn('"319"', retry)
            self.assertIn('"322"', retry)
            self.assertNotIn('"21"', retry)
            self.assertNotIn("400", retry)
            self.assertNotIn("Reviewer problem", retry)
            self.assertNotIn("Resolution", retry)
            self.assertNotIn("comments=true", retry)
            read("21", canonical_id=True)
            self.assertTrue(list(root.glob("pending-read-*")))
            self.assertIn("retry_for", read("21"))
            read("319", canonical_id=True)
            self.assertEqual(len(list(root.glob("pending-read-*"))), 2)
            read("319", canonical_id=True, retry_for="21")
            self.assertEqual(len(list(root.glob("pending-read-*"))), 1)
            read("319", canonical_id=True, retry_for="21")
            self.assertEqual(len(list(root.glob("pending-read-*"))), 1)
            read("322", canonical_id=True, retry_for="#21")
            self.assertFalse(list(root.glob("pending-read-*")))
            self.assertIn("Ambiguous", read("21"))
            self.assertEqual(json.loads(read("21", canonical_id=True, retry_for="21"))["id"], "21")
            self.assertFalse(list(root.glob("pending-read-*")))
            settings["assignment"] = {"parent": "319", "source": "319"}
            restricted = read("#21", comments=True)
            self.assertIn('"319"', restricted)
            self.assertNotIn("322", restricted)
            self.assertIn("comments=true", restricted)
            self.assertEqual(json.loads(read("Reviewer problem", comments=True))["id"], "319")
            self.assertTrue(list(root.glob("pending-read-*")))
            self.client.tasks[322]["index"] = 24
            self.assertEqual(json.loads(read("#21", comments=True))["id"], "319")
            self.assertTrue(list(root.glob("pending-read-*")))
            with self.assertRaises(ValueError):
                role_tools.tracker(root, settings, dict(action="update", task="319", revision="r", text="premature"))
            read("319", canonical_id=True, retry_for="#21")
            self.assertTrue(list(root.glob("pending-read-*")))
            read("319", canonical_id=True, comments=True, retry_for="#21")
            self.assertFalse(list(root.glob("pending-read-*")))

    def test_uncertain_write_recovery_reads_the_journal_of_the_original_task(self):
        """ID 21 collides with a visible number; the verified task URL still identifies its journal."""
        original = self.get('Other task', '--no-comments')
        with patch.object(cli, 'context', return_value=(self.adapter, self.binding, None)), \
             patch.object(self.adapter, 'comments', return_value=['Correction saved']) as comments:
            recovered = cli.dispatch(cli.parser().parse_args(['get', original['url'], '--comments']))
        self.assertEqual((recovered['id'], recovered['comments']), ('21', ['Correction saved']))
        comments.assert_called_once_with('21')

    def test_visible_number_wins_over_global_id_and_description(self):
        """A copied UI number identifies #21 even when global ID 21 exists."""
        for reference in ('21', '#21'):
            with self.subTest(reference=reference):
                found = self.resolve(reference)
                self.assertEqual(found.id, '319')
                for full in (True, False):
                    self.assertEqual(found.to_dict(full=full)['number'], 21)
                self.assertEqual(self.adapter.get(found.id).id, '319')
        self.assertEqual(self.client.writes, [])

    def test_number_uses_native_index_lookup_without_listing_tasks(self):
        """The provider resolves (project, index) without downloading all tasks."""
        with patch.object(self.adapter, 'search', side_effect=AssertionError('Unexpected task listing')):
            self.assertEqual(self.resolve('21').id, '319')
        for project in (1, 2):
            self.assertTrue(any(path.startswith(f'/projects/{project}/tasks/by-index/21?')
                                for path in self.client.reads))

    def test_partial_index_lookup_failure_cannot_claim_unique_match(self):
        """An unreadable sibling could contain another #21, so errors propagate."""
        original = self.client.get
        for status, code in ((403, 0), (404, 1), (500, 0)):
            def get(path):
                if path.startswith('/projects/2/tasks/by-index/'):
                    raise api.APIError(status, 'lookup failed', code)
                return original(path)
            with self.subTest(status=status), patch.object(self.client, 'get', side_effect=get):
                with self.assertRaises(api.APIError):
                    self.resolve('21')
        self.assertEqual(self.client.writes, [])

    def test_exact_title_does_not_match_description_or_partial_title(self):
        """Only a complete title can establish an automatic selection."""
        self.assertEqual(self.resolve('Reviewer problem').id, '319')
        for reference in ('Reviewer', '999', '21:01'):
            with self.subTest(reference=reference), self.assertRaisesRegex(TrackerError, 'No exact'):
                self.resolve(reference)

    def test_missing_number_does_not_fall_back_to_global_id(self):
        """An existing canonical ID cannot rescue an absent visible number."""
        with self.assertRaisesRegex(TrackerError, 'No exact'):
            self.resolve('319')

    def test_recursive_scope_finds_child_without_prioritizing_root(self):
        """Duplicate numbers and titles across projects require a choice."""
        self.assertEqual(self.resolve('24').id, '322')
        self.client.tasks[322].update(index=21, title='Reviewer problem')
        for reference in ('21', 'Reviewer problem'):
            with self.subTest(reference=reference), self.assertRaises(TrackerError) as caught:
                self.resolve(reference)
            message = str(caught.exception)
            self.assertIn('Root (project 1)', message)
            self.assertIn('Child (project 2)', message)
            self.assertIn('ID 319', message)
            self.assertIn('ID 322', message)
        self.assertEqual(self.resolve('21', '--project', '2').id, '322')
        self.assertEqual(self.client.writes, [])

    def test_nonrecursive_binding_and_project_override_keep_scope(self):
        """An explicit project can narrow a binding, never widen it."""
        self.binding = Binding('vikunja', self.client.url, '1', False)
        with self.assertRaisesRegex(TrackerError, 'No exact'):
            self.resolve('24')
        for project in ('2', '9'):
            with self.assertRaisesRegex(TrackerError, 'outside'):
                self.resolve('21', '--project', project)

    def test_url_selects_canonical_task_without_adoption_redirect(self):
        """A URL points at its own object; old/outside objects are not copies."""
        self.assertEqual(self.resolve(self.client.url + '/tasks/21').id, '21')
        self.assertEqual(self.resolve(self.client.url + '/tasks/319?view=1#details').id, '319')
        for reference in (self.client.url + '/tasks/400',
                          'https://elsewhere.example/tasks/319',
                          self.client.url + '/tasks/319/other'):
            with self.subTest(reference=reference), self.assertRaises(TrackerError):
                self.resolve(reference)
        self.assertEqual(self.client.writes, [])

    def test_browser_url_survives_container_transport_translation(self):
        """Users paste public links, while the API may use a container host alias."""
        self.binding = Binding('vikunja', 'http://localhost:3456/vikunja', '1', True)
        self.client.url = 'http://host.containers.internal:3456/vikunja'
        self.adapter = VikunjaAdapter(self.client.url, 'token', self.binding, self.client)
        public = self.binding.server + '/tasks/319'
        self.assertEqual(self.resolve(public).id, '319')
        for found in (self.resolve('21'), self.adapter.get('319')):
            for full in (True, False):
                self.assertEqual(found.to_dict(full=full)['url'], public)
        self.assertEqual(self.client.url, 'http://host.containers.internal:3456/vikunja')

    def test_explicit_title_disambiguates_numeric_titles(self):
        """A title resembling a number remains reachable without guessing."""
        self.client.tasks[322]['title'] = '21'
        self.assertEqual(self.resolve('21', '--title').id, '322')
        self.assertEqual(self.resolve('21').id, '319')

    def test_canonical_result_reaches_update_without_number_resolution(self):
        """Passing the resolved ID to a write cannot switch to another #319."""
        self.client.tasks[322]['index'] = 319
        found = self.resolve('21')
        with patch.object(cli, 'context', return_value=(self.adapter, self.binding, None)):
            changed = cli.dispatch(cli.parser().parse_args(['update', found.id, '--title', 'Fixed']))
        self.assertEqual(changed.id, '319')
        self.assertEqual(self.client.tasks[319]['title'], 'Fixed')
        self.assertEqual(self.client.tasks[322]['title'], 'Resolution')

    def test_unbound_resolution_refuses_to_guess_project(self):
        """User numbers need a known project namespace."""
        self.binding = None
        with self.assertRaisesRegex(TrackerError, 'binding'):
            self.resolve('21')


class SyncMembershipTests(unittest.TestCase):
    def test_unknown_project_after_a_failed_lookup_stays_unverified(self):
        """Only a known other project proves exclusion; an empty project must keep the pending-read safeguard."""
        from unittest.mock import Mock
        from agent_box.tracker.core import Task
        adapter = Mock()
        adapter.get.side_effect = TrackerError("membership lookup failed", "provider")
        adapter.subtree.return_value = ["owner/repo"]
        adapter.context_relations.return_value = None
        binding = Mock(project="owner/repo", recursive=False)
        args = cli.parser().parse_args(["get", "5", "--no-comments"])
        with patch.dict(os.environ, AGENT_BOX_SYNC_SOURCE="1", AGENT_BOX_SYNC_PARENT=""):
            for project, expected in (("", cli.TrackerError), ("other/repo", cli.SyncReadScopeError)):
                adapter.context_neighbor.return_value = Task("5", project, "Neighbor")
                with self.subTest(project=project), self.assertRaises(expected) as caught:
                    cli.sync_task(adapter, binding, args)
                self.assertEqual(type(caught.exception) is cli.SyncReadScopeError, bool(project))
