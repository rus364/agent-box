"""The standalone smoke test must not depend on or disclose caller credentials."""
import os
import unittest
from unittest import mock

from agent_box import notify, selftest
from test_notify_service import fixture_route


class SelftestTests(unittest.TestCase):
    def test_notification_environment_cannot_change_selftest_routes(self):
        """An active session's grant must survive the isolated smoke checks."""
        route = fixture_route(container=True)
        with mock.patch.dict(os.environ, route):
            self.assertGreater(selftest.run_selftest(), 0)
            self.assertEqual({key: os.environ[key] for key in route}, route)

    def test_workspace_session_environment_does_not_fail_selftest(self):
        """Inside a box the session's AGENT_BOX_* variables must neither fail checks nor be lost."""
        session = {"AGENT_BOX_RUNTIME_CONFIG": "/nonexistent/config.json",
                   notify.NOTIFY_OFF_ENV: "1", "AGENT_BOX_PRIMARY_PROVIDER": "codex"}
        with mock.patch.dict(os.environ, session, clear=False):
            self.assertGreater(selftest.run_selftest(), 0)
            for name, value in session.items():
                self.assertEqual(os.environ[name], value)

    def test_failed_credential_check_does_not_disclose_values(self):
        """A bad credential result must identify the check without serializing secrets."""
        token = "test-only-token"
        chat_id = "test-only-chat-id"
        with mock.patch.object(notify, "configured_credentials", return_value=(token, chat_id)):
            with self.assertRaises(AssertionError) as caught:
                selftest.run_selftest()

        message = str(caught.exception)
        self.assertIn("no standalone destination by default", message)
        self.assertNotIn(token, message)
        self.assertNotIn(chat_id, message)
