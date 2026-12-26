"""Workers and scouts are launched, not tracked: the answer is Markdown and nothing binds it.

The prepare/descriptor/report ceremony bound a delegate's report to its scope,
HEAD and requirements; most of its refusals fired after a paid run, on edits
that changed nothing the delegate relied on. These tests protect the
replacement. Deliver the selected candidate's assignment to a fresh native
agent or managed process and keep no run that later commands must check.
"""
import contextlib
import copy
import io
import json
import os
import select
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_box import delegation, mcode, project_config, provider_runner, runtime, text_delivery, workflow, workflow_state
from agent_box import git_workflow as gw
from agent_box.agent_profiles import body
from agent_box.config import BalanceConfig
from agent_box.errors import AgentBoxError
from agent_box.tracker.core import Task
from test_external_config import external_config
from workflow_fixtures import BINDING, WorkflowCase, candidate, install_profiles, repository, routing_session

ANSWER = "## Done\nEdited change.py.\n\n## Evidence\n- unittest passed\n\n## Limitations\nNone."


class DelegateCommandTests(WorkflowCase):
    def setUp(self):
        super().setUp()
        self.config.workflow.worker.models = [candidate("claude", "worker-model", "high")]
        self.config.workflow.scout.models = [candidate("codex", "scout-model", "high"),
                                             candidate("claude", "scout-fallback", "low")]
        install_profiles(self.config)
        usage = patch.object(workflow, "usage_snapshot", return_value={})
        usage.start()
        self.addCleanup(usage.stop)
        # Routing is tested here. Missing logins on the fixture host have their own tests.
        self.enterContext(patch.object(workflow, "candidate_preflight_issues", return_value=[]))

    def delegate(self, role, *flags, brief=None):
        return self.run_workflow("delegate", "1", "--role", role, "--brief", str(brief or self.review_brief), *flags)

    def test_scoped_writes_cannot_turn_into_an_unrestricted_profile(self):
        """Even an exact native match cannot enforce a per-launch filesystem grant."""
        with routing_session("claude"), patch.object(workflow, "run", return_value=ANSWER) as run:
            for options in ((), ("--model", "claude:worker-model:high")):
                for native in ((), ("--native",)):
                    with self.subTest(options=options, native=native):
                        result = self.delegate("worker", "--write-path", "docs", *native, *options)
                        self.assertEqual(result["response"], ANSWER)
                        self.assertEqual(run.call_args.args[0]["assignment"], {"writes": ["docs"]})
                        if native:
                            self.assertIn("managed", result["warnings"][0])
                        run.reset_mock()

    def test_delegate_reports_shell_refusals_from_a_completed_freehand_run(self):
        """The successful delegate response carries the gate count when the runner reports it."""
        for count in (None, 0, 2):
            def run(route, *args, diagnostics, **kwargs):
                self.assertEqual(route["provider"], "freehand")
                if count is not None:
                    diagnostics["refused_commands"] = count
                return ANSWER

            with (self.subTest(count=count), routing_session("claude"),
                  patch.object(workflow, "run", side_effect=run)):
                result = self.delegate("scout", "--managed", "--model", "freehand:role-model:high")
                self.assertEqual(result["response"], ANSWER)
                self.assertEqual("refused_commands" in result, count is not None)
                self.assertEqual(result.get("refused_commands"), count)

    def test_foreign_task_never_reaches_a_delegate_or_its_summary_scout(self):
        """A readable canonical ID alone does not place that task inside the bound project."""
        self.task.project = "unrelated"
        for role in ("scout", "worker"):
            for mode in ("--managed", "--native"):
                with self.subTest(role=role, mode=mode), patch.object(workflow, "read_brief") as brief, \
                        patch.object(workflow, "run") as run:
                    with self.assertRaisesRegex(AgentBoxError, "outside the repository binding"):
                        self.delegate(role, mode)
                    brief.assert_not_called()
                    run.assert_not_called()

    def test_nonrecursive_project_name_accepts_its_canonical_task(self):
        """A session can select a project by name even when its tasks carry numeric IDs."""
        binding = copy.copy(BINDING)
        binding.project = "My Project"
        with patch.object(workflow.Binding, "session", return_value=binding), \
                patch.object(workflow, "run", return_value=ANSWER) as run:
            self.delegate("scout", "--managed")
            self.adapter.subtree.assert_called_with("My Project", False)
            run.assert_called_once()

    def test_recursive_binding_includes_only_its_tracker_subprojects(self):
        """The same canonical ID may be in an authorized subproject or a readable sibling."""
        binding = copy.copy(BINDING)
        binding.recursive = True
        self.task.project = "child"
        self.adapter.subtree.return_value = [binding.project, self.task.project]
        with patch.object(workflow.Binding, "session", return_value=binding), \
                patch.object(workflow, "run", return_value=ANSWER) as run:
            self.delegate("scout", "--managed")
            run.assert_called_once()
            self.adapter.subtree.return_value = [binding.project]
            with self.assertRaisesRegex(AgentBoxError, "outside the repository binding"):
                self.delegate("scout", "--managed")
            run.assert_called_once()

    def test_one_launch_model_runs_managed_with_empty_lists_and_no_unpinned_profile(self):
        """An explicit choice supplies the candidate without requiring saved models or an installed native profile."""
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = []
            (runtime.CODEX_HOME / f"agents/ab-{role}-unpinned.toml").unlink()
            for spec, provider, model, effort in (("codex:gpt-6.1-sol:high", "codex", "gpt-6.1-sol", "high"),
                                                 ("claude:opus:low", "claude", "opus", "low"),
                                                 ("codex:model:variant", "codex", "model:variant", "default")):
                with self.subTest(role=role, spec=spec), routing_session(provider), \
                        patch.object(workflow, "run", return_value=ANSWER) as run:
                    result = self.run_workflow("delegate", "1", "--role", role, "--brief", str(self.review_brief),
                                               "--model", spec)
                self.assertEqual(result["response"], ANSWER)
                self.assertNotIn("launch", result)
                run.assert_called_once()
                selected = run.call_args.args[0]
                self.assertEqual((selected["provider"], selected["model"], selected["effort"], selected["speed"]),
                                 (provider, model, effort, "inherit"))
                self.assertEqual(selected["fallbacks"], [])

    def test_one_launch_model_overrides_tiers_and_session_pins_without_changing_later_launches(self):
        """A one-call pin must not leak into the original object or displace the next call's saved or session route."""
        self.config.workflow.worker.tiers["1"] = [candidate("claude", "tier-worker", "medium")]
        for role in ("worker", "scout"):
            for pinned in (False, True):
                self.config.workflow.pins = {role: [candidate("claude", "session-model", "low")]} if pinned else {}
                before = copy.deepcopy(self.config)
                with self.subTest(role=role, pinned=pinned), patch("agent_box.config.save_config") as save, \
                        patch.object(workflow, "run", return_value=ANSWER) as run:
                    result = self.run_workflow("delegate", "1", "--role", role, "--brief", str(self.review_brief),
                                               "--model", "codex:gpt-6.1-sol:high", "--managed")
                    self.assertEqual(result["route"]["model"], "gpt-6.1-sol")
                    self.assertEqual(self.config, before)
                    regular = self.delegate(role, "--managed")
                    self.assertEqual(regular["route"]["model"], "session-model" if pinned else
                                     "tier-worker" if role == "worker" else "scout-model")
                    self.assertEqual(run.call_count, 2)
                    self.assertEqual(self.config, before)
                    save.assert_not_called()

    def test_one_launch_model_bypasses_balancing_and_exhausted_subscription_reserve(self):
        """An explicit pin must run its sole candidate even when ordinary routing would choose another vendor."""
        self.config.workflow.balance = BalanceConfig("weighted", {"claude": 1, "codex": 1})
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("claude", "ordinary", "high"),
                                                     candidate("codex", "gpt-6.1-sol", "high")]
            install_profiles(self.config)
            with self.subTest(role=role), routing_session("codex"), \
                    patch.object(workflow, "usage_snapshot", return_value=exhausted), \
                    patch.object(workflow, "balance_vendor", side_effect=AssertionError("balance turn consumed")), \
                    patch.object(workflow, "run", return_value=ANSWER) as run:
                opened = self.run_workflow("delegate", "1", "--role", role, "--brief", str(self.review_brief),
                                           "--model", "codex:gpt-6.1-sol:high")
                run.assert_not_called()
                result = self.run_workflow("delegate", "1", "--role", role, "--brief", str(self.review_brief),
                                           "--model", "codex:gpt-6.1-sol:high", "--managed")
            self.assertEqual((opened["launch"], opened["route"]["model"]), ("native", "gpt-6.1-sol"))
            self.assertEqual(result["route"]["model"], "gpt-6.1-sol")
            self.assertNotIn("launch", result)
            run.assert_called_once()

    def test_one_launch_model_failure_never_uses_configured_fallbacks(self):
        """Unavailable models and quota failures must not silently replace an explicitly requested model."""
        for role in ("worker", "scout"):
            for category in ("model-unavailable", "quota"):
                failure = provider_runner.ProviderFailure("Requested model failed", category)
                with self.subTest(role=role, category=category), \
                        patch.object(workflow, "run", side_effect=[failure, ANSWER]) as run, \
                        self.assertRaises(workflow.ProviderFailures) as caught:
                    self.run_workflow("delegate", "1", "--role", role, "--brief", str(self.review_brief),
                                      "--model", "codex:requested:high")
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0]["model"], "requested")
                self.assertEqual([item["category"] for item in caught.exception.failures], [category])

    def test_one_launch_model_missing_cli_does_not_select_an_installed_fallback(self):
        """An available configured provider cannot satisfy a request for another CLI."""
        with patch.object(workflow.shutil, "which", side_effect=lambda name, path=None: name if name == "claude" else None), \
                patch.object(workflow, "run") as run, self.assertRaisesRegex(AgentBoxError, "CLI installed"):
            self.run_workflow("delegate", "1", "--role", "worker", "--brief", str(self.review_brief),
                              "--model", "codex:requested:high")
        run.assert_not_called()

    def test_one_launch_model_uses_the_session_profile_only_when_it_runs_exactly_that_model(self):
        """A coordinator must spawn its own subagent instead of a managed copy of the same model, and nothing else.

        The profile is rendered from the saved list, so it matches even as a
        fallback candidate or under a session pin; another model, effort, CLI
        or an unknown session would make the profile run something not chosen.
        """
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("codex", "first", "high"),
                                                     candidate("claude", "claude-opus-5-5", "high")]
            install_profiles(self.config)
            for session, spec, pinned, native in (("claude", "claude:claude-opus-5-5:high", False, True),
                                                  ("claude", "claude:claude-opus-5-5:high", True, True),
                                                  ("claude", "claude:claude-opus-5-5:low", False, False),
                                                  ("claude", "claude:other:high", False, False),
                                                  ("codex", "claude:claude-opus-5-5:high", False, False),
                                                  (None, "claude:claude-opus-5-5:high", False, False)):
                self.config.workflow.pins = {role: [candidate("codex", "session-model", "low")]} if pinned else {}
                command = ("delegate", "1", "--role", role, "--brief", str(self.review_brief), "--model", spec)
                with self.subTest(role=role, session=session, spec=spec, pinned=pinned), routing_session(session), \
                        patch.object(workflow, "run", return_value=ANSWER) as run:
                    result = self.run_workflow(*command)
                    self.assertEqual(result.get("launch"), "native" if native else None)
                    self.assertEqual(run.call_count, 0 if native else 1)
                    if native:
                        self.assertEqual(result["profile"], f"ab-{role}")
                        self.assertEqual(result["route"]["model"], "claude-opus-5-5")
                        self.assertIn(result["input"]["path"], result["message"])
                        self.assertEqual(self.run_workflow(*command, "--native")["profile"], f"ab-{role}")
                        managed = self.run_workflow(*command, "--managed")
                        self.assertEqual((managed["route"]["model"], managed["response"]), ("claude-opus-5-5", ANSWER))
                        self.assertEqual(run.call_count, 1)
        self.config.workflow.pins = {}

    def test_one_launch_codex_model_uses_the_pinned_profile_only_for_an_exact_match(self):
        """A Codex pin overrides spawn arguments, so a different model or effort needs an unpinned role."""
        brief = Path(self.directory.name) / "worker's notes.md"
        brief.write_text(self.review_brief.read_text())
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("codex", "astra", "xhigh")]
            install_profiles(self.config)
            with (self.subTest(role=role), routing_session("codex"),
                  patch.object(workflow, "run", return_value=ANSWER) as run):
                pinned = self.delegate(role, "--model", "codex:astra:xhigh")
                self.assertEqual(pinned["profile"], f"ab-{role}")
                self.assertNotIn("spawn_options", pinned)
                self.assertIn("--managed", shlex.split(pinned["managed_retry"]))
                for model, effort in (("gpt-6.2-sol", "xhigh"), ("astra", "medium")):
                    spec = f"codex:{model}:{effort}"
                    opened = self.delegate(role, "--model", spec, "--output", "reference", brief=brief)
                    self.assertEqual((opened["launch"], opened["profile"]), ("native", f"ab-{role}-unpinned"))
                    self.assertEqual(opened["spawn_options"], {"model": model, "reasoning_effort": effort})
                    for token in ("fresh context", "all spawn_options", "managed_retry"):
                        self.assertIn(token, opened["instructions"])
                    run.assert_not_called()
                    retry = shlex.split(opened["managed_retry"])
                    self.assertEqual(retry, ["agent-box", "workflow", "delegate", "1", "--role", role,
                                             "--brief", str(brief), "--model", spec, "--managed", "--output", "reference"])
                    result = self.run_workflow(*retry[2:])
                    self.assertEqual((result["route"]["model"], result["route"]["effort"]), (model, effort))
                    run.assert_called_once()
                    run.reset_mock()

    def test_speed_is_passed_directly_to_the_native_codex_child(self):
        """The pinned profile supplies model and effort, while only this child gets Fast."""
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("codex", "gpt-6.3-astra", "xhigh")]
            install_profiles(self.config)
            with (self.subTest(role=role), routing_session("codex"),
                  patch.object(workflow, "run", return_value=ANSWER) as run):
                result = self.delegate(role, "--model", "codex:gpt-6.3-astra:xhigh:fast")
                run.assert_not_called()
                self.assertEqual(result["profile"], "ab-" + role)
                self.assertEqual(result["spawn_options"], {"service_tier": "priority"})
                self.assertIn("codex:gpt-6.3-astra:xhigh:fast", result["managed_retry"])
                other = self.delegate(role, "--model", "codex:other:high:standard")
                self.assertEqual(other["spawn_options"], {"service_tier": "default", "model": "other",
                                                         "reasoning_effort": "high"})

    def test_codex_unpinned_role_runs_a_session_pin_but_cannot_supply_default_effort(self):
        """Omitting effort can inherit the parent's override; a pinned model and effort travel as spawn options."""
        for role in ("worker", "scout"):
            self.config.workflow.pins[role] = [candidate("codex", "session", "high")]
            with (self.subTest(role=role), routing_session("codex"),
                  patch.object(workflow, "run", return_value=ANSWER) as run):
                self.assertEqual(self.delegate(role)["spawn_options"], {"model": "session", "reasoning_effort": "high"})
                run.assert_not_called()
                result = self.delegate(role, "--model", "codex:other:default")
                self.assertEqual((result["route"]["model"], result["route"]["effort"]), ("other", "default"))
                self.assertEqual(run.call_count, 1)

    def test_codex_unpinned_profile_must_be_owned_and_current(self):
        """A user edit or a stale role contract can defeat the handoff even when the name matches."""
        from agent_box.agent_profiles import reconcile_file

        for role in ("worker", "scout"):
            profile = runtime.CODEX_HOME / f"agents/ab-{role}-unpinned.toml"
            reconcile_file(profile, profile.read_text() + "# stale contract\n", [])
            for condition in ("stale", "edited", "missing"):
                with (self.subTest(role=role, condition=condition), routing_session("codex"),
                      patch.object(workflow, "run", return_value=ANSWER) as run):
                    if condition == "edited":
                        profile.write_text('model = "other"\n')
                    elif condition == "missing":
                        profile.unlink()
                    result = self.delegate(role, "--model", "codex:requested:high")
                    self.assertEqual((result["route"]["model"], result["response"]), ("requested", ANSWER))
                    run.assert_called_once()

    def test_one_launch_native_refusal_preserves_a_shell_safe_managed_retry(self):
        """Unknown sessions and unmatched profiles both need a retry retaining the exact spec and brief path."""
        brief = Path(self.directory.name) / "brief ' $(touch unused).md"
        brief.write_text(self.review_brief.read_text())
        for role in ("worker", "scout"):
            for provider, spec in (("codex", "codex:gpt-6.1-sol:default"),
                                   (None, "codex:model'$(printf unused);:high")):
                self.config.workflow.role(role).models = [candidate("codex", "gpt-6.1-sol", "high")]
                with self.subTest(role=role, provider=provider), routing_session(provider), \
                        patch.object(workflow, "run") as run, patch.object(text_delivery, "publish") as publish, \
                        self.assertRaisesRegex(AgentBoxError, "matches no installed native profile .*; run ") as caught:
                    self.run_workflow("delegate", "1", "--role", role, "--brief", str(brief),
                                      "--model", spec, "--native", "--output", "reference")
                run.assert_not_called()
                publish.assert_not_called()
                retry = shlex.split(str(caught.exception).split("; run ", 1)[1])
                self.assertEqual(retry, ["agent-box", "workflow", "delegate", "1", "--role", role,
                                        "--brief", str(brief), "--model", spec, "--managed", "--output", "reference"])
                with patch.object(workflow, "run", return_value=ANSWER):
                    self.assertEqual(self.run_workflow(*retry[2:])["response"], ANSWER)

    def test_invalid_one_launch_spec_is_refused_before_summary_or_delegate_calls(self):
        """Malformed choices must be rejected by the existing parser before any model can consume the brief."""
        for spec in ("", "codex", "codex:", "other:model", "codex@:model", "claude@bad/name:model", "codex: "):
            with self.subTest(spec=spec), patch.object(workflow, "run") as run, \
                    patch("agent_box.text_summary.compact", side_effect=AssertionError("summary reached")), \
                    self.assertRaises(AgentBoxError):
                self.run_workflow("delegate", "1", "--role", "scout", "--brief", str(self.review_brief), "--model", spec)
            run.assert_not_called()

    def test_one_launch_external_model_keeps_its_api_and_effort(self):
        """A CLI/model match must not replace an explicit external API with the subscription route."""
        self.config.agents.external_apis = external_config().agents.external_apis
        for role, provider in (("worker", "codex"), ("scout", "claude")):
            with self.subTest(role=role), routing_session(provider), patch.object(workflow, "run", return_value=ANSWER) as run:
                result = self.run_workflow("delegate", "1", "--role", role, "--brief", str(self.review_brief),
                                           "--model", f"{provider}@deepseek:external-small:high")
            self.assertEqual((result["route"]["provider"], result["route"]["api_provider"], result["route"]["effort"]),
                             (provider, "deepseek", "high"))
            self.assertTrue(result["route"]["api_fingerprint"])
            self.assertEqual(run.call_args.args[0]["fallbacks"], [])

    def test_explicit_speed_keeps_the_named_connection_and_effort(self):
        """A one-launch choice should produce a usable answer on the exact named endpoint."""
        from test_external_config import agy_config

        self.config.agents.external_apis = agy_config().agents.external_apis
        self.config.agents.external_apis["lab"].mcode.url = "https://api.example/chat"
        for role, cli in (("worker", "agy"), ("scout", "mcode")):
            for speed in ("fast", "standard", "inherit"):
                with self.subTest(role=role, speed=speed), patch.object(workflow, "run", return_value=ANSWER) as run:
                    result = self.delegate(role, "--model", f"{cli}@lab:actor:low:{speed}")
                    run.assert_called_once()
                    route = result["route"]
                    self.assertEqual((route["provider"], route["api_provider"], route["model"], route["effort"]),
                                     (cli, "lab", "actor", "low"))
                    self.assertEqual(route["speed"], "inherit")
                    self.assertEqual(result["failures"], [])
                    if speed == "inherit":
                        self.assertNotIn("warnings", result)
                        self.assertNotIn("requested_speed", route)
                    else:
                        self.assertEqual(route["requested_speed"], speed)
                        self.assertRegex(result["warnings"][0], f"{speed}.*default speed")

    def test_invalid_one_launch_external_api_is_refused_before_any_model_call(self):
        """Missing credentials, endpoints and unsupported efforts must fail before summarizing or starting work."""
        for provider in ("codex", "claude"):
            for invalid in ("missing", "disabled", "key", "url", "effort"):
                self.config.agents.external_apis = external_config().agents.external_apis
                api = self.config.agents.external_apis["deepseek"]
                if invalid == "missing":
                    self.config.agents.external_apis.clear()
                elif invalid == "disabled":
                    api.enabled = False
                elif invalid == "key":
                    api.api_key = ""
                elif invalid == "url":
                    getattr(api, provider).url = ""
                else:
                    getattr(api, provider).models["external-small"]["supported_efforts"] = ["low"]
                with self.subTest(provider=provider, invalid=invalid), patch.object(workflow, "run") as run, \
                        patch("agent_box.text_summary.compact", side_effect=AssertionError("summary reached")), \
                        self.assertRaisesRegex(AgentBoxError, "missing or disabled|requires an API key|not supported"):
                    self.run_workflow("delegate", "1", "--role", "scout", "--brief", str(self.review_brief),
                                      "--model", f"{provider}@deepseek:external-small:high")
                run.assert_not_called()

    def test_one_launch_scout_override_does_not_change_the_text_summary_route(self):
        """Summarizing an oversized brief is separate work and retains the configured scout candidates."""
        self.config.workflow.text_max_bytes = 20000
        self.config.workflow.scout.limit = 1
        self.review_brief.write_text("large supplemental note\n" * 1000)
        with patch.object(workflow, "run", side_effect=["Compact assignment notes.", ANSWER]) as run:
            result = self.run_workflow("delegate", "1", "--role", "scout", "--brief", str(self.review_brief),
                                       "--model", "claude:requested:high")
        self.assertEqual([call.args[0]["model"] for call in run.call_args_list], ["scout-model", "requested"])
        self.assertEqual(result["assignment_summary"]["route"]["model"], "scout-model")
        self.assertEqual(result["response"], ANSWER)

    def test_balanced_delegates_consume_one_turn_for_each_native_or_managed_launch(self):
        """A native turn must advance the same rotation so the next run returns to the other CLI."""
        self.config.workflow.balance = BalanceConfig("weighted", {"claude": 1, "codex": 1})
        for role in ("worker", "scout"):
            models = [{**candidate("claude", "first", "high"), "speed": "standard"},
                      candidate("codex", "second", "high")]
            if role == "worker":
                self.config.workflow.worker.tiers["1"] = models
            else:
                self.config.workflow.scout.models = models
            install_profiles(self.config)
            with self.subTest(role=role), routing_session("codex"), \
                    patch.object(workflow, "balance_vendor", wraps=workflow.balance_vendor) as turn, \
                    patch.object(workflow, "run", return_value=ANSWER) as run:
                first = self.delegate(role)
                opened = self.delegate(role)
                third = self.delegate(role)
                forced = self.run_workflow("delegate", "1", "--role", role, "--brief", str(self.review_brief), "--managed")
                self.assertEqual(turn.call_count, 4)
                self.assertEqual(run.call_count, 3)
            self.assertEqual((first["route"]["provider"], third["route"]["provider"]), ("claude", "claude"))
            self.assertEqual((forced["route"]["provider"], forced["response"]), ("codex", ANSWER))
            self.assertEqual(opened["launch"], "native")
            self.assertEqual(opened["profile"], "ab-worker-1" if role == "worker" else "ab-scout")
            self.assertEqual((opened["route"]["provider"], opened["route"]["model"]), ("codex", "second"))
            self.assertNotIn("native_limitation", opened["route"])
            self.assertIn(str(self.review_brief), shlex.split(opened["route"]["managed"]))
            self.assertIn(opened["input"]["path"], opened["message"])

    def test_managed_retry_runs_the_sole_weighted_native_delegate_and_its_fallbacks(self):
        """A failed native spawn must be able to retry managed even when every weighted pick matches its CLI."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1})
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("claude", "first", "high"),
                                                     candidate("codex", "weighted", "high")]
            install_profiles(self.config)
            command = ("delegate", "1", "--role", role, "--brief", str(self.review_brief))
            with self.subTest(role=role), routing_session("codex"), \
                    patch.object(workflow, "run", return_value=ANSWER) as run:
                opened = self.run_workflow(*command)
                self.assertEqual(opened["launch"], "native")
                run.assert_not_called()
                result = self.run_workflow(*command, "--managed")
                self.assertEqual((result["route"]["model"], result["response"]), ("weighted", ANSWER))
                self.assertEqual(run.call_count, 1)
                run.reset_mock()
                run.side_effect = [provider_runner.ProviderFailure("CLI unavailable", "unavailable"), ANSWER]
                fallback = self.run_workflow(*command, "--managed")
                self.assertEqual([call.args[0]["model"] for call in run.call_args_list], ["weighted", "first"])
                self.assertEqual((fallback["route"]["model"], fallback["response"]), ("first", ANSWER))

    def test_managed_retry_keeps_the_native_delegate_speed_and_turn(self):
        """Retry a later pick even if the original opener can run again. The next launch still gets its turn."""
        self.config.workflow.balance = BalanceConfig("weighted", {"claude": 1, "codex": 1})
        for role in ("worker", "scout"):
            models = [dict(candidate("claude", "first", "high"), speed="standard"),
                      dict(candidate("codex", "second:fast", "xhigh"), speed="fast")]
            self.config.workflow.role(role).models = models
            install_profiles(self.config)
            with (self.subTest(role=role), routing_session("codex"),
                  patch.object(workflow, "balance_vendor", wraps=workflow.balance_vendor) as turn,
                  patch.object(workflow, "run", return_value=ANSWER) as run):
                self.assertEqual(self.delegate(role)["route"]["provider"], "claude")
                opened = self.delegate(role)
                self.assertEqual(opened["spawn_options"], {"service_tier": "priority"})
                retry = shlex.split(opened["managed_retry"])[2:]
                result = self.run_workflow(*retry)
                self.assertEqual(tuple(result["route"][key] for key in ("model", "effort", "speed")),
                                 ("second:fast", "xhigh", "fast"))
                self.assertEqual([spec["model"] for spec in run.call_args.args[0]["fallbacks"]], ["first"])
                self.assertEqual(turn.call_count, 2)
                self.assertEqual(self.delegate(role)["route"]["provider"], "claude")

    def test_managed_retry_rechecks_the_configured_delegate_and_reserve(self):
        """A retry cannot override a new reserve exclusion or silently change a configured speed."""
        models = [dict(candidate("codex", "second", "high"), speed="fast"), candidate("claude", "backup", "high")]
        self.config.workflow.scout.models = models
        install_profiles(self.config)
        with routing_session("codex"), patch.object(workflow, "run", return_value=ANSWER) as run:
            retry = shlex.split(self.delegate("scout")["managed_retry"])[2:]
            exhausted = {"windows": [{"remaining": 5, "reset_at": 4102444800, "models": ["second"]}]}
            with patch.object(workflow, "usage_snapshot", return_value=exhausted):
                self.assertEqual(self.run_workflow(*retry)["route"]["model"], "backup")
            models[0]["speed"] = "standard"
            with self.assertRaisesRegex(AgentBoxError, "workflow.scout.models"):
                self.run_workflow(*retry)
            run.assert_called_once()

    def test_managed_retry_cannot_replace_a_pin_or_mix_launch_modes(self):
        """Only the original configured list can supply a retry, and it must run managed."""
        with routing_session("codex"), patch.object(workflow, "run") as run:
            retry = shlex.split(self.delegate("scout")["managed_retry"])[2:]
            for args in ([arg for arg in retry if arg != "--managed"], [*retry, "--model", "claude:override"]):
                with self.subTest(args=args), self.assertRaisesRegex(AgentBoxError, "--retry-model requires --managed"):
                    self.run_workflow(*args)
            self.config.workflow.pins["scout"] = [candidate("codex", "scout-model", "high")]
            with self.assertRaisesRegex(AgentBoxError, "configured candidate list"):
                self.run_workflow(*retry)
            run.assert_not_called()

    def test_native_handoff_archives_its_unchanged_reply_without_rerunning_the_delegate(self):
        """Both native roles must reach the same checkout archive as managed and fallback runs."""
        for role, provider in (("worker", "claude"), ("scout", "codex")):
            with self.subTest(role=role), routing_session(provider), patch.object(workflow, "run") as run:
                opened = self.delegate(role)
                data = f"  {role} report\r\nlast line  ".encode()
                for broker in ("", "minimax"):
                    with (patch.dict(os.environ, {mcode.BROKER: broker}),
                          patch.object(workflow.sys, "stdin", io.TextIOWrapper(io.BytesIO(data))),
                          patch.object(workflow, "make_adapter", side_effect=AssertionError("unneeded tracker access"))):
                        *_, command = shlex.split(opened["result_command"])
                        saved = self.run_workflow(command)
                    self.assertEqual(set(saved), {"response_path"})
                    path = Path(saved["response_path"])
                    self.assertEqual(path.read_bytes(), data)
                    self.assertEqual(path.parent, provider_runner.WORKFLOW_STATE / "workspaces"
                                     / workflow_state.repository_key(self.root) / "delegate-responses")
                run.assert_not_called()

    def test_balanced_delegates_preserve_explicit_speed_in_a_native_launch(self):
        """A matching CLI must not inherit session speed when the selected candidate requests standard speed."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1})
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("claude", "first", "high"),
                {**candidate("codex", "standard", "high"), "speed": "standard"}]
            with self.subTest(role=role), routing_session("codex"), \
                    patch.object(workflow, "run", return_value=ANSWER) as run:
                result = self.delegate(role)
            self.assertEqual(result["route"]["speed"], "standard")
            self.assertEqual(result["spawn_options"]["service_tier"], "default")
            run.assert_not_called()

    def test_sole_weighted_delegate_uses_native_only_when_its_session_is_detected(self):
        """A weighted vendor behind the opener can use its profile, but an unknown session must run managed."""
        self.config.workflow.balance = BalanceConfig("weighted", {"claude": 0, "codex": 1})
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("claude", "first", "high"),
                                                       candidate("codex", "weighted", "high")]
            install_profiles(self.config)
            for provider in ("codex", None):
                with self.subTest(role=role, provider=provider), routing_session(provider), \
                        patch.object(workflow, "balance_vendor", side_effect=AssertionError("sole vendor spent a counter")), \
                        patch.object(workflow, "run", return_value=ANSWER) as run:
                    result = self.delegate(role)
                self.assertEqual(result["route"]["model"], "weighted")
                self.assertEqual(result.get("launch"), "native" if provider else None)
                self.assertEqual(run.call_count, 0 if provider else 1)

    def test_balanced_delegate_preserves_reserve_selection_over_the_native_profile(self):
        """The unpinned role must honor the reserve fallback because a Codex pin would restore the exhausted model."""
        self.config.workflow.balance = BalanceConfig("weighted", {"codex": 1})
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800, "models": ["profile"]}]}
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("claude", "first", "high"),
                                                       candidate("codex", "profile", "high"),
                                                       candidate("codex", "reserve", "high")]
            install_profiles(self.config)
            with self.subTest(role=role), routing_session("codex"), \
                    patch.object(workflow, "usage_snapshot", return_value=exhausted), \
                    patch.object(workflow, "run", return_value=ANSWER) as run:
                result = self.delegate(role)
            self.assertEqual(result["route"]["model"], "reserve")
            self.assertEqual((result["launch"], result["profile"]), ("native", f"ab-{role}-unpinned"))
            self.assertEqual(result["spawn_options"], {"model": "reserve", "reasoning_effort": "high"})
            run.assert_not_called()

    def test_unbalanced_reserve_fallback_of_the_session_cli_runs_on_its_native_profile(self):
        """A reserve-skipped opener of the other CLI must not turn the session's own profile model into a managed run.

        Inspection names only the opener's CLI natively, so it reports managed;
        the plain command sees the launch-time pick. Running it as a managed
        `claude -p` duplicated the model the installed profile already runs.
        """
        usage = {"codex": {"windows": [{"remaining": 0, "reset_at": 4102444800}]}}
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("codex", "opener", "high"),
                                                     candidate("claude", "opus", "high"),
                                                     candidate("codex", "later", "high")]
            install_profiles(self.config)
            with self.subTest(role=role), routing_session("claude"), \
                    patch.object(workflow, "usage_snapshot", side_effect=lambda provider, **_: usage.get(provider, {})), \
                    patch.object(workflow, "run", return_value=ANSWER) as run:
                self.assertEqual(workflow.execution(self.config, role, None, "1")["for_this_session"], "managed")
                opened = self.delegate(role)
                run.assert_not_called()
                forced = self.delegate(role, "--managed")
            self.assertEqual((opened["launch"], opened["profile"]), ("native", f"ab-{role}"))
            self.assertEqual((opened["route"]["model"], opened["route"]["native"], opened["route"]["for_this_session"]),
                             ("opus", {"claude": f"ab-{role}"}, "native"))
            self.assertIn(opened["input"]["path"], opened["message"])
            self.assertEqual((forced["route"]["model"], forced["response"]), ("opus", ANSWER))
            run.assert_called_once()

    def test_native_worker_handoff_from_mixed_list_retries_as_printed(self):
        """A native handoff and its managed retry keep scoped-capable backups in the list without grants."""
        for backup in (candidate("mcode", "minimax/MiniMax-M3", "default"),
                       candidate("agy", "claude-sonnet-5-5-low", "default"),
                       candidate("freehand", "role-model", "high")):
            self.config.workflow.worker.models = [candidate("codex", "opener", "high"), backup]
            install_profiles(self.config)
            with (self.subTest(provider=backup["provider"]), routing_session("codex"),
                  patch.object(workflow, "run", return_value=ANSWER) as run):
                route = self.run_workflow("inspect", "1")["execution"]["worker"]
                self.assertEqual((route["for_this_session"], route["native"]), ("native", {"codex": "ab-worker"}))
                self.assertNotIn("--write-path", route["managed"])
                self.assertNotIn("skipped_candidates", route)
                for flags in ((), ("--native",)):
                    opened = self.delegate("worker", *flags)
                    self.assertEqual((opened["launch"], opened["profile"]), ("native", "ab-worker"))
                    run.assert_not_called()
                    retry = shlex.split(opened["managed_retry"])
                    self.assertIn("--managed", retry)
                    self.assertNotIn("--write-path", retry)
                    result = self.run_workflow(*retry[2:])
                    self.assertEqual(result["response"], ANSWER)
                    self.assertNotIn("skipped_candidates", result)
                    selected = run.call_args.args[0]
                    self.assertEqual([item["provider"] for item in selected["fallbacks"]], [backup["provider"]])
                    run.reset_mock()

    def test_inspected_worker_command_keeps_all_candidates_in_order_and_rotation(self):
        """Without --write-path, mcode, agy and freehand stay in the worker list and rotation."""
        ordinary = [dict(candidate("codex", "opener", "high"), speed="standard"),
                    dict(candidate("claude", "second", "high"), speed="standard")]
        external = dict(candidate("codex", "external-small", "high"), api_provider="deepseek")
        self.config.agents.external_apis = external_config().agents.external_apis
        additional = [candidate("mcode", "minimax/MiniMax-M3", "default"),
                      candidate("agy", "claude-sonnet-5-5-low", "default"),
                      candidate("freehand", "role-model", "high")]
        all_candidates = [*ordinary, *additional, external]
        self.config.workflow.worker.tiers["1"] = all_candidates
        for weighted in (False, True):
            self.config.workflow.balance = (BalanceConfig("weighted", {"codex": 1, "claude": 1,
                                                                      "mcode": 1, "agy": 1, "freehand": 1})
                                            if weighted else BalanceConfig())
            for session in (None, "claude", "codex", "mcode", "agy", "freehand"):
                self.run_as(session)
                with (self.subTest(weighted=weighted, session=session),
                      patch.object(workflow, "balance_vendor", wraps=workflow.balance_vendor) as turn,
                      patch.object(workflow, "usage_snapshot", return_value={}) as usage,
                      patch.object(workflow, "run", return_value=ANSWER) as run):
                    route = self.run_workflow("inspect", "1")["execution"]["worker"]
                    turn.assert_not_called()
                    usage.assert_not_called()
                    self.assertNotIn("skipped_candidates", route)
                    command = shlex.split(route["managed"])
                    self.assertNotIn("--write-path", command)
                    # Standard speed can now run natively on a matching Codex session.
                    command.append("--managed")
                    command[command.index("--brief") + 1] = str(self.review_brief)
                    with contextlib.redirect_stdout(io.StringIO()) as stdout, \
                         contextlib.redirect_stderr(io.StringIO()) as stderr:
                        self.assertEqual(workflow.main(command[2:]), 0, stdout.getvalue())
                    result = json.loads(stderr.getvalue())
                    self.assertEqual(stdout.getvalue(), ANSWER + "\n")
                    self.assertNotIn("skipped_candidates", result)
                    selected = run.call_args.args[0]
                    if not weighted:
                        self.assertEqual(result["route"]["provider"], "codex")
                        self.assertEqual([item["provider"] for item in selected["fallbacks"]],
                                         ["claude", "mcode", "agy", "freehand", "codex"])
                    else:
                        turn.assert_called_once_with("worker", 1, {"codex": 1, "claude": 1, "mcode": 1,
                                                                   "agy": 1, "freehand": 1})
                    self.assertEqual(sorted(call.args[0] for call in usage.call_args_list),
                                     ["agy", "claude", "codex", "mcode"])

    def test_mcode_and_agy_workers_run_without_grants_in_configured_order(self):
        """A list starting with mcode, agy or freehand runs directly without requiring --write-path."""
        self.config.workflow.worker.models = [dict(candidate("mcode", "minimax/MiniMax-M3", "default"), speed="fast"),
                                              dict(candidate("agy", "claude-sonnet-5-5-low", "default"), speed="standard"),
                                              candidate("freehand", "role-model", "high")]
        route = self.run_workflow("inspect", "1")["execution"]["worker"]
        self.assertNotIn("--write-path", route["managed"])
        self.assertNotIn("skipped_candidates", route)
        command = shlex.split(route["managed"])
        command[command.index("--brief") + 1] = str(self.review_brief)
        quota = provider_runner.ProviderFailure("Quota exhausted", "quota", stage="initial-rejection")
        with (patch.object(workflow, "run", side_effect=[quota, ANSWER]) as run,
              contextlib.redirect_stdout(io.StringIO()) as stdout,
              contextlib.redirect_stderr(io.StringIO()) as stderr):
            self.assertEqual(workflow.main(command[2:]), 0, stdout.getvalue())
        result = json.loads(stderr.getvalue())
        self.assertEqual((result["route"]["provider"], stdout.getvalue()), ("agy", ANSWER + "\n"))
        failure, = result["failures"]
        self.assertEqual((failure["requested_speed"], failure["speed"]), ("fast", "inherit"))
        self.assertRegex(failure["warnings"][0], "MiniMax Code.*fast.*default speed")
        self.assertRegex(result["warnings"][0], "Antigravity.*standard.*default speed")
        self.assertEqual([call.args[0]["provider"] for call in run.call_args_list], ["mcode", "agy"])
        for call in run.call_args_list:
            self.assertNotIn("assignment", call.args[0])
        with patch.object(workflow, "run", return_value=ANSWER) as run:
            freehand_result = self.delegate("worker", "--model", "freehand:role-model:high")
        self.assertEqual((freehand_result["route"]["provider"], freehand_result["response"]), ("freehand", ANSWER))
        self.assertEqual(run.call_args.args[0]["assignment"], {"writes": ["./"]})

    def test_grantless_worker_preserves_reserve_selection_with_mcode_opener(self):
        """Reserve filtering skips an exhausted mcode opener without removing ordinary backups."""
        opener = candidate("mcode", "minimax/MiniMax-M3", "default")
        self.config.workflow.worker.models = [opener, candidate("codex", "reserved", "high"),
                                              candidate("claude", "worker-model", "high")]
        install_profiles(self.config)
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        with (routing_session("claude"), patch.object(workflow, "run", return_value=ANSWER) as run,
              patch.object(workflow, "usage_snapshot",
                           side_effect=lambda provider, **_: exhausted if provider in ("mcode", "codex") else {}) as usage):
            opened = self.delegate("worker")
            self.assertEqual((opened["launch"], opened["profile"], opened["route"]["provider"]),
                             ("native", "ab-worker", "claude"))
            self.assertEqual(sorted(call.args[0] for call in usage.call_args_list), ["claude", "codex", "mcode"])
            run.assert_not_called()
            result = self.run_workflow(*shlex.split(opened["managed_retry"])[2:])
            self.assertEqual((result["route"]["provider"], result["response"]), ("claude", ANSWER))
            self.assertEqual(run.call_args.args[0]["fallbacks"], [])

    def test_worker_reserve_refusal_checks_the_full_list_without_skip_messages(self):
        """Every configured candidate counts toward reserve filtering when none is dropped for missing grants."""
        additional = [candidate("mcode", "minimax/MiniMax-M3", "default"),
                      candidate("agy", "claude-sonnet-5-5-low", "default")]
        self.config.workflow.worker.models.extend(additional)
        self.config.workflow.balance = BalanceConfig("weighted", {"claude": 1, "mcode": 1, "agy": 1})
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        exhausted_agy = {"windows": [{"remaining": 0, "reset_at": 4102444800, "models": ["3p"]}]}
        snapshot = lambda provider, **_: exhausted_agy if provider == "agy" else exhausted
        with (patch.object(workflow, "usage_snapshot", side_effect=snapshot) as usage,
              patch.object(workflow, "balance_vendor") as turn,
              patch.object(workflow, "run") as run,
              self.assertRaisesRegex(AgentBoxError, "at or below the 5% usage reserve") as caught):
            self.delegate("worker", "--managed")
        self.assertEqual(sorted(call.args[0] for call in usage.call_args_list), ["agy", "claude", "mcode"])
        turn.assert_not_called()
        run.assert_not_called()
        self.assertNotIn("--write-path", str(caught.exception))
        # Freehand has no usage adapter, so keeping it in the list lets it run when others are exhausted.
        self.config.workflow.worker.models.append(candidate("freehand", "role-model", "high"))
        with (patch.object(workflow, "usage_snapshot", side_effect=snapshot),
              patch.object(workflow, "run", return_value=ANSWER) as run):
            result = self.delegate("worker", "--managed")
        self.assertEqual((result["route"]["provider"], result["response"]), ("freehand", ANSWER))
        run.assert_called_once()

    def test_worker_exhaustion_tries_every_candidate_in_order_with_structured_failures(self):
        """Pre-work rejections try freehand too without reporting it as skipped for missing grants."""
        additional = candidate("freehand", "role-model", "high")
        self.config.workflow.worker.models.extend([additional, candidate("codex", "worker-backup", "high")])
        quota = provider_runner.ProviderFailure("Quota exhausted", "quota", stage="initial-rejection")
        quota.diagnostic = {"artifact": "provider-failures/fixture.json"}
        unavailable = provider_runner.ProviderFailure("CLI unavailable", "unavailable", stage="launch")
        with (patch.object(workflow, "run", side_effect=[quota, unavailable, unavailable]) as run,
              self.assertRaisesRegex(workflow.ProviderFailures, "No provider produced a valid answer") as caught):
            self.delegate("worker", "--managed")
        self.assertEqual([call.args[0]["provider"] for call in run.call_args_list], ["claude", "freehand", "codex"])
        self.assertEqual(caught.exception.failures, [
            {"provider": "claude", "category": "quota",
             "diagnostic": str(workflow.WORKFLOW_STATE / "provider-failures/fixture.json")},
            {"provider": "freehand", "category": "unavailable"},
            {"provider": "codex", "category": "unavailable"},
        ])
        self.assertNotIn("--write-path", caught.exception.message)

    def test_explicit_worker_grants_apply_to_the_weighted_pick_and_any_fallback(self):
        """Every candidate in a granted run receives the same scoped tools across a provider rejection."""
        opener = candidate("claude", "worker-model", "high")
        for scoped in (candidate("mcode", "minimax/MiniMax-M3", "default"),
                       candidate("agy", "claude-sonnet-5-5-low", "default"),
                       candidate("freehand", "role-model", "high")):
            provider = scoped["provider"]
            self.config.workflow.worker.models = [opener, scoped]
            self.config.workflow.balance = BalanceConfig("weighted", {"claude": 1, provider: 1})
            install_profiles(self.config)
            with (self.subTest(provider=provider), routing_session("claude"),
                  patch.object(workflow, "balance_vendor", return_value="claude") as turn,
                  patch.object(workflow, "run") as run):
                failure = provider_runner.ProviderFailure("CLI unavailable", "unavailable", stage="launch")
                run.side_effect = [failure, ANSWER]
                result = self.delegate("worker", "--write-path", "change.py", "--native")
                self.assertEqual((result["route"]["provider"], result["response"]), (provider, ANSWER))
                self.assertNotIn("skipped_candidates", result)
                turn.assert_called_once_with("worker", 1, {"claude": 1, provider: 1})
                attempts = [call.args[0] for call in run.call_args_list]
                self.assertEqual([item["provider"] for item in attempts], ["claude", provider])
                for item in attempts:
                    self.assertEqual(item["assignment"], {"writes": ["change.py"]})

    def test_explicit_worker_grants_remain_after_reserve_removes_the_scoped_opener(self):
        """A worker's granted file scope survives the reserve filter."""
        scoped = candidate("mcode", "minimax/MiniMax-M3", "default")
        self.config.workflow.worker.models = [scoped, candidate("claude", "worker-model", "high")]
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        with (routing_session("claude"), patch.object(workflow, "run", return_value=ANSWER) as run,
              patch.object(workflow, "usage_snapshot",
                           side_effect=lambda provider, **_: exhausted if provider == "mcode" else {})):
            self.assertEqual(self.delegate("worker", "--write-path", "change.py")["response"], ANSWER)
            selected = run.call_args.args[0]
            self.assertEqual((selected["provider"], selected["fallbacks"]), ("claude", []))
            self.assertEqual(selected["assignment"], {"writes": ["change.py"]})

    def test_managed_only_candidates_elsewhere_in_the_list_do_not_block_the_native_pick(self):
        """Only the model that runs matters: a refused subagent made the coordinator start a copy of its own profile."""
        pick = candidate("codex", "first", "high")
        with routing_session("codex"):
            for role in ("scout", "reviewer", "sync"):
                for other in (candidate("agy", "claude-sonnet-5-5-low", "default"),
                              candidate("freehand", "role-model", "high")):
                    with self.subTest(role=role, other=other["provider"]):
                        self.config.workflow.role(role).models = [pick, other]
                        install_profiles(self.config)
                        route = workflow.execution(self.config, role, None, "1", authors=())
                        self.assertEqual((route["for_this_session"], route["native"]), ("native", {"codex": f"ab-{role}"}))
                        self.assertNotIn("native_limitation", route)
                        # Behind it, the pick waits for launch: inspection never skips the preferred opener.
                        self.config.workflow.role(role).models = [other, pick]
                        install_profiles(self.config)
                        route = workflow.execution(self.config, role, None, "1", authors=())
                        self.assertEqual((route["for_this_session"], route["native"]), ("managed", {}))
                        self.assertEqual(route["native_limitation"], f"{other['provider']} requires managed execution")
                        selected = workflow.launch_native_route(self.config, role, None, "1", pick, authors=())
                        self.assertEqual((selected["native"], selected["for_this_session"]),
                                         ({"codex": f"ab-{role}"}, "native"))
                        self.assertNotIn("native_limitation", selected)
                        self.assertIsNone(workflow.launch_native_route(self.config, role, None, "1", other, authors=()))

    def test_a_session_pin_runs_on_the_profile_that_has_its_model(self):
        """A pin and --model name a model the same way, so both can use the session's own subagent."""
        pin = candidate("codex", "pinned", "high")
        for role in ("worker", "scout", "reviewer", "sync"):
            for installed in (True, False):
                self.config.workflow.role(role).models = [pin if installed else candidate("codex", "saved", "high"),
                                                          candidate("claude", "other", "high")]
                self.config.workflow.pins = {role: [pin]}
                install_profiles(self.config)
                # Unpinned Codex worker and scout profiles take any model with an explicit effort.
                native = installed or role in ("worker", "scout")
                with self.subTest(role=role, installed=installed), routing_session("codex"):
                    route = workflow.execution(self.config, role, None, "1", authors=())
                    self.assertEqual(route["for_this_session"], "native" if native else "managed")
                    self.assertEqual(self.config.workflow.pins, {role: [pin]})
                    if native and role in ("worker", "scout"):
                        # Naming a model is a choice past the reserve on both launch forms.
                        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
                        with patch.object(workflow, "usage_snapshot", return_value=exhausted):
                            for flags in ((), ("--native",)):
                                self.assertEqual(self.delegate(role, *flags)["launch"], "native")
                with self.subTest(role=role, installed=installed, session="claude"), routing_session("claude"):
                    self.assertEqual(workflow.execution(self.config, role, None, "1", authors=())["for_this_session"],
                                     "managed")
        self.config.workflow.pins = {}

    def test_antigravity_scout_pin_requires_managed_execution_and_rejects_orchestrator(self):
        """Workflow pins choose one model, even in an Antigravity coordinator conversation."""
        pin = "agy:claude-sonnet-5-5-low"
        with routing_session("agy"), patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "coordinator"}), \
                patch.object(workflow, "run", return_value=ANSWER) as run:
            with self.assertRaisesRegex(AgentBoxError, "matches no installed native profile"):
                self.delegate("scout", "--model", pin, "--native")
            with self.assertRaisesRegex(AgentBoxError, "Orchestrator models cannot run managed roles"):
                self.delegate("scout", "--model", "agy:gemini-pro-orchestrator-neon")
            run.assert_not_called()
            self.assertEqual(self.delegate("scout", "--model", pin)["response"], ANSWER)
            selected = run.call_args.args[0]
            self.assertEqual((selected["provider"], selected["model"], selected["effort"]),
                             ("agy", "claude-sonnet-5-5-low", "default"))
            self.assertIn("mcp__scope__inspect_path", run.call_args.args[3])

    def test_claude_overrides_keep_the_worker_pick_managed(self):
        """An inherited model or effort setting defeats exact native routing, even if its value matches the pick."""
        opener = candidate("codex", "opener", "high")
        worker = candidate("claude", "opus", "high")
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        for models in ([worker], [opener, worker]):
            self.config.workflow.worker.models = models
            install_profiles(self.config)
            with routing_session("claude"), \
                    patch.object(workflow, "usage_snapshot", side_effect=lambda provider, **_: (
                        exhausted if provider == "codex" else {})), \
                    patch.dict(os.environ, {"CLAUDE_CODE_EFFORT_LEVEL": "", "CLAUDE_CODE_SUBAGENT_MODEL": ""}):
                self.assertEqual(self.delegate("worker")["launch"], "native")
                for name, value in (("CLAUDE_CODE_EFFORT_LEVEL", "high"), ("CLAUDE_CODE_SUBAGENT_MODEL", "opus")):
                    with self.subTest(opener=models[0]["provider"], override=name), \
                            patch.dict(os.environ, {name: value}), \
                            patch.object(workflow, "run", return_value=ANSWER) as run:
                        result = self.delegate("worker")
                        self.assertNotIn("launch", result)
                        self.assertEqual((result["route"]["model"], result["response"]), ("opus", ANSWER))
                        run.assert_called_once()
                        if models == [worker]:
                            route = self.run_workflow("inspect", "1")["execution"]["worker"]
                            self.assertEqual(route["for_this_session"], "managed")
                            self.assertIn(name, route["native_limitation"])
                            with self.assertRaisesRegex(AgentBoxError, name):
                                self.delegate("worker", "--native")
                            pinned = self.delegate("worker", "--model", "claude:opus:high")
                            self.assertEqual((pinned["route"]["model"], pinned["response"]), ("opus", ANSWER))

    def test_claude_safe_mode_keeps_worker_picks_managed(self):
        """Safe mode hides the matching Claude profile even for a reserve fallback or a one-launch model."""
        opus = candidate("claude", "opus", "high")
        codex = candidate("codex", "opener", "high")
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        limitation = "Claude safe mode hides custom agent profiles"
        with patch.dict(os.environ, {runtime.CLAUDE_SAFE_MODE_ENV: "1"}):
            for models in ([opus], [codex, opus]):
                self.config.workflow.worker.models = models
                install_profiles(self.config)
                with self.subTest(opener=models[0]["provider"]), routing_session("claude"), \
                        patch.object(workflow, "usage_snapshot", side_effect=lambda provider, **_: (
                            exhausted if provider == "codex" else {})), \
                        patch.object(workflow, "run", return_value=ANSWER) as run:
                    result = self.delegate("worker")
                    self.assertEqual((result["route"]["model"], result["response"]), ("opus", ANSWER))
                    run.assert_called_once()
                    if models == [opus]:
                        route = self.run_workflow("inspect", "1")["execution"]["worker"]
                        self.assertEqual((route["for_this_session"], route["native_limitation"]), ("managed", limitation))
                        with self.assertRaisesRegex(AgentBoxError, limitation):
                            self.delegate("worker", "--native")
                        pinned = self.delegate("worker", "--model", "claude:opus:high")
                        self.assertEqual((pinned["route"]["model"], pinned["response"]), ("opus", ANSWER))
            with routing_session("codex"), patch.object(workflow, "run") as run:
                result = self.delegate("worker")
                self.assertEqual((result["launch"], result["route"]["model"]), ("native", "opener"))
                run.assert_not_called()

    def test_unbalanced_reserve_fallback_stays_managed_unless_the_session_profile_runs_it(self):
        """A Claude pin for an exhausted model, a different CLI or an unknown session cannot run the selected pick."""
        exhausted = {"windows": [{"remaining": 0, "reset_at": 4102444800}]}
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("codex", "opener", "high"),
                                                     candidate("claude", "opus", "high"),
                                                     candidate("claude", "sonnet", "high")]
            install_profiles(self.config)
            for session, usage, expected in (
                    ("claude", {"codex": exhausted, "claude": {"windows": [{**exhausted["windows"][0], "models": ["opus"]}]}},
                     "sonnet"),
                    ("codex", {"codex": exhausted}, "opus"),
                    (None, {"codex": exhausted}, "opus")):
                with self.subTest(role=role, session=session), routing_session(session), \
                        patch.object(workflow, "usage_snapshot", side_effect=lambda provider, **_: usage.get(provider, {})), \
                        patch.object(workflow, "run", return_value=ANSWER) as run:
                    result = self.delegate(role)
                self.assertNotIn("launch", result)
                self.assertEqual((result["route"]["model"], result["response"]), (expected, ANSWER))
                run.assert_called_once()

    def test_balanced_external_pick_cannot_use_a_same_model_native_profile(self):
        """Matching model, effort and CLI must not discard an explicitly selected external API identity."""
        self.config.agents.external_apis = external_config().agents.external_apis
        self.config.workflow.balance = BalanceConfig("weighted", {"deepseek": 1})
        for role in ("worker", "scout"):
            spec = candidate("codex", "external-small", "high")
            self.config.workflow.role(role).models = [spec, {**spec, "api_provider": "deepseek"}]
            install_profiles(self.config)
            with self.subTest(role=role), routing_session("codex"), patch.object(workflow, "preflight"), \
                    patch.object(workflow, "run", return_value=ANSWER) as run:
                result = self.delegate(role)
            self.assertEqual(result["route"]["api_provider"], "deepseek")
            self.assertEqual(run.call_count, 1)
            self.assertNotIn("launch", result)

    def test_balanced_delegate_refuses_explicit_native_without_consuming_a_turn(self):
        """Explicit native cannot bypass selection, even when the calling CLI is undetected."""
        self.config.workflow.balance = BalanceConfig("weighted", {"claude": 1, "codex": 1})
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("claude", "first", "high"),
                                                       candidate("codex", "second", "high")]
            with self.subTest(role=role), routing_session(None), \
                    patch.object(workflow, "candidates", side_effect=AssertionError("selection consumed")):
                with self.assertRaisesRegex(AgentBoxError, f"run agent-box workflow delegate 1 --role {role} "
                                                          f"--brief {self.review_brief} --output reference$"):
                    self.run_workflow("delegate", "1", "--role", role, "--brief", str(self.review_brief), "--native")

    def test_unavailable_native_route_does_not_send_oversized_notes_to_a_scout(self):
        """The coordinator can select another route without first paying to disclose the same brief."""
        self.config.workflow.text_max_bytes = 16 * 1024
        self.review_brief.write_text("assignment " * 4096)
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("claude", "opener", "high")]
        install_profiles(self.config)
        for role in ("worker", "scout"):
            with self.subTest(role=role), routing_session("codex"), patch.object(workflow, "execute") as execute:
                with self.assertRaisesRegex(AgentBoxError, "route is managed"):
                    self.delegate(role, "--native")
                execute.assert_not_called()

    def test_explicit_native_delegates_respect_the_reserve_before_publishing_a_handoff(self):
        """Native profiles cannot skip headroom checks or consume a turn while refusing the opener."""
        self.config.workflow.reserve_percent = 12
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("codex", "opener", "high"),
                                                     candidate("claude", "fallback", "high")]
            install_profiles(self.config)
            command = ("delegate", "1", "--role", role, "--brief", str(self.review_brief))
            for mode in ("off", "weighted"):
                self.config.workflow.balance = BalanceConfig(mode, {"codex": 1})
                for remaining in (11, 12, 13):
                    snapshot = {"fresh": False, "windows": [{"remaining": remaining, "reset_at": 4102444800}]}
                    with self.subTest(role=role, mode=mode, remaining=remaining), routing_session("codex"), \
                            patch.object(workflow, "usage_snapshot", return_value=snapshot) as usage, \
                            patch.object(workflow, "balance_vendor", side_effect=AssertionError("turn consumed")), \
                            patch.object(workflow, "run") as run, \
                            patch.object(text_delivery, "publish", wraps=text_delivery.publish) as publish:
                        if remaining <= 12:
                            with self.assertRaisesRegex(AgentBoxError, f"12% usage reserve; run agent-box workflow "
                                    f"delegate 1 --role {role} --brief {self.review_brief} --output reference$"):
                                self.run_workflow(*command, "--native")
                            publish.assert_not_called()
                        else:
                            result = self.run_workflow(*command, "--native")
                            self.assertEqual((result["launch"], result["route"]["native"]),
                                             ("native", {"codex": f"ab-{role}"}))
                            publish.assert_called_once()
                        usage.assert_called_once_with("codex", no_cache=True)
                        run.assert_not_called()
            self.assertFalse(workflow.review_budget_path(self.root, BINDING, self.task).exists())

    def test_balanced_delegate_cli_prints_a_native_handoff_as_json(self):
        """The plain command can return a handoff instead of the Markdown response its stdout path expects."""
        self.config.workflow.balance = BalanceConfig("weighted", {"claude": 1})
        with routing_session("claude"), patch.object(workflow, "run") as run, \
                contextlib.redirect_stdout(io.StringIO()) as stdout, \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = workflow.main(["delegate", "1", "--role", "scout", "--brief", str(self.review_brief)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout.getvalue())["profile"], "ab-scout")
        self.assertEqual(json.loads(stdout.getvalue())["launch"], "native")
        self.assertEqual(stderr.getvalue(), "")
        run.assert_not_called()

    def test_scout_takes_the_first_candidate_and_skips_an_exhausted_window(self):
        """Order states the preference; a known exhausted subscription is passed over, not launched to fail."""
        exhausted = {"windows": [{"seconds": 18000, "remaining": 0, "reset_at": 4102444800}]}
        for usage, expected in (({}, "scout-model"), ({"codex": exhausted}, "scout-fallback")):
            with self.subTest(expected=expected), \
                 patch.object(workflow, "usage_snapshot", side_effect=lambda provider, **_: usage.get(provider, {})), \
                 patch.object(workflow, "run", return_value=ANSWER) as run:
                result = self.delegate("scout", "--managed")
            self.assertEqual(run.call_args.args[0]["model"], expected)
            self.assertEqual(run.call_args.args[1], "scout")
            self.assertEqual(result["route"]["model"], expected)

    def test_the_task_tier_selects_a_worker_list_only_when_tiers_are_on_and_never_a_scouts(self):
        """The task is labelled tier 1; tiers off must run the role's own list, and scouts have no tier lists."""
        self.config.workflow.worker.tiers["1"] = [candidate("codex", "worker-tier1", "high")]
        for use_tiers, expected in ((False, "worker-model"), (True, "worker-tier1")):
            self.config.workflow.use_tiers = use_tiers
            with self.subTest(use_tiers=use_tiers), patch.object(workflow, "run", return_value=ANSWER) as run:
                self.delegate("worker", "--managed")
                self.assertEqual(run.call_args.args[0]["model"], expected)
                self.delegate("scout", "--managed")
                self.assertEqual((run.call_args.args[0]["model"], run.call_args.args[0]["tier"]), ("scout-model", None))

    def test_worker_answer_is_returned_as_markdown_and_saved_privately(self):
        """The coordinator reads the answer as written; the saved copy is private and nothing else is recorded."""
        before = workflow.read_evidence(self.root, self.task)

        def provider(route, role, root, prompt, **kwargs):
            self.assertEqual((route["model"], role), ("worker-model", "worker"))
            (Path(root) / "change.py").write_text("value = 1\n")
            return ANSWER

        with patch.object(workflow, "run", side_effect=provider):
            result = self.delegate("worker", "--managed")
        self.assertEqual(result["response"], ANSWER)
        saved = Path(result["response_path"])
        self.assertEqual(saved.parent, provider_runner.WORKFLOW_STATE / "workspaces" / workflow_state.repository_key(self.root)
                         / "delegate-responses")
        self.assertEqual(saved.read_text(), ANSWER)
        self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
        self.assertEqual(workflow.read_evidence(self.root, self.task), before)
        self.assertFalse(workflow.review_budget_path(self.root, BINDING, self.task).exists())

    def test_checkout_stays_exclusive_until_the_last_writer_exits(self):
        """An orphaned CLI or restarted stdio server can still write after the launcher loses its locks."""
        from agent_box import config

        def launch(command, **kwargs):
            def exchange(*args, **options):
                # Keep real writers alive past the runner's return without
                # killing the test launcher or leaving unowned processes.
                if scoped:
                    server = json.loads(command[command.index("--mcp-config") + 1])["mcpServers"]["scope"]
                    argv = [server["command"], *server["args"]]
                else:
                    argv = [sys.executable, "-c", "import sys; print('ready', flush=True); sys.stdin.read()"]
                for _ in range(2 if scoped else 1):
                    child = writers.enter_context(subprocess.Popen(
                        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                        pass_fds=() if scoped else kwargs.get("pass_fds", ())))
                    if scoped:
                        child.stdin.write('{"id":1,"method":"ping"}\n')
                        child.stdin.flush()
                    self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                    self.assertIn('"result"' if scoped else "ready", child.stdout.readline())
                kwargs["stdout"].write(json.dumps({"type": "result", "result": ANSWER}) + "\n")
            return unittest.mock.Mock(pid=None, returncode=0, communicate=exchange)

        key = workflow_state.repository_key(self.root)
        workflow_state.prepare_checkout(workflow_state.WORKFLOW_STATE, self.root)
        with patch.object(workflow_state, "checkout_key", return_value=key), \
                patch.object(config, "effective_config", return_value=self.config), \
                patch.object(provider_runner, "_claude_stream_communicate",
                             side_effect=lambda process, stdout, prompt, timeout: process.communicate(prompt, timeout=timeout)), \
                patch.object(provider_runner, "subprocess", wraps=subprocess) as runner:
            runner.Popen.side_effect = launch
            for scoped in (False, True):
                with self.subTest(scoped=scoped), contextlib.ExitStack() as writers:
                    flags = ["--write-path", "change.py"] if scoped else []
                    self.assertEqual(self.delegate("worker", "--managed", *flags)["response"], ANSWER)
                    for handoff in (True, False):
                        with self.assertRaisesRegex(AgentBoxError, "Another local work operation"):
                            with workflow_state.lock(self.root, "work", handoff=handoff):
                                self.fail("A second writer acquired the checkout")
                    with routing_session("claude"):
                        for options in (("--managed", "--write-path", "change.py"), ("--native",)):
                            with self.assertRaisesRegex(AgentBoxError, "Another local work operation") as refusal:
                                self.delegate("worker", *options)
                            for guidance in (f"task {self.task.id} running delegate worker",
                                             "Wait for its command or managed worker to finish",
                                             "inspect the checkout"):
                                self.assertIn(guidance, str(refusal.exception))
                with workflow_state.lock(self.root, "work"):
                    pass
                with workflow_state.lock(self.root, "work", handoff=True):
                    pass

    def test_delayed_worker_server_cannot_use_a_dead_launchers_grant(self):
        """An abrupt exit leaves private files behind but cannot admit a fresh writer."""
        from agent_box import role_tools
        target = self.root / "change.py"
        with tempfile.TemporaryDirectory() as directory:
            private = Path(directory)
            with role_tools.work_socket(private, listen=True):
                route = {"work_locks": 1, "assignment": {"writes": [target.name]}}
                server, _ = role_tools.server(route, "worker", private, self.root, [])
            request = dict(id=1, method="tools/call", params=dict(name="save_file",
                           arguments=dict(entry=target.name, text="stale")))
            with workflow_state.lock(self.root, "work"):
                launched = subprocess.run([server["command"], *server["args"]], input=json.dumps(request) + "\n",
                                          capture_output=True, text=True, timeout=10)
            self.assertNotEqual(launched.returncode, 0)
            self.assertFalse(target.exists())

    def test_command_prints_the_answer_and_puts_its_route_beside_it(self):
        with patch.object(workflow, "run", return_value=ANSWER), \
             contextlib.redirect_stdout(io.StringIO()) as stdout, \
             contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = workflow.main(["delegate", "1", "--role", "scout", "--brief", str(self.review_brief)])
        self.assertEqual(code, 0)
        self.assertEqual(stdout.getvalue(), ANSWER + "\n")
        metadata = json.loads(stderr.getvalue())
        self.assertEqual(metadata["route"]["model"], "scout-model")
        self.assertTrue(Path(metadata["response_path"]).exists())

    def test_managed_delegate_returns_safe_outside_read_diagnostics_beside_the_answer(self):
        """After private captures disappear the coordinator still needs the refusal, without its arguments."""
        from agent_box import config, role_tools

        def launch(command, **kwargs):
            server = json.loads(command[command.index("--mcp-config") + 1])["mcpServers"]["scope"]
            scope = json.loads(Path(server["args"][-1]).read_bytes())
            requests = [dict(id=i, method="tools/call", params=dict(name="inspect_path", arguments={"entry": entry}))
                        for i, entry in enumerate(("../unassigned-name", ".git/config"))]
            with (patch.object(sys, "stdin", io.StringIO("\n".join(map(json.dumps, requests)))),
                  contextlib.redirect_stdout(io.StringIO())):
                role_tools.serve(scope)
            payload = {"type": "result", "result": ANSWER} if role == "worker" else {"result": ANSWER}
            kwargs["stdout"].write(json.dumps(payload) + "\n")
            return unittest.mock.Mock(pid=None, returncode=0)

        selected = dict(candidate("claude", "fixture", "high"), fallbacks=[])
        for role, flags in (("worker", ["--write-path", "change.py"]),):
            with (self.subTest(role=role), patch.object(config, "effective_config", return_value=self.config),
                  patch.object(workflow, "candidates", return_value=selected),
                  patch.object(provider_runner, "_claude_stream_communicate",
                               side_effect=lambda process, stdout, prompt, timeout: process.communicate(prompt, timeout=timeout)),
                  patch.object(provider_runner, "subprocess", wraps=subprocess) as runner,
                  contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as stderr):
                runner.Popen.side_effect = launch
                code = workflow.main(["delegate", "1", "--role", role, "--managed",
                                      "--brief", str(self.review_brief), *flags])
                self.assertEqual(code, 0)
                self.assertEqual(stdout.getvalue(), ANSWER + "\n")
                self.assertEqual(json.loads(stderr.getvalue())["tool_diagnostics"], [
                    {"tool": "inspect_path", "code": "path_outside_scope", "path": "outside the checkout"},
                    {"tool": "inspect_path", "code": "path_outside_scope", "path": "protected path"}])
                self.assertNotIn("unassigned-name", stderr.getvalue())

    def test_prompt_carries_the_brief_rules_and_repository_instructions(self):
        """Claude's managed run is in safe mode, so the repository's own rules travel in the prompt."""
        (self.root / "AGENTS.md").write_text("Never add a compatibility shim.\n")
        with patch.object(workflow, "run", return_value=ANSWER) as run:
            self.delegate("scout")
        prompt = run.call_args.args[3]
        self.assertIn(self.review_brief.read_text(), prompt)
        self.assertIn("Never add a compatibility shim.", prompt)
        self.assertIn("Read-only: change nothing", prompt)
        self.assertIn("## Done, ## Evidence, ## Limitations", prompt)

    def test_busy_assignment_neither_selects_a_candidate_nor_summarizes_the_brief(self):
        """A worker or scout without a slot cannot use a paid summary or its balance turn."""
        self.config.workflow.scout.limit = 1
        self.config.workflow.text_max_bytes = 20000
        self.review_brief.write_text("large notes " * 3000)
        for role, slot in (("worker", workflow_state.lock(self.root, "work")),
                           ("scout", workflow_state.scout_slot(self.root, 1))):
            with self.subTest(role=role), slot, patch.object(workflow, "candidates") as select, \
                    patch("agent_box.text_summary.compact") as compact:
                with self.assertRaisesRegex(AgentBoxError, "Another local work|slots are busy"):
                    self.delegate(role, "--managed")
                select.assert_not_called()
                compact.assert_not_called()

    def test_managed_scouts_beyond_the_limit_are_refused_before_launch(self):
        """Live managed scouts hold repository slot locks; one more than the limit does not start."""
        self.config.workflow.scout.limit = 2
        with contextlib.ExitStack() as held:
            for index in range(2):
                held.enter_context(workflow_state.lock(self.root, f"scout-{index}"))
            with patch.object(workflow, "run") as run, self.assertRaisesRegex(AgentBoxError, "All 2 local scout slots are busy"):
                self.delegate("scout")
            run.assert_not_called()
        with patch.object(workflow, "run", return_value=ANSWER):
            self.assertEqual(self.delegate("scout")["response"], ANSWER)

    def test_native_scout_handoffs_check_capacity_without_reserving_an_unstarted_process(self):
        """Saturation blocks scouts across providers but a returned handoff is not a running child."""
        self.config.workflow.scout.limit = 1
        for provider, model, effort in (("claude", "scout-fallback", "low"), ("codex", "scout-model", "high")):
            with self.subTest(provider=provider), routing_session(provider):
                flags = ("--model", f"{provider}:{model}:{effort}")
                with workflow_state.scout_slot(self.root, 1):
                    with self.assertRaisesRegex(AgentBoxError, "scout slots are busy"):
                        self.delegate("scout", *flags)
                    if provider == "claude":
                        self.assertEqual(self.delegate("worker", "--native")["profile"], "ab-worker")
                self.assertEqual(self.delegate("scout", *flags)["profile"], "ab-scout")
                with patch.object(workflow, "run", return_value=ANSWER):
                    self.assertEqual(self.delegate("scout", "--managed")["response"], ANSWER)

    def test_scout_keeps_its_slot_after_dispatch_even_before_the_first_read(self):
        """An orphaned CLI can still be waiting for a model, including a page-only summary."""
        from agent_box import config, text_summary

        class LauncherLost(Exception):
            pass

        def launch(command, **kwargs):
            children.enter_context(subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
                pass_fds=kwargs.get("pass_fds", ())))
            raise LauncherLost

        self.config.workflow.scout.limit = 1
        self.config.workflow.scout.models = [candidate("claude", "fixture", "high")]
        workflow_state.prepare_checkout(workflow_state.WORKFLOW_STATE, self.root)
        for summary in (False, True):
            with (self.subTest(summary=summary),
                  patch.object(config, "effective_config", return_value=self.config),
                  patch.object(workflow_state, "checkout_key", return_value=workflow_state.repository_key(self.root)),
                  patch.object(provider_runner, "subprocess", wraps=subprocess) as runner):
                runner.Popen.side_effect = launch
                with contextlib.ExitStack() as children:
                    with self.assertRaises(LauncherLost):
                        if summary:
                            text_summary.compact("x" * 2048, self.config, self.root, label="fixture", budget=1024)
                        else:
                            self.delegate("scout", "--managed")
                    with self.assertRaisesRegex(AgentBoxError, "scout slots are busy"):
                        with workflow_state.scout_slot(self.root, 1):
                            self.fail("Another scout started while the first CLI was alive")
                    with workflow_state.scout_slot(self.root, 2), workflow_state.lock(self.root, "work"):
                        pass
                with workflow_state.scout_slot(self.root, 1):
                    pass

    def test_task_card_edits_while_a_delegate_runs_change_nothing(self):
        """Requirements, checkboxes and hierarchy may move during the run; the answer still arrives and is usable."""
        def provider(route, role, root, prompt, **kwargs):
            self.task.title = "Renamed while running"
            self.task.description = "## Acceptance\n- [x] requirement\n- [ ] added while running"
            self.task.children = ["2"]
            (Path(root) / "change.py").write_text("value = 1\n")
            return ANSWER

        with patch.object(workflow, "run", side_effect=provider):
            self.assertEqual(self.delegate("worker", "--managed")["response"], ANSWER)
        self.task.children = []
        gw.git(self.root, "add", ".")
        gw.git(self.root, "commit", "-m", "coordinator commits the worker's edit")
        self.assertEqual(self.run_workflow("validate", "1", "--", "true")["validation"]["exit"], 0)

    def test_provider_failure_names_its_category_and_readable_diagnostic(self):
        failure = provider_runner.ProviderFailure("Quota exhausted", "quota")
        failure.diagnostic = {"provider": "codex", "model": "scout-model", "category": "quota",
                              "artifact": "provider-failures/fixture.json", "stdout_bytes": 7}
        fallback = provider_runner.ProviderFailure("Model missing", "model-unavailable")
        fallback.diagnostic = {"provider": "claude", "model": "scout-fallback", "artifact": None}
        with patch.object(workflow, "run", side_effect=[failure, fallback]), \
             contextlib.redirect_stdout(io.StringIO()) as stdout:
            code = workflow.main(["delegate", "1", "--role", "scout", "--brief", str(self.review_brief)])
        self.assertEqual(code, 2)
        output = json.loads(stdout.getvalue())
        self.assertIn("No provider produced a valid answer", output["error"])
        self.assertEqual(output["failures"][0], {
            "provider": "codex", "model": "scout-model", "category": "quota",
            "diagnostic": str(workflow.WORKFLOW_STATE / "provider-failures/fixture.json")})
        self.assertEqual(output["failures"][1]["category"], "model-unavailable")
        self.assertNotIn("diagnostic", output["failures"][1])

    def test_worker_quota_failure_with_a_clean_tree_tries_the_next_candidate(self):
        """A quota failure without edits can use the next candidate without risking unfinished work."""
        self.config.workflow.worker.models.append(candidate("codex", "worker-fallback", "high"))
        failure = provider_runner.ProviderFailure("Quota exhausted", "quota", stage="execution")
        self.assertTrue(gw._worktree_clean(self.root))
        with patch.object(workflow, "run", side_effect=[failure, ANSWER]) as run:
            result = self.delegate("worker", "--managed")
        self.assertEqual([call.args[0]["model"] for call in run.call_args_list], ["worker-model", "worker-fallback"])
        self.assertEqual(run.call_args_list[0].args[3], run.call_args_list[1].args[3])
        self.assertEqual((result["route"]["model"], result["response"]), ("worker-fallback", ANSWER))
        self.assertEqual(result["failures"][0]["category"], "quota")

    def test_a_cut_off_worker_hands_its_edits_to_the_next_candidate(self):
        """Quota or an outage says nothing about the edits, so the next worker continues from them, granted or not."""
        self.config.workflow.worker.models += [candidate("freehand", "role-model", "high"),
                                               candidate("codex", "worker-fallback", "high")]
        changed = self.root / os.fsdecode(b"partial-\xff")
        for category in ("quota", "unavailable", "authentication", "provider-error"):
            for flags in ((), ("--write-path", ".")):
                def provider(route, role, root, prompt, **kwargs):
                    if route["model"] == "worker-fallback":
                        return ANSWER
                    changed.write_text(changed.read_text() + "more" if changed.exists() else "unfinished")
                    raise provider_runner.ProviderFailure("Stopped", category, stage="execution")

                with self.subTest(category=category, flags=flags), \
                        patch.object(workflow, "run", side_effect=provider) as run:
                    result = self.delegate("worker", "--managed", *flags)
                self.assertEqual(result["route"]["model"], "worker-fallback")
                self.assertEqual([item["category"] for item in result["failures"]], [category] * 2)
                first, second = (call.args[3] for call in run.call_args_list[:2])
                self.assertNotIn("previous worker", first)
                self.assertIn(f"stopped before finishing ({category})", second)
                self.assertIn(r"?? partial-\xff", second)
                grants = {json.dumps(call.args[0].get("assignment", {}).get("writes")) for call in run.call_args_list}
                self.assertEqual(len(grants), 1 if flags else 2)
                self.assertTrue(changed.exists())
                changed.unlink()

    def test_edits_already_handed_over_do_not_stop_a_later_worker(self):
        """Only the worker that failed decides; the edits before it belong to the assignment by then."""
        self.config.workflow.worker.models += [candidate("codex", "second", "high"), candidate("codex", "third", "high")]
        partial = self.root / "partial work.py"

        def provider(route, *args, **kwargs):
            if route["model"] == "third":
                return ANSWER
            if route["model"] == "second":
                raise provider_runner.ProviderFailure("No answer", "invalid-report", stage="execution")
            partial.write_text("unfinished")
            raise provider_runner.ProviderFailure("Limit", "quota", stage="execution")

        with patch.object(workflow, "run", side_effect=provider) as run:
            self.assertEqual(self.delegate("worker", "--managed")["route"]["model"], "third")
        self.assertIn("partial work.py", run.call_args.args[3])

    def test_checkout_state_sees_another_edit_to_a_changed_file(self):
        """Git quotes some names and joins renames, so its readable lines cannot locate those files."""
        spaced, renamed = self.root / "a file.py", self.root / "new name.py"
        spaced.write_text("one")
        (self.root / "old.py").write_text("value = 1\n" * 20)
        gw.git(self.root, "add", ".")
        gw.git(self.root, "commit", "-m", "Files")
        spaced.write_text("two")
        gw.git(self.root, "mv", "old.py", "new name.py")
        for path in (spaced, renamed):
            before = workflow.checkout_state(self.root)
            path.write_text(path.read_text() + "more")
            with self.subTest(path=path.name):
                self.assertNotEqual(workflow.checkout_state(self.root), before)
        self.assertEqual(workflow.checkout_state(self.root), workflow.checkout_state(self.root))

    def test_a_broken_assignment_does_not_pay_for_the_whole_list(self):
        """Three unusable answers point at the assignment; outages in between say nothing about it."""
        self.config.workflow.scout.models = [candidate("codex", f"scout-{number}", "high") for number in range(6)]
        failures = [provider_runner.ProviderFailure("Stopped", category, stage="execution")
                    for category in ("invalid-report", "quota", "invalid-report", "provider-error")]
        with patch.object(workflow, "run", side_effect=failures) as run, \
                self.assertRaisesRegex(workflow.ProviderFailures, "3 scout runs ended without a usable answer"):
            self.delegate("scout", "--managed")
        self.assertEqual(run.call_count, 4)

    def test_a_worker_commit_counts_as_work_left_behind(self):
        """A clean tree is no proof of an untouched checkout when the worker broke its contract and committed."""
        self.config.workflow.worker.models.append(candidate("codex", "worker-fallback", "high"))
        for category in ("quota", "invalid-report"):
            def provider(route, *args, **kwargs):
                if route["model"] == "worker-fallback":
                    return ANSWER
                gw.git(self.root, "commit", "--allow-empty", "-m", "Worker commit")
                raise provider_runner.ProviderFailure("Stopped", category, stage="execution")

            before = gw.head_sha(self.root)
            with self.subTest(category=category), patch.object(workflow, "run", side_effect=provider) as run:
                if category == "quota":
                    self.delegate("worker", "--managed")
                    self.assertIn(f"moved from commit {before}", run.call_args.args[3])
                else:
                    with self.assertRaisesRegex(workflow.ProviderFailures, "kept in the checkout"):
                        self.delegate("worker", "--managed")
                    run.assert_called_once()

    def test_initial_rejection_does_not_attribute_existing_edits_to_the_worker(self):
        """The same working tree is valid for the backup if the opener never acted."""
        self.config.workflow.worker.models.append(candidate("codex", "worker-fallback", "high"))
        existing = self.root / "existing.py"
        existing.write_text("existing = True\n")
        failure = provider_runner.ProviderFailure("Initial quota rejection", "quota", stage="initial-rejection")
        with patch.object(workflow, "run", side_effect=[failure, ANSWER]):
            self.assertEqual(self.delegate("worker", "--managed")["route"]["model"], "worker-fallback")
        self.assertEqual(existing.read_text(), "existing = True\n")

    def test_initial_authentication_rejection_preserves_each_delegated_role(self):
        """An account rejected before work should not require a coordinator substitution."""
        selected = {**candidate("claude", "one", "high"), "fallbacks": [candidate("codex", "two", "high")]}
        for role in ("worker", "scout", "sync", "reviewer"):
            failure = provider_runner.ProviderFailure("Account rejected", "authentication", stage="initial-rejection")
            with self.subTest(role=role), patch.object(workflow, "run", side_effect=[failure, ANSWER]) as run:
                result = workflow.execute(self.config.workflow, selected, role, self.root, "brief")
                self.assertEqual([call.args[1] for call in run.call_args_list], [role, role])
                self.assertEqual(result["route"]["model"], "two")

    def test_a_worker_stops_only_where_the_coordinator_must_decide(self):
        """A used-up time limit, a cancellation, or edits without a usable answer need a look before more work."""
        self.config.workflow.worker.models.append(candidate("codex", "worker-fallback", "high"))
        changed = self.root / "change.py"
        for category, edits, stops in (("timeout", False, True), ("timeout", True, True),
                                       ("interrupted", False, True), ("invalid-report", True, True),
                                       ("denied", True, True), ("invalid-report", False, False),
                                       ("denied", False, False), ("unsupported", False, False)):
            message = provider_runner.timeout_error_message(60) if category == "timeout" else "Worker failed"

            def provider(route, *args, **kwargs):
                if route["model"] == "worker-fallback":
                    return ANSWER
                if edits:
                    changed.write_text("unfinished = True\n")
                failure = provider_runner.ProviderFailure(message, category, stage="execution")
                failure.time_limit = category == "timeout"
                raise failure

            with self.subTest(category=category, edits=edits), patch.object(workflow, "run", side_effect=provider) as run:
                if stops:
                    with self.assertRaises(workflow.ProviderFailures) as caught:
                        self.delegate("worker", "--managed")
                    run.assert_called_once()
                    self.assertIn("interrupted by a signal" if category == "interrupted" else message,
                                  caught.exception.message)
                else:
                    self.assertEqual(self.delegate("worker", "--managed")["route"]["model"], "worker-fallback")
                    self.assertNotIn("previous worker", run.call_args.args[3])
            changed.unlink(missing_ok=True)

    def test_a_providers_own_request_timeout_does_not_count_as_the_worker_time_limit(self):
        """An upstream 408 says nothing about the size of the assignment, so another model continues."""
        self.config.workflow.worker.models.append(candidate("codex", "worker-fallback", "high"))
        late = provider_runner.ProviderFailure("upstream error: 408", "timeout")
        with patch.object(workflow, "run", side_effect=[late, ANSWER]):
            self.assertEqual(self.delegate("worker", "--managed")["route"]["model"], "worker-fallback")

    def test_an_exhausted_list_still_mentions_the_edits_an_earlier_worker_left(self):
        """The last failure is about the provider, but the checkout is no longer as the coordinator left it."""
        def provider(route, *args, **kwargs):
            if route["model"].startswith("absent"):
                raise provider_runner.ProviderFailure("missing CLI", "unavailable", stage="launch")
            if route["model"] != "idle":
                with (self.root / "change.py").open("a") as stream:
                    stream.write("more = True\n")
            raise provider_runner.ProviderFailure("cut off", "provider-error")

        first = list(self.config.workflow.worker.models)
        for names in (("absent",), ("two", "three", "four"), ("idle",)):
            self.config.workflow.worker.models = first + [candidate("codex", name, "high") for name in names]
            with self.subTest(names=names), patch.object(workflow, "run", side_effect=provider), \
                    self.assertRaisesRegex(workflow.ProviderFailures, "Edits of an earlier worker are kept in the checkout"):
                self.delegate("worker", "--managed")

    def test_a_pick_that_cannot_start_passes_to_the_sessions_own_subagent(self):
        """A signed-out opener must not turn the next model, which this session can run itself, into a second process."""
        opener, own = candidate("agy", "claude-sonnet-5-5-low", "default"), candidate("codex", "own", "high")
        broken = provider_runner.ProviderFailure("Sign in to Antigravity", "authentication", stage="preflight")
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [opener, own]
            install_profiles(self.config)
            with self.subTest(role=role), routing_session("codex"), \
                    patch.object(workflow, "preflight", side_effect=broken) as check, \
                    patch.object(workflow, "run", return_value=ANSWER) as run:
                handoff = self.delegate(role)
                self.assertEqual((handoff["launch"], handoff["route"]["model"]), ("native", "own"))
                self.assertEqual([item["category"] for item in handoff["failures"]], ["authentication"])
                run.assert_not_called()
                check.assert_called_once()
                self.assertEqual(self.delegate(role, "--managed")["response"], ANSWER)

    def test_refusal_before_launch_still_names_its_reason_and_diagnostic(self):
        """Settings refused before a process starts still name why and where the private diagnostic is."""
        self.config.workflow.scout.models = [candidate("claude", "claude-opus-5", "high") | {"speed": "fast"}]
        # Popen is patched module-wide, including Git's checkout discovery.
        with patch.dict("os.environ", {"CLAUDE_CODE_DISABLE_FAST_MODE": "1"}), \
             patch.object(workflow, "task_checkout", return_value=self.root), \
             patch.object(provider_runner.subprocess, "Popen") as popen, \
             contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(workflow.main(["delegate", "1", "--role", "scout", "--brief", str(self.review_brief)]), 2)
        popen.assert_not_called()
        failure = json.loads(stdout.getvalue())["failures"][0]
        self.assertEqual((failure["category"], failure["stage"]), ("unsupported", "preflight"))
        self.assertIn("CLAUDE_CODE_DISABLE_FAST_MODE", failure["reason"])
        artifact = json.loads(Path(failure["diagnostic"]).read_text())
        self.assertEqual(artifact["metadata"]["reason"], failure["reason"])
        self.assertEqual(artifact["streams"], {})

    def test_worker_needs_its_task_branch_and_a_configured_candidate(self):
        """A managed worker edits the checkout, so it must be the task's; with no candidate the coordinator works itself.

        Suggesting a native subagent instead would only rerun the session's own
        model in a fresh context that rereads everything.
        """
        gw.git(self.root, "switch", "main")
        with (patch.object(workflow, "run") as run,
              self.assertRaisesRegex(AgentBoxError, "git switch --no-overwrite-ignore ab/1-task")):
            self.delegate("worker")
        run.assert_not_called()
        gw.git(self.root, "switch", "ab/1-task")
        self.config.workflow.worker.models = []
        with patch.object(workflow, "run") as run, \
             self.assertRaisesRegex(AgentBoxError, "workflow.worker.models is empty, so the coordinator does this "
                                                   "worker work itself in its own session") as raised:
            self.delegate("worker")
        run.assert_not_called()
        self.assertNotIn("subagent", str(raised.exception))

    def test_inspect_names_how_each_assignment_runs(self):
        """Empty means the session itself; a list names its first candidate's native profile and the managed command.

        Only the provider opening the list gets a profile: another provider's
        profile runs a later fallback, which would silently skip the preferred
        model. A tier list selects the tier's profile only while tiers are on.
        The fixture runs from a Claude session, so only a claude profile is its native route.
        """
        self.config.workflow.worker.tiers["1"] = [candidate("codex", "worker-tier1", "high")]
        install_profiles(self.config)
        self.config.workflow.scout.models = []
        for use_tiers, worker in ((False, {"mode": "delegate", "models": "workflow.worker.models",
                                           "native": {"claude": "ab-worker"}, "for_this_session": "native"}),
                                  (True, {"mode": "delegate", "models": "workflow.worker.tiers.1",
                                          "native": {"codex": "ab-worker-1"}, "for_this_session": "managed"})):
            self.config.workflow.use_tiers = use_tiers
            with self.subTest(use_tiers=use_tiers):
                execution = self.run_workflow("inspect", "1")["execution"]
                self.assertEqual(execution["worker"], {
                    **worker, "managed": "agent-box workflow delegate 1 --role worker --brief FILE --output reference"})
                self.assertEqual(execution["scout"], {"mode": "self", "models": "workflow.scout.models"})
        self.config.workflow.use_tiers = False
        self.config.workflow.worker.models = [{**candidate("claude", "worker-model", "high"), "api_provider": "deepseek"}]
        self.config.workflow.scout.models = [candidate("codex", "scout-model", "high"),
                                             candidate("claude", "scout-fallback", "low")]
        execution = self.run_workflow("inspect", "1")["execution"]
        self.assertEqual((execution["worker"]["native"], execution["scout"]["native"]), ({}, {"codex": "ab-scout"}))

    def test_delegate_switch_off_keeps_the_models_while_the_coordinator_does_the_work(self):
        """An emptied list was the only way to work in-session and discarded the candidates.

        A launch pin and one-launch --model still delegate and require the task branch for a worker.
        """
        for role in ("worker", "scout"):
            settings = self.config.workflow.role(role)
            settings.models, settings.delegate = [candidate("claude", "saved", "high")], False
            with self.subTest(role=role):
                self.assertEqual(self.run_workflow("inspect", "1")["execution"][role],
                                 {"mode": "self", "models": f"workflow.{role}.models",
                                  "reason": f"workflow.{role}.delegate is off"})
                for flags in ((), ("--native",), ("--managed",)):
                    with patch.object(workflow, "run") as run, \
                            self.assertRaisesRegex(AgentBoxError, f"workflow.{role}.delegate is off, so the coordinator"):
                        self.delegate(role, *flags)
                    run.assert_not_called()
                with patch.object(workflow, "run", return_value=ANSWER) as run:
                    self.delegate(role, "--model", "codex:explicit:high")
                self.assertEqual(run.call_args.args[0]["model"], "explicit")
                self.config.workflow.pins[role] = [candidate("codex", "pinned", "high")]
                self.assertEqual(self.run_workflow("inspect", "1")["execution"][role]["mode"], "delegate")
                with patch.object(workflow, "run", return_value=ANSWER) as run:
                    self.delegate(role)
                self.assertEqual(run.call_args.args[0]["model"], "pinned")
                del self.config.workflow.pins[role]
            self.assertEqual(settings.models, [candidate("claude", "saved", "high")])

        gw.git(self.root, "switch", "main")
        with self.assertRaisesRegex(AgentBoxError, r"workflow\.worker\.delegate is off"):
            self.delegate("worker")
        with self.assertRaisesRegex(AgentBoxError, "git switch --no-overwrite-ignore ab/1-task"):
            self.delegate("worker", "--model", "codex:explicit:high")
        self.config.workflow.pins["worker"] = [candidate("codex", "pinned", "high")]
        with self.assertRaisesRegex(AgentBoxError, "git switch --no-overwrite-ignore ab/1-task"):
            self.delegate("worker")

    def test_workers_take_parallel_tasks_while_the_coordinator_implements_its_own(self):
        """Delegate off left one session to implement every parallel task, so the limit was never used.

        Whatever keeps the work in one session, inspect offers no route and the refusal names it.
        """
        settings = self.config.workflow
        settings.worker.delegate = settings.scout.delegate = False
        settings.scout.models = [candidate("claude", "scout", "high")]
        models = settings.worker.models
        refused = [(False, 3, models, "workflow.worktrees is off"), (True, 1, models, "workflow.parallel_tasks is 1"),
                   (True, 3, [], "workflow.worker.models is empty")]
        for worktrees, limit, workers, reason in refused:
            settings.worktrees, settings.parallel_tasks, settings.worker.models = worktrees, limit, workers
            with self.subTest(reason=reason):
                self.assertEqual(self.run_workflow("inspect", "1")["execution"]["worker"],
                                 {"mode": "self", "models": "workflow.worker.models",
                                  "reason": "workflow.worker.delegate is off"})
                with patch.object(workflow, "run") as run, self.assertRaisesRegex(AgentBoxError, reason):
                    self.delegate("worker")
                run.assert_not_called()

        settings.worktrees, settings.parallel_tasks, settings.worker.models = True, 2, models
        settings.worker.delegate = True
        delegated = self.run_workflow("inspect", "1")["execution"]["worker"]
        settings.worker.delegate = False
        execution = self.run_workflow("inspect", "1")["execution"]
        self.assertEqual(execution["worker"].pop("parallel"),
                         {"when": "Another task is the one you implement yourself", **delegated})
        self.assertEqual(execution["worker"]["mode"], "self")
        with patch.object(workflow, "run", return_value=ANSWER) as run:
            self.delegate("worker", "--managed")
        self.assertEqual(run.call_args.args[0]["model"], "worker-model")
        # The native handoff must be the ordinary delegate route, not the coordinator's own.
        install_profiles(self.config)
        with routing_session("claude"):
            for flags in ((), ("--native",)):
                self.assertEqual(self.delegate("worker", *flags)["profile"], "ab-worker")
        # Scouts serve questions, not tasks, so nothing about them runs in parallel to the coordinator.
        self.assertNotIn("parallel", execution["scout"])
        with self.assertRaisesRegex(AgentBoxError, "launch$"):
            self.delegate("scout")

    def test_a_project_list_cannot_borrow_the_profile_rendered_from_the_saved_list(self):
        """Claude profiles pin saved models, so a project override needs a managed launch when the pin differs."""
        saved = copy.deepcopy(self.config)
        saved.workflow.worker.models = [candidate("claude", "global", "medium")]
        self.config._project_base = saved
        install_profiles(self.config)
        self.assertEqual(self.run_workflow("inspect", "1")["execution"]["worker"]["native"], {})
        with patch.object(workflow, "run", return_value=ANSWER) as run:
            result = self.delegate("worker")
        self.assertNotIn("launch", result)
        self.assertEqual(run.call_args.args[0]["model"], "worker-model")
        saved.workflow.worker.models = copy.deepcopy(self.config.workflow.worker.models)
        install_profiles(self.config)
        with patch.object(workflow, "run") as run:
            self.assertEqual(self.delegate("worker")["profile"], "ab-worker")
        run.assert_not_called()

    def test_delegate_uses_managed_for_an_edited_missing_or_stale_profile(self):
        """A matching saved candidate alone cannot establish what would run, even during inspection."""
        path = runtime.CLAUDE_HOME / "agents/ab-worker.md"
        original = path.read_text()
        cases = (("edited", original.replace('model: "worker-model"', 'model: "edited"'), "worker-model"),
                 ("missing", None, "worker-model"),
                 ("stale", original, "new-model"))
        for condition, content, model in cases:
            with self.subTest(condition=condition):
                path.unlink(missing_ok=True)
                if content is not None:
                    path.write_text(content)
                self.config.workflow.worker.models[0]["model"] = model
                route = self.run_workflow("inspect", "1")["execution"]["worker"]
                self.assertEqual((route["native"], route["for_this_session"]), ({}, "managed"))
                with patch.object(workflow, "run", return_value=ANSWER) as run:
                    result = self.delegate("worker")
                self.assertNotIn("launch", result)
                self.assertEqual(run.call_args.args[0]["model"], model)

    def test_codex_project_pick_supplies_both_spawn_arguments_even_with_explicit_native(self):
        """Inspect and --native must honor project overrides without silently restoring the saved profile's pins."""
        self.config._project_base = copy.deepcopy(self.config)
        for role in ("worker", "scout"):
            self.config.workflow.role(role).models = [candidate("codex", "project-model", "high")]
            with self.subTest(role=role), routing_session("codex"), patch.object(workflow, "run") as run:
                route = self.run_workflow("inspect", "1")["execution"][role]
                self.assertEqual(route["native"], {"codex": f"ab-{role}-unpinned"})
                opened = self.delegate(role, "--native")
                self.assertEqual(opened["profile"], f"ab-{role}-unpinned")
                self.assertEqual(opened["spawn_options"], {"model": "project-model", "reasoning_effort": "high"})
                run.assert_not_called()

    def test_project_tier_uses_the_saved_list_at_its_effective_path(self):
        """Clearing a project tier uses the role profile, while an unsaved tier has no tier profile."""
        self.config.workflow.worker.tiers["1"] = [candidate("claude", "tier-model", "high")]
        install_profiles(self.config)
        for tier, models, path, profile in (("1", [], "workflow.worker.models", "ab-worker"),
                                            ("2", self.config.workflow.worker.models, "workflow.worker.tiers.2", None)):
            with self.subTest(tier=tier):
                self.task.labels = [f"ab:tier:{tier}"]
                effective = project_config.apply(self.config, {"workflow": {"worker": {"tiers": {tier: models}}}})
                with patch.object(workflow, "effective_config", return_value=effective), \
                        patch.object(workflow, "run", return_value=ANSWER) as run:
                    route = self.run_workflow("inspect", "1")["execution"]["worker"]
                    launched = self.delegate("worker")
                self.assertEqual(route["models"], path)
                self.assertEqual(route["for_this_session"], "native" if profile else "managed")
                self.assertEqual(launched.get("profile"), profile)
                self.assertEqual(run.call_count, 0 if profile else 1)

    def test_a_native_assignment_is_refused_where_the_sessions_route_is_managed(self):
        """The scout list opens with codex, so a Claude session's same-named profile is the fallback."""
        inspected = self.run_workflow("inspect", "1")
        self.assertEqual((inspected["session_provider"], inspected["execution"]["scout"]["for_this_session"]),
                         ("claude", "managed"))
        with self.assertRaisesRegex(AgentBoxError, r"managed for this claude session.*"
                                                   r"run agent-box workflow delegate 1 --role scout"):
            self.run_workflow("delegate", "1", "--role", "scout", "--brief", str(self.review_brief), "--native")
        self.run_as("codex")
        opened = self.run_workflow("delegate", "1", "--role", "scout", "--brief", str(self.review_brief), "--native")
        self.assertEqual(opened["route"]["native"], {"codex": "ab-scout"})

    def test_provider_alone_keeps_the_configured_scout_route(self):
        """A redundant CLI name cannot override selection or force a native handoff."""
        with patch.object(workflow, "run", return_value=ANSWER) as run:
            result = self.delegate("scout", "--provider", "claude")
        self.assertEqual(run.call_args.args[0]["provider"], "codex")
        self.assertEqual(result["response"], ANSWER)
        self.assertIn("Ignoring --provider", result["warnings"][0])

    def test_managed_worker_assignment_states_time_limit_and_report_unlike_native_or_scout(self):
        """Every managed worker sees its limit and partial-report rules; native workers and scouts do not."""
        from test_text_delivery import delivered_bytes
        self.config.workflow.timeout_seconds = 1800
        expected = ("Run time limit: 30 minutes. Before the limit ends, finish with a final "
                    "report listing finished work, remaining work and checks not run.")
        with routing_session("claude"), patch.object(workflow, "run", return_value=ANSWER) as run:
            native = self.delegate("worker", "--native")
            run.assert_not_called()
            self.assertNotIn("Run time limit:", delivered_bytes(native["input"]).decode())
            self.delegate("worker", "--managed")
            self.assertIn(expected, run.call_args.args[3])
            run.reset_mock()
            self.delegate("worker", "--managed", "--write-path", "change.py")
            self.assertIn(expected, run.call_args.args[3])
            run.reset_mock()
            self.delegate("scout", "--managed")
            self.assertNotIn("Run time limit:", run.call_args.args[3])

    def test_a_brief_that_fills_a_native_assignment_is_not_cut_for_the_managed_limit_line(self):
        """Only a managed prompt states the run limit, so a native one keeps those bytes for the brief."""
        from test_text_delivery import delivered_bytes
        self.config.workflow.scout.models = []
        with routing_session("claude"), patch.object(workflow, "run", return_value=ANSWER) as run:
            self.review_brief.write_text("x")
            room = self.config.workflow.text_max_bytes - len(delivered_bytes(self.delegate("worker")["input"]))
            self.review_brief.write_text("x" * (room + 1))
            handoff = self.delegate("worker")
            self.assertEqual(handoff["launch"], "native")
            self.assertEqual(len(delivered_bytes(handoff["input"])), self.config.workflow.text_max_bytes)
            self.review_brief.write_text("x" * (room + 2))
            with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED"):
                self.delegate("worker")
        run.assert_not_called()

    def test_validate_and_worker_timeouts_name_setting_and_location(self):
        """Timeout errors tell the coordinator how long ran, which setting to change and what stayed."""
        self.config.workflow.timeout_seconds = 120
        timeout = provider_runner.ProviderFailure(provider_runner.timeout_error_message(120), "timeout", stage="execution")
        for label, extra in (
                ("unscoped", []),
                ("scoped", ["--write-path", "change.py"]),
                ("freehand", ["--model", "freehand:role-model:high", "--write-path", "change.py"])):
            with self.subTest(label=label), patch.object(workflow, "run", side_effect=timeout), \
                    self.assertRaises(workflow.ProviderFailures) as caught:
                self.delegate("worker", "--managed", *extra)
            message = caught.exception.message
            for token in ("2 minutes", "workflow.timeout_seconds",
                          "agent-box config > Workflow > Delegation", "kept in the checkout"):
                self.assertIn(token, message)

        self.config.workflow.auto_push = False
        real_run = subprocess.run

        def run_validate(command, *args, **kwargs):
            if command == ["pytest"]:
                raise subprocess.TimeoutExpired(command, 120)
            return real_run(command, *args, **kwargs)

        with patch.object(workflow.subprocess, "run", side_effect=run_validate), \
                self.assertRaises(AgentBoxError) as caught:
            self.run_workflow("validate", "1", "--", "pytest")
        for token in ("2 minutes", "workflow.timeout_seconds", "agent-box config > Workflow > Delegation"):
            self.assertIn(token, str(caught.exception))

    def test_inspect_exposes_the_root_native_wait_policy(self):
        """The coordinator can follow the global switch without passing it to delegates."""
        self.config.agents.codex.native_agent_wait.enabled = False
        self.config.agents.codex.native_agent_wait.interval_seconds = 900
        summary = self.run_workflow("inspect", "1")["configuration"]
        self.assertEqual(summary["native_agent_wait"], {"enabled": False, "interval_seconds": 900})

    def test_reviewer_native_route_preserves_candidate_order_and_effective_tier(self):
        """A matching session uses the first candidate's profile, never a later fallback."""
        self.config.workflow.review.models = [candidate("codex", "gpt-5.6-luna", "max"),
                                              candidate("claude", "fallback", "high")]
        self.config.workflow.review.tiers["1"] = [candidate("claude", "tier-reviewer", "high")]
        install_profiles(self.config)
        for tiered, native, source, session in (
                (False, {"codex": "ab-reviewer"}, "workflow.review.models", "managed"),
                (True, {"claude": "ab-reviewer-1"}, "workflow.review.tiers.1", "native")):
            self.config.workflow.use_tiers = tiered
            with self.subTest(tiered=tiered):
                self.assertEqual(self.run_workflow("inspect", "1")["execution"]["reviewer"],
                                 {"mode": "delegate", "models": source, "native": native,
                                  "for_this_session": session, "managed": "agent-box workflow review 1"})
        self.config.workflow.use_tiers = False
        self.config.workflow.review.models[0]["api_provider"] = "deepseek"
        self.assertEqual(self.run_workflow("inspect", "1")["execution"]["reviewer"]["native"], {})

    def test_review_and_sync_with_default_effort_stay_managed_to_avoid_inherited_effort(self):
        """Omitting native effort can inherit the coordinator's override instead of the model default."""
        for role, provider in (("reviewer", "codex"), ("reviewer", "claude"), ("sync", "codex")):
            with self.subTest(role=role, provider=provider), routing_session(provider):
                self.config.workflow.role(role).models = [candidate(provider, "chosen", "default")]
                install_profiles(self.config)
                inspected = self.run_workflow("inspect", "1")
                route = inspected["execution"][role] if role == "reviewer" else inspected["plan_sync"]["execution"]
                self.assertEqual(route["native"], {})
                self.assertEqual(route["for_this_session"], "managed")
                self.assertIn("workflow review 1" if role == "reviewer" else "workflow sync 1", route["managed"])

    def test_explicit_speed_only_requires_managed_for_claude(self):
        """Claude has no per-child speed override. Codex passes it at spawn time."""
        for role in ('worker', 'scout', 'reviewer'):
            for provider, model in (('claude', 'claude-opus-5'), ('codex', 'gpt-5.6-luna')):
                for speed in ('inherit', 'standard', 'fast'):
                    with self.subTest(role=role, provider=provider, speed=speed):
                        self.config.workflow.role(role).models = [{**candidate(provider, model, 'high'), 'speed': speed}]
                        install_profiles(self.config)
                        route = self.run_workflow('inspect', '1')['execution'][role]
                        native = {provider: 'ab-' + role} if speed == 'inherit' or provider == 'codex' else {}
                        self.assertEqual(route['native'], native)
                        if not native:
                            self.assertIn('managed CLI to request ' + speed, route['native_limitation'])
                        self.assertIn('agent-box workflow', route['managed'])

    def test_empty_reviewer_list_never_suggests_self_review_or_overrides_cloud(self):
        """An empty reviewer list must not borrow the worker's tier or override cloud review."""
        self.config.workflow.worker.tiers["1"] = self.config.workflow.worker.models
        self.config.workflow.review.models = []
        self.assertEqual(self.run_workflow("inspect", "1")["execution"]["reviewer"],
                         {"mode": "native", "models": "workflow.review.models"})
        self.config.workflow.merge_mode = "github"
        self.config.workflow.review.github_provider = "codex"
        self.assertEqual(self.run_workflow("inspect", "1")["execution"]["reviewer"],
                         {"mode": "cloud", "command": "agent-box workflow review 1"})

    def test_direct_work_needs_no_record_before_validation_review_and_finish(self):
        """The coordinator's own commit goes straight to validate, policy review and finish."""
        self.task.description = "## Acceptance\n- [x] requirement"
        self.config.workflow.review.policy = "off"
        (self.root / "change.py").write_text("value = 1\n")
        gw.git(self.root, "add", ".")
        gw.git(self.root, "commit", "-m", "direct change")
        self.run_workflow("validate", "1", "--", "true")
        self.assertEqual(self.run_workflow("review", "1")["review"]["verdict"], "SKIPPED")
        self.assertEqual(self.run_workflow("finish", "1")["state"], "In review")
        for removed in ("writer", "run"):
            with self.subTest(command=removed), contextlib.redirect_stderr(io.StringIO()), \
                 self.assertRaises(SystemExit):
                workflow.parser().parse_args([removed, "1"])


class DelegateContractTests(unittest.TestCase):
    """One worker contract, whichever backend runs the delegation.

    A delegation runs either as a native subagent of the coordinator's own
    session or as an agent-box-managed `codex exec` / `claude -p`. The native one
    inherits the coordinator's workspace, `.git` and credentials, so no
    per-delegate isolation is available to it; deliberately, none is imposed on
    the managed one either.
    """

    def test_managed_launch_rejects_native_and_result_modes_before_dispatch(self):
        """Contradictory launch or recording modes must fail as arguments before they can consume a turn or write state."""
        commands = [("delegate", "1", "--role", role, "--brief", "FILE") for role in ("worker", "scout")]
        commands += [("review", "1"), ("sync", "1")]
        for command in commands:
            conflicts = [("--native",)]
            if command[0] in ("review", "sync"):
                conflicts.append(("--result", "FILE"))
            if command[0] == "sync":
                conflicts.append(("--reconcile", "FILE"))
            for flags in conflicts:
                with self.subTest(command=command, flags=flags), \
                        contextlib.redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as error:
                    workflow.parser().parse_args([*command, "--managed", *flags])
                self.assertEqual(error.exception.code, 2)
                self.assertIn("not allowed with argument --managed", stderr.getvalue())

    def test_worker_and_scout_receive_one_contract_with_the_supplied_tracker_evidence(self):
        """Both backends need the role's rules; native agents read them in the handoff once."""
        for role in ("worker", "scout"):
            with self.subTest(role=role):
                profile = body("claude", role, 1, {"speed": "inherit", "model": "m", "effort": "high"})
                prompt = delegation.delegate_prompt(role, Task("1", "1", "Task"), "Brief.", "")
                self.assertEqual((profile + prompt).count(delegation.delegate_rules(role)), 1)
                self.assertIn("never write to any of them", prompt)
                self.assertIn("or read tracker comments", prompt)

    def test_claude_delegation_keeps_the_isolated_safe_mode_context(self):
        """Safe mode is why the instructions must travel; it stays deliberately on."""
        command = provider_runner.build_command({"speed": "inherit", "provider": "claude", "model": "m", "effort": "high"},
                                                "worker", Path("/tmp"), Path("/tmp/out"))
        self.assertIn("--safe-mode", command)


class RepositoryInstructionTests(unittest.TestCase):
    def test_instructions_are_complete_and_invalid_utf8_is_explicit(self):
        """Rules beyond the old 16 KiB cutoff must reach managed delegates."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "CLAUDE.md").write_text("@AGENTS.md\n")
            path = root / "AGENTS.md"
            text = "Repository rule.\n" * 2000 + "FINAL_MANDATORY_RULE\n"
            path.write_text(text, encoding="utf-8")
            guidance = workflow.repository_instructions(root)
            self.assertIn(text, guidance)
            self.assertIn("@AGENTS.md", guidance)
            self.assertEqual(guidance.count("FINAL_MANDATORY_RULE"), 1)
            path.write_bytes(b"invalid UTF-8: \xff")
            with self.assertRaisesRegex(AgentBoxError, "Cannot read repository instruction AGENTS.md"):
                workflow.repository_instructions(root)

    def test_a_symlinked_instruction_file_is_not_followed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = repository(directory)
            secret = Path(directory) / "secret.md"
            secret.write_text("private note")
            (root / "AGENTS.md").symlink_to(secret)
            self.assertNotIn("private note", workflow.repository_instructions(root))
            self.assertNotIn("AGENTS.md", workflow.repository_instruction_paths(root))


if __name__ == "__main__":
    unittest.main()


class SessionProviderTests(unittest.TestCase):
    def test_the_session_is_read_from_each_clis_own_marker_and_never_guessed(self):
        """CODEX_HOME is set in every box, so only CLAUDECODE and CODEX_THREAD_ID name the calling CLI.

        Both markers mean one CLI runs inside the other; naming either could pick
        the wrong route, so the coordinator must say which with --provider.
        """
        import os
        cases = (({"CLAUDECODE": "1"}, "claude"), ({"CODEX_THREAD_ID": "t"}, "codex"),
                 ({"CLAUDECODE": "1", "CODEX_THREAD_ID": "t"}, None), ({"CODEX_HOME": "/x"}, None))
        for markers, expected in cases:
            with self.subTest(markers=markers):
                environment = {key: value for key, value in os.environ.items()
                               if key not in ("CLAUDECODE", "CODEX_THREAD_ID")}
                with patch.dict(os.environ, {**environment, **markers}, clear=True):
                    self.assertEqual(workflow.session_provider(), expected)
