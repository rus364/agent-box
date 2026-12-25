"""Session options last one session: they win over both configuration files and change neither."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_box import cli, launch_options, notify, project_config, runtime
from agent_box.config import Config, TrackerConnection, effective_config, model_entry
from agent_box.errors import AgentBoxError
from agent_box.launch_options import LaunchOptions
from agent_box.routing import select
from agent_box.workspace import Workspace
from test_notify_service import fixture_notification_launch


PROVIDERS = ["codex", "claude"]


def workflow_config():
    config = Config()
    config.workflow.enabled = True
    config.workflow.scout.models = [model_entry({"provider": provider, "model": provider + "-scout"}) for provider in PROVIDERS]
    for role in (config.workflow.worker, config.workflow.review):
        for tier in role.tiers:
            role.tiers[tier] = [model_entry({"provider": provider, "model": provider + "-tier"}) for provider in PROVIDERS]
    return config


class IsolatedLaunchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for patcher in (patch.dict(os.environ, {}, clear=True),
                        patch.object(runtime, "TRACKER_RUNTIME_DIR", self.root / "tracker"),
                        patch.object(runtime, "POLICY_RUNTIME_DIR", self.root / "policy"),
                        patch.object(runtime, "NOTIFY_CREDENTIALS", self.root / "notify.json"),
                        patch.object(runtime, "inside_box", return_value=False),
                        patch.object(runtime.notify_service, "launch", side_effect=fixture_notification_launch),
                        patch.object(runtime, "container_tracker_url", side_effect=lambda url: url),
                        patch.object(project_config, "load", return_value={})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def launch(self, config, overrides, project=None):
        with patch.object(runtime, "load_config", return_value=config), \
             patch.object(project_config, "load", return_value=project or {}):
            launched = runtime.launch_config(LaunchOptions(overrides=overrides))
            return launched, runtime.session_runtime(launched, container=False)


class SessionPrecedenceTests(IsolatedLaunchTest):
    def test_saved_glab_config_survives_replay_and_nested_launch_without_a_flag(self):
        """A saved opt-in must not disappear when the host config is unavailable inside the box."""
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                config = Config()
                config.credentials.gitlab.config = enabled
                _, snapshot = self.launch(config, {})
                with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}):
                    self.assertEqual(effective_config().credentials.gitlab.config, enabled)
                    self.assertEqual(runtime.runtime_config_base().credentials.gitlab.config, enabled)

    def test_glab_config_switches_override_saved_exposure_for_one_launch(self):
        """Both flag spellings must stay launcher options and preserve the saved setting."""
        for enabled, flag in ((True, "--glab-config"), (False, "--no-glab-config")):
            with self.subTest(flag=flag):
                config = Config()
                config.credentials.gitlab.config = not enabled
                options, remaining = launch_options.parse([flag, "codex"])
                self.assertEqual(remaining, ["codex"])
                launched, snapshot = self.launch(config, options.overrides)
                with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}):
                    self.assertEqual(effective_config().credentials.gitlab.config, enabled)
                self.assertEqual(launched.credentials.gitlab.config, enabled)
                self.assertEqual(config.credentials.gitlab.config, not enabled)

    def test_profile_override_is_session_only_and_does_not_grant_access(self):
        """A profile choice must survive snapshot replay without changing the saved opt-in."""
        for enabled, toggle in ((False, []), (True, []), (True, ["--no-personal-browser"]),
                                (False, ["--personal-browser"])):
            for flags in (["--personal-browser-profile", "Profile 1,chromium:Default"],
                          ["--personal-browser-profile=Profile 1, chromium:Default"]):
                with self.subTest(enabled=enabled, toggle=toggle, flags=flags):
                    config = Config()
                    config.host.personal_browser.enabled = enabled
                    config.host.personal_browser.profiles = ["Default"]
                    before = config.to_dict()
                    options, rest = launch_options.parse([*flags, *toggle, "codex", "--profile", "agent-profile"])
                    self.assertEqual(rest, ["codex", "--profile", "agent-profile"])
                    launched, snapshot = self.launch(config, options.overrides)
                    with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}):
                        replay = effective_config()
                        self.assertEqual(effective_config(include_project=False).host.personal_browser.profiles, [])
                    for result in (launched, replay):
                        self.assertEqual(result.host.personal_browser.profiles, ["Profile 1", "chromium:Default"])
                    self.assertEqual(launched.host.personal_browser.enabled,
                                     toggle == ["--personal-browser"] if toggle else enabled)
                    self.assertEqual(replay.host.personal_browser.enabled, toggle == ["--personal-browser"])
                    self.assertEqual(config.to_dict(), before)

    def test_profile_option_rejects_missing_empty_and_duplicate_values(self):
        """An accidental empty or repeated selection must not silently choose another profile."""
        flag = "--personal-browser-profile"
        for args in ([flag], [flag, ""], [flag + "="], [flag, "Default", flag, "Profile 1"]):
            with self.subTest(args=args), self.assertRaises(AgentBoxError):
                launch_options.parse(args)

    def test_removed_tmp_flags_follow_unknown_option_forwarding(self):
        """Removed switches must not grant host access or gain special compatibility handling."""
        for flag in ('--host-tmp', '--no-host-tmp'):
            with self.subTest(flag=flag):
                options, rest = launch_options.parse([flag, 'codex'])
                self.assertEqual(options.overrides, {})
                self.assertEqual(rest, [flag, 'codex'])

    def test_old_tmp_setting_is_not_rendered_into_new_sessions(self):
        """An obsolete setting must not revive sharing through a nested session snapshot."""
        config = Config.from_dict({'box': {'host_tmp': True}})
        launched, snapshot = self.launch(config, {})
        self.assertNotIn('host_tmp', launched.box.to_dict())
        self.assertNotIn('host_tmp', snapshot.read_text())

    def test_k3s_override_survives_project_changes_without_becoming_a_saved_setting(self):
        """A one-launch cluster choice wins over the project and remains absent from its global baseline."""
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                config = Config()
                config.box.k3s.enabled = not enabled
                project = {'box': {'k3s': {'enabled': not enabled}}}
                launched, snapshot = self.launch(config, {'k3s': enabled}, project)
                self.assertEqual(config.box.k3s.enabled, not enabled)
                self.assertEqual(launched.box.k3s.enabled, enabled)
                with patch.dict(os.environ, {'AGENT_BOX_RUNTIME_CONFIG': str(snapshot)}), \
                     patch.object(project_config, 'load', return_value=project):
                    self.assertEqual(effective_config().box.k3s.enabled, enabled)
                    self.assertEqual(effective_config(include_project=False).box.k3s.enabled, not enabled)

    def test_session_options_win_over_project_inside_the_session_too(self):
        """The session re-applies the project, so the flags must be re-applied after it."""
        config = workflow_config()
        config.workflow.review.policy = "off"
        project = {"workflow": {"review": {"policy": "auto", "max_rounds": 2}, "auto_push": True}}
        launched, snapshot = self.launch(config, {"review": "always", "push": False}, project)
        self.assertEqual(config.workflow.review.policy, "off")
        with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}), \
             patch.object(project_config, "load", return_value=project):
            session = effective_config()
        for result in (launched, session):
            self.assertEqual((result.workflow.review.policy, result.workflow.auto_push, result.workflow.review.max_rounds),
                             ("always", False, 2))

    def test_no_workflow_session_receives_no_tracker_token(self):
        """Switching the tracker off for a session must also keep its credential out of the box."""
        config = workflow_config()
        config.tracker.enabled = True
        config.tracker.connections["vikunja"] = TrackerConnection("https://tasks.example", "SECRET")
        launched, snapshot = self.launch(config, {"workflow": False})
        self.assertFalse(launched.workflow.enabled or launched.tracker.enabled)
        self.assertNotIn("SECRET", snapshot.read_text())

    def test_nested_launch_keeps_the_outer_session_options_and_adds_its_own(self):
        _, snapshot = self.launch(workflow_config(), {"review": "always", "rounds": 4})
        with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}):
            nested = runtime.launch_config(LaunchOptions(overrides={"rounds": 7}))
        self.assertEqual((nested.workflow.review.policy, nested.workflow.review.max_rounds), ("always", 7))
        self.assertEqual(nested._launch, {"review": "always", "rounds": 7})

    def test_a_project_copy_inside_the_session_cannot_pick_up_session_options(self):
        """The editor's global baseline is the snapshot's base layer; flags must not be saved from it."""
        _, snapshot = self.launch(workflow_config(), {"review": "always", "push": False})
        with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}):
            baseline = effective_config(include_project=False)
        self.assertEqual((baseline.workflow.review.policy, baseline.workflow.auto_push), ("auto", True))

    def test_notify_on_needs_configured_notifications_and_leaves_them_on(self):
        unusable, _ = self.launch(Config(), {"notify": True})
        self.assertFalse(unusable.host.notifications.usable)
        [line] = launch_options.ineffective(unusable, {"notify": True})
        self.assertIn("set up Telegram notifications", line)
        config = Config()
        config.host.notifications.enabled, config.host.notifications.telegram_token, config.host.notifications.telegram_chat_id = True, "t", "c"
        launched, _ = self.launch(config, {"notify": True})
        self.assertTrue(launched.host.notifications.usable)
        with patch.object(runtime.shutil, "which", return_value="/usr/bin/codex"), \
             patch.object(runtime, "resolve_workspace", return_value=Workspace(self.root, self.root)), \
             patch.object(runtime, "launch_config", return_value=launched), \
             patch.object(runtime, "tmux_enabled", return_value=False), \
             patch.object(runtime.subprocess, "call", return_value=0) as call:
            runtime.host_main("codex", [])
        self.assertNotIn(notify.NOTIFY_OFF_ENV, call.call_args.kwargs["env"])

    def test_notify_clears_only_an_inherited_opt_out(self):
        """A saved or shell opt-out can be lifted for one launch without erasing an explicit restriction."""
        config = Config()
        bot = config.host.notifications
        bot.enabled, bot.telegram_token, bot.telegram_chat_id = True, "t", "c"
        off = notify.NOTIFY_OFF_ENV
        for saved, shell in (({off: "1"}, {}), ({}, {off: "1"}), ({}, {"AGENT_BOX_ENV_" + off: "1"})):
            config.box.env.set = dict(saved)
            with self.subTest(saved=saved, shell=shell), patch.dict(os.environ, shell), \
                    patch.object(runtime, "runtime_config_base", return_value=config):
                for flags, expected in ((["--notify"], True), (["--notify", "--env", off + "=1"], False),
                                        (["--no-notify", "--env", off + "="], False), ([], False)):
                    options, _ = launch_options.parse(flags)
                    credentials, proxy = runtime.session_notifications(runtime.launch_config(options), "codex", [])
                    self.assertEqual(bool(credentials), expected)
                    self.assertEqual(proxy, "")
                self.assertEqual(config.box.env.set, saved)
                self.assertTrue(bot.enabled)

    def test_session_tracker_follows_the_provider_the_project_selects(self):
        """The saved configuration may name another provider; the account lands where the session reads it."""
        config = workflow_config()
        config.tracker.enabled, config.tracker.provider = True, "jira"
        project = {"tracker": {"provider": "vikunja"}}
        with patch.dict(os.environ, {"VIKUNJA_TOKEN": "session-secret"}):
            launched, snapshot = self.launch(config, {"tracker": "https://tasks.example"}, project)
        self.assertEqual(launched._project_base.tracker.connection("vikunja").token, "session-secret")
        rendered = json.loads(snapshot.read_text())["tracker"]
        self.assertEqual(rendered["connections"]["vikunja"], {"url": "https://tasks.example", "token": "session-secret"})
        with patch.dict(os.environ, {"VIKUNJA_TOKEN": "session-secret"}), \
             self.assertRaisesRegex(AgentBoxError, "supports the vikunja tracker; this configuration selects jira"):
            enabled = workflow_config()
            enabled.tracker.enabled = True
            self.launch(enabled, {"tracker": "https://tasks.example"}, {"tracker": {"provider": "jira"}})

    def test_session_tracker_requires_explicit_vikunja_selection(self):
        """A server URL does not silently restore the old default provider."""
        config = Config()
        config.tracker.enabled = True
        with patch.dict(os.environ, {"VIKUNJA_TOKEN": "session-secret"}):
            with self.assertRaisesRegex(AgentBoxError, "vikunja provider selected.*agent-box config"):
                self.launch(config, {"tracker": "https://tasks.example"})
            launched, _ = self.launch(config, {"tracker": "https://tasks.example"},
                                      {"tracker": {"provider": "vikunja"}})
        self.assertEqual(launched.tracker.provider, "vikunja")
        self.assertEqual(launched.tracker.connection().token, "session-secret")

    def test_notify_inside_a_session_is_ignored_for_what_it_is(self):
        """A snapshot carries no notification settings, so the host-side reason would be false there."""
        _, snapshot = self.launch(workflow_config(), {})
        with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}):
            nested = runtime.launch_config(LaunchOptions(overrides={"notify": True}))
        self.assertNotIn("notify", nested._launch)
        [line] = launch_options.ineffective(nested, {"notify": True}, session=True)
        self.assertIn("a session cannot turn notifications on", line)

    def test_config_show_names_the_session_options(self):
        _, snapshot = self.launch(workflow_config(), {"worker": "codex:gpt-5.5:high", "push": False})
        with patch.dict(os.environ, {"AGENT_BOX_RUNTIME_CONFIG": str(snapshot)}), \
             patch.object(cli, "_image_note", return_value=""), \
             patch.object(cli, "_statusline_note", return_value=""), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            cli.config_show()
        self.assertIn("Session options: --no-push --worker codex:gpt-5.5:high", output.getvalue())

    def test_a_repeated_option_is_refused_only_when_the_values_differ(self):
        """A wrapper or alias may repeat a flag; only two different answers leave no choice."""
        options, rest = launch_options.parse(
            ["--network", "host", "--network=host", "--no-push", "--no-push", "--no-publish", "--no-publish", "claude"])
        self.assertEqual((options.network, options.overrides, options.publish, rest),
                         ("host", {"push": False}, [], ["claude"]))
        for argv in (["--network", "host", "--network", "default"], ["--push", "--no-push"],
                     ["--publish", "1:1", "--no-publish"], ["--no-publish", "--publish", "1:1"]):
            with self.subTest(argv=argv), self.assertRaises(AgentBoxError):
                launch_options.parse(argv)

    def test_options_that_need_a_disabled_integration_are_refused(self):
        for config, overrides, message in (
                (Config(), {"review": "always"}, "--review needs workflow"),
                (workflow_config(), {"workflow": False, "rounds": 2}, "drop --no-workflow"),
                (workflow_config(), {"tracker": "https://tasks.example", "workflow": False}, "contradict --no-workflow"),
                (Config(), {"project": "12"}, "--project needs the tracker"),
                (workflow_config(), {"tracker": "https://tasks.example"}, "--tracker needs the tracker"),
                (workflow_config(), {"reviewer": "claude@deepseek:v4"}, "not an enabled external provider")):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(AgentBoxError, message):
                launch_options.apply(config, overrides)

    def test_no_browser_keeps_the_mcp_server_out_without_changing_the_image(self):
        """The session opts out; the build and drift check still see the group."""
        config = Config()
        config.box.browser.enabled = True
        result = launch_options.apply(config, {"browser": False})
        self.assertFalse(result.box.browser.active())
        self.assertNotIn("browser", result.box.tools.enabled_groups())

    def test_describe_spells_overrides_as_the_flags_that_set_them(self):
        self.assertEqual(launch_options.describe({"worker": "codex:gpt-5.5:high", "push": False, "gh-token": True,
                                                  "rounds": 4, "notify": False, "tiers": True}),
                         "--worker codex:gpt-5.5:high --no-push --gh-token --rounds 4 --no-notify --tiers")


class PinnedRouteTests(unittest.TestCase):
    def test_agy_pins_share_named_connection_and_managed_model_checks(self):
        """Built-in and named pins use their own model and effort constraints."""
        for effort in ("default", "none", "low", "medium", "high", "xhigh", "max"):
            with self.subTest(effort=effort):
                spec, = launch_options.parse_spec("--model", f"agy:gemini-test:{effort}")
                self.assertEqual((spec["provider"], spec["model"], spec["effort"], spec["api_provider"]),
                                 ("agy", "gemini-test", effort, ""))
        for effort in ("default", "max"):
            with self.subTest(external_effort=effort):
                spec, = launch_options.parse_spec("--scout", f"agy@lab:gemini-test:{effort}")
                self.assertEqual((spec["api_provider"], spec["model"], spec["effort"]), ("lab", "gemini-test", effort))
        spec, = launch_options.parse_spec("--scout", "agy@lab:openrouter/free")
        self.assertEqual(spec["model"], "openrouter/free")
        for text, message in (
            ("agy@lab:gemini-test:none", "does not support effort none"),
            ("agy@lab:models/../gemini-test", "invalid Antigravity model ID"),
            ("agy@lab:openrouter/free:hgh", "does not support effort hgh"),
            ("agy:gemini-pro-orchestrator-argon", "Orchestrator models cannot run managed roles"),
            ("agy:gemini-test:ultra", "does not support effort ultra"),
            ("agy:--help", "invalid Antigravity model ID"),
            ("agy:gemini-test:hgh:default", "invalid Antigravity model ID"),
            ("agy@lab:gemini-test:hgh:default", "invalid Antigravity model ID"),
        ):
            with self.subTest(text=text), self.assertRaisesRegex(AgentBoxError, message):
                launch_options.parse_spec("--scout", text)

    def test_agy_unknown_effort_reports_the_selected_routes_supported_levels(self):
        """Antigravity IDs cannot contain colons, so a typo after a valid ID is an effort error."""
        for head, levels in (
            ("agy", "default, none, low, medium, high, xhigh, max"),
            ("agy@lab", "default, low, medium, high, xhigh, max"),
        ):
            with self.subTest(head=head):
                with self.assertRaises(AgentBoxError) as error:
                    launch_options.parse_spec("--worker", f"{head}:gemini-test:hgh")
                self.assertEqual(str(error.exception), f"--worker: {head} does not support effort hgh. Use {levels}")

    def test_other_providers_keep_unrecognized_suffixes_in_model_ids(self):
        """A suffix can belong to a Codex, Claude or MiniMax model even with an explicit default effort."""
        for provider in ("codex", "claude", "mcode"):
            for api in ("", "@lab"):
                for effort in ("", ":default"):
                    text = f"{provider}{api}:org/model:hgh{effort}"
                    with self.subTest(text=text):
                        spec, = launch_options.parse_spec("--worker", text)
                        self.assertEqual((spec["model"], spec["effort"]), ("org/model:hgh", "default"))

    def pinned(self, **overrides):
        return launch_options.apply(workflow_config(), overrides).workflow

    def test_pinned_reviewer_ignores_the_tier(self):
        """--reviewer runs as written, even where a tier list would apply."""
        for tier in (None, 2):
            workflow = self.pinned(reviewer="claude:opus:high", tiers=True)
            workflow.review.tiers["2"] = [model_entry({"provider": "codex", "model": "gpt-5.5"})]
            with self.subTest(tier=tier):
                route = select(workflow, "reviewer", tier, {}, available=PROVIDERS)
                self.assertEqual((route["provider"], route["model"], route["effort"], route["fallbacks"]),
                                 ("claude", "opus", "high", []))

    def test_pinned_worker_and_scout_replace_the_configured_lists(self):
        workflow = self.pinned(worker="codex:gpt-5.5", scout="claude:haiku:low")
        worker = select(workflow, "worker", 2, available=PROVIDERS)
        scout = select(workflow, "scout", None, available=PROVIDERS)
        self.assertEqual((worker["provider"], worker["model"], worker["effort"], worker["fallbacks"]),
                         ("codex", "gpt-5.5", "default", []))
        self.assertEqual((scout["provider"], scout["model"], scout["effort"]), ("claude", "haiku", "low"))

    def test_a_pin_replaces_session_inheritance_and_is_never_saved(self):
        """Untiered work would otherwise inherit the active session and ignore the flag."""
        workflow = self.pinned(reviewer="codex:gpt-5.5:high")
        self.assertEqual(workflow_config().workflow.models_for("reviewer", None), ("workflow.review.models", []))
        self.assertEqual(workflow.models_for("reviewer", None)[0], "--reviewer")
        self.assertNotIn("pins", workflow.to_dict())
        self.assertNotIn("pins", project_config.PROJECT_FIELDS["workflow"])

    def test_a_pinned_provider_without_its_cli_is_an_error_not_a_substitute(self):
        workflow = self.pinned(reviewer="claude:opus")
        with self.assertRaisesRegex(AgentBoxError, "CLI installed"):
            select(workflow, "reviewer", 1, {}, available=["codex"])


class NotifyOffTests(IsolatedLaunchTest):
    def test_interactive_codex_uses_the_launch_environment_for_stop_hooks(self):
        """The shared server can keep either an earlier opt-out or an earlier grant."""
        off = notify.NOTIFY_OFF_ENV
        for enabled, flags, env, isolate, effective_off in (
            (True, [], {}, True, None),
            (False, ["--no-notify"], {}, True, "1"),
            (False, [], {off: "1"}, True, "1"),
            (True, ["--notify"], {off: "1"}, True, ""),
            (False, [], {}, False, None),
            (True, ["exec", "prompt"], {}, False, None),
        ):
            with self.subTest(enabled=enabled, flags=flags, env=env):
                config = Config()
                bot = config.host.notifications
                bot.enabled, bot.telegram_token, bot.telegram_chat_id = enabled, "t", "c"
                options, rest = launch_options.parse(flags)
                with (patch.dict(os.environ, env),
                      patch.object(runtime, "load_config", return_value=config),
                      patch.object(runtime, "resolve_workspace", return_value=Workspace(self.root, self.root)),
                      patch.object(runtime, "desktop_launch", return_value=None),
                      patch.object(runtime.host_k3s, "reserve", return_value=None),
                      patch.object(runtime.sys.stdin, "isatty", return_value=True),
                      patch.object(runtime.sys.stdout, "isatty", return_value=True),
                      patch.object(runtime.shutil, "which", return_value="/usr/bin/codex"),
                      patch.object(runtime, "tmux_enabled", return_value=False),
                      patch.object(runtime.herdr, "codex_args",
                                   side_effect=lambda command, **_: [command[0], "--no-daemon", *command[1:]]) as probe,
                      patch.object(runtime.subprocess, "call", return_value=0) as call):
                    self.assertEqual(runtime.host_main("codex", rest, options), 0)
                self.assertEqual(probe.call_count, int(isolate))
                self.assertEqual("--no-daemon" in call.call_args.args[0], isolate)
                self.assertEqual(call.call_args.kwargs["env"].get(off), effective_off)

    def test_no_notify_withholds_the_saved_destination_from_a_native_hook(self):
        """A native hook with the opt-out cannot fall back to the saved destination."""
        config = Config()
        bot = config.host.notifications
        bot.enabled, bot.telegram_token, bot.telegram_chat_id = True, "t", "c"
        with (patch("agent_box.config.load_config", return_value=config),
              patch.object(runtime, "inside_box", return_value=False)):
            self.assertEqual(notify.load_credentials(), ("t", "c"))
            with patch.dict(os.environ, {notify.NOTIFY_OFF_ENV: "1"}):
                self.assertIsNone(notify.load_credentials())

    def test_host_launch_sets_the_off_switch_for_its_hooks(self):
        config = launch_options.apply(Config(), {"notify": False})
        with patch.object(runtime.shutil, "which", return_value="/usr/bin/codex"), \
             patch.object(runtime, "resolve_workspace", return_value=Workspace(self.root, self.root)), \
             patch.object(runtime, "launch_config", return_value=config), \
             patch.object(runtime, "tmux_enabled", return_value=False), \
             patch.object(runtime.subprocess, "call", return_value=0) as call:
            self.assertEqual(runtime.host_main("codex", []), 0)
        self.assertEqual(call.call_args.kwargs["env"][notify.NOTIFY_OFF_ENV], "1")


if __name__ == "__main__":
    unittest.main()
