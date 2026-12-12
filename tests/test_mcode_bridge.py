"""MiniMax reads a profile-wide registry even for simultaneous launches."""
import contextlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from agent_box import mcode_bridge as bridge, personal_browser, runtime

ISOLATED = runtime.BROWSER_MCP_SERVER_NAME
PERSONAL = personal_browser.SERVER

# Exercise the registered command as a child of the actual exec target.
PROVIDER = """
import json, os, subprocess, sys
from pathlib import Path
print("ready", flush=True)
for line in sys.stdin:
    servers = json.loads((Path(os.environ["MINIMAX_DATA_DIR"]) / "mcp.json").read_text())["mcpServers"]
    server = servers[line.strip()]
    query = json.dumps({"id":1, "method":"tools/list"}) + chr(10)
    response = subprocess.run([server["command"], *server["args"]], input=query, text=True,
                              capture_output=True, timeout=6, check=True)
    print(json.loads(response.stdout)["result"]["tools"], flush=True)
"""


class MiniMaxBridgeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.registry = self.root / "mcp.json"
        self.original = {"untouched": 1, "mcpServers": {"local": {"command": "mine"}}}
        self.registry.write_text(json.dumps(self.original))

    def provider(self, name=None):
        routes = {} if not name else {name: [sys.executable, "-c", "import sys; sys.stdin.readline(); "
                                             f"print('{{\"result\":{{\"tools\":[\"{name}\"]}}}}')"]}
        command = bridge.command([sys.executable, "-c", PROVIDER], routes)
        child = self.enterContext(subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                  text=True, env={"MINIMAX_DATA_DIR": str(self.root)}))
        self.addCleanup(child.terminate)
        self.assertEqual(child.stdout.readline().strip(), "ready")
        return child

    def test_permission_is_per_process_even_in_one_profile(self):
        """A disabled sibling must see no tools. Each active sibling gets only its own browser."""
        with bridge.registrations(self.root, {ISOLATED, PERSONAL}):
            for provider, allowed in ((self.provider(ISOLATED), ISOLATED), (self.provider(PERSONAL), PERSONAL),
                                      (self.provider(), None)):
                for name in (ISOLATED, PERSONAL):
                    provider.stdin.write(name + "\n")
                    provider.stdin.flush()
                    self.assertEqual(provider.stdout.readline().strip(), str([name] if name == allowed else []))

    def test_last_exit_preserves_user_edits_and_other_sessions(self):
        """Exiting out of order must not break discovery or remove a user's modified command."""
        with contextlib.ExitStack() as first, contextlib.ExitStack() as second:
            first.enter_context(bridge.registrations(self.root, {PERSONAL}))
            second.enter_context(bridge.registrations(self.root, {ISOLATED}))
            first.close()
            doc = json.loads(self.registry.read_text())
            self.assertIn(ISOLATED, doc["mcpServers"])
            doc["mcpServers"][PERSONAL]["enabled"] = False
            self.registry.write_text(json.dumps(doc))
        del doc["mcpServers"][ISOLATED]
        self.assertEqual(json.loads(self.registry.read_text()), doc)

    def test_disabled_or_conflicting_server_is_not_replaced(self):
        """An existing server name is not authorization to start an agent-box browser."""
        self.original["mcpServers"][PERSONAL] = {"command": "owner", "enabled": False}
        self.registry.write_text(json.dumps(self.original))
        with bridge.registrations(self.root, {PERSONAL}) as notices:
            self.assertIn(PERSONAL, str(notices))
        self.assertEqual(json.loads(self.registry.read_text()), self.original)

    def test_malformed_and_linked_settings_stay_untouched(self):
        """A symlink or duplicate key cannot safely carry a temporary registration."""
        bad = '{"a": 1, "a": 2}'
        self.registry.write_text(bad)
        with self.assertRaises(ValueError), bridge.registrations(self.root, {ISOLATED}):
            self.fail("accepted duplicate keys")
        self.assertEqual(self.registry.read_text(), bad)
        target = self.registry.rename(self.root / "mine")
        self.registry.symlink_to(target)
        with self.assertRaises(ValueError), bridge.registrations(self.root, {ISOLATED}):
            self.fail("accepted symlink")
        self.assertTrue(self.registry.is_symlink())
        self.assertEqual(target.read_text(), bad)
