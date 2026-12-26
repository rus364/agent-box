"""Priority chosen during task creation must survive into task selection."""
import unittest
from unittest.mock import patch

from agent_box.repo_binding import Binding
from agent_box.tracker import cli
from agent_box.tracker.vikunja import VikunjaAdapter
from tracker_fixtures import NativeClient, task


class PriorityClient(NativeClient):
    def post(self, path, body):
        if path.startswith('/projects/') and path.split('?')[0].endswith('/tasks'):
            self.writes.append((path, body))
            ident = max(self.tasks) + 1
            project = int(path.split('/')[2])
            self.tasks[ident] = task(ident, project, project * 10, project * 100, **body)
            return dict(self.tasks[ident])
        return super().post(path, body)


class PriorityTests(unittest.TestCase):
    def test_invalid_board_prevents_creation(self):
        """A missing lifecycle column is knowable before a task exists."""
        client = PriorityClient()
        client.boards[1]["buckets"][10].pop(1)
        adapter = VikunjaAdapter(client.url, "token", Binding("vikunja", client.url, "1"), client)
        with self.assertRaisesRegex(cli.TrackerError, "Ready"):
            adapter.create("1", "Work")
        self.assertEqual(client.writes, [])

    def test_create_identifies_the_task_after_initialization_or_tier_failure(self):
        """Even the first failed reread must give the operator a way back to the new task."""
        for method in ("read_task", "_relate_checked", "set_state", "set_tier"):
            client = PriorityClient()
            adapter = VikunjaAdapter(client.url, "token", Binding("vikunja", client.url, "1"), client)
            args = ["create", "--title", "Work", "--description-file", "/dev/null", "--tier", "2"]
            if method in ("_relate_checked", "set_state"):
                args.extend(["--parent", "5"])
            with self.subTest(method=method), patch.object(cli, "context", return_value=(adapter, adapter.binding, None)), \
                    patch.object(adapter, method, side_effect=cli.TrackerError("offline", "transport", True)):
                with self.assertRaisesRegex(cli.TrackerError, "8.*Do not create it again") as caught:
                    cli.dispatch(cli.parser().parse_args(args))
                self.assertEqual(caught.exception.category, "transport")
                self.assertIn(8, client.tasks)
                if method == "set_state":
                    # The creation check authorizes the child. Only the new parent link needs confirmation.
                    self.assertEqual(sum(path.startswith("/tasks/8?") for path in client.reads), 2)

    def test_create_without_a_task_id_reports_an_unknown_outcome(self):
        """A malformed success must never direct another write to an arbitrary task."""
        client = PriorityClient()
        adapter = VikunjaAdapter(client.url, "token", Binding("vikunja", client.url, "1"), client)
        with patch.object(client, "post", return_value={}), self.assertRaises(cli.TrackerError) as caught:
            adapter.create("1", "Work")
        self.assertEqual((caught.exception.category, caught.exception.retryable), ("unknown-outcome", False))

    def test_created_priority_is_visible_and_drives_ready_order_after_update(self):
        """CLI creation must not discard urgency already supported by the adapter."""
        client = PriorityClient()
        binding = Binding('vikunja', client.url, '1', True)
        adapter = VikunjaAdapter(client.url, 'token', binding, client)
        with patch.object(cli, 'context', return_value=(adapter, binding, None)), \
                patch.object(adapter, 'identity', return_value={'id': 7}):
            def run(*args):
                return cli.dispatch(cli.parser().parse_args(args))
            low = run('create', '--title', 'Ordinary', '--description-file', '/dev/null')
            high = run('create', '--title', 'Deadline', '--priority', '4', '--description-file', '/dev/null')
            self.assertEqual((low.priority, high.priority), (0, 4))
            for item in (low, high):
                run('state', item.id, 'Ready')
            self.assertEqual(run('next')['id'], high.id)
            changed = run('update', low.id, '--priority', '5')
            self.assertEqual(changed.priority, 5)
            self.assertEqual(run('next')['id'], low.id)
            rows = {row['id']: row for row in run('search')}
            self.assertEqual((rows[low.id]['priority'], rows[high.id]['priority']), (5, 4))
