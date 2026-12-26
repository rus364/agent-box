"""MiniMax can finish successfully with a failed child, wrong model or incomplete summary."""
import contextlib
import copy
import json
import os
from pathlib import Path
import sqlite3
from unittest.mock import patch

from agent_box import agent_profiles, mcode, mcode_bridge, mcode_scout, text_delivery, workflow, workflow_state
from agent_box.delegation import profile_instructions
from agent_box.errors import AgentBoxError
from test_text_delivery import delivered_bytes
from workflow_fixtures import WorkflowCase, candidate, routing_session


class NativeScoutTests(WorkflowCase):
    def setUp(self):
        super().setUp()
        self.run_as("mcode")
        self.home = Path(self.directory.name) / "account"
        self.spec = candidate("mcode", "minimax/MiniMax-M4#thinking", "low")
        self.models = self.config.workflow.scout.models = [self.spec]
        self.enterContext(patch.dict(os.environ, {mcode.DATA_ENV: str(self.home), mcode.SCOUT_PID: "123",
                                                   mcode.BROKER: "local"}))
        self.profile = self.home / "agents/ab-scout/agent.md"
        self.enterContext(mcode_bridge.registrations(self.home, (), scout=self.models))
        database = self.home / "v2/sqlite/runtime-state.sqlite"
        database.parent.mkdir(parents=True)
        self.db = sqlite3.connect(database)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE local_runtime_session_locks(session_id,owner_kind,owner_id,expires_at_ms);
            INSERT INTO local_runtime_session_locks VALUES ('root','turn','turn-lease:123:fixture',9999999999999);
            CREATE TABLE local_runtime_sessions(session_id,parent_session_id,workspace_dir,session_kind,
                archived,status,extra_data_json,agent_name,error_code,history_relative_dir);
            CREATE TABLE local_runtime_session_agent_definitions(session_id,definition_json);
            CREATE TABLE local_runtime_background_tasks(kind,owner_session_id,record_json);
        """)
        self.settings = dict(effectiveModel="minimax/MiniMax-M4", effectiveModelVariant="thinking",
                             effectiveModelThinking={"effort": "low"}, toolCallMode="native", advisor={"enabled": False})
        self.parent_settings = dict(self.settings, effectiveModel="minimax/MiniMax-M3.1-Flash",
                                    effectiveModelThinking={"effort": "default"})
        self.db.execute("INSERT INTO local_runtime_sessions VALUES ('root',NULL,?,'conversation',0,'started',?,NULL,NULL,'y/m/d/root')",
                        (str(Path.cwd()), json.dumps(self.parent_settings)))
        self.db.commit()
        self.call = dict(schemaVersion=1, provider="minimax", model="MiniMax-M4", thinkingLevel="low",
                         tools=[{"name": "task"}, {"name": "bash"}])
        self.snapshot = self.home / "v2/sessions/y/m/d/root/llm-call.json"
        self.snapshot.parent.mkdir(parents=True)
        self.snapshot.write_text(json.dumps(self.call))

    def launch(self, *flags):
        return self.run_workflow("delegate", "1", "--role", "scout", "--brief", str(self.review_brief), *flags)

    def test_a_full_checkout_cannot_issue_a_foreground_task(self):
        """A managed scout may have occupied the last slot since the coordinator inspected the route."""
        self.config.workflow.scout.limit = 1
        with routing_session("mcode"):
            with workflow_state.scout_slot(self.root, 1):
                for flags in ((), ("--native",), ("--model", "mcode:minimax/MiniMax-M4#thinking:low")):
                    with self.subTest(flags=flags), self.assertRaisesRegex(AgentBoxError, "scout slots are busy"):
                        self.launch(*flags)
            self.assertIn("task_call", self.launch())

    def test_managed_only_opener_does_not_hide_a_native_scout_selected_at_launch(self):
        """Keep the managed preference while rendering the first eligible native fallback."""
        self.models.insert(0, candidate("mcode", "minimax/MiniMax-M3", "default"))
        agent_profiles.sync_mcode(self.home, self.models)
        with routing_session("mcode"):
            self.assertIsNone(workflow.launch_native_route(self.config, "scout", None, "1", self.models[0]))
            self.assertEqual(self.launch("--model", "mcode:minimax/MiniMax-M4#thinking:low")["launch"], "native")
            self.assertEqual(workflow.launch_native_route(self.config, "scout", None, "1", self.spec)["native"],
                             {"mcode": "ab-scout"})

    def test_native_scout_speed_warns_without_changing_the_profile_or_retry(self):
        """A different speed alone cannot disqualify the verified model and effort."""
        original = self.profile.read_bytes()
        with routing_session("mcode"):
            self.assertNotIn("warnings", self.launch())
            self.spec["speed"] = "fast"
            agent_profiles.sync_mcode(self.home, self.models)
            for flags, speed in (((), "fast"), (("--native",), "fast"),
                                 (("--model", "mcode:minimax/MiniMax-M4#thinking:low:standard"), "standard")):
                with self.subTest(flags=flags):
                    opened = self.launch(*flags)
                    self.assertEqual(opened["launch"], "native")
                    self.assertEqual((opened["route"]["requested_speed"], opened["route"]["speed"]), (speed, "inherit"))
                    self.assertRegex(opened["warnings"][0], f"MiniMax Code.*{speed}.*default speed")
                    self.assertIn(f"mcode:minimax/MiniMax-M4#thinking:low:{speed}", opened["managed_retry"])
                    self.assertNotIn("spawn_options", opened)
        self.assertEqual(self.spec["speed"], "fast")
        self.assertEqual(self.profile.read_bytes(), original)

    def test_only_live_scout_with_exact_role_and_model_can_use_native_task(self):
        """Role names, a matching fallback or another process's conversation cannot authorize a launch."""
        self.assertIn('model: "minimax/MiniMax-M4"\n', self.profile.read_text())
        self.assertIn("mcpServers: []", self.profile.read_text())
        self.assertIn("workflow delegate", self.profile.read_text())
        self.assertIn("task_call", self.profile.read_text())
        self.assertEqual(list(self.profile.parent.parent.iterdir()), [self.profile.parent])
        for role in ("worker", "sync", "reviewer"):
            self.assertIsNone(workflow.native_profile(self.config, role, None, self.spec))
        for spec in (dict(self.spec, model="minimax/MiniMax-M3.1-Flash"), dict(self.spec, effort="high"),
                     dict(self.spec, effort="default"), dict(self.spec, api_provider="lab")):
            self.assertIsNone(workflow.native_profile(self.config, "scout", None, spec))
        with routing_session("mcode"):
            for flags in ((), ("--native",), ("--model", "mcode:minimax/MiniMax-M4#thinking:low")):
                result = self.launch(*flags)
                self.assertEqual(result["launch"], "native")
                self.assertEqual(result["result_command"], "agent-box workflow delegate-result --mcode-scout "
                                 + result["input"]["id"])
                self.assertEqual(result["task_call"], dict(agent_name="ab-scout", run_in_background=False,
                                                           prompt=result["message"], description="ab-scout " + result["input"]["id"]))
                self.assertLessEqual(len(result["task_call"]["description"]), 50)
            with patch.dict(os.environ, {mcode.SCOUT_PID: "12"}):
                self.assertEqual(workflow.execution(self.config, "scout", None, "1")["for_this_session"], "managed")
            for change in ({"advisor": {"enabled": True}}, {"toolCallMode": "ptc"}, {"effectiveModel": "external/m"}):
                self.db.execute("UPDATE local_runtime_sessions SET extra_data_json=?", (json.dumps(self.settings | change),))
                self.db.commit()
                with self.subTest(change=change), self.assertRaisesRegex(AgentBoxError, "managed"):
                    self.launch("--native")

    def test_account_must_be_running_the_requested_model_and_effort(self):
        """A built-in catalog or saved session default can differ from the active request."""
        self.db.execute("UPDATE local_runtime_sessions SET extra_data_json=?", (json.dumps(self.settings),))
        self.db.commit()
        for change in ({"provider": "other"}, {"model": "MiniMax-M3.1-Flash"}, {"thinkingLevel": "high"},
                       {"tools": [{"name": "bash"}]}, {"schemaVersion": 2}):
            self.snapshot.write_text(json.dumps(self.call | change))
            with self.subTest(change=change), self.assertRaisesRegex(AgentBoxError, "managed"):
                self.launch("--native")
        self.snapshot.unlink()
        self.assertFalse(mcode_scout.eligible(self.config, self.spec))

    def test_observers_keep_a_shared_profile_until_idle_and_leave_edits_alone(self):
        """An account may serve two sessions whose saved models differ."""
        original = self.profile.read_bytes()
        with mcode_bridge.registrations(self.home, (), scout=[dict(self.spec, effort="high")]):
            self.assertEqual(self.profile.read_bytes(), original)
        self.assertEqual(self.profile.read_bytes(), original)
        self.profile.write_text("personal")
        self.assertFalse(mcode_scout.eligible(self.config, self.spec))
        agent_profiles.sync_mcode(self.home, None)
        self.assertEqual(self.profile.read_text(), "personal")

    def test_a_harmless_save_during_retirement_does_not_leave_the_temporary_role(self):
        """The last observer has no caller that could ask for another attempt."""
        lstat, pending = Path.lstat, [self.profile]

        def save(path, *args, **kwargs):
            observed = lstat(path, *args, **kwargs)
            if pending and path.name == self.profile.name and path.resolve() == self.profile:
                pending.clear()
                copy = self.profile.with_suffix(".save")
                copy.write_bytes(self.profile.read_bytes())
                copy.replace(self.profile)
            return observed

        with patch.object(Path, "lstat", save), patch("time.sleep"):
            agent_profiles.sync_mcode(self.home, None)
        self.assertFalse(pending)
        self.assertFalse(self.profile.exists())

    def test_last_observer_of_a_moved_role_retires_it_while_account_hooks_stay_live(self):
        """A sibling joining after the move cannot clean the old directory on account exit."""
        for holders in (1, 2):
            for edited in (False, True):
                with self.subTest(holders=holders, edited=edited), contextlib.ExitStack() as stack:
                    account = self.home / f"session-{holders}-{edited}"
                    owners = [stack.enter_context(contextlib.ExitStack()) for _ in range(holders)]
                    for owner in owners:
                        owner.enter_context(mcode_bridge.registrations(account, (), scout=self.models))
                    moved = (account / "agents/ab-scout").rename(account / "moved")
                    profile = moved / "agent.md"
                    if edited:
                        profile.write_text("personal")
                    hooks = account / "hooks.json"
                    with mcode_bridge.registrations(account, (), events=("Stop",), scout=self.models):
                        for owner in owners:
                            self.assertTrue(profile.exists())
                            owner.close()
                        if edited:
                            self.assertEqual(profile.read_text(), "personal")
                        else:
                            self.assertFalse(list(moved.iterdir()))
                        self.assertIn("Stop", json.loads(hooks.read_bytes())["hooks"])
                    self.assertNotIn("Stop", json.loads(hooks.read_bytes())["hooks"])

    def test_only_owned_nested_profiles_retire_and_links_are_never_followed(self):
        """A MiniMax-owned instance ID and a sibling directory must survive retirement."""
        sibling = self.profile.with_name(".agent-instance-id")
        sibling.write_text("other")
        agent_profiles.sync_mcode(self.home, [])
        self.assertFalse(self.profile.exists())
        self.assertEqual(sibling.read_text(), "other")
        target = self.home / "user"
        self.profile.parent.rename(target)
        self.profile.parent.symlink_to(target)
        with self.assertRaises(OSError):
            agent_profiles.sync_mcode(self.home, self.models)
        self.assertFalse((target / "agent.md").exists())

    def test_moving_either_scout_directory_during_publication_retires_only_owned_files(self):
        """The observer cannot rediscover a detached directory after the publisher closes it."""
        reconcile = agent_profiles.reconcile_file
        for parent in (False, True):
            for edit in ("none", "file", "marker", "interrupted"):
                with self.subTest(parent=parent, edit=edit):
                    root = self.home / f"account-{parent}-{edit}"
                    root.mkdir()
                    other = root / "replacement"
                    other.mkdir()
                    moved = root / "moved"
                    account_roles = root / "agents"
                    target = account_roles if parent else account_roles / "ab-scout"
                    profile = (moved / "ab-scout" if parent else moved) / "agent.md"
                    marker = profile.with_name("agent.md.agent-box")

                    def move(path, content, *args, **kwargs):
                        if content:
                            target.rename(moved)
                            target.symlink_to(other)
                        result = reconcile(path, content, *args, **kwargs)
                        if content:
                            if edit in ("file", "marker"):
                                (profile if edit == "file" else marker).write_text("personal")
                            if edit == "interrupted":
                                raise OSError("interrupted publication")
                        return result

                    with patch.object(agent_profiles, "reconcile_file", move):
                        with mcode_bridge.registrations(root, (), scout=self.models) as notices:
                            self.assertFalse(list(other.iterdir()))
                            if edit in ("file", "marker"):
                                self.assertEqual((profile if edit == "file" else marker).read_text(), "personal")
                            else:
                                self.assertFalse(profile.exists())
                                self.assertFalse(marker.exists())
                            self.assertIn(str(moved), str(notices))
                            self.assertNotIn("/proc/self/fd", str(notices))

    def test_two_saves_during_retirement_keep_both_edits_and_report_the_recovery_path(self):
        """A second save can take the live name before the first one is restored."""
        root = Path(self.directory.name) / "other"
        rename = os.rename
        with mcode_bridge.registrations(root, (), scout=self.models) as report:
            profile = root / "agents/ab-scout/agent.md"
            first = root / "first"
            first.write_text("first edit")

            def save(source, dest):
                if Path(source).name == profile.name:
                    first.replace(profile)
                    rename(source, dest)
                    profile.write_text("second edit")
                else:
                    rename(source, dest)

            self.enterContext(patch.object(os, "rename", save))
        self.assertEqual(profile.read_text(), "second edit")
        recovery, = profile.parent.glob(".agent-box-retire-*/agent.md")
        self.assertEqual(recovery.read_text(), "first edit")
        self.assertIn(str(recovery), " ".join(report))

    def child(self, launch):
        artifact = launch["input"]
        turn = "turn"
        meta = dict(parentSessionId="root", childSessionId="child", executionMode="foreground", subTurnId=turn,
                    resolvedAgentName="ab-scout", trustedBuiltin=False)
        task = dict(description=launch["task_call"]["description"], ownerSessionId="root", status="succeeded",
                    isDeleted=False, metadata=meta)
        self.db.execute("INSERT INTO local_runtime_background_tasks VALUES ('subagent','root',?)", (json.dumps(task),))
        self.db.execute("INSERT INTO local_runtime_sessions VALUES ('child','root',?,'task',0,'idle',?,'ab-scout',NULL,'y/m/d/child')",
                        (str(Path.cwd()), json.dumps(self.settings)))
        definition = dict(model=dict(providerId="minimax", modelId="MiniMax-M4", variant="thinking", thinking={"effort": "low"}),
                          exactOwnerName="ab-scout", systemPrompt=profile_instructions("scout"),
                          capabilities=dict(tools=["read", "grep", "glob"], mcpServers=[":none"]))
        self.db.execute("INSERT INTO local_runtime_session_agent_definitions VALUES ('child',?)", (json.dumps(definition),))
        self.db.commit()
        self.log = self.home / "v2/sessions/y/m/d/child/messages.jsonl"
        self.log.parent.mkdir(parents=True)
        tools = [{"name": name} for name in ("read", "grep", "glob", "tool_search", "mcp_invoke")]
        self.log.with_name("llm-call.json").write_text(json.dumps(dict(self.call, tools=tools)))
        assistant = dict(role="assistant", model="MiniMax-M4", provider="minimax")
        wrapper = ("<system-reminder>\n<agent-context>\n  sessionId: child\n  parentSessionId: root\n"
                   "  resultDelivery: runtime-managed. Return your result normally.\n  date: Tue Dec 15 2026\n"
                   "</agent-context>\n\n<persona_missing>\nProfile instructions\n</persona_missing>\n</system-reminder>\n\n")
        messages = [dict(role="user", content=[dict(type="text", text=wrapper + launch["message"])])]
        for index in range(1, artifact["pages"]+1):
            page = Path(artifact["path"]).with_name(text_delivery.page_name(index))
            call = dict(type="toolCall", name="read", id=str(index))
            file = dict(path=str(page), content=page.read_text(), wholeFileAutoTruncated=False, truncatedByOutputLimit=False)
            shown = "".join(f"{n:6}→{line}" for n, line in enumerate(file["content"].splitlines(keepends=True), 1))
            messages.extend([dict(assistant, stopReason="toolUse", content=[dict(type="text", text="progress"), call]),
                             dict(role="toolResult", isError=False, toolName="read", toolCallId=str(index),
                                  content=[dict(type="text", text=shown)], details={"textFile": file})])
        self.text = "Δ" * 2000 + "final answer"
        messages.append(dict(assistant, stopReason="stop", content=[dict(type="thinking"), dict(type="text", text=self.text)]))
        return [dict(turn_id=turn, message=item) for item in messages]

    def test_task_selection_needs_no_sqlite_json_functions_and_rejects_ambiguous_titles(self):
        """The host verifying a paid turn can lack extensions used by the provider's own SQLite."""
        def without_json(action, arg1, arg2, database, source):
            if action == sqlite3.SQLITE_FUNCTION and arg2.lower().startswith("json"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        connect = sqlite3.connect

        def limited(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_authorizer(without_json)
            return db

        with patch.object(sqlite3, "connect", limited):
            launch = self.launch("--native")
            rows = self.child(launch)
            self.log.write_text("".join(json.dumps(row) + "\n" for row in rows))
            args = ("delegate-result", "--mcode-scout", launch["input"]["id"])
            raw, = self.db.execute("SELECT record_json FROM local_runtime_background_tasks").fetchone()
            self.db.executemany("INSERT INTO local_runtime_background_tasks VALUES (?,?,?)", [
                ("subagent", "another", raw), ("other", "root", raw),
                ("subagent", "root", json.dumps({"description": "other"}))])
            self.db.commit()
            self.assertEqual(Path(self.run_workflow(*args)["response_path"]).read_text(), self.text)
            self.db.execute("INSERT INTO local_runtime_background_tasks VALUES ('subagent','root',?)", (raw,))
            self.db.commit()
            with self.assertRaisesRegex(AgentBoxError, "Cannot verify"):
                self.run_workflow(*args)

    def test_long_native_answer_returns_every_byte_without_relaxing_the_assignment_limit(self):
        """A successful child may outgrow both the provider summary and the input budget."""
        launch = self.launch("--native")
        rows = self.child(launch)
        limit = self.config.workflow.text_max_bytes
        answer = "Ω" * (limit // 2 + 1) + " last line  "
        rows[-1]["message"]["content"][-1]["text"] = answer
        self.log.write_text("".join(json.dumps(row) + "\n" for row in rows))
        with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED"):
            text_delivery.publish(answer, self.config)
        result = self.run_workflow("delegate-result", "--mcode-scout", launch["input"]["id"])
        self.assertEqual(Path(result["response_path"]).read_bytes(), answer.encode())
        self.assertEqual(delivered_bytes(result["response_text"]), answer.encode())
        self.assertEqual(self.config.workflow.text_max_bytes, limit)
        with self.assertRaisesRegex(AgentBoxError, "TEXT_LIMIT_EXCEEDED"):
            text_delivery.publish(answer, self.config)

    def test_unscoped_store_still_binds_the_issuing_checkout_and_parent(self):
        """Replaying the same assignment in another eligible conversation must not verify its reply."""
        with patch.dict(os.environ, AGENT_BOX_HANDOFF_DIR=""):
            launch = self.launch("--native")
            rows = self.child(launch)
            self.log.write_text("".join(json.dumps(row) + "\n" for row in rows))
            args = ("delegate-result", "--mcode-scout", launch["input"]["id"])
            with patch.object(workflow, "repository_root", return_value=self.home), self.assertRaises(AgentBoxError):
                self.run_workflow(*args)
            self.run_workflow(*args)
            self.db.execute("UPDATE local_runtime_sessions SET session_id='other' WHERE session_id='root'")
            self.db.execute("UPDATE local_runtime_sessions SET parent_session_id='other' WHERE session_id='child'")
            self.db.execute("UPDATE local_runtime_session_locks SET session_id='other'")
            self.db.execute("UPDATE local_runtime_background_tasks SET owner_session_id='other', "
                            "record_json=replace(record_json, '\"root\"', '\"other\"')")
            self.db.commit()
            self.log.write_text(self.log.read_text().replace("parentSessionId: root", "parentSessionId: other"))
            self.assertTrue(mcode_scout.eligible(self.config, self.spec))
            with self.assertRaises(AgentBoxError):
                self.run_workflow(*args)

    def test_page_storage_failure_identifies_the_verified_original(self):
        """An unavailable page store must not force a second paid turn."""
        launch = self.launch("--native")
        rows = self.child(launch)
        self.log.write_text("".join(json.dumps(row) + "\n" for row in rows))
        with (patch.object(text_delivery, "archived_answer", side_effect=OSError("full")),
              self.assertRaisesRegex(AgentBoxError, "archived at .*Cannot deliver pages") as error):
            self.run_workflow("delegate-result", "--mcode-scout", launch["input"]["id"])
        saved = str(error.exception).partition("archived at ")[2].partition(". Cannot deliver")[0]
        self.assertEqual(Path(saved).read_text(), self.text)

    def test_research_waits_for_the_last_assignment_result_even_with_parallel_tools(self):
        """A correct read transcript cannot authorize research that started before delivery."""
        launch = self.launch("--native")
        rows = self.child(launch)

        def record(items):
            self.log.write_text("".join(json.dumps(row) + "\n" for row in items))
            return self.run_workflow("delegate-result", "--mcode-scout", launch["input"]["id"])

        for tool in ("glob", "grep", "read"):
            call, result = copy.deepcopy(rows[1:3])
            call["message"]["content"][-1].update(name=tool, id="extra")
            result["message"].update(toolName=tool, toolCallId="extra")
            valid = [*rows[:-1], call, result, rows[-1]]
            self.assertEqual(delivered_bytes(record(valid)["response_text"]), self.text.encode())
            concurrent = copy.deepcopy(rows)
            concurrent[-3]["message"]["content"].append(call["message"]["content"][-1])
            concurrent.insert(-1, result)
            with self.subTest(tool=tool, position="batched"), self.assertRaisesRegex(AgentBoxError, "Discard"):
                record(concurrent)
            if tool != "read":
                for pos in {1, len(rows)-3}:
                    with self.subTest(tool=tool, position=pos), self.assertRaisesRegex(AgentBoxError, "Discard"):
                        record([*rows[:pos], call, result, *rows[pos:]])

    def test_foreground_result_uses_final_text_and_proves_page_reads(self):
        """An outer success or a plausible summary cannot hide a failed or partial child turn."""
        launch = self.launch("--native")
        rows = self.child(launch)
        def record(items):
            self.log.write_text("".join(json.dumps(row) + "\n" for row in items))
            return self.run_workflow("delegate-result", "--mcode-scout", launch["input"]["id"])
        result = record(rows)
        self.assertEqual(Path(result["response_path"]).read_text(), self.text)
        self.assertEqual(delivered_bytes(result["response_text"]), self.text.encode())
        original = rows[0]["message"]["content"][0]["text"]
        prefix = original.removesuffix(launch["message"])
        for text in ("prior context\n" + original, prefix + "prior context\n" + launch["message"],
                     prefix + original, original.replace("parentSessionId: root", "parentSessionId: other")):
            invalid = copy.deepcopy(rows)
            invalid[0]["message"]["content"][0]["text"] = text
            with self.assertRaisesRegex(AgentBoxError, "Discard"):
                record(invalid)
        extra = copy.deepcopy(rows)
        extra[0]["message"]["content"].insert(0, dict(type="text", text="prior context"))
        with self.assertRaisesRegex(AgentBoxError, "Discard"):
            record(extra)
        shown = rows[2]["message"]["content"][0]["text"]
        for pos, changes in ((2, {"isError": True}), (2, {"toolName": "write"}), (2, {"details": {}}),
                             (2, {"content": []}), (2, {"content": [dict(type="text", text=shown[:-1])]}),
                             (2, {"content": [dict(type="text", text=shown.replace("1→", "2→", 1))]}),
                             (-1, {"model": "other"}), (-1, {"stopReason": "length"}), (0, {"content": []})):
            invalid = copy.deepcopy(rows)
            invalid[pos]["message"].update(changes)
            with self.subTest(pos=pos, changes=changes), self.assertRaisesRegex(AgentBoxError, "Discard"):
                record(invalid)
        for invalid in (rows[:-1], [rows[0], rows[-1]], rows + [rows[-1]]):
            with self.assertRaisesRegex(AgentBoxError, "Discard"):
                record(invalid)
        call = self.log.with_name("llm-call.json")
        original = call.read_bytes()
        for change in (dict(thinkingLevel="high"), dict(tools=[{"name": "read"}, {"name": "write"}])):
            call.write_text(json.dumps(json.loads(original) | change))
            with self.subTest(change=change), self.assertRaisesRegex(AgentBoxError, "Discard"):
                record(rows)
        call.write_bytes(original)
        self.db.execute("UPDATE local_runtime_sessions SET extra_data_json=? WHERE session_id='child'",
                        (json.dumps(dict(self.settings, effectiveModelThinking={"effort": "high"})),))
        self.db.commit()
        with self.assertRaisesRegex(AgentBoxError, "Discard"):
            record(rows)
        with self.assertRaisesRegex(AgentBoxError, "No native review round"):
            self.run_workflow("review", "1", "--provider", "codex", "--model", "m", "--result", str(self.report))
