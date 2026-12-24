"""Several desktop profiles reach the agent through one server, without mixing them up."""
from contextlib import contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from agent_box import browser, browser_profiles, config_menu, launch_options, personal_browser, personal_config, runtime
from agent_box.config import Config, PersonalBrowserConfig
from agent_box.errors import AgentBoxError
from test_config_menu import Screen, select

TOOL = {"name": "browser_navigate", "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}},
                                                    "required": ["url"]}}
#: A Playwright MCP stand-in that says which profile's process answered.
SERVER = """
import json, sys
name, wrong_token, waiting = sys.argv[1], sys.argv[2], None
def say(**message): print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)
for line in sys.stdin:
    message = json.loads(line)
    method, arguments = message.get("method"), message.get("params", {}).get("arguments", {})
    if method == "initialize":
        say(id=message["id"], result={})
    elif method == "notifications/cancelled":
        say(id=waiting, result={"content": [{"type": "text", "text": f"{name} cancelled"}]})
    elif method == "tools/call":
        url = arguments["url"]
        if url == "crash": sys.exit(1)
        if url in ("hold", "ask"): waiting = message["id"]
        if url == "ask": say(id=0, method="roots/list")
        elif url == "wrong-token": say(id=message["id"], result={"isError": True, "content": [{"type": "text", "text": wrong_token}]})
        elif url != "hold": say(id=message["id"], result={"content": [{"type": "text", "text": f"{name} {arguments}"}]})
    elif method is None:
        say(id=waiting, result={"content": [{"type": "text", "text": f"{name} got {message}"}]})
"""


class RelayTests(unittest.TestCase):
    def setUp(self):
        self.lacking = {}
        self.started, self.released, self.broken = [], [], {"chrome:Gone": AgentBoxError("no such browser")}
        incoming, self.agent = os.pipe()
        answers, outgoing = os.pipe()
        self.agent = os.fdopen(self.agent, "wb")
        self.answers = queue.Queue()
        self.relay = browser_profiles.Relay(
            os.fdopen(incoming, "rb"), os.fdopen(outgoing, "wb"),
            [("chrome:Default", "Work"), ("chromium:Default", "Home"), ("chrome:Gone", "Old")],
            self.start, lambda _client: [TOOL], "Not available: chrome:Profile 2 (Bank): no longer exists",
            self.lacking.get)
        self.thread = threading.Thread(target=self.relay.run, daemon=True)
        self.thread.start()

        def read():
            with os.fdopen(answers, "rb") as stream:
                for line in stream:
                    self.answers.put(json.loads(line))

        threading.Thread(target=read, daemon=True).start()
        self.addCleanup(self.finish)
        self.send(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        self.assertEqual(self.answer()["result"]["protocolVersion"], "2025-06-18")

    def start(self, ident):
        if ident in self.broken:
            raise self.broken[ident]
        self.started.append(ident)
        process = subprocess.Popen([sys.executable, "-c", SERVER, ident, personal_browser.TOKEN_TIMEOUT],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        return process, lambda: self.released.append(ident)

    def finish(self):
        if not self.agent.closed:
            self.agent.close()
        self.thread.join(20)
        self.assertFalse(self.thread.is_alive())
        self.relay.source.close()
        self.relay.sink.close()

    def post(self, message):
        self.agent.write(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")
        self.agent.flush()

    def send(self, ident, method, params=None):
        self.post({"id": ident, "method": method, "params": params or {}})

    def call(self, ident, url, profile=None):
        self.send(ident, "tools/call", {"name": TOOL["name"], "arguments": {
            "url": url, **({"profile": profile} if profile else {})}})

    def answer(self):
        return self.answers.get(timeout=20)

    def text(self, answer, ident):
        self.assertEqual(answer["id"], ident)
        return answer["result"]["content"][0]["text"]

    def test_tools_name_the_profiles_and_start_none_of_them(self):
        """Listing happens in every session, while a connection asks the user for consent."""
        self.send(2, "tools/list")
        listing, navigate = self.answer()["result"]["tools"]
        self.assertEqual(listing["name"], "browser_profiles")
        for part in ("chrome:Default: Work", "chromium:Default: Home", "chrome:Profile 2 (Bank): no longer exists"):
            self.assertIn(part, listing["description"])
        self.assertEqual(navigate["inputSchema"]["required"], ["profile", "url"])
        self.assertEqual(navigate["inputSchema"]["properties"]["profile"]["enum"],
                         ["chrome:Default", "chromium:Default", "chrome:Gone"])
        self.assertEqual(TOOL["inputSchema"]["required"], ["url"])
        self.assertEqual(self.started, [])

    def test_the_list_shows_what_a_profile_lacks_now(self):
        """The user may install the extension after the session started."""
        for ident, lacking in ((2, {"chrome:Default": "extension not installed"}), (3, {})):
            self.lacking.clear()
            self.lacking.update(lacking)
            self.send(ident, "tools/call", {"name": "browser_profiles", "arguments": {}})
            text = self.text(self.answer(), ident)
            self.assertEqual("chrome:Default: Work (extension not installed" in text, bool(lacking))
        self.assertEqual(self.started, [])

    def test_each_call_reaches_only_the_named_profile(self):
        """An action in the wrong profile would use another account."""
        self.call(2, "https://a", "chrome:Default")
        self.assertEqual(self.text(self.answer(), 2), "chrome:Default {'url': 'https://a'}")
        self.assertEqual(self.started, ["chrome:Default"])
        self.call(3, "https://b", "chromium:Default")
        self.assertEqual(self.text(self.answer(), 3), "chromium:Default {'url': 'https://b'}")
        self.call(4, "https://c", "chrome:Default")
        self.assertIn("https://c", self.text(self.answer(), 4))
        self.assertEqual(self.started, ["chrome:Default", "chromium:Default"])

    def test_a_missing_or_unknown_profile_is_never_guessed(self):
        """Falling back to some profile would act in an account nobody chose."""
        for ident, profile in ((2, None), (3, "chrome:Profile 2"), (4, ["chrome:Default"]), (5, {"id": 1})):
            with self.subTest(profile=profile):
                self.call(ident, "https://a", profile)
                answer = self.answer()
                self.assertTrue(answer["result"]["isError"])
                self.assertIn("chrome:Default: Work", self.text(answer, ident))
        self.assertEqual(self.started, [])

    def test_one_profile_waiting_for_consent_does_not_hold_up_another(self):
        """Consent waits for the user, who may be busy approving the other profile."""
        self.call(2, "hold", "chrome:Default")
        self.call(3, "https://b", "chromium:Default")
        self.assertIn("https://b", self.text(self.answer(), 3))
        self.post({"method": "notifications/cancelled", "params": {"requestId": 2}})
        self.assertEqual(self.text(self.answer(), 2), "chrome:Default cancelled")

    def test_a_refused_token_names_only_that_profile_and_says_how_to_retry(self):
        """The timeout needs an actionable profile name, and the other account must stay reachable."""
        self.call(2, "wrong-token", "chrome:Default")
        reply = self.answer()
        self.assertTrue(reply["result"]["isError"])
        text = self.text(reply, 2)
        for part in ("Work (chrome:Default)", "extension is enabled", "Approve the consent page",
                     "wait a minute", "repeat the call"):
            self.assertIn(part, text)
        self.assertNotIn(personal_browser.TOKEN_ENV, text)
        self.call(3, "https://b", "chromium:Default")
        self.assertIn("https://b", self.text(self.answer(), 3))

    def test_a_failed_or_ended_profile_leaves_the_others_and_can_reconnect(self):
        """Closing one browser must not take away the session's other accounts."""
        self.call(2, "https://a", "chromium:Default")
        self.answer()
        self.call(3, "https://a", "chrome:Gone")
        answer = self.answer()
        self.assertTrue(answer["result"]["isError"])
        self.assertIn("chrome:Gone (Old): no such browser", self.text(answer, 3))
        self.call(4, "crash", "chrome:Default")
        self.assertIn("connection ended. Call the tool again", self.text(self.answer(), 4))
        self.call(5, "https://again", "chrome:Default")
        self.assertIn("https://again", self.text(self.answer(), 5))
        self.assertEqual(self.released, ["chrome:Default"])
        self.call(6, "https://b", "chromium:Default")
        self.assertIn("https://b", self.text(self.answer(), 6))
        self.assertEqual(self.started.count("chromium:Default"), 1)

    def test_a_queued_call_is_answered_once_after_the_one_before_it_failed(self):
        """Reporting it as failed and running it later would make the agent repeat the action."""
        entered, go = threading.Event(), threading.Event()
        start = self.relay.profiles["chrome:Default"].start

        def first_start_fails(ident):
            self.relay.profiles[ident].start = start
            entered.set()
            go.wait(20)
            raise AgentBoxError("not ready yet")

        self.relay.profiles["chrome:Default"].start = first_start_fails
        self.call(2, "https://a", "chrome:Default")
        self.assertTrue(entered.wait(20))
        self.call(3, "https://b", "chrome:Default")
        while len(self.relay.profiles["chrome:Default"].pending) < 2:
            threading.Event().wait(.02)
        go.set()
        self.assertIn("not ready yet", self.text(self.answer(), 2))
        self.assertEqual(self.text(self.answer(), 3), "chrome:Default {'url': 'https://b'}")
        self.assertTrue(self.answers.empty())

    def test_a_late_end_of_the_old_connection_leaves_calls_on_the_new_one(self):
        """Reporting a running call as failed would make the agent repeat the action."""
        profile = self.relay.profiles["chrome:Default"]
        fail, ending, go, done = profile.fail, threading.Event(), threading.Event(), threading.Event()

        def late(reason, *calls):
            if threading.current_thread() is profile.thread:
                fail(reason, *calls)
                return
            ending.set()
            go.wait(20)
            fail(reason, *calls)
            done.set()

        self.call(2, "https://a", "chrome:Default")
        self.answer()
        with patch.object(profile, "fail", side_effect=late):
            profile.process.terminate()
            self.assertTrue(ending.wait(20))
            self.call(3, "hold", "chrome:Default")
            while not profile.sent or len(self.started) < 2:
                threading.Event().wait(.02)
            go.set()
            self.assertTrue(done.wait(20))
        self.post({"method": "notifications/cancelled", "params": {"requestId": 3}})
        self.assertEqual(self.text(self.answer(), 3), "chrome:Default cancelled")

    def test_a_question_from_one_profiles_server_gets_its_own_answer(self):
        """Both servers number their questions from zero, so an unmarked answer could reach either."""
        self.call(2, "ask", "chrome:Default")
        self.call(3, "ask", "chromium:Default")
        questions = [self.answer(), self.answer()]
        self.assertEqual({question["method"] for question in questions}, {"roots/list"})
        self.assertEqual(len({question["id"] for question in questions}), 2)
        for question in questions:
            self.post({"id": question["id"], "result": {"roots": [question["id"]]}})
        for answer in (self.answer(), self.answer()):
            profile = {2: "chrome:Default", 3: "chromium:Default"}[answer["id"]]
            text = self.text(answer, answer["id"])
            self.assertTrue(text.startswith(f"{profile} got") and f"['{profile}:0']" in text and "'id': 0" in text, text)

    def test_the_agents_exit_ends_every_profile_even_during_a_call(self):
        """A leftover connection would keep access to the browser after the session."""
        self.call(2, "https://b", "chromium:Default")
        self.answer()
        self.call(3, "hold", "chrome:Default")
        while len(self.started) < 2:
            threading.Event().wait(.02)
        self.agent.close()
        self.thread.join(20)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(sorted(self.released), ["chrome:Default", "chromium:Default"])

    def test_the_agents_exit_drops_a_queued_call_before_it_can_start_a_profile(self):
        """A queued call could open an installation page or container after its agent has left."""
        profile = self.relay.profiles["chrome:Default"]
        entered, resume, stopping = threading.Event(), threading.Event(), threading.Event()
        stop = profile.stop

        def fail_start(_ident):
            entered.set()
            resume.wait(20)
            raise AgentBoxError("not ready yet")

        def shutdown():
            stop()
            stopping.set()

        with patch.object(profile, "start", side_effect=fail_start) as start, \
                patch.object(profile, "stop", side_effect=shutdown):
            try:
                self.call(2, "https://a", "chrome:Default")
                self.assertTrue(entered.wait(20))
                self.call(3, "https://b", "chrome:Default")
                self.send(4, "ping")
                self.assertEqual(self.answer()["id"], 4)
                self.agent.close()
                self.assertTrue(stopping.wait(20))
            finally:
                resume.set()
            self.thread.join(20)
            self.assertFalse(self.thread.is_alive())
            start.assert_called_once_with("chrome:Default")


class Desktop(unittest.TestCase):
    """Chrome and Chromium with their own profile stores."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.installed = {"google-chrome-stable": "chrome", "chromium": "chromium"}
        for patcher in (patch.dict(os.environ, {"DISPLAY": ":0"}, clear=True),
                        patch.object(runtime, "inside_box", return_value=False),
                        patch.object(personal_browser.shutil, "which",
                                     side_effect=lambda name: f"/opt/{name}" if name in self.installed else None),
                        patch.object(personal_browser, "browser_user_data_dir",
                                     side_effect=lambda path: self.root / self.installed[Path(path).name])):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.browser("chrome", {"Profile 10": ("Bank", {}), "Default": ("Work", {"state": 1}),
                                "Profile 2": ("Home", {"state": 1})})
        self.browser("chromium", {"Default": ("Tests", {"state": 0})})

    def browser(self, name, profiles):
        root = self.root / name
        for directory, (_, entry) in profiles.items():
            (root / directory).mkdir(parents=True, exist_ok=True)
            settings = {personal_browser.EXTENSION: entry} if entry else {}
            (root / directory / "Preferences").write_text(json.dumps({"extensions": {"settings": settings}}))
        (root / "Local State").write_text(json.dumps({"profile": {
            "last_used": "Profile 2", "info_cache": {key: {"name": label} for key, (label, _) in profiles.items()}}}))

    def prepare(self, *profiles, browser="auto"):
        return personal_browser.prepare(PersonalBrowserConfig(True, browser, list(profiles)))


class DiscoveryTests(Desktop):
    def test_profiles_of_both_browsers_are_listed_by_the_names_users_know(self):
        """Directories such as Profile 2 mean nothing to the person choosing."""
        found, problems = personal_browser.discover()
        self.assertEqual(found, [("chrome:Default", "Work", "registered"), ("chrome:Profile 2", "Home", "registered"),
                                 ("chrome:Profile 10", "Bank", "missing"), ("chromium:Default", "Tests", "disabled")])
        self.assertEqual(problems, [])
        del self.installed["chromium"]
        self.assertEqual(len(personal_browser.discover()[0]), 3)

    def test_profiles_with_the_same_name_stay_distinguishable_in_the_menu(self):
        """Browsers allow equal names; a choice between identical rows could connect the wrong account."""
        self.browser("chrome", {"Default": ("Work", {"state": 1}), "Profile 2": ("Work", {"state": 1})})
        self.browser("chromium", {"Default": ("Work", {"state": 1})})
        labels = personal_browser.choices([])[1]
        self.assertEqual(labels[1:-1], ["Work (chrome:Default)", "Work (chrome:Profile 2)", "Work (chromium:Default)"])

    def test_a_damaged_browser_file_hides_neither_the_other_browser_nor_the_reason(self):
        """An empty list would read as a computer without profiles."""
        for text in ("{", "[]", '{"profile": {"info_cache": []}}'):
            with self.subTest(text=text):
                (self.root / "chrome/Local State").write_text(text)
                found, problems = personal_browser.discover()
                self.assertEqual([ident for ident, _, _ in found], ["chromium:Default"])
                self.assertIn("chrome/Local State", problems[0])

    def test_a_profile_that_cannot_be_listed_can_be_typed_beside_the_listed_ones(self):
        """Chrome's damaged file must not leave only Chromium to choose from."""
        import curses

        (self.root / "chrome/Local State").write_text("{")
        config = Config()
        path = ("host", "personal_browser")
        for typed, expected in (("chrome:Default, chromium:Default", ["chrome:Default", "chromium:Default"]), ("../x", [])):
            with self.subTest(typed=typed):
                screen = Screen([*select("host"), "\n", *select("personal_browser", ("host",)), "\n",
                                 *select("profiles", path), "\n", curses.KEY_END, " ", "\n", *typed, "\n",
                                 "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"])
                with patch.object(config_menu.sys.stdin, "isatty", return_value=True), \
                        patch.object(config_menu.sys.stdout, "isatty", return_value=True), \
                        patch.object(curses, "wrapper", side_effect=lambda callback: callback(screen)), \
                        patch.object(curses, "curs_set"):
                    result = config_menu.edit(config)
                self.assertEqual(result.config.host.personal_browser.profiles, expected)
        self.assertIn("chrome/Local State", personal_browser.choices([])[2][-1])

    def test_a_malformed_selection_is_named_before_anything_uses_it(self):
        """A stray comma must not fall back to the last-used account, nor a hand edit hide the settings."""
        config = Config.from_dict({"host": {"personal_browser": {"profiles": None}}})
        self.assertIsNone(config.to_dict()["host"]["personal_browser"]["profiles"])
        self.assertIn("profiles must be a list", config.host.personal_browser.validate()[0])
        with self.assertRaisesRegex(AgentBoxError, "needs a profile"):
            launch_options.apply(Config(), {"personal-browser-profile": " , "})

    def test_one_launch_can_return_to_the_last_used_profile(self):
        """With all saved, omitting the option keeps all, and an empty value is refused as a mistake."""
        config = Config()
        config.host.personal_browser.profiles = ["all"]
        launch_options.apply(config, {"personal-browser-profile": "last"})
        self.assertEqual(config.host.personal_browser.profiles, [])

    def test_the_browser_preference_only_resolves_bare_directories(self):
        """Both browsers stay selectable, including saved choices and profiles selected by all."""
        import curses

        config = Config()
        config.host.personal_browser = PersonalBrowserConfig(True, "chromium", ["Default", "chrome:Old"])
        path = ("host", "personal_browser")
        screen = Screen([*select("host"), "\n", *select("personal_browser", ("host",)), "\n",
                         *select("profiles", path), "\n",
                         curses.KEY_DOWN, curses.KEY_DOWN, " ", "\n", "\x1b", "\x1b",
                         curses.KEY_END, curses.KEY_UP, "\n"])
        with patch.object(config_menu.sys.stdin, "isatty", return_value=True), \
                patch.object(config_menu.sys.stdout, "isatty", return_value=True), \
                patch.object(curses, "wrapper", side_effect=lambda callback: callback(screen)), \
                patch.object(curses, "curs_set"):
            result = config_menu.edit(config)
        self.assertEqual(result.config.host.personal_browser.profiles,
                         ["chrome:Profile 2", "chromium:Default", "chrome:Old"])
        self.assertEqual([profile["id"] for profile in self.prepare("chrome:Default", browser="chromium")[0]["profiles"]],
                         ["chrome:Default"])
        self.assertEqual([profile["id"] for profile in self.prepare("all", browser="chromium")[0]["profiles"]],
                         ["chrome:Default", "chrome:Profile 2", "chrome:Profile 10", "chromium:Default"])


class SelectionTests(Desktop):
    def test_launch_notices_only_ask_for_consent_where_it_is_still_needed(self):
        """The checkbox covers all known profiles while an unknown directory still requires consent."""
        for enabled in (False, True):
            config = PersonalBrowserConfig(True, profiles=["chrome:Default", "chrome:Profile 2", "chromium:Default"],
                                           auto_connect=enabled)
            path = personal_browser.browser_user_data_dir.side_effect
            with patch.object(personal_browser, "browser_user_data_dir",
                              side_effect=lambda name: path(name) if not name.endswith("/chromium") else None):
                selection, notice = personal_browser.prepare(config)
            self.assertEqual([profile["auto_connect"] for profile in selection["profiles"]], [enabled, enabled, False])
            self.assertEqual("without confirmation: chrome:Default, chrome:Profile 2" in notice, enabled)
            consent = "chromium:Default" if enabled else "chrome:Default, chrome:Profile 2, chromium:Default"
            self.assertIn(f"opens for: {consent}", notice)

    def test_profiles_without_the_extension_stay_available_and_are_named(self):
        """Skipping them would need a new session after installing the extension; nothing opens before use."""
        with patch.object(personal_browser.subprocess, "Popen") as opened:
            selection, notice = self.prepare("Default", "chrome:Default", "chrome:Profile 10", "chromium:Default", "chrome:Old")
        opened.assert_not_called()
        self.assertEqual([(item["id"], item["label"], item["argv"]) for item in selection["profiles"]],
                         [("chrome:Default", "Work", ["/opt/google-chrome-stable", "--profile-directory=Default"]),
                          ("chrome:Profile 10", "Bank", ["/opt/google-chrome-stable", "--profile-directory=Profile 10"]),
                          ("chromium:Default", "Tests", ["/opt/chromium", "--profile-directory=Default"])])
        self.assertEqual(selection["note"], "Not available: chrome:Old (Old): no longer exists")
        for part in ("chrome:Profile 10 (Bank): extension not installed", "chromium:Default (Tests): extension disabled",
                     selection["note"]):
            self.assertIn(part, notice)
        self.assertTrue(browser.several(selection))

    def test_the_extension_can_be_installed_during_the_session(self):
        """The agent's first call opens the page once; after installing, the same call goes through."""
        profile = self.prepare("chrome:Default", "chrome:Profile 10")[0]["profiles"][1]
        asked = set()
        with patch.object(personal_browser.subprocess, "Popen") as opened:
            for _ in range(2):
                with self.assertRaisesRegex(AgentBoxError, "page is open.*Ask the user to install.*repeat the call"):
                    personal_browser.require_extension(profile, asked)
            opened.assert_called_once()
            self.assertEqual(opened.call_args.args[0],
                             ["/opt/google-chrome-stable", "--profile-directory=Profile 10", personal_browser.STORE])
            self.browser("chrome", {"Profile 10": ("Bank", {"state": 0})})
            with self.assertRaisesRegex(AgentBoxError, "chrome://extensions"):
                personal_browser.require_extension(profile, asked)
            self.browser("chrome", {"Profile 10": ("Bank", {"state": 1})})
            personal_browser.require_extension(profile, asked)
            opened.assert_called_once()
        with patch.object(personal_browser.subprocess, "Popen", side_effect=OSError), \
                self.assertRaises(AgentBoxError) as failure:
            self.browser("chrome", {"Profile 10": ("Bank", {})})
            personal_browser.require_extension(profile, set())
        self.assertNotIn("page is open", str(failure.exception))
        self.assertIn(personal_browser.STORE, str(failure.exception))

    def test_a_project_narrows_all_profiles_and_returns_to_them(self):
        """The owner grants everything once and restricts single projects, not the other way round."""
        config = Config()
        config.host.personal_browser = PersonalBrowserConfig(True, "auto", ["all"])
        for settings, enabled, profiles in (
                ({"profiles": ["chrome:Default"]}, True, ["chrome:Default"]),
                ({"enabled": False}, False, ["all"]), ({}, True, ["all"])):
            with self.subTest(settings=settings):
                merged = personal_config.layered(config, {}, {"host": {"personal_browser": settings}} if settings else {})
                self.assertEqual((merged.host.personal_browser.enabled, merged.host.personal_browser.profiles),
                                 (enabled, profiles))
        self.assertEqual(config.host.personal_browser.profiles, ["all"])

    def test_all_follows_the_profiles_found_at_launch(self):
        """A saved list would miss a profile created later."""
        found = ["chrome:Default", "chrome:Profile 2", "chrome:Profile 10", "chromium:Default"]
        self.assertEqual([item["id"] for item in self.prepare("all")[0]["profiles"]], found)
        self.browser("chromium", {"Default": ("Tests", {"state": 0}), "Profile 1": ("New", {"state": 1})})
        self.assertEqual([item["id"] for item in self.prepare("all")[0]["profiles"]], [*found, "chromium:Profile 1"])

    def test_all_with_the_only_profile_behaves_like_choosing_it(self):
        """There is nothing to choose between, so calls need no argument and launch gives the advice."""
        del self.installed["google-chrome-stable"]
        self.browser("chromium", {"Default": ("Tests", {"state": 1})})
        selection, _ = self.prepare("all", browser="chromium")
        self.assertFalse(browser.several(selection))
        self.browser("chromium", {"Default": ("Tests", {})})
        with patch.object(personal_browser.subprocess, "Popen") as opened, \
                self.assertRaisesRegex(AgentBoxError, "opened its installation page"):
            self.prepare("all", browser="chromium")
        opened.assert_called_once()

    def test_a_single_remaining_profile_keeps_the_plain_connection_and_launch_check(self):
        """An unavailable choice should not add a tool argument or delay extension setup."""
        selection, notice = self.prepare("chrome:Default", "chrome:Old")
        self.assertFalse(browser.several(selection))
        self.assertEqual(browser.single(selection)["id"], "chrome:Default")
        self.assertIn("chrome:Old (Old): no longer exists", notice)
        with patch.object(personal_browser.subprocess, "Popen") as opened, \
                self.assertRaisesRegex(AgentBoxError, "opened its installation page.*chrome:Old .*no longer exists"):
            self.prepare("chrome:Profile 10", "chrome:Old")
        self.assertEqual(opened.call_args.args[0],
                         ["/opt/google-chrome-stable", "--profile-directory=Profile 10", personal_browser.STORE])

    def test_no_existing_profile_explains_each_reason(self):
        """A server without profiles would leave the agent with tools that cannot work."""
        with self.assertRaisesRegex(AgentBoxError, "chrome:Old .*no longer exists.*chromium:Gone .*no longer exists"):
            self.prepare("chrome:Old", "chromium:Gone")

    def test_one_profile_keeps_the_plain_connection(self):
        """Existing sessions of one profile need neither an extra argument nor a relay."""
        for chosen, expected in ((["chrome:Default"], "chrome:Default"), ([], "chrome:Profile 2")):
            with self.subTest(chosen=chosen):
                selection, _ = self.prepare(*chosen)
                self.assertEqual([item["id"] for item in selection["profiles"]], [expected])
                self.assertFalse(browser.several(selection))
        with self.assertRaisesRegex(AgentBoxError, "chrome:Old no longer exists"):
            self.prepare("chrome:Old")

    def test_a_closed_profile_is_opened_before_its_consent_page(self):
        """The extension's page cannot open in a profile whose extension is not running yet."""
        profile = self.prepare("chrome:Default")[0]["profiles"][0]
        lock = Path(profile["directory"]) / personal_browser.PROFILE_LOCK
        lock.parent.mkdir()
        lock.touch()
        self.assertFalse(personal_browser.loaded(profile["directory"]))
        holder = []

        def start(argv, **_kwargs):
            self.assertEqual(argv, profile["argv"])
            holder.append(real([sys.executable, "-c", "import fcntl,sys; f=open(sys.argv[1],'w'); fcntl.lockf(f,fcntl.LOCK_EX);"
                                "print(flush=True); sys.stdin.read()", str(lock)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE))
            holder[0].stdout.readline()

        real = subprocess.Popen
        with patch.object(personal_browser.subprocess, "Popen", side_effect=start) as opened, \
                patch.object(personal_browser, "EXTENSION_START_DELAY", 0):
            personal_browser.open_profile(profile, threading.Event())
            try:
                self.assertTrue(personal_browser.loaded(profile["directory"]))
                personal_browser.open_profile(profile, threading.Event())
                self.assertEqual(opened.call_count, 1)
            finally:
                holder[0].communicate()


class ContainerTests(unittest.TestCase):
    ARGV = ["podman", "run", "--name", "prepared", "image"]

    def test_only_known_profiles_get_a_deadline_in_a_mixed_session(self):
        """An unknown profile directory still allows unhurried approval in its consent page."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            saved = PersonalBrowserConfig(auto_connect=True)
            profiles = [{"id": ident, "label": ident, "directory": directory, "argv": []}
                        for ident, directory in (("chrome:Default", str(root / "Default")),
                                                 ("chrome:Profile 2", str(root / "Profile 2")), ("chromium", ""))]
            for profile in profiles[:2]:
                Path(profile["directory"]).mkdir()
            with (patch.object(personal_browser, "STATE_ROOT", root),
                  patch.object(browser, "create_container") as created, patch.object(browser, "remove_container"),
                  patch.object(browser.subprocess, "Popen")):
                desktop = {"note": "", "profiles": [personal_browser.connection_policy(profile, saved)
                                                    for profile in profiles]}
                session = browser.relay(self.ARGV, desktop, [], None)
                for ident, profile in session.profiles.items():
                    _, release = profile.start(ident)
                    args = created.call_args.args[0]
                    release()
                    self.assertEqual(personal_browser.TOKEN_ARGUMENT in args, ident.startswith("chrome:"))
                session.run()

    def test_profiles_have_their_own_container_and_opener(self):
        """A shared name lets one profile's cleanup remove another's connection."""
        opened, removed = [], []

        @contextmanager
        def opener(argv, profile):
            opened.append((argv[3], profile["id"]))
            yield argv
            opened.remove((argv[3], profile["id"]))

        desktop = {"note": "", "profiles": [{"id": ident, "label": ident, "argv": [], "directory": ""}
                                            for ident in ("chrome:Default", "chromium:Default")]}
        with patch.object(browser.personal_browser, "opener", side_effect=opener), \
                patch.object(browser, "create_container", side_effect=lambda argv: argv) as created, \
                patch.object(browser, "remove_container", side_effect=lambda argv: removed.append(argv[3])), \
                patch.object(browser.subprocess, "Popen"):
            session = browser.relay(self.ARGV, desktop, [], None)
            releases = [profile.start(ident)[1] for ident, profile in session.profiles.items()]
            names = [call.args[0][3] for call in created.call_args_list]
            self.assertEqual(opened, list(zip(names, ("chrome:Default", "chromium:Default"))))
            self.assertEqual(len({*names, "prepared"}), 3)
            releases[0]()
            self.assertEqual((removed, [name for name, _ in opened]), ([names[0]], [names[1]]))
            releases[1]()
            with patch.object(browser.personal_browser, "require_extension", side_effect=AgentBoxError("install it")), \
                    self.assertRaisesRegex(AgentBoxError, "install it"):
                session.profiles["chrome:Default"].start("chrome:Default")
            self.assertEqual((opened, created.call_count), ([], 2))
            with patch.object(browser.subprocess, "Popen", side_effect=OSError("no podman")), self.assertRaises(OSError):
                session.profiles["chrome:Default"].start("chrome:Default")
            self.assertEqual((opened, len(removed)), ([], 3))
            session.run()

    def test_the_tool_list_is_read_once_without_touching_a_profile(self):
        """Asking a profile's own connection would make every session request consent."""
        server = ("import json,sys\nfor line in sys.stdin:\n m=json.loads(line)\n"
                  " if 'id' in m: print(json.dumps({'id': m['id'], 'result': {'tools': [{'name': 'x'}]}}), flush=True)\n")
        with tempfile.TemporaryDirectory() as temporary, patch.object(browser, "STATE_ROOT", Path(temporary)), \
                patch.object(browser, "create_container", return_value=[sys.executable, "-c", server]) as created, \
                patch.object(browser, "remove_container") as removed, \
                patch.object(browser.personal_browser, "opener") as opener:
            for _ in range(2):
                self.assertEqual(browser.browser_tools(self.ARGV, {}), [{"name": "x"}])
            self.assertEqual((created.call_count, removed.call_count), (1, 1))
            opener.assert_not_called()

    def test_a_tool_listing_that_cannot_attach_or_is_abandoned_leaves_no_container(self):
        """Session cleanup knows only the prepared name, not this container's own."""
        with tempfile.TemporaryDirectory() as temporary, patch.object(browser, "STATE_ROOT", Path(temporary)), \
                patch.object(browser, "create_container", side_effect=lambda argv: argv), \
                patch.object(browser, "remove_container") as removed:
            with patch.object(browser.subprocess, "Popen", side_effect=OSError("no podman")), self.assertRaises(OSError):
                browser.browser_tools(self.ARGV, {})
            removed.assert_called_once()
            self.assertNotEqual(removed.call_args.args[0][3], "prepared")
            session = browser.relay(self.ARGV, {"note": "", "profiles": []}, [], None)
            with patch.object(browser, "create_container", return_value=[sys.executable, "-c", "import time; time.sleep(60)"]):
                waiting = threading.Thread(target=lambda: self.assertRaises(ValueError, session.tools, {}), daemon=True)
                waiting.start()
                while session.probe is None:
                    threading.Event().wait(.02)
                session.abandon()
                waiting.join(10)
            self.assertFalse(waiting.is_alive())
            self.assertEqual(removed.call_count, 2)

    def test_a_slow_container_removal_neither_ends_the_profile_nor_is_forgotten(self):
        """Its worker would stop answering, and the container would outlive the session."""
        desktop = {"note": "", "profiles": [{"id": "chrome:Default", "label": "Work", "argv": [], "directory": ""}]}
        with patch.object(browser.personal_browser, "opener", side_effect=lambda argv, _profile: contextmanager(lambda: iter([argv]))()), \
                patch.object(browser, "create_container", side_effect=lambda argv: argv), \
                patch.object(browser, "remove_container", side_effect=[subprocess.TimeoutExpired("podman", 20), None]) as removed, \
                patch.object(browser.subprocess, "Popen"):
            session = browser.relay(self.ARGV, desktop, [], None)
            session.profiles["chrome:Default"].start("chrome:Default")[1]()
            removed.assert_called_once()
            session.run()
            self.assertEqual(removed.call_args_list[0], removed.call_args_list[1])

    def test_a_slow_tool_list_container_removal_keeps_the_reply_and_is_retried(self):
        """A cleanup timeout must not hide the tools or orphan the probe container."""
        desktop = {"note": "", "profiles": [{"id": ident, "label": ident, "argv": [], "directory": ""}
                                            for ident in ("chrome:Default", "chromium:Default")]}
        requests = [{"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                    {"id": 2, "method": "tools/list"}, {"id": 3, "method": "ping"}]
        source = [json.dumps(message) for message in requests]
        sink = BytesIO()
        process = Mock(stdin=BytesIO(), stdout=BytesIO(json.dumps({"id": 2, "result": {"tools": [TOOL]}}).encode()))
        process.poll.return_value = 0
        with tempfile.TemporaryDirectory() as temporary, patch.object(browser, "STATE_ROOT", Path(temporary)), \
                patch.object(browser, "create_container", side_effect=lambda argv: argv), \
                patch.object(browser, "remove_container", side_effect=[subprocess.TimeoutExpired("podman", 20), None]) as removed, \
                patch.object(browser.subprocess, "Popen", return_value=process):
            session = browser.relay(self.ARGV, desktop, source, sink)
            session.finishing = removed.assert_called_once
            session.run()
        initialized, listed, ping = map(json.loads, sink.getvalue().splitlines())
        self.assertEqual((initialized["id"], listed["id"], ping["id"]), (1, 2, 3))
        self.assertEqual([tool["name"] for tool in listed["result"]["tools"]], ["browser_profiles", TOOL["name"]])
        self.assertEqual(removed.call_count, 2)
        self.assertEqual(removed.call_args_list[0], removed.call_args_list[1])

    def test_a_container_that_dies_before_listing_reports_it_and_is_removed(self):
        """A cached empty list would hide the browser from every later session."""
        with tempfile.TemporaryDirectory() as temporary, patch.object(browser, "STATE_ROOT", Path(temporary)), \
                patch.object(browser, "create_container", return_value=[sys.executable, "-c", "import sys; sys.stdin.read(9)"]), \
                patch.object(browser, "remove_container") as removed:
            with self.assertRaises((ValueError, OSError)):
                browser.browser_tools(self.ARGV, {})
            removed.assert_called_once()
            self.assertFalse(any(Path(temporary).rglob("*.json")))


if __name__ == "__main__":
    unittest.main()
