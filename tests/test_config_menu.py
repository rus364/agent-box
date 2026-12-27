"""Menu cancellation and secret display are independent of terminal escape codes."""
import copy
import json
import re
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from agent_box.config import AGENT_EFFORTS, AGENT_PROVIDERS, Config, TrackerConnection
from agent_box import config_menu
from agent_box.model_catalog import BUNDLED_MODELS


def select(key, path=()):
    """Navigate by field identity so behavior tests survive presentation changes."""
    import curses
    data = Config().to_dict()
    for part in path:
        data = data[part]
    keys = config_menu.menu_keys(data, path)
    return [curses.KEY_HOME, *[curses.KEY_DOWN] * keys.index(key)]


class Screen:
    def __init__(self, keys, sizes=None):
        self.keys = iter(keys)
        self.drawn = []
        self.sizes = iter(sizes or [])
        self.size = (24, 120)
        self.cursor = []
        self.frames = []
        self.writes = []
        self.frame_writes = []
        self.attributes = []
    def getmaxyx(self):
        self.size = next(self.sizes, self.size)
        return self.size
    def get_wch(self):
        return next(self.keys)
    def addnstr(self, y, x, text, width, attr):
        self.drawn.append(text)
        self.writes.append((y, x, text[:width], attr))
        self.frame_writes.append((y, x, text[:width], attr))
        while len(self.frame) <= y:
            self.frame.append(" " * self.size[1])
        visible = text[:width]
        line = self.frame[y]
        self.frame[y] = line[:x] + visible + line[x + len(visible):]
    def erase(self):
        self.frame_writes = []
        self.frame = [" " * self.size[1] for _ in range(self.size[0])]
    def refresh(self):
        self.frames.append("\n".join(self.frame))
        self.attributes.append(self.frame_writes.copy())
    def keypad(self, enabled):
        pass
    def move(self, y, x):
        self.cursor.append((y, x))


class ConfigMenuTests(unittest.TestCase):
    def test_purpose_order_does_not_follow_configuration_serialization(self):
        """Routing, review and delivery stay together even if storage order changes."""
        data = Config().to_dict()
        data.pop('version')
        expected = {
            (): ['agents', 'usage', 'box', 'credentials', 'tracker', 'workflow', 'host'],
            ('agents',): ['default', 'funes', 'claude', 'codex', 'agy', 'mcode', 'proxy', 'host_env', 'external_apis'],
            ('agents', 'agy'): ['remote_control', 'bypass_permissions', 'host_bypass_permissions', 'workflow_permissions', 'statusline'],
            ('agents', 'codex'): ['native_agent_wait', 'remote_control', 'bypass_permissions', 'host_bypass_permissions'],
            ('agents', 'claude'): ['remote_control', 'bypass_permissions', 'host_bypass_permissions', 'statusline'],
            ('agents', 'mcode'): ['bypass_permissions', 'host_bypass_permissions'],
            ('box',): ['tools', 'network', 'browser', 'k3s', 'podman', 'persistent_cache', 'audio', 'links', 'env'],
            ('credentials',): ['git', 'github', 'gitlab', 'registries', 'kubernetes', 'cloud'],
            ('host',): ['notifications', 'personal_browser', 'claude_skill_links', 'tool_skills'],
            ('workflow',): ['enabled', 'worktrees', 'parallel_tasks', 'merge_mode', 'auto_push', 'cleanup_local_branches',
                           'cleanup_remote_branches', 'cleanup_ignored_paths', 'language', 'tracker_language', 'use_tiers', 'reserve_percent', 'balance', 'worker', 'scout', 'review', 'sync',
                           'delegation_grant', 'timeout_seconds', 'text_max_bytes', 'text_retention_days'],
            ('workflow', 'worker'): ['delegate', 'models', 'tiers'],
            ('workflow', 'scout'): ['delegate', 'limit', 'models'],
            ('workflow', 'sync'): ['policy', 'events', 'paths', 'scope', 'references', 'models', 'tiers'],
            ('workflow', 'review'): ['policy', 'max_files', 'max_lines', 'sensitive_paths',
                                    'ignored_paths', 'label', 'incremental', 'dismiss', 'models', 'tiers', 'final_review',
                                    'other_vendor_first', 'max_rounds',
                                    'github_provider', 'github_model', 'github_effort', 'wait_seconds'],
        }
        for path, keys in expected.items():
            section = data
            for part in path:
                section = section[part]
            with self.subTest(path=path):
                self.assertEqual(config_menu.menu_keys(dict(reversed(section.items())), path), keys)
                self.assertEqual(config_menu.menu_keys(section, path), keys)
                hidden = {
                    ("workflow", "review"): {"final_reviewer"}, ("host",): {"herdr_desktop"},
                }.get(path, set())
                self.assertCountEqual(keys, section.keys() - hidden)

    def test_bypass_controls_name_the_target_and_explain_the_native_limits(self):
        """A host grant must be a separate decision, including for MiniMax's exec-only option."""
        import curses
        for agent in ("claude", "codex", "agy", "mcode"):
            path = ("agents", agent)
            keys = [*select("agents"), "\n", *select(agent, ("agents",)), "\n",
                    *select("host_bypass_permissions", path), " ", "\x1b", "\x1b",
                    curses.KEY_END, curses.KEY_UP, "\n"]
            with self.subTest(agent=agent):
                result, screen = self.edit(Config(), keys)
                settings = getattr(result.config.agents, agent)
                self.assertTrue(settings.host_bypass_permissions)
                self.assertFalse(settings.bypass_permissions)
                frame = next(frame for frame in screen.frames if "Bypass permissions (--host)" in frame)
                self.assertIn("Bypass permissions (container)", frame)
                self.assertIn("your host permissions", config_menu.help_for((*path, "host_bypass_permissions")))
                if agent == "mcode":
                    self.assertIn("exec only", frame)
                    self.assertIn("--permission full", config_menu.help_for((*path, "bypass_permissions")))
                small = Screen(keys, sizes=[(8, 40)])
                self.edit(Config(), [], screen=small)
                self.assertTrue(any("Bypass permissions (--host)" in row and "[x]" in row
                                    for frame in small.frames for row in frame.splitlines()))
                self.assertTrue(any("Bypass permissions (container)" in row and "[ ]" in row
                                    for frame in small.frames for row in frame.splitlines()))
        self.assertIn("no sandbox or approval prompts", config_menu.OPTION_HELP["agents.default"]["freehand"])

    def test_bypass_help_names_native_policy_exceptions_in_both_modes(self):
        """A profile or settings file can keep its policy even with bypass enabled."""
        for agent, options in (("codex", ("--profile",)), ("claude", ("--safe-mode", "--settings")),
                               ("agy", ("--mode", "--sandbox", "--settings"))):
            for field in ("bypass_permissions", "host_bypass_permissions"):
                with self.subTest(agent=agent, field=field):
                    help_text = config_menu.help_for(("agents", agent, field))
                    for option in options:
                        self.assertIn(option, help_text)

    def test_role_model_settings_read_as_their_purpose(self):
        """Labels name what a role's lists hold rather than the storage key."""
        self.assertEqual(config_menu.label_for("use_tiers", ("workflow",)), "Use tiers")
        self.assertEqual(config_menu.label_for("sync", ("workflow",)), "Sync")
        for role in ("worker", "scout", "review", "sync"):
            self.assertEqual(config_menu.label_for("models", ("workflow", role)), "Models")
        for role in ("worker", "review", "sync"):
            self.assertEqual(config_menu.label_for("tiers", ("workflow", role)), "Models by tier")
        self.assertEqual(config_menu.label_for("1", ("workflow", "worker", "tiers")), "Tier 1")

    def test_labels_keep_value_columns_and_full_selected_help_at_supported_widths(self):
        """Labels of different lengths share one value column, and full help stays reachable."""
        keys = [*select('workflow'), '\n', *select('worker', ('workflow',)), '\n',
                *select('tiers', ('workflow', 'worker')), '?', '\x1b', *['\x1b'] * 4]
        for size in ((8, 40), (24, 80), (24, 100), (40, 160)):
            with self.subTest(size=size):
                screen = Screen(keys, sizes=[size])
                self.edit(Config(), [], screen=screen)
                for frame, writes in zip(screen.frames, screen.attributes):
                    if 'Models  ' not in frame or 'Models by tier' not in frame or 'PgUp/PgDn: scroll' in frame:
                        continue
                    columns = [text.index(':') for _, x, text, _ in writes
                               if x == 0 and re.match(r' *(Models|Models by tier) *: ', text)]
                    self.assertEqual(len(set(columns)), 1)
                full_help = next(frame for frame in screen.frames if 'Help: workflow.worker.tiers' in frame)
                self.assertIn('Optional worker', full_help)

    def test_editor_field_has_default_background_cursor_and_overflow_markers(self):
        """Input stays legible at 40 columns, with both hidden ends and no reverse fill."""
        import curses
        config = Config()
        config.host.notifications.telegram_chat_id = 'a' * 90
        keys = [*select('host'), '\n', *select('notifications', ('host',)), '\n', curses.KEY_DOWN, curses.KEY_DOWN, '\n',
                curses.KEY_HOME, *[curses.KEY_RIGHT] * 35, curses.KEY_END, 'Z', '\n',
                '\x1b', '\x1b', curses.KEY_END, curses.KEY_UP, '\n']
        screen = Screen(keys, sizes=[(8, 40)])
        result, _ = self.edit(config, [], screen=screen)
        self.assertEqual(result.config.host.notifications.telegram_chat_id, 'a' * 90 + 'Z')
        editors = [(frame, attrs) for frame, attrs in zip(screen.frames, screen.attributes)
                   if frame.startswith('Edit ')]
        self.assertTrue(editors)
        self.assertTrue(any('Value: [<' in frame and '>]' in frame for frame, _ in editors))
        for frame, attrs in editors:
            self.assertIn('Value: [', frame)
            self.assertIn('Position ', frame)
            self.assertIn('Esc cancel', frame)
            self.assertTrue(all(not attr & (curses.A_REVERSE | curses.A_COLOR) for _, _, _, attr in attrs))
        self.assertTrue(all(y == 3 and 9 <= x < 37 for y, x in screen.cursor))

    def test_unicode_values_are_clipped_before_the_terminal_or_sidebar_boundary(self):
        """Wide characters use two columns; combining marks stay with their base."""
        keys = [*select('workflow'), '\n', *select('review', ('workflow',)), '\n',
                *select('label', ('workflow', 'review')), *['\x1b'] * 3]
        # Grouped rows sit two columns in, under their heading.
        for width, label_columns, value_columns in ((40, 18, 17), (100, 22, 23)):
            for character, columns in (('界', 2), ('e\u0301', 1)):
                with self.subTest(width=width, character=character):
                    config = Config()
                    config.workflow.review.label = character * 30
                    screen = Screen(keys, sizes=[(24, width)])
                    self.edit(config, [], screen=screen)
                    rows = [text for _, x, text, _ in screen.writes
                            if x == 0 and text.startswith('  Label') and ':' in text]
                    expected = '  ' + 'Label'.ljust(label_columns) + ': ' + character * ((value_columns - 3) // columns) + '...'
                    self.assertTrue(rows)
                    self.assertTrue(all(text == expected for text in rows))

    def test_unicode_editor_scroll_and_cursor_use_displayed_columns(self):
        """CJK scrolls by cells, while a combining accent never adds a cursor column."""
        import curses
        cases = (
            ('界' * 20, '界' * 13 + '  ', [35, 9, 11, 13, 35], True),
            ('e\u0301' * 20, 'e\u0301' * 20 + ' ' * 8, [29, 9, 10, 10, 29], False),
            ('e\u0301' * 40, 'e\u0301' * 27 + ' ', [36, 9, 10, 10, 36], True),
        )
        keys = [*select('host'), '\n', *select('notifications', ('host',)), '\n', curses.KEY_DOWN, curses.KEY_DOWN, '\n',
                curses.KEY_HOME, curses.KEY_RIGHT, curses.KEY_RIGHT, curses.KEY_END, '\n',
                '\x1b', '\x1b', curses.KEY_END, curses.KEY_UP, '\n']
        for value, first_field, cursor_columns, overflow in cases:
            with self.subTest(value=value):
                config = Config()
                config.host.notifications.telegram_chat_id = value
                screen = Screen(keys, sizes=[(8, 40)])
                result, _ = self.edit(config, [], screen=screen)
                self.assertEqual(result.config.host.notifications.telegram_chat_id, value)
                fields = [text for y, x, text, _ in screen.writes if y == 3 and x == 9]
                self.assertEqual(fields[0], first_field)
                self.assertTrue(all(not text.startswith('\u0301') for text in fields))
                self.assertEqual(screen.cursor, [(3, column) for column in cursor_columns])
                left = [text for y, x, text, _ in screen.writes if y == 3 and x == 0 and text.startswith('Value: [')]
                right = [text for y, x, text, _ in screen.writes if y == 3 and x == 37]
                self.assertEqual(left[0], 'Value: [<' if overflow else 'Value: [ ')
                self.assertEqual(right[0], ' ]')
                self.assertEqual(right[1], '>]' if overflow else ' ]')

    def test_global_field_and_section_reset_restore_program_defaults_and_sparse_save(self):
        """Reset removes stored global choices, without changing the input draft on cancel."""
        import curses
        from agent_box.config import save_config
        config = Config()
        config.box.browser.enabled = True
        config.workflow.auto_push = False
        config.workflow.review.max_lines = 31
        browser = [*select("box"), '\n', *select("browser", ("box",)), '\n', *select("enabled", ("box", "browser")), 'r', '\x1b', '\x1b']
        cancelled, _ = self.edit(config, [*browser, '\x1b'])
        self.assertIsNone(cancelled)
        self.assertTrue(config.box.browser.enabled)
        result, screen = self.edit(config, [*browser, *select("workflow"), 'r',
                                           curses.KEY_END, curses.KEY_UP, '\n'])
        self.assertEqual(result.config.to_dict(), Config().to_dict())
        self.assertIn('Reset to default', '\n'.join(screen.drawn))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'config.json'
            save_config(result.config, path)
            self.assertEqual(json.loads(path.read_text()), {'version': Config().to_dict()['version']})


    def test_cleanup_toggles_save_independently_without_enabling_the_other(self):
        import curses
        for field in ('cleanup_local_branches', 'cleanup_remote_branches'):
            keys = [*select("workflow"), '\n', *select(field, ("workflow",)),
                    ' ', '\x1b', curses.KEY_END, curses.KEY_UP, '\n']
            result, _ = self.edit(Config(), keys)
            self.assertTrue(getattr(result.config.workflow, field))
            other = 'cleanup_remote_branches' if field == 'cleanup_local_branches' else 'cleanup_local_branches'
            self.assertFalse(getattr(result.config.workflow, other))

    def test_merge_mode_is_an_explicit_menu_choice(self):
        self.assertEqual(config_menu.CHOICES["workflow.merge_mode"], ("github", "local"))

    def test_group_headings_are_drawn_in_the_list_but_never_selected(self):
        """A heading sits above its group; Down from the last field of one group lands on the next group's first field."""
        import curses
        keys = config_menu.menu_keys(Config().to_dict()["workflow"], ("workflow",))
        result, screen = self.edit(Config(), [*select("workflow"), "\n", curses.KEY_HOME, *[curses.KEY_DOWN] * 3,
                                              " ", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"])
        frame = next(frame for frame in screen.frames if "Merge mode" in frame)
        lines = [line.split("|")[0].strip() for line in frame.splitlines()]
        self.assertLess(lines.index("Delivery"), next(i for i, line in enumerate(lines) if line.startswith("Merge mode")))
        self.assertIn(f"1/{len(keys)}", frame)
        self.assertEqual(result.config.workflow.merge_mode, "local")
        # At the supported minimum the list holds one row; its group's heading stays above it.
        screen = Screen([*select("workflow"), "\n", curses.KEY_HOME, *[curses.KEY_DOWN] * 3, curses.KEY_END, "\x1b", "\x1b"],
                        sizes=[(8, 40)])
        self.edit(Config(), [], screen=screen)
        for row, heading in (("Merge mode", "Delivery"), ("Text retention days", "Delegation")):
            with self.subTest(row=row):
                frame = next(frame for frame in screen.frames if row in frame)
                self.assertIn(heading, frame)

    def test_every_offered_value_of_a_fixed_choice_has_its_own_description(self):
        """A value without one would fall back to the field's paragraph and read as describing every row."""
        for dotted, options in config_menu.CHOICES.items():
            with self.subTest(field=dotted):
                self.assertEqual(set(config_menu.OPTION_HELP[dotted]), set(options))
        for dotted, options in config_menu.MULTI_CHOICES.items():
            self.assertEqual(set(config_menu.OPTION_HELP[dotted]), set(options))
        from agent_box.config import AGENT_EFFORTS
        from agent_box.external_config import EFFORTS
        from agent_box.speed import SPEEDS
        self.assertLessEqual({*EFFORTS, *(e for efforts in AGENT_EFFORTS.values() for e in efforts)}, set(config_menu.EFFORT_HELP))
        self.assertEqual(set(config_menu.SPEED_HELP), set(SPEEDS))

    def test_a_choice_describes_the_value_under_the_cursor_and_keeps_the_field_help_behind_question_mark(self):
        """Moving changes the description, in the sidebar and in the bottom area of a narrow terminal."""
        import curses
        keys = [*select("agents"), "\n", *select("default", ("agents",)), "\n",
                curses.KEY_HOME, curses.KEY_DOWN, "?", "\x1b", "\x1b", "\x1b", "\x1b", "\x1b"]
        claude, codex = (config_menu.OPTION_HELP["agents.default"][agent] for agent in ("claude", "codex"))
        for size in ((24, 80), (24, 140)):
            with self.subTest(size=size):
                screen = Screen(keys, sizes=[size])
                self.edit(Config(), [], screen=screen)
                text = [" ".join(frame.split()) for frame in screen.frames]
                first = next(i for i, frame in enumerate(text) if claude in frame)
                self.assertNotIn(codex, text[first])
                moved = next(i for i, frame in enumerate(text) if i > first and codex in frame)
                self.assertNotIn(claude, text[moved])
                self.assertIn(config_menu.help_for(("agents", "default")), text[moved + 1])

    def test_question_mark_shows_an_option_description_a_short_terminal_cut_together_with_the_field_help(self):
        """At 40x8 the bottom area holds two lines; the rest of the option's text must stay reachable."""
        import curses
        keys = [*select("tracker"), "\n", *select("provider", ("tracker",)), "\n",
                curses.KEY_HOME, *[curses.KEY_DOWN] * config_menu.CHOICES["tracker.provider"].index("jira"), "?", "\x1b", *["\x1b"] * 3]
        screen = Screen(keys, sizes=[(8, 40)])
        self.edit(Config(), [], screen=screen)
        jira = config_menu.OPTION_HELP["tracker.provider"]["jira"]
        cut = next(" ".join(frame.split()) for frame in screen.frames if "?: full explanation" in frame and "jira" in frame)
        self.assertNotIn(jira, cut)
        shown = [" ".join(frame.split()) for frame in screen.frames if "Up/Down PgUp/PgDn: scroll" in frame]
        self.assertTrue(any(jira in frame and " ".join(config_menu.help_for(("tracker", "provider")).split()[:3]) in frame
                            for frame in shown))

    def test_sync_events_are_toggled_as_checkboxes_and_escape_keeps_the_saved_list(self):
        """Space toggles, Enter keeps the selection in vocabulary order, Esc discards it."""
        import curses
        toggles = [*select("workflow"), "\n", *select("sync", ("workflow",)), "\n", *select("events", ("workflow", "sync")), "\n",
                   curses.KEY_HOME, " ", curses.KEY_END, " "]
        save = ["\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, screen = self.edit(Config(), [*toggles, "\n", *save])
        self.assertEqual(result.config.workflow.sync.events, ["before", "after"])
        self.assertTrue(any("[x] before" in frame and "[ ] plan" in frame for frame in screen.frames))
        self.assertTrue(any(config_menu.OPTION_HELP["workflow.sync.events"]["plan"] in " ".join(frame.split())
                            for frame in screen.frames))
        result, _ = self.edit(Config(), [*toggles, "\x1b", *save])
        self.assertEqual(result.config.workflow.sync.events, ["plan", "after"])

    def test_registry_hosts_are_ticked_from_what_the_host_holds(self):
        """A vanished earlier choice stays visible so it can be unticked; no login value is drawn."""
        import curses
        from agent_box import registries
        with tempfile.TemporaryDirectory() as temp:
            auth = Path(temp) / "auth.json"
            auth.write_text(json.dumps({"auths": {"cr.yandex": {"auth": "SECRET-LOGIN"}}}))
            config = Config()
            config.credentials.registries.hosts = ["old.example"]
            keys = [*select("credentials"), "\n", *select("registries", ("credentials",)), "\n",
                    *select("hosts", ("credentials", "registries")), "\n", curses.KEY_HOME, " ", curses.KEY_END, " ", "\n",
                    "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
            with patch.object(registries, "CONTAINERS_AUTH_FILES", (auth,)), \
                 patch.object(registries, "HELM_REGISTRY_CONFIG", Path(temp) / "missing.json"), \
                 patch.object(registries, "HELM_REPOSITORY_CONFIG", Path(temp) / "missing.yaml"):
                result, screen = self.edit(config, keys)
        self.assertEqual(result.config.credentials.registries.hosts, ["cr.yandex"])
        self.assertTrue(any("[ ] cr.yandex" in frame and "[x] old.example" in frame for frame in screen.frames))
        self.assertFalse(any("SECRET-LOGIN" in frame for frame in screen.frames))

    def test_kubeconfigs_are_ticked_with_their_authentication_beside_each_row(self):
        """An exec file is visible as one before it is chosen, without moving onto it; no token is drawn."""
        import curses
        from agent_box import kubeconfigs
        with tempfile.TemporaryDirectory() as temp:
            kube = Path(temp)
            (kube / "dev").write_text("kind: Config\nusers:\n- name: u\n  user:\n    exec:\n      command: yc\n")
            (kube / "prod").write_text("kind: Config\nusers:\n- name: u\n  user:\n    token: SECRET-TOKEN\n")
            keys = [*select("credentials"), "\n", *select("kubernetes", ("credentials",)), "\n",
                    *select("files", ("credentials", "kubernetes")), "\n", curses.KEY_END, " ", "\n",
                    "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
            with patch.object(kubeconfigs, "KUBECONFIG_DIR", kube):
                result, screen = self.edit(Config(), keys)
        self.assertEqual(result.config.credentials.kubernetes.files, ["prod"])
        lines = [line for frame in screen.frames for line in frame.splitlines()]
        self.assertTrue(any("[ ] dev" in line and "exec: yc" in line for line in lines))
        self.assertTrue(any("[ ] prod" in line and ": token" in line for line in lines))
        self.assertFalse(any("SECRET-TOKEN" in frame for frame in screen.frames))

    def test_yc_profiles_are_ticked_with_their_sign_in_and_bring_their_tool_group(self):
        """Forwarded profiles without yc in the image look set up and are not, so choosing
        one ticks the yc group; the sign-in kind is drawn, never a token or a key."""
        import curses
        from agent_box import cloud
        with tempfile.TemporaryDirectory() as temp:
            yc = Path(temp)
            (yc / "credentials").mkdir()
            (yc / "config.yaml").write_text("current: dixy\nprofiles:\n  dixy:\n    federation-id: fed\n"
                                            "  lenta:\n    service-account-key:\n      private_key: |\n"
                                            "        SECRET-KEY\n")
            (yc / "credentials/dixy").write_text('{"token": "SECRET-TOKEN"}')
            config = Config()
            config.credentials.cloud.enabled = True
            keys = [*select("credentials"), "\n", *select("cloud", ("credentials",)), "\n",
                    *select("yc", ("credentials", "cloud")), "\n", *select("profiles", ("credentials", "cloud", "yc")),
                    "\n", curses.KEY_HOME, " ", "\n", "\x1b", "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
            with patch.object(cloud, "YC_CONFIG_DIR", yc):
                result, screen = self.edit(config, keys)
        self.assertEqual(result.config.credentials.cloud.yc, ["dixy"])
        self.assertTrue(result.config.box.tools.groups["yc"])
        lines = [line for frame in screen.frames for line in frame.splitlines()]
        self.assertTrue(any("[ ] dixy" in line and ": federation" in line for line in lines))
        self.assertTrue(any("[ ] lenta" in line and ": service account key" in line for line in lines))
        self.assertTrue(any("Image tools: yc on for" in " ".join(frame.split()) for frame in screen.frames))
        self.assertFalse(any("SECRET" in frame for frame in screen.frames))

    def test_aws_profile_selection_shows_auth_and_enables_its_tool_group(self):
        """The existing credentials menu must grant AWS access only after a deliberate profile choice."""
        import curses
        from agent_box import aws_cloud
        with tempfile.TemporaryDirectory() as temp:
            aws = Path(temp)
            (aws / "credentials").write_text("[dev]\naws_access_key_id = SECRET-KEY\naws_secret_access_key = SECRET-ACCESS\n")
            config = Config()
            config.credentials.cloud.enabled = True
            keys = [*select("credentials"), "\n", *select("cloud", ("credentials",)), "\n",
                    *select("aws", ("credentials", "cloud")), "\n", *select("profiles", ("credentials", "cloud", "aws")),
                    "\n", curses.KEY_HOME, " ", "\n", "\x1b", "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
            with patch.object(aws_cloud, "AWS_CONFIG_DIR", aws):
                result, screen = self.edit(config, keys)
        self.assertEqual(result.config.credentials.cloud.aws, ["dev"])
        self.assertTrue(result.config.box.tools.groups["aws"])
        self.assertFalse(result.config.box.tools.groups["yc"])
        self.assertTrue(any("static keys" in frame for frame in screen.frames))
        self.assertFalse(any("SECRET" in frame for frame in screen.frames))

    def test_a_tool_group_stays_ticked_while_configuration_needing_it_is_forwarded(self):
        """Unticking kubectl or yc under forwarded configuration would build a box with configs
        and no tool to read them. Every way to the tick counts: the toggle, a reset of the row
        and a reset of the whole tools section."""
        import curses
        config = Config()
        config.credentials.kubernetes.enabled = True
        config.credentials.kubernetes.files = ["prod"]
        config.credentials.cloud.enabled = True
        config.credentials.cloud.yc = ["gb"]
        config.box.tools.groups["yc"] = True
        tools = [*select("box"), "\n", *select("tools", ("box",)), "\n"]
        save = [curses.KEY_END, curses.KEY_UP, "\n"]
        for name, keys in (("toggle", [*tools, *select("kubernetes", ("box", "tools")), " ", "\x1b", "\x1b", *save]),
                           ("row reset", [*tools, *select("yc", ("box", "tools")), "r", "\x1b", "\x1b", *save]),
                           ("section reset", [*select("box"), "\n", *select("tools", ("box",)), "r", "\x1b", *save])):
            with self.subTest(name):
                result, screen = self.edit(copy.deepcopy(config), keys)
                self.assertTrue(result.config.box.tools.groups["kubernetes"])
                self.assertTrue(result.config.box.tools.groups["yc"])
                self.assertTrue(any("Image tools:" in frame and " on for " in frame for frame in screen.frames))

    def edit(self, config, keys, screen=None, project=None, catalogs=None, published=None, responses=None,
             probe_catalogs=True):
        """``published`` is what every external provider's model list returns; tests never reach a network."""
        import curses
        screen = screen or Screen(keys)
        with patch.object(config_menu.sys.stdin, "isatty", return_value=True), patch.object(config_menu.sys.stdout, "isatty", return_value=True), \
             patch.object(curses, "wrapper", side_effect=lambda callback: callback(screen)), patch.object(curses, "curs_set"), \
             patch.object(config_menu, "load_model_catalogs", return_value=catalogs or BUNDLED_MODELS) as refresh, \
             patch.object(config_menu.api_models, "load", return_value=published or ({}, "not requested in tests"),
                          side_effect=responses):
            result = config_menu.edit(config, project=project)
            if probe_catalogs:
                self.assertLessEqual(refresh.call_count, 1)
            else:
                refresh.assert_not_called()
            return result, screen

    def test_git_worktrees_menu_saves_and_reloads_only_on_save(self):
        """Isolation requires a saved choice and the row explains the effect on active tasks."""
        import curses
        from agent_box.config import load_config, save_config

        path = ("workflow",)
        keys = [*select("workflow"), "\n", *select("worktrees", path)]
        self.assertEqual(config_menu.menu_keys(Config().workflow.to_dict(), path).count("worktrees"), 1)
        self.assertEqual(config_menu.label_for("worktrees", path), "Git worktrees")
        cancel = ["\x1b", curses.KEY_END, "\n"]
        save = ["\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            save_config(Config(), config_path)
            initial = config_path.read_bytes()
            baseline = load_config(config_path)
            self.assertFalse(baseline.workflow.worktrees)
            abandoned, _ = self.edit(baseline, [*keys, " ", *cancel])
            self.assertIsNone(abandoned)
            self.assertEqual(config_path.read_bytes(), initial)
            self.assertFalse(baseline.workflow.worktrees)

            result, screen = self.edit(baseline, [*keys, "?", "\x1b", " ", *save])
            self.assertIn("Existing task worktrees keep working", " ".join("\n".join(screen.drawn).split()))
            save_config(result.config, config_path)
            self.assertTrue(load_config(config_path).workflow.worktrees)
            self.assertTrue(json.loads(config_path.read_text())["workflow"]["worktrees"])

    def test_a_non_string_personal_browser_profile_can_be_corrected_in_the_editor(self):
        """A hand-edited entry must get a validation message and leave the field repairable."""
        import curses

        config = Config.from_dict({"host": {"personal_browser": {"profiles": ["chrome:Default", 2]}}})
        enter = [*select("host"), "\n", *select("personal_browser", ("host",)), "\n",
                 *select("profiles", ("host", "personal_browser")), "\n"]
        save = ["\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, screen = self.edit(config, [*enter, "\n", "\n", "\x15", *'["chrome:Default"]', "\n", *save])
        self.assertIn("host.personal_browser.profiles must be a list of names", "\n".join(screen.drawn))
        self.assertEqual(result.config.host.personal_browser.profiles, ["chrome:Default"])

    def test_the_global_browser_menu_can_enable_connection_without_confirmation(self):
        """The owner can change the global default through the personal browser menu."""
        import curses

        path = ("host", "personal_browser")
        saved = Config()
        enter = [*select("host"), "\n", *select("personal_browser", ("host",)), "\n"]
        save = ["\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, screen = self.edit(saved, [*enter, *select("auto_connect", path), " ", *save])
        self.assertFalse(saved.host.personal_browser.auto_connect)
        self.assertTrue(result.config.host.personal_browser.auto_connect)
        self.assertIn("Connect without confirmation", "\n".join(screen.drawn))

    def test_project_git_worktrees_menu_can_override_enabled_global_default(self):
        """An explicit project opt-out survives reload instead of inheriting the global opt-in."""
        import curses
        from agent_box import project_config

        config = Config()
        config.workflow.worktrees = True
        keys = [*select("workflow"), "\n", *select("worktrees", ("workflow",))]
        save = ["\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, screen = self.edit(config, [*keys, " ", *save], project={})
        self.assertEqual(result.project, {"workflow": {"worktrees": False}})
        self.assertIn("Inherited", "\n".join(screen.drawn))
        self.assertIn("Overridden", "\n".join(screen.drawn))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / ".agent-box.json"
            project_config.save(path, result.project)
            self.assertFalse(project_config.apply(config, project_config.load(path)).workflow.worktrees)
        self.assertTrue(config.workflow.worktrees)

    def test_claude_status_line_checkbox_can_be_saved_or_cancelled(self):
        """The Claude row has its own help and toggles the saved activation field directly."""
        import curses
        config = Config()
        keys = [*select("agents"), "\n", *select("claude", ("agents",)), "\n",
                *select("statusline", ("agents", "claude"))]
        back = ["\x1b", "\x1b"]
        result, _ = self.edit(config, [*keys, " ", *back, curses.KEY_END, "\n"])
        self.assertIsNone(result)
        self.assertTrue(config.agents.claude.statusline.enabled)

        result, screen = self.edit(config, [*keys, "?", "\x1b", "\n", *back, curses.KEY_END, curses.KEY_UP, "\n"])
        self.assertFalse(result.config.agents.claude.statusline.enabled)
        self.assertTrue(config.agents.claude.statusline.enabled)
        drawn = "\n".join(screen.drawn)
        self.assertRegex(drawn, r"(?m)^  Status line *: \[x\]$")
        self.assertRegex(drawn, r"(?m)^  Status line *: \[ \]$")
        self.assertIn("Help: agents.claude.statusline", drawn)
        self.assertIn("user-owned status lines", drawn)

    def test_claude_status_line_resets_preserve_shared_usage(self):
        """Resetting activation or its parent menus keeps the separately edited Usage settings."""
        import curses
        config = Config()
        config.agents.agy.statusline = True
        blocks = config.agents.claude.statusline
        blocks.enabled = False
        config.usage = {"enabled": ["claude", "agy"], "commands": {
            "command:balance": {"name": "Balance", "command": "echo balance"},
        }}

        agents = select("agents")
        claude = [*agents, "\n", *select("claude", ("agents",))]
        statusline = [*claude, "\n", *select("statusline", ("agents", "claude"))]
        resets = [("Status line", statusline, 2, True), ("Claude", claude, 1, True), ("Agents", agents, 0, False)]
        expected = copy.deepcopy(blocks)
        expected.enabled = Config().agents.claude.statusline.enabled
        for label, keys, depth, agy_enabled in resets:
            with self.subTest(label=label):
                result, _ = self.edit(config, [*keys, "r", *["\x1b"] * depth, curses.KEY_END, curses.KEY_UP, "\n"])
                self.assertEqual(result.config.agents.claude.statusline, expected)
                self.assertEqual(result.config.usage, config.usage)
                self.assertEqual(result.config.agents.agy.statusline, agy_enabled)

    def test_network_menu_edits_and_resets_the_original_k3s_port_list(self):
        """The shared networking menu must write the sidecar key, never a disconnected duplicate."""
        import curses
        config = Config()
        enter = [*select("box"), "\n", *select("network", ("box",)), "\n", curses.KEY_END, "\n"]
        save = ["\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, _ = self.edit(config, [*enter, "\n", "\x15", *'["8080:80"]', "\n", *save])
        self.assertEqual(result.config.box.k3s.ports, ["8080:80"])
        self.assertEqual(result.config.box.network.ports, [])
        result, _ = self.edit(result.config, [*enter, curses.KEY_DOWN, "\n", *save])
        self.assertEqual(result.config.box.k3s.ports, [])

    def test_tracker_provider_can_be_selected_and_cleared_without_changing_accounts(self):
        """The empty choice must be visible and survive saving, not cycle back to Vikunja."""
        import curses
        config = Config()
        config.tracker.connections["github"] = TrackerConnection("", "fixture")
        enter = [*select("tracker"), "\n", *select("provider", ("tracker",)), "\n"]
        save = ["\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        selected, screen = self.edit(config, [*enter, curses.KEY_END, "\n", *save])
        self.assertEqual(selected.config.tracker.provider, "github")
        self.assertIn("Not selected", "\n".join(screen.drawn))
        self.assertNotIn("Linear", "\n".join(screen.drawn))
        cleared, _ = self.edit(selected.config, [*enter, curses.KEY_HOME, "\n", *save])
        self.assertEqual(cleared.config.tracker.provider, "")
        self.assertEqual(cleared.config.tracker.connections, config.tracker.connections)

    def test_usage_opens_directly_and_scope_blocks_project_edits(self):
        """The root Usage row opens the layout, and native and project settings stay separate."""
        import curses

        config = Config()
        config.host.herdr_desktop = False
        config.agents.claude.statusline.enabled = False
        config.usage = {"enabled": ["codex"], "order": ["codex"]}
        enter = [*select("usage"), "\n"]
        leave = ["\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        toggle = ["\n", "\n", "\x1b"]
        cancelled, _ = self.edit(config, [*enter, *toggle, "\x1b", "\x1b"])
        self.assertIsNone(cancelled)
        result, screen = self.edit(config, [*enter, *toggle, *leave], probe_catalogs=False)
        first = next(frame for frame in screen.frames if frame.startswith("Usage "))
        for text in ("[on] Codex", "[off] Claude", "+ Add indicator", "+ Add rotation group"):
            self.assertIn(text, first)
        self.assertNotIn("Indicators and order", first)
        reloaded = Config.from_dict(result.config.to_dict())
        self.assertFalse(reloaded.agents.claude.statusline.enabled)
        self.assertFalse(reloaded.host.herdr_desktop)
        self.assertEqual(reloaded.usage, {"order": ["codex"]})
        self.assertEqual(config.usage["enabled"], ["codex"])

        project, screen = self.edit(config, [*enter, "r", curses.KEY_END, curses.KEY_UP, "\n"], project={})
        self.assertIn("Global only", "\n".join(screen.drawn))
        self.assertEqual(project.project, {})
        self.assertEqual(project.config.usage, config.usage)

    def test_named_usage_commands_edit_in_the_draft_and_keep_identity_through_reload(self):
        """Creation and editing never run a script or fetch quota, and shell text stays in its editor."""
        import curses
        from agent_box import usage
        from agent_box.config import load_config, save_config

        enter = [*select("usage"), "\n"]
        save = ["\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        add = [curses.KEY_END, curses.KEY_UP, "\n"]
        create = [*add, *"Buil\tds", "\n", *"echo\tprivate-builds", "\n", "\n"]
        config = Config()
        with (patch.object(usage, "run_usage_command") as run,
              patch.object(usage, "usage_snapshot") as fetch):
            cancelled, _ = self.edit(config, [*enter, *create, "\x1b", "\x1b"])
            self.assertIsNone(cancelled)
            self.assertEqual(config.usage, {})

            created, screen = self.edit(config, [*enter, *create, *save])
            with tempfile.TemporaryDirectory() as tmp:
                config_path = Path(tmp) / "config.json"
                save_config(created.config, config_path)
                loaded = load_config(config_path)
            key, = loaded.usage["commands"]
            self.assertEqual(loaded.usage["commands"][key],
                             {"name": "Builds", "command": "echo\tprivate-builds", "enabled": False})
            editor = "Edit One-line shell command"
            self.assertTrue(any(frame.startswith(editor) and "echo⇥private-builds" in frame for frame in screen.frames))
            self.assertFalse(any("\t" in frame for frame in screen.frames))
            self.assertFalse(any("private-builds" in frame for frame in screen.frames if not frame.startswith(editor)))

            last_indicator = [curses.KEY_END, curses.KEY_UP, curses.KEY_UP, "\n"]
            edit, screen = self.edit(loaded, [
                *enter, *last_indicator, "\n",
                curses.KEY_DOWN, "\n", curses.KEY_END, "\n", "\x15", *"#123456", "\n",
                curses.KEY_END, curses.KEY_UP, curses.KEY_UP, "\n",
                *[curses.KEY_BACKSPACE] * len("private-builds"), *"reports", "\n",
                curses.KEY_DOWN, "\n", curses.KEY_END, "\n", "\x1b", *save,
            ])
            self.assertTrue(any(frame.startswith(editor) and "echo⇥private-builds" in frame for frame in screen.frames))
            self.assertFalse(any("echo⇥reports" in frame for frame in screen.frames if not frame.startswith(editor)))
            self.assertEqual(edit.config.usage["commands"][key],
                             {"name": "Builds", "command": "echo\treports", "enabled": True, "output": "multi"})
            self.assertEqual(edit.config.usage["colors"], {key: "#123456"})

            removed, _ = self.edit(edit.config, [
                *enter, *last_indicator, curses.KEY_END, "\n", curses.KEY_END, "\n", *save,
            ])
            self.assertNotIn(key, json.dumps(removed.config.usage))
            reset, _ = self.edit(edit.config, [*select("usage"), "r", curses.KEY_END, curses.KEY_UP, "\n"])
            self.assertEqual(reset.config.usage, {})
            run.assert_not_called()
            fetch.assert_not_called()

    def test_nine_named_scripts_fit_and_default_resets_the_selected_color(self):
        """Both output modes share the same slots and the tenth addition stops before editing."""
        import curses
        from agent_box.usage_config import Layout
        from agent_box.usage_display import CUSTOM

        enter = [*select("usage"), "\n"]
        save = ["\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        add = [curses.KEY_END, curses.KEY_UP, "\n"]
        create = []
        for number in range(1, 10):
            create.extend([*add, *f"Job {number}", "\n", *f"echo {number}", "\n"])
            if number == 9:
                create.append(curses.KEY_DOWN)
            create.append("\n")
        edited, screen = self.edit(Config(), [*enter, *create, *add, "?", "\x1b", *save])
        self.assertIn("Usage supports up to 9 named commands", "\n".join(screen.drawn))
        layout = Layout(edited.config.usage)
        keys = [key for key in layout.rows() if key in layout.commands]
        self.assertEqual(len(keys), 9)
        self.assertEqual([key for key in keys if layout.multiple(key)], [keys[-1]])
        self.assertFalse(any(layout.enabled(key) for key in keys))
        self.assertEqual([layout.color(key) for key in keys], list(CUSTOM.values()))
        self.assertEqual(layout.color(keys[-1]), "#927000")

        reset, _ = self.edit(edited.config, [
            *enter, curses.KEY_END, curses.KEY_UP, curses.KEY_UP, "\n", curses.KEY_DOWN, "\n",
            curses.KEY_HOME, "\n", "\x1b", *save,
        ])
        reloaded = Layout(reset.config.usage)
        self.assertEqual(reloaded.colors, {key: layout.colors[key] for key in keys[:-1]})
        self.assertEqual(reloaded.color(keys[-1]), CUSTOM["magenta"])

    def test_group_actions_keep_order_and_disabled_members(self):
        """Create from the first view, then add, edit, move and dissolve members through real menu paths."""
        import curses

        command = "command:builds"
        config = Config(usage={
            "enabled": ["claude", "codex", "agy"],
            "commands": {command: {"name": "Builds", "command": "echo private-fixture"}},
            "order": ["mcode", "codex", command, "claude", "agy", "agy-third-party"],
            "colors": {command: "#123456", "codex": "orange"},
        })
        enter = [*select("usage"), "\n"]
        save = ["\x1b", curses.KEY_END, curses.KEY_UP, "\n"]

        def pick(index):
            return [curses.KEY_HOME, *[curses.KEY_DOWN] * index, "\n"]

        new_group = [curses.KEY_END, "\n", *"Team", "\n"]
        kept, _ = self.edit(config, [*enter, *new_group, " ", "\x1b", *save])
        self.assertEqual(kept.config.usage, config.usage)
        grouped, _ = self.edit(config, [
            *enter, *new_group, curses.KEY_DOWN, " ", curses.KEY_DOWN, " ", "\n",
            "\n", curses.KEY_END, curses.KEY_UP, "\n", *pick(3), "\x1b", *save,
        ])
        initial = grouped.config.usage
        self.assertEqual(initial["groups"], {"Team": ["codex", command, "agy-third-party"]})
        self.assertEqual(initial["order"], ["mcode", "group:Team", "claude", "agy"])

        moved, screen = self.edit(grouped.config, [
            *enter, *pick(1), *pick(1), "\n", "\x1b",
            curses.KEY_LEFT, "\x1b", curses.KEY_RIGHT, *save,
        ])
        first = next(frame for frame in screen.frames if frame.startswith("Usage "))
        self.assertIn("[on] (3) Team · Codex, Builds, Antigravity third-party", first)
        self.assertNotIn("private-fixture", "\n".join(screen.drawn))
        self.assertEqual(moved.config.usage["groups"], {"Team": [command, "codex", "agy-third-party"]})
        self.assertEqual(moved.config.usage["order"], ["mcode", "claude", "group:Team", "agy"])

        standalone, _ = self.edit(moved.config, [
            *enter, *pick(2), *pick(0), *pick(2), *pick(0), "\x1b", *save,
        ])
        self.assertEqual(standalone.config.usage["groups"], {"Team": ["codex", "agy-third-party"]})
        self.assertEqual(standalone.config.usage["order"], ["mcode", "claude", "group:Team", command, "agy"])
        self.assertEqual(standalone.config.usage["commands"], moved.config.usage["commands"])

        # A grouped script switched to multiple values leaves its group by itself and says so.
        rotating, screen = self.edit(moved.config, [
            *enter, *pick(2), *pick(0), *pick(5), curses.KEY_DOWN, "\n", "\x1b", "\x1b", *save,
        ])
        self.assertIn("Left group Team", "\n".join(screen.drawn))
        self.assertEqual(rotating.config.usage["groups"], {"Team": ["codex", "agy-third-party"]})
        self.assertEqual(rotating.config.usage["commands"][command]["output"], "multi")

        dissolve = [*enter, *pick(2), curses.KEY_END, "\n"]
        kept, screen = self.edit(moved.config, [*dissolve, "\n", "\x1b", *save])
        self.assertIn("Dissolve Team?", "\n".join(screen.drawn))
        self.assertEqual(kept.config.usage, moved.config.usage)
        dissolved, _ = self.edit(moved.config, [*dissolve, curses.KEY_END, "\n", *save])
        layout = Config.from_dict(dissolved.config.to_dict()).usage
        self.assertNotIn("groups", layout)
        self.assertEqual(layout["order"], ["mcode", "claude", command, "codex", "agy-third-party", "agy"])
        self.assertEqual(layout["colors"], config.usage["colors"])
        self.assertTrue(layout["commands"][command]["enabled"])

    def test_group_choices_identify_colliding_indicators_in_a_narrow_menu(self):
        """Use help to tell the two Claude rows apart and select the script by its ID."""
        import curses

        script = "command:named-claude"
        wide = "command:wide"
        wide_start, wide_end = "共有" * 7 + "名", "共有" * 8 + "枠"
        command_text = "echo private-fixture"
        commands = {
            script: {"name": "Claude", "command": command_text},
            wide: {"name": wide_start + wide_end, "command": command_text},
        }
        order = ["claude", script, wide]
        enter = [*select("usage"), "\n"]
        help_keys = ["?", "\x1b"]
        inspect_choices = [*help_keys, curses.KEY_DOWN, *help_keys, curses.KEY_DOWN,
                           *help_keys, curses.KEY_UP]
        save = ["\x1b", curses.KEY_END, curses.KEY_UP, "\n"]

        def narrow_edit(config, keys):
            screen = Screen(keys, sizes=[(8, 40)])
            result, _ = self.edit(config, keys, screen=screen, probe_catalogs=False)
            self.assertNotIn(command_text, "\n".join(screen.drawn))
            return result.config.usage, screen

        def full_details(screen, title):
            frames = (frame.splitlines() for frame in screen.frames)
            return [[line.rstrip() for line in lines[2:4]] for lines in frames
                    if lines[0].rstrip() == title and "PgUp/PgDn: scroll" in lines[1]]

        created, create_screen = narrow_edit(Config(usage={"commands": commands, "order": order}), [
            *enter, *inspect_choices, curses.KEY_END, "\n", *"Team", "\n",
            *inspect_choices, " ", "\n", *save,
        ])
        self.assertEqual(created["groups"], {"Team": [script]})

        added, add_screen = narrow_edit(Config(usage={
            "commands": commands, "groups": {"Team": ["codex"]}, "order": ["group:Team", *order],
        }), [
            *enter, "\n", curses.KEY_END, curses.KEY_UP, "\n",
            *inspect_choices, "\n",
            curses.KEY_HOME, curses.KEY_DOWN, *help_keys, "\x1b", *save,
        ])
        self.assertEqual(added["groups"], {"Team": ["codex", script]})
        self.assertEqual(full_details(add_screen, "Rotation group Team"), [["Script · Claude", ""]])

        for screen, title in ((create_screen, "Usage"), (create_screen, "Members of Team"),
                              (add_screen, "Add member to Team")):
            with self.subTest(menu=title):
                frames = map(str.splitlines, screen.frames)
                inline = {lines[5].rstrip() for lines in frames
                          if lines[0].startswith(f"{title} ") and "? help" in lines[-1]}
                self.assertLessEqual({"Built-in · Claude", "Script · Claude"}, inline)
                details = full_details(screen, title)
                self.assertEqual([lines[0] for lines in details],
                                 ["Built-in · Claude", "Script · Claude", f"Script · {wide_start}"])
                self.assertEqual(details[-1][1], wide_end)

    def test_group_count_and_full_details_fit_the_minimum_terminal(self):
        """The count stays visible at 40 columns and help shows the name and both members."""
        for name_parts in (("Team usage with a very long name",), ("集計" * 9 + "表", "共有" * 6 + "枠")):
            name = "".join(name_parts)
            with self.subTest(name=name):
                config = Config(usage={
                    "enabled": ["codex"],
                    "groups": {name: ["codex", "claude"]},
                    "order": [f"group:{name}"],
                })
                keys = [*select("usage"), "\n", "?", "\x1b", "\x1b", "\x1b"]
                screen = Screen(keys, sizes=[(8, 40)])
                self.edit(config, keys, screen=screen, probe_catalogs=False)
                first = next(frame for frame in screen.frames if frame.startswith("Usage "))
                row = first.splitlines()[3]
                self.assertTrue(row.startswith("[on] (2) "), row)
                self.assertNotIn(name, row)
                help_frame = next(frame for frame in screen.frames if "PgUp/PgDn: scroll" in frame)
                detail = [line.rstrip() for line in help_frame.splitlines()[2:]]
                self.assertEqual(detail[:len(name_parts) + 2], [*name_parts, "[on] Codex", "[off] Claude"])

    def test_saved_token_is_not_drawn_when_opening_its_connection(self):
        import curses
        config = Config()
        config.tracker.connections["vikunja"] = TrackerConnection("https://example.invalid", "secret-token")
        _, screen = self.edit(config, [*select("tracker"), "\n", curses.KEY_DOWN, curses.KEY_DOWN, "\n", "\n",
                                       curses.KEY_DOWN, "\n", "\x1b", *["\x1b"] * 4])
        self.assertNotIn("secret-token", "\n".join(screen.drawn))
        self.assertIn("Access token: <configured>", screen.drawn)

    def test_the_tier_switch_is_toggled_and_saved_from_the_workflow_menu(self):
        """Use tiers sits beside the roles it affects, and saving it keeps the tier lists."""
        import curses
        prefix = [*select("workflow"), "\n", *select("use_tiers", ("workflow",)), " "]
        suffix = ["\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        config = Config()
        config.workflow.worker.tiers["2"] = [{"provider": "codex", "model": "gpt-5.5", "effort": "high",
                                              "speed": "inherit", "api_provider": ""}]
        cancelled, screen = self.edit(config, [*prefix, *["\x1b"] * 2])
        self.assertIsNone(cancelled)
        self.assertFalse(config.workflow.use_tiers)
        self.assertTrue(any("Use tiers" in line for line in screen.drawn))
        result, _ = self.edit(config, [*prefix, *suffix])
        self.assertTrue(result.config.workflow.use_tiers)
        self.assertEqual(result.config.workflow.worker.tiers["2"][0]["model"], "gpt-5.5")

    def test_every_generated_section_and_field_has_specific_help(self):
        data = Config().to_dict()
        data.pop("version")
        for provider in ("vikunja", "jira", "github"):
            data["tracker"]["connections"].setdefault(provider, {"url": "", "token": ""})

        def check(value, path=()):
            if not isinstance(value, dict):
                return
            for key, child in value.items():
                full = (*path, key)
                self.assertTrue(config_menu.help_for(full), ".".join(full))
                check(child, full)

        check(data)
        self.assertEqual(set(config_menu.ACTION_HELP), {"save", "cancel", "preset"})

    def test_reserve_editor_saves_an_edited_percentage(self):
        """The reserve must be editable from the Roles group without touching the original configuration."""
        import curses
        config = Config()
        result, _ = self.edit(config, [*select("workflow"), "\n", *select("reserve_percent", ("workflow",)),
                                       "\n", "\x15", *"7", "\n", "\x1b",
                                       curses.KEY_END, curses.KEY_UP, "\n"])
        self.assertEqual(result.config.workflow.reserve_percent, 7)
        self.assertEqual(config.workflow.reserve_percent, 5)

    def test_invalid_reserve_keeps_the_menu_open_without_saving(self):
        """The menu must refuse out-of-range or nonfinite reserves before returning a save."""
        import curses
        for text in ("-1", "100"):
            with self.subTest(text=text):
                config = Config()
                result, screen = self.edit(config, [*select("workflow"), "\n", *select("reserve_percent", ("workflow",)),
                                                    "\n", "\x15", *text, "\n", "\x1b",
                                                    curses.KEY_END, curses.KEY_UP, "\n", "\x1b"])
                self.assertIsNone(result)
                self.assertEqual(config.workflow.reserve_percent, 5)
                self.assertIn("workflow.reserve_percent must be a whole number from 0 through 99", " ".join(screen.drawn))

    def test_balance_editor_selects_mode_and_saves_json_vendor_weights(self):
        """The Roles menu must edit the map as one value, including names that are not preset fields."""
        import curses
        config = Config()
        path = ("workflow", "balance")
        result, _ = self.edit(config, [*select("workflow"), "\n", *select("balance", ("workflow",)), "\n",
                                       *select("mode", path), " ", *select("weights", path), "\n", "\x15",
                                       *'{"claude": 3, "codex": 1}', "\n", "\x1b", "\x1b",
                                       curses.KEY_END, curses.KEY_UP, "\n"])
        self.assertEqual(result.config.workflow.to_dict()["balance"], {
            "mode": "weighted", "weights": {"claude": 3, "codex": 1}})
        self.assertEqual(config.workflow.to_dict()["balance"], {"mode": "off", "weights": {}})

    def test_invalid_balance_weights_keep_the_menu_open(self):
        """Unknown vendors and invalid allocations cannot be saved through the JSON editor."""
        import curses
        path = ("workflow", "balance")
        for value, expected in (('{"unknown": 1}', "unknown vendor"), ('{"codex": -1}', "nonnegative whole number"),
                                ('{"codex": 0}', "positive weight")):
            with self.subTest(value=value):
                result, screen = self.edit(Config(), [*select("workflow"), "\n", *select("balance", ("workflow",)), "\n",
                    *select("mode", path), " ", *select("weights", path), "\n", "\x15", *value, "\n",
                    "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n", "\x1b"])
                self.assertIsNone(result)
                self.assertIn(expected, " ".join(screen.drawn))

    def test_editor_inserts_and_deletes_at_the_visible_cursor(self):
        import curses
        config = Config()
        config.host.notifications.telegram_chat_id = "abcd"
        keys = [*select("host"), "\n", *select("notifications", ("host",)), "\n", curses.KEY_DOWN, curses.KEY_DOWN, "\n",
                curses.KEY_HOME, "X", curses.KEY_RIGHT, curses.KEY_DC,
                curses.KEY_END, curses.KEY_LEFT, curses.KEY_BACKSPACE, "\n",
                "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, screen = self.edit(config, keys)
        self.assertEqual(result.config.host.notifications.telegram_chat_id, "Xad")
        self.assertIn((3, len("Value: [ ")), screen.cursor)

    def test_secret_editor_masks_the_value_and_escape_restores_it(self):
        """A Telegram token and pasted replacement stay private when editing is cancelled."""
        import curses
        config = Config()
        config.host.notifications.telegram_token = "do-not-draw-this"
        result, screen = self.edit(config, [*select("host"), "\n", *select("notifications", ("host",)), "\n", curses.KEY_DOWN,
                                            "\n", "\x15", *"do-not-draw-paste", "\x1b",
                                            "\x1b", "\x1b", "\x1b"])
        self.assertIsNone(result)
        drawn = "\n".join(screen.drawn)
        self.assertNotIn("do-not-draw-this", drawn)
        self.assertNotIn("do-not-draw-paste", drawn)
        self.assertEqual(config.host.notifications.telegram_token, "do-not-draw-this")

    def test_proxy_endpoint_editor_masks_every_edit_and_rejects_pasted_credentials(self):
        """Hide the proxy URL throughout editing and show accepted ordinary URLs in the summary."""
        import curses
        config = Config()
        endpoint = 'http://visible.example:8082'
        updated = 'http://new-proxy.example:8080'
        config.agents.proxy.url = endpoint
        open_proxy = [*select('agents'), '\n', *select('proxy', ('agents',)), '\n']
        open_url = [*select('url', ('agents', 'proxy')), '\n']
        for pasted in ('http://some-user:secret-paste', 'http://some-user:secret-paste@proxy.example'):
            with self.subTest(pasted=pasted):
                edited, screen = self.edit(config, [*open_proxy, *open_url, '\x15', *pasted, '\n', '\n',
                                                    '\x15', *updated, '\n',
                                                    '\x1b', '\x1b', curses.KEY_END, curses.KEY_UP, '\n'])
                drawn = '\n'.join(screen.drawn)
                fields = [frame.splitlines()[3] for frame in screen.frames if frame.startswith("Edit ")]
                for field in fields:
                    self.assertRegex(field, r"^Value: \[ [*]* +\] *$")
                self.assertIn('*' * len(endpoint), fields[0])
                self.assertEqual(fields[len(pasted) + 2], fields[0])
                self.assertIn('*' * len(updated), fields[-1])
                self.assertNotIn('secret-paste', drawn)
                self.assertNotIn('some-user', drawn)
                self.assertIn('Agent HTTP proxy needs an http://host[:port] URL.', drawn)
                summaries = '\n'.join(frame for frame in screen.frames if not frame.startswith("Edit "))
                self.assertIn(endpoint, summaries)
                self.assertIn(updated, summaries)
                self.assertEqual(edited.config.agents.proxy.url, updated)

    def test_proxy_credentials_have_distinct_editor_visibility(self):
        """Edit the username in the clear while keeping the summary and password masked."""
        import curses
        config = Config()
        config.agents.proxy.username = "private-account"
        config.agents.proxy.password = "private-password"
        open_proxy = [*select('agents'), '\n', *select('proxy', ('agents',)), '\n']
        open_username = [*select('username', ('agents', 'proxy')), '\n']
        open_password = [*select('password', ('agents', 'proxy')), '\n']
        edited, screen = self.edit(config, [*open_proxy, *open_username, "Z", "\n",
                                            *open_password, "\x1b",
                                            "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"])
        username = "private-accountZ"
        self.assertEqual(edited.config.agents.proxy.username, username)
        self.assertEqual(edited.config.agents.proxy.password, "private-password")
        self.assertNotIn("private-password", "\n".join(screen.drawn))
        self.assertTrue(any(username in frame for frame in screen.frames if frame.startswith("Edit ")))
        self.assertFalse(any("private-account" in frame for frame in screen.frames if not frame.startswith("Edit ")))

    def test_environment_values_are_visible_and_malformed_names_are_refused_while_editing(self):
        """env.set and env.forward hold no secrets by design.

        Masking them hid the pre-filled JSON that blind typing then corrupted,
        and a name that saving drops must not be reported as a draft change.
        """
        import curses
        config = Config()
        config.box.env.set = {"TZ": "UTC"}
        open_set = [*select("box"), "\n", *select("env", ("box",)), "\n", *select("set", ("box", "env")), "\n"]
        save = ["\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, screen = self.edit(config, [*open_set, curses.KEY_LEFT, *', "LANG": "C"', "\n", *save])
        self.assertEqual(result.config.box.env.set, {"TZ": "UTC", "LANG": "C"})
        self.assertTrue(any(line.startswith("Set") and '{"TZ": "UTC"}' in line for line in screen.drawn))
        self.assertTrue(any(line.startswith('{"TZ": "UTC"}') for line in screen.drawn), "editor field is masked")

        refused, screen = self.edit(config, [*open_set, "\x15", *'{"my-var": "x"}', "\n", *save])
        self.assertEqual(refused.config.box.env.set, {"TZ": "UTC"})
        self.assertTrue(any(line.startswith('Not saved: "my-var"') for line in screen.drawn))

        open_forward = [*select("box"), "\n", *select("env", ("box",)), "\n", *select("forward", ("box", "env")), "\n"]
        refused, screen = self.edit(config, [*open_forward, "\x15", *'["TOKEN", "1BAD"]', "\n", *save])
        self.assertEqual(refused.config.box.env.forward, [])
        self.assertTrue(any(line.startswith('Not saved: "1BAD"') for line in screen.drawn))

    def test_default_terminal_colors_and_short_escape_delay_are_restored(self):
        import curses
        with patch.object(curses, "use_default_colors") as colors, \
             patch.object(curses, "get_escdelay", return_value=1000), \
             patch.object(curses, "set_escdelay") as delay:
            result, _ = self.edit(Config(), ["\x1b"])
        self.assertIsNone(result)
        colors.assert_called_once_with()
        self.assertEqual(delay.call_args_list[0].args, (25,))
        self.assertEqual(delay.call_args_list[-1].args, (1000,))

    def test_small_terminal_recovers_after_resize_and_full_help_scrolls(self):
        import curses
        screen = Screen([curses.KEY_RESIZE, "?", curses.KEY_DOWN, "\x1b", "\x1b"],
                        sizes=[(7, 39), (8, 40), (8, 40), (8, 40)])
        with patch.object(config_menu.sys.stdin, "isatty", return_value=True), \
             patch.object(config_menu.sys.stdout, "isatty", return_value=True), \
             patch.object(curses, "wrapper", side_effect=lambda callback: callback(screen)), \
             patch.object(curses, "curs_set"), \
             patch.object(config_menu, "load_model_catalogs", return_value=BUNDLED_MODELS):
            self.assertIsNone(config_menu.edit(Config()))
        self.assertIn("Resize terminal to at least 40 columns x 8 rows (Esc: back)", screen.drawn)
        self.assertIn("Help: " + config_menu.menu_keys(Config().to_dict())[0], screen.drawn)

    def test_candidate_list_adds_edits_reorders_and_removes_in_the_draft(self):
        """One editor serves every role list; cancelling the menu keeps the input untouched."""
        import curses
        config = Config()
        opened = [*select("workflow"), "\n", *select("scout", ("workflow",)), "\n", *select("models", ("workflow", "scout")), "\n"]
        claude_suggestion = len(BUNDLED_MODELS["codex"])  # suggestions list every Codex model before Claude's
        keys = [*opened,
                "\n", curses.KEY_HOME, *[curses.KEY_DOWN] * (len(AGENT_PROVIDERS) + claude_suggestion), "\n",   # add the first Claude suggestion
                curses.KEY_END, "\n", curses.KEY_HOME, "\n", *"gpt-6-astra", "\n",       # add a custom Codex model
                curses.KEY_HOME, curses.KEY_DOWN, curses.KEY_LEFT,                       # move it up in the list
                "\n", curses.KEY_DOWN, "\n", curses.KEY_HOME, *[curses.KEY_DOWN] * 3, "\n",  # effort high
                "\n", *[curses.KEY_DOWN] * 2, "\n", curses.KEY_END, "\n",                    # speed fast
                "\x1b"]
        cancelled, _ = self.edit(config, [*keys, "\x1b", "\x1b", "\x1b"])
        self.assertIsNone(cancelled)
        self.assertEqual(config.workflow.scout.models, [])
        result, screen = self.edit(config, [*keys, "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"])
        self.assertEqual(result.config.workflow.scout.models, [
            {"provider": "codex", "model": "gpt-6-astra", "effort": "high", "speed": "fast", "api_provider": ""},
            {"provider": "claude", "model": BUNDLED_MODELS["claude"][0], "effort": "medium", "speed": "inherit", "api_provider": ""}])
        self.assertTrue(any(line.lstrip().startswith("Models") and "codex:gpt-6-astra:high speed=fast" in line for line in screen.drawn))
        self.assertEqual(result.config.workflow.worker, config.workflow.worker)
        removed, _ = self.edit(result.config, [*opened, curses.KEY_HOME, "\n", curses.KEY_END, "\n", "\x1b",
                                               "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"])
        self.assertEqual([spec["model"] for spec in removed.config.workflow.scout.models], [BUNDLED_MODELS["claude"][0]])

    def test_final_review_switch_suggests_second_and_reordering_keeps_the_selection(self):
        """The checkbox and list select a durable candidate instead of interpreting its rank at launch."""
        import curses
        from agent_box.config import model_entry
        config = Config()
        first = model_entry({"provider": "claude", "model": "quick", "effort": "medium"})
        second = model_entry({"provider": "codex", "model": "thorough", "effort": "high"})
        config.workflow.review.models = [first, second]
        path = ("workflow", "review")
        opened = [*select("workflow"), "\n", *select("review", ("workflow",)), "\n"]
        saving = ["\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        result, _ = self.edit(config, [*opened, *select("final_review", path), " ", *saving])
        self.assertTrue(result.config.workflow.review.final_review)
        self.assertEqual(result.config.workflow.review.final_reviewer, second)
        self.assertFalse(config.workflow.review.final_review)
        edit_list = [*opened, *select("models", path), "\n"]
        moved, screen = self.edit(result.config, [*edit_list, curses.KEY_DOWN, curses.KEY_LEFT, "\x1b", *saving])
        self.assertEqual(moved.config.workflow.review.models, [second, first])
        self.assertEqual(moved.config.workflow.review.final_reviewer, second)
        self.assertTrue(any("[Final]" in line and "thorough" in line for line in screen.drawn))
        changed, _ = self.edit(moved.config, [*edit_list, curses.KEY_DOWN, "\n", curses.KEY_END, "\n",
                                              "\x1b", *saving])
        self.assertEqual(changed.config.workflow.review.final_reviewer, first)

    def test_candidate_arrows_reorder_both_ways_and_keep_edges_and_add_row_safe(self):
        """Left and Right reorder candidates in place without leaving the list or marking edge no-ops as edits."""
        import curses
        from agent_box.config import model_entry

        first = model_entry({"provider": "claude", "model": "first", "effort": "medium"})
        second = model_entry({"provider": "codex", "model": "second", "effort": "high"})
        third = model_entry({"provider": "mcode", "model": "minimax/MiniMax-M4", "effort": "default"})
        config = Config()
        config.workflow.worker.models = [first, second, third]
        opened = [*select("workflow"), "\n", *select("worker", ("workflow",)), "\n",
                  *select("models", ("workflow", "worker")), "\n"]
        save = ["\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]

        # Move right twice, then left once; the cursor follows the moved item on each press.
        reordered, _ = self.edit(config, [
            *opened, curses.KEY_RIGHT, curses.KEY_RIGHT, curses.KEY_LEFT, "\x1b", *save,
        ])
        self.assertEqual(reordered.config.workflow.worker.models, [second, first, third])

        # Reordering in a project draft records the override even when leaving with Esc.
        project_moved, _ = self.edit(config, [*opened, curses.KEY_RIGHT, "\x1b", *save], project={})
        self.assertEqual(project_moved.project["workflow"]["worker"]["models"], [second, first, third])

        # Edge presses and Left/Right on Add model stay in the list and leave the draft untouched.
        untouched, screen = self.edit(config, [
            *opened,
            curses.KEY_LEFT,                         # top edge: no-op
            curses.KEY_DOWN, curses.KEY_DOWN,
            curses.KEY_RIGHT,                        # bottom edge: no-op
            curses.KEY_END, curses.KEY_LEFT, curses.KEY_RIGHT,  # Add model: stays in list
            curses.KEY_HOME, "\n",                   # still in candidate list; open candidate 1
            curses.KEY_LEFT,                         # item submenu keeps Left as back
            "\x1b", *save,
        ], project={})
        self.assertEqual(untouched.project, {})
        self.assertFalse(any("Draft updated; save to keep changes" in frame for frame in screen.frames))
        item_frames = [frame for frame in screen.frames if frame.startswith("Workflow / Workers / Models / 1 ")]
        self.assertTrue(item_frames)
        for removed_action in ("Move up", "Move down"):
            self.assertFalse(any(removed_action in frame for frame in item_frames))

        # Left on Add model in an empty list also stays in the list.
        empty_screen = Screen([*opened, curses.KEY_LEFT, "?", "\x1b", "\x1b", "\x1b", "\x1b", "\x1b"])
        self.edit(Config(), [], screen=empty_screen)
        self.assertTrue(any("Append a candidate." in frame and "PgUp/PgDn: scroll" in frame
                            for frame in empty_screen.frames))

    def test_usage_arrows_skip_disabled_rows_explain_refused_moves_and_stay_in_list(self):
        """Usage arrows reorder enabled items and group members, explain blocked moves, and keep Left in the list."""
        import curses

        disabled_script = "command:off"
        config = Config(usage={
            "enabled": ["claude", "codex", "agy"],
            "commands": {disabled_script: {"name": "OffScript", "command": "echo off"}},
            "groups": {"Active": ["codex", "mcode", "agy"], "Paused": ["agy-third-party"]},
            "order": ["claude", disabled_script, "group:Active", "group:Paused"],
        })
        enter = [*select("usage"), "\n"]
        save = ["\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        keys = [
            *enter,
            curses.KEY_LEFT,                         # first enabled row cannot move earlier
            curses.KEY_RIGHT,                        # skips disabled script to swap with Active; clears notice
            curses.KEY_RIGHT,                        # Paused is disabled, so no later enabled neighbor
            curses.KEY_DOWN,                         # move to Paused; clears notice
            curses.KEY_LEFT,                         # disabled group explains why it cannot move
            curses.KEY_UP, curses.KEY_UP,            # move to OffScript; clears notice
            curses.KEY_RIGHT,                        # disabled indicator explains why it cannot move
            curses.KEY_END, curses.KEY_LEFT,         # + Add rotation group stays in Usage
            curses.KEY_UP, curses.KEY_LEFT,          # + Add indicator stays in Usage
            curses.KEY_HOME, "\n",                   # open Active (now at index 0)
            curses.KEY_LEFT,                         # first enabled member cannot move earlier
            curses.KEY_RIGHT,                        # skips disabled mcode to swap with agy; clears notice
            curses.KEY_UP, curses.KEY_LEFT,          # disabled member mcode explains why it cannot move
            curses.KEY_END, curses.KEY_LEFT,         # Dissolve group stays in group menu
            curses.KEY_UP, curses.KEY_LEFT,          # Add member stays in group menu
            curses.KEY_HOME, "\n",                   # open member agy
            curses.KEY_LEFT,                         # indicator menu keeps Left as back
            "\x1b", *save,
        ]
        result, screen = self.edit(config, keys, probe_catalogs=False)
        self.assertEqual(result.config.usage["order"], ["group:Active", disabled_script, "claude", "group:Paused"])
        self.assertEqual(result.config.usage["groups"]["Active"], ["agy", "mcode", "codex"])

        usage_frames = [frame for frame in screen.frames if frame.startswith("Usage ")]
        # Verify refusal notices appear and clear after a successful move or cursor movement.
        self.assertIn("No enabled neighbor in that direction", usage_frames[1])
        self.assertNotIn("No enabled neighbor in that direction", usage_frames[2])
        self.assertIn("No enabled neighbor in that direction", usage_frames[3])
        self.assertNotIn("No enabled neighbor in that direction", usage_frames[4])
        self.assertIn("Enable a member to move this group", usage_frames[5])
        self.assertNotIn("Enable a member to move this group", usage_frames[6])
        self.assertIn("Enable this indicator to move it", usage_frames[8])

        group_frames = [frame for frame in screen.frames if frame.startswith("Rotation group Active ")]
        self.assertIn("No enabled neighbor in that direction", group_frames[1])
        self.assertNotIn("No enabled neighbor in that direction", group_frames[2])
        self.assertIn("Enable this indicator to move it", group_frames[4])
        for removed_action in ("Move group up", "Move group down"):
            self.assertFalse(any(removed_action in frame for frame in group_frames))

        indicator_frames = [frame for frame in screen.frames if frame.startswith("Antigravity Gemini ")]
        self.assertTrue(indicator_frames)
        for removed_action in ("Move up", "Move down"):
            self.assertFalse(any(removed_action in frame for frame in indicator_frames))

    def test_reorderable_lists_show_arrow_hint_at_minimum_width_and_other_lists_keep_left_as_back(self):
        """The arrow hint fits at 40 columns only on reorderable lists; other choice screens keep Left as back."""
        import curses

        config = Config(usage={
            "enabled": ["claude", "codex"],
            "groups": {"Team": ["claude", "codex"]},
            "order": ["group:Team"],
        })
        keys = [
            *select("workflow"), "\n", *select("worker", ("workflow",)), "\n",
            *select("models", ("workflow", "worker")), "\n", "\x1b", "\x1b", "\x1b",
            *select("usage"), "\n", "\n", "\x1b", "\x1b",
            *select("agents"), "\n", *select("default", ("agents",)), "\n",
            curses.KEY_LEFT,                         # ordinary choice list leaves on Left
            "\x1b", "\x1b",
        ]
        screen = Screen(keys, sizes=[(8, 40)])
        self.edit(config, [], screen=screen, probe_catalogs=False)

        for prefix in ("Workflow / Workers / Models ", "Usage ", "Rotation group Team "):
            with self.subTest(screen=prefix):
                frame = next(frame for frame in screen.frames if frame.startswith(prefix))
                bottom = frame.splitlines()[-1]
                for token in ("Enter open", "←→ order", "? help", "Esc back"):
                    self.assertIn(token, bottom)

        default_frame = next(frame for frame in screen.frames if frame.startswith("agents.default "))
        self.assertNotIn("←→ order", default_frame.splitlines()[-1])
        after_default = screen.frames[screen.frames.index(default_frame) + 1]
        self.assertTrue(after_default.startswith("agent-box config / Agents "))

    def test_resetting_the_models_list_requires_a_remaining_final_candidate(self):
        """Reset must not leave an unlisted reviewer active or remove a choice still listed in a tier."""
        import curses
        from agent_box.config import model_entry
        config = Config()
        final = model_entry({"provider": "codex", "model": "thorough", "effort": "high"})
        settings = config.workflow.review
        settings.final_review = True
        settings.final_reviewer = final.copy()
        settings.models = [final]
        path = ("workflow", "review")
        reset = [*select("workflow"), "\n", *select("review", ("workflow",)), "\n",
                 *select("models", path), "r", "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        refused, screen = self.edit(config, [*reset, "\x1b"])
        self.assertIsNone(refused)
        self.assertIn("choose a candidate in the global reviewer lists", " ".join(screen.drawn))
        settings.tiers["2"] = [final]
        saved, _ = self.edit(config, reset)
        self.assertEqual(saved.config.workflow.review.models, [])
        self.assertEqual(saved.config.workflow.review.final_reviewer, final)

    def test_removing_one_copy_keeps_the_selected_reviewer_in_another_list(self):
        """A candidate's identity survives removal from a single tier or ordinary list."""
        import curses
        from agent_box.config import model_entry
        config = Config()
        final = model_entry({"provider": "codex", "model": "thorough", "effort": "high"})
        settings = config.workflow.review
        settings.final_review = True
        settings.final_reviewer = final.copy()
        settings.models = [final]
        settings.tiers["2"] = [final]
        keys = [*select("workflow"), "\n", *select("review", ("workflow",)), "\n",
                *select("models", ("workflow", "review")), "\n", "\n",
                curses.KEY_END, curses.KEY_UP, "\n", "\x1b", "\x1b", "\x1b",
                curses.KEY_END, curses.KEY_UP, "\n", "\x1b"]
        saved, _ = self.edit(config, keys)
        self.assertIsNotNone(saved)
        self.assertEqual(saved.config.workflow.review.models, [])
        self.assertEqual(saved.config.workflow.review.final_reviewer, final)

    def test_scout_speed_selects_standard_inherit_and_can_cancel(self):
        """All speeds can be saved for a new model ID and cancellation preserves the candidate."""
        import curses
        config = Config()
        config.workflow.scout.models = [{"provider": "codex", "model": "gpt-6.3-astra", "effort": "xhigh",
                                         "speed": "fast", "api_provider": ""}]
        opened = [*select("workflow"), "\n", *select("scout", ("workflow",)), "\n",
                  *select("models", ("workflow", "scout")), "\n", "\n",
                  curses.KEY_DOWN, curses.KEY_DOWN, "\n"]
        saved = ["\x1b", "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        for choice, speed in (([curses.KEY_HOME, curses.KEY_DOWN, "\n"], "standard"),
                              ([curses.KEY_HOME, "\n"], "inherit"), (["\x1b"], "fast")):
            with self.subTest(speed=speed):
                result, _ = self.edit(config, [*opened, *choice, *saved])
                self.assertEqual(result.config.workflow.scout.models[0]["speed"], speed)
                self.assertEqual(config.workflow.scout.models[0]["speed"], "fast")

    def test_every_candidate_offers_all_speeds(self):
        """Keep the draft editable even when a CLI cannot send an explicit speed."""
        import curses
        opened = [*select("workflow"), "\n", *select("scout", ("workflow",)), "\n",
                  *select("models", ("workflow", "scout")), "\n", "\n", curses.KEY_DOWN, curses.KEY_DOWN, "\n"]
        for provider, model, api in (
            ("mcode", "minimax/MiniMax-M4", ""),
            ("agy", "gemini-4-neon-low", ""),
            ("freehand", "role-model", ""),
            ("codex", "gpt-6-astra", "lab"),
            ("claude", "some-model", "lab"),
        ):
            with self.subTest(provider=provider):
                config = Config()
                config.workflow.scout.models = [dict(provider=provider, model=model, api_provider=api,
                                                     effort="default", speed="inherit")]
                _, screen = self.edit(config, [*opened, *["\x1b"] * 5])
                speed_frame = next(frame for frame in screen.frames if "/ speed" in frame.splitlines()[0])
                rows = {line.partition("|")[0].strip() for line in speed_frame.splitlines()}
                self.assertTrue(set(config_menu.SPEED_HELP) <= rows)

    def test_switching_to_minimax_preserves_explicit_speed(self):
        """Changing the CLI must not silently change speed."""
        import curses
        opened = [*select("workflow"), "\n", *select("scout", ("workflow",)), "\n",
                  *select("models", ("workflow", "scout")), "\n", "\n", "\n"]
        save = ["\x1b", "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n", "\x1b"]
        for speed in ("standard", "fast"):
            with self.subTest(speed=speed):
                config = Config()
                config.workflow.scout.models = [dict(provider="codex", model="gpt-6-astra", api_provider="",
                                                     effort="default", speed=speed)]
                model = "minimax/MiniMax-M4"
                result, _ = self.edit(config, [*opened, *model, "\n", *save])
                self.assertIsNotNone(result)
                self.assertEqual(result.config.workflow.scout.models[0],
                                 dict(provider="mcode", model=model, api_provider="", effort="default", speed=speed))

    def test_switching_a_tier_final_reviewer_to_builtin_agy_resets_inherited_effort(self):
        """A changed Antigravity model uses its default and remains the selected final reviewer."""
        import curses
        path = ("workflow", "review", "tiers")
        opened = [*select("workflow"), "\n", *select("review", path[:1]), "\n",
                  *select("tiers", path[:2]), "\n", curses.KEY_DOWN, "\n", "\n", "\n"]
        save = [*["\x1b"] * 4, curses.KEY_END, curses.KEY_UP, "\n"]
        catalogs = {**BUNDLED_MODELS, "agy": {"gemini-4-neon": ("low",), "gemini-custom": (), "gemini-next": ()}}
        codex = dict(provider="codex", model="gpt-6-astra", api_provider="", effort="high", speed="inherit")
        agy = dict(codex, provider="agy", model="gemini-4-neon")
        explicit = dict(agy, model="gemini-custom")
        for starting, picker_keys, expected in (
            (codex, [*"gemini-4-neon", "\n"], dict(agy, effort="default")),
            (explicit, [*"gemini-next", "\n"], dict(explicit, model="gemini-next", effort="default")),
            (explicit, ["\n"], explicit),
            (explicit, ["\x1b"], explicit),
        ):
            with self.subTest(starting=starting, picker_keys=picker_keys):
                config = Config()
                review = config.workflow.review
                review.tiers["2"] = [starting.copy()]
                review.final_review = True
                review.final_reviewer = starting.copy()
                result, _ = self.edit(config, [*opened, *picker_keys, *save], catalogs=catalogs)
                saved = result.config.workflow.review
                self.assertEqual(saved.tiers["2"], [expected])
                self.assertEqual(saved.final_reviewer, expected)
                self.assertEqual(review.final_reviewer, starting)

    def test_agy_effort_choices_follow_listed_levels(self):
        """Antigravity rejects a level its catalog rules out. Without that knowledge every level stays open."""
        tree = Config().to_dict()
        all_levels = tuple(AGENT_EFFORTS["agy"])
        catalog = {"agy": {"gemini-4-neon": ("low", "high"), "product-max": ()}}
        for label, model, effort, catalogs, expected in (
            ("grouped", "gemini-4-neon", "default", catalog, ("default", "low", "high")),
            ("saved level is refused", "gemini-4-neon", "max", catalog, ("default", "low", "high")),
            ("saved grouped ID", "gemini-4-neon-low", "default", {"agy": {"gemini-4-neon": ("low", "high")}},
             ("default", "low")),
            ("saved ID refuses its saved effort", "gemini-4-neon-low", "high",
             {"agy": {"gemini-4-neon": ("low", "high")}}, ("default", "low")),
            ("name only looks like a level", "product-max", "default", catalog, all_levels),
            ("alias owns the plain ID", "gemini-4-neon-low", "default", {"agy": {"gemini-4-neon-low": ("low",)}},
             ("default", "low")),
            ("unknown ID", "manual", "high", catalog, all_levels),
            ("unknown encoded ID", "manual-low", "default", catalog, all_levels),
            ("empty catalog", "gemini-4-neon-low", "default", {}, all_levels),
            ("empty provider catalog", "gemini-4-neon", "default", {"agy": {}}, all_levels),
            ("unreadable levels", "gemini-4-neon", "default", {"agy": ()}, all_levels),
        ):
            spec = {"provider": "agy", "api_provider": "", "model": model, "effort": effort}
            with self.subTest(label=label):
                self.assertEqual(config_menu.candidate_efforts(spec, tree, catalogs), expected)

    def test_agy_saved_level_effort_submenu_loads_catalog_once_before_picker(self):
        """Opening Effort first still restricts refused levels from one lazy catalog probe."""
        import curses
        config = Config()
        config.workflow.scout.models = [dict(provider="agy", model="gemini-4-neon-low", api_provider="",
                                             effort="default", speed="inherit")]
        catalogs = {**BUNDLED_MODELS, "agy": {"gemini-4-neon": ("low", "high")}}
        opened = [*select("workflow"), "\n", *select("scout", ("workflow",)), "\n",
                  *select("models", ("workflow", "scout")), "\n", "\n",
                  curses.KEY_DOWN, "\n"]
        _, screen = self.edit(config, [*opened, *["\x1b"] * 5], catalogs=catalogs)
        effort = next(frame for frame in screen.frames if "/ effort" in frame.splitlines()[0])
        available = {line.partition("|")[0].strip() for line in effort.splitlines()} & set(config_menu.EFFORT_HELP)
        self.assertEqual(available, {"default", "low"})

    def test_agy_picker_groups_levels_and_saves_a_plain_model_with_chosen_effort(self):
        """A managed scout must receive one plain Antigravity ID and the catalog level chosen in the menu."""
        import curses
        config = Config()
        catalogs = {**BUNDLED_MODELS, "agy": {"gemini-4-neon": ("low", "high"),
                                              "claude-opus-5-5": ("low",)}}
        keys = [*select("workflow"), "\n", *select("scout", ("workflow",)), "\n",
                *select("models", ("workflow", "scout")), "\n",
                "\n", *"gemini-4-neon", "\n",
                "\n", curses.KEY_DOWN, "\n",
                curses.KEY_END, "\n",
                "\x1b", "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n", "\x1b"]
        result, screen = self.edit(config, keys, catalogs=catalogs)
        self.assertEqual(result.config.workflow.scout.models,
                         [dict(provider="agy", model="gemini-4-neon", api_provider="",
                               effort="high", speed="inherit")])
        frames = [" ".join(frame.split()) for frame in screen.frames]
        self.assertTrue(any("gemini-4-neon [agy]" in frame for frame in frames))
        self.assertFalse(any("gemini-4-neon-low [agy]" in frame for frame in frames))
        effort = next(frame for frame in screen.frames if "/ effort" in frame.splitlines()[0])
        available = {line.partition("|")[0].strip() for line in effort.splitlines()} & set(config_menu.EFFORT_HELP)
        self.assertEqual(available, {"default", "low", "high"})

    def test_switching_agy_model_keeps_only_a_level_the_new_model_lists(self):
        """A model switch must preserve a compatible effort and reset one the new model refuses."""
        import curses
        catalogs = {**BUNDLED_MODELS, "agy": {"gemini-4-neon": ("low", "high"),
                                              "gemini-4-carbon": ("low",)}}
        opened = [*select("workflow"), "\n", *select("scout", ("workflow",)), "\n",
                  *select("models", ("workflow", "scout")), "\n", "\n", "\n"]
        save = [*["\x1b"] * 3, curses.KEY_END, curses.KEY_UP, "\n", "\x1b"]
        for starting, chosen, expected in (
            ("gemini-4-neon", "gemini-4-carbon", "default"),
            ("gemini-4-carbon", "gemini-4-neon", "high"),
        ):
            config = Config()
            config.workflow.scout.models = [dict(provider="agy", model=starting, api_provider="",
                                                 effort="high", speed="inherit")]
            with self.subTest(starting=starting, chosen=chosen):
                result, _ = self.edit(config, [*opened, *chosen, "\n", *save], catalogs=catalogs)
                self.assertEqual(result.config.workflow.scout.models,
                                 [dict(provider="agy", model=chosen, api_provider="",
                                       effort=expected, speed="inherit")])

    def test_switching_candidate_keeps_only_compatible_effort(self):
        """Switching CLI or API preserves an effort only when the destination supports it."""
        import curses
        opened = [*select("workflow"), "\n", *select("scout", ("workflow",)), "\n",
                  *select("models", ("workflow", "scout")), "\n", "\n", "\n"]
        save = [*["\x1b"] * 3, curses.KEY_END, curses.KEY_UP, "\n", "\x1b"]
        catalogs = {**BUNDLED_MODELS, "claude": ("opus",)}
        config = Config.from_dict({"agents": {"external_apis": {"lab": {
            "enabled": True, "api_key": "fixture",
            "codex": {"url": "https://api.example.invalid/v1"},
            "agy": {"url": "https://api.example.invalid/gemini"},
            "models": {"gpt-6-astra": {"supported_efforts": ["low"]},
                       "gemini-test": {"supported_efforts": ["high"]}},
        }}}})
        for provider, api, model, inherited, expected in (
            ("claude", "", "opus", "ultra", "default"),
            ("claude", "", "opus", "high", "high"),
            ("mcode", "", "minimax/MiniMax-M3", "high", "default"),
            ("codex", "lab", "gpt-6-astra", "high", "default"),
            ("agy", "lab", "gemini-test", "high", "high"),
        ):
            with self.subTest(provider=provider, api=api, inherited=inherited):
                config.workflow.scout.models = [dict(provider="codex", model="gpt-6-astra", api_provider="",
                                                     effort=inherited, speed="inherit")]
                search = f"[{provider}@{api}: {model}]" if api else f"{model} [{provider}]"
                result, _ = self.edit(config, [*opened, *search, "\n", *save], catalogs=catalogs)
                self.assertIsNotNone(result)
                self.assertEqual(result.config.workflow.scout.models,
                                 [dict(provider=provider, model=model, api_provider=api,
                                       effort=expected, speed="inherit")])

    def test_picker_offers_all_clis_keeps_an_unknown_current_model_and_refreshes_catalogs_once(self):
        """Any CLI's model may serve any role, so a Codex list offers Claude models too."""
        import curses
        catalogs = {cli: ("new-" + cli,) for cli in BUNDLED_MODELS}
        for project in (None, {}):
            config = Config()
            config.workflow.review.tiers["2"] = [{"provider": "claude", "model": "private-model", "effort": "medium",
                                                   "speed": "inherit", "api_provider": ""}]
            path = ("workflow", "review", "tiers")
            keys = [*select("workflow"), "\n", *select("review", path[:1]), "\n", *select("tiers", path[:2]), "\n",
                    curses.KEY_DOWN, "\n", "\n", "\n", "\x1b", "\x1b", "\n", "\n", *["\x1b"] * 7]
            with self.subTest(project=project):
                result, screen = self.edit(config, keys, project=project, catalogs=catalogs)
                self.assertIsNone(result)
                self.assertIn("private-model [claude] (current)", screen.drawn)
                self.assertIn("new-codex [codex]", screen.drawn)
                self.assertIn("new-claude [claude]", screen.drawn)
                self.assertIn("new-mcode [mcode]", screen.drawn)
                self.assertIn("new-agy [agy]", screen.drawn)
                self.assertIn("Enter a custom model ID... [agy]", screen.drawn)
                self.assertIn("Enter a custom model ID... [freehand]", screen.drawn)
                self.assertIn("Enter a custom model ID... [codex]", screen.drawn)
                # A kept ID is described as entered by hand, never as coming from a catalog it is not in.
                text = [" ".join(frame.split()) for frame in screen.frames]
                self.assertTrue(any("private-model: the saved ID, entered by hand" in frame for frame in text))
                self.assertFalse(any("private-model: a suggested" in frame for frame in text))

    def test_picker_allows_manual_plan_ids_without_a_catalog_or_named_endpoint(self):
        """Both CLI accounts must stay selectable alongside an unrelated named Codex connection."""
        import curses
        config = Config.from_dict({"agents": {"external_apis": {"lab": {
            "enabled": True, "api_key": "fixture", "codex": {"url": "https://api.example.invalid/v1"},
        }}}})
        for provider, model in (("agy", "gemini-4-neon-low"), ("freehand", "role-model")):
            with self.subTest(provider=provider):
                keys = [*select("workflow"), "\n", *select("scout", ("workflow",)), "\n",
                        *select("models", ("workflow", "scout")), "\n", "\n",
                        *f"custom model ID... [{provider}]", "\n", *model, "\n",
                        "\x1b", "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
                result, screen = self.edit(config, keys, catalogs=BUNDLED_MODELS)
                self.assertEqual(result.config.workflow.scout.models,
                                 [dict(provider=provider, model=model, api_provider="", effort="default", speed="inherit")])
                self.assertIn("Enter a custom model ID... [codex@lab]", screen.drawn)
                self.assertNotIn(f"Enter a custom model ID... [{provider}@lab]", screen.drawn)

    def test_picker_enters_a_named_agy_candidate_and_omits_orchestrator(self):
        """The named Gemini URL enables the choice independently of the built-in listing."""
        import curses
        config = Config.from_dict({"agents": {"external_apis": {"lab": {
            "enabled": True, "api_key": "fixture", "agy": {"url": "https://api.example.invalid/gateway"},
        }}}})
        model = "gemini-test"
        keys = [*select("workflow"), "\n", *select("scout", ("workflow",)), "\n",
                *select("models", ("workflow", "scout")), "\n", "\n",
                *"[agy@lab]", "\n", *model, "\n",
                "\x1b", "\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        catalogs = {**BUNDLED_MODELS, "agy": ("gemini-pro-orchestrator-neon",)}
        result, screen = self.edit(config, keys, catalogs=catalogs)
        self.assertEqual(result.config.workflow.scout.models,
                         [dict(provider="agy", model=model, api_provider="lab", effort="default", speed="inherit")])
        self.assertNotIn("gemini-pro-orchestrator-neon [agy]", screen.drawn)

    def test_project_list_edit_records_the_whole_list_and_reset_inherits_again(self):
        """A list is one value: a project either owns all of it or inherits all of it."""
        import curses
        config = Config()
        config.workflow.worker.models = [{"provider": "claude", "model": "opus", "effort": "high", "speed": "inherit", "api_provider": ""}]
        prefix = [*select("workflow"), "\n", *select("worker", ("workflow",)), "\n", *select("models", ("workflow", "worker"))]
        save = ["\x1b", "\x1b", curses.KEY_END, curses.KEY_UP, "\n"]
        added = [*prefix, "\n", curses.KEY_END, "\n", curses.KEY_HOME, "\n", *"gpt-5.5", "\n", "\x1b"]
        result, _ = self.edit(config, [*added, *save], project={})
        self.assertEqual([spec["model"] for spec in result.project["workflow"]["worker"]["models"]], ["opus", "gpt-5.5"])
        self.assertNotIn("tiers", result.project["workflow"]["worker"])
        reset, _ = self.edit(config, [*prefix, "r", *save], project=result.project)
        self.assertEqual(reset.project, {})

    def test_narrow_screen_keeps_help_and_exit_keys_visible(self):
        """A supported 40-column screen must not require guessing an offscreen exit key."""
        screen = Screen(["\x1b"], sizes=[(8, 40)])
        self.edit(Config(), [], screen=screen)
        visible = screen.frames[-1]
        self.assertIn("? help", visible)
        self.assertIn("Esc back", visible)
        self.assertIn("Enter open", visible)

    def test_long_help_reaches_its_end_and_resets_when_another_setting_is_selected(self):
        """Full help must actually scroll, and stale notices must not hide the next field's explanation."""
        import curses
        first, second = config_menu.menu_keys(Config().to_dict())[:2]
        screen = Screen(["?", curses.KEY_END, "\x1b", curses.KEY_DOWN, "?", "\x1b", "\x1b"], sizes=[(8, 40)])
        with patch.dict(config_menu.HELP, {first: "First paragraph. " * 50 + "LAST_SENTENCE"}):
            self.edit(Config(), [], screen=screen)
        self.assertTrue(any("LAST_SENTENCE" in frame for frame in screen.frames))
        self.assertIn("Help: " + second, "\n".join(screen.frames))

    def test_editor_scrolls_long_values_and_preserves_draft_across_resize(self):
        """Editing the visible tail and then shrinking the terminal must retain the full value."""
        import curses
        config = Config()
        config.host.notifications.telegram_chat_id = "a" * 150
        keys = [*select("host"), "\n", *select("notifications", ("host",)), "\n", curses.KEY_DOWN, curses.KEY_DOWN, "\n",
                curses.KEY_LEFT, "Z", curses.KEY_RESIZE, curses.KEY_RESIZE,
                curses.KEY_HOME, "Q", curses.KEY_END, "\n", "\x1b", "\x1b",
                curses.KEY_END, curses.KEY_UP, "\n"]
        screen = Screen(keys)
        # Resize on actual editor key events instead of depending on draw-call counts.
        original = screen.get_wch
        sizes = iter([(6, 30), (24, 80)])
        def keypress():
            key = original()
            if key == curses.KEY_RESIZE:
                screen.size = next(sizes)
            return key
        screen.get_wch = keypress
        result, _ = self.edit(config, [], screen=screen)
        self.assertEqual(result.config.host.notifications.telegram_chat_id, "Q" + "a" * 149 + "Za")
        self.assertTrue(any("Resize terminal" in frame for frame in screen.frames))
        self.assertTrue(all(0 <= x < 120 for _, x in screen.cursor))


class ProjectMenuTests(unittest.TestCase):
    edit = ConfigMenuTests.edit

    def test_global_only_leaf_stays_visible_and_read_only_at_minimum_width(self):
        """A long label must not hide the scope restriction or expose a global value."""
        import curses
        config = Config()
        config.workflow.enabled = True
        keys = [*select('workflow'), '\n', ' ', 'r', 'g', '\x1b', curses.KEY_END, curses.KEY_UP, '\n']
        screen = Screen(keys, sizes=[(8, 40)])
        result, _ = self.edit(config, [], screen=screen, project={})
        self.assertEqual(result.project, {})
        self.assertTrue(result.config.workflow.enabled)
        rows = [(text, attr) for _, x, text, attr in screen.writes
                if x == 0 and text.lstrip().startswith('Enabled') and ':' in text]
        self.assertTrue(rows)
        self.assertTrue(all('[Global only]' in text for text, _ in rows))
        self.assertTrue(all(not attr & curses.A_REVERSE for _, attr in rows))

    def test_use_global_pins_equal_values_while_reset_follows_later_global_changes(self):
        """Copying global is an explicit choice; reset resumes live inheritance."""
        import curses
        from agent_box import project_config
        config = Config()
        browser = [*select("box"), '\n', *select("browser", ("box",)), '\n', *select("enabled", ("box", "browser"))]
        save = ['\x1b', '\x1b', curses.KEY_END, curses.KEY_UP, '\n']
        pinned, screen = self.edit(config, [*browser, 'g', *save], project={})
        self.assertEqual(pinned.project, {'box': {'browser': {'enabled': False}}})
        self.assertIn('copy and pin', '\n'.join(screen.drawn))
        reset, _ = self.edit(config, [*browser, 'r', *save], project=pinned.project)
        self.assertEqual(reset.project, {})
        config.box.browser.enabled = True
        self.assertFalse(project_config.apply(config, pinned.project).box.browser.active())
        self.assertTrue(project_config.apply(config, reset.project).box.browser.active())

    def test_section_copy_filters_global_only_and_keeps_empty_explicit_values(self):
        """Section pinning must never serialize the global integration permission."""
        import curses
        config = Config()
        config.workflow.enabled = True
        config.workflow.auto_push = False
        config.workflow.review.sensitive_paths = []
        workflow = [*select("workflow")]
        save = [curses.KEY_END, curses.KEY_UP, '\n']
        pinned, _ = self.edit(config, [*workflow, 'g', *save], project={})
        expected = config.workflow.to_dict()
        for key in ('enabled', 'delegation_grant', 'text_max_bytes', 'text_retention_days', 'reserve_percent', 'balance'):
            del expected[key]
        for key in ('final_review', 'final_reviewer'):
            del expected['review'][key]
        self.assertEqual(pinned.project, {'workflow': expected})
        self.assertEqual(pinned.project['workflow']['review']['models'], [])
        reset, _ = self.edit(config, [*workflow, 'r', *save], project=pinned.project)
        self.assertEqual(reset.project, {})
        self.assertTrue(reset.config.workflow.enabled)

    def test_tracker_section_copy_preserves_identity_without_copying_tokens_or_permission(self):
        """The shared tracker section includes global secrets and project-only identity."""
        import curses
        from agent_box.config import TRACKER_PROVIDERS
        config = Config()
        config.tracker.provider = "vikunja"
        config.tracker.enabled = True
        config.tracker.connections = {provider: TrackerConnection(f'https://{provider}.example', 'FAKE_SECRET')
                                      for provider in TRACKER_PROVIDERS}
        project = {'tracker': {'project': '12', 'recursive': True}}
        result, screen = self.edit(config, [*select("tracker"), 'g',
                                          curses.KEY_END, curses.KEY_UP, '\n'], project=project)
        self.assertEqual(result.project, {'tracker': {'project': '12', 'recursive': True,
            'provider': 'vikunja', 'connections': {provider: {'url': f'https://{provider}.example'}
                                                 for provider in TRACKER_PROVIDERS}}})
        self.assertNotIn('FAKE_SECRET', '\n'.join(screen.drawn))

    def test_tracker_section_copy_does_not_create_accounts_from_empty_menu_rows(self):
        """A section snapshot copies configured accounts, so unused URL editors cannot block save."""
        import curses
        config = Config()
        for connections in ({}, {'vikunja': TrackerConnection('https://tracker.example', 'FAKE_SECRET')}):
            with self.subTest(configured=bool(connections)):
                config.tracker.connections = connections
                result, _ = self.edit(config, [*select("tracker"), 'g',
                                              curses.KEY_END, curses.KEY_UP, '\n'], project={})
                self.assertEqual(result.project, {'tracker': {'provider': '', 'connections': {
                    provider: {'url': connection.url} for provider, connection in connections.items()}}})

    def test_tracker_section_copy_removes_stale_project_account_from_draft_and_file(self):
        """The draft must reflect copied account keys immediately, including removed overrides."""
        import curses
        config = Config()
        config.tracker.connections['vikunja'] = TrackerConnection('https://global.example', 'FAKE_SECRET')
        project = {'tracker': {'connections': {'jira': {'url': 'https://project.example'}}}}
        result, _ = self.edit(config, [*select("tracker"), 'g',
                                      curses.KEY_END, curses.KEY_UP, '\n'], project=project)
        self.assertNotIn('jira', result.project['tracker']['connections'])
        self.assertNotIn('jira', result.config.tracker.connections)
        self.assertEqual(result.config.tracker.connections['vikunja'].url, 'https://global.example')

    def test_connections_copy_replaces_stale_accounts_and_preserves_project_identity(self):
        """Copying the connections map replaces its keys, including an empty global map."""
        import curses
        from agent_box import project_config
        for connections in ({}, {'vikunja': TrackerConnection('https://global.example', 'FAKE_SECRET')}):
            config = Config()
            config.tracker.connections = connections
            project = {'tracker': {'project': '12', 'recursive': True,
                                  'connections': {'jira': {'url': 'https://project.example'}}}}
            result, _ = self.edit(config, [*select("tracker"), '\n', *[curses.KEY_DOWN] * 2, 'g',
                                          '\x1b', curses.KEY_END, curses.KEY_UP, '\n'], project=project)
            expected = {provider: {'url': connection.url} for provider, connection in connections.items()}
            self.assertEqual(result.project, {'tracker': {'project': '12', 'recursive': True,
                                                         'connections': expected}})
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / '.agent-box.json'
                project_config.save(path, result.project)
                reloaded = project_config.apply(config, project_config.load(path))
            self.assertEqual(result.config.to_dict(), reloaded.to_dict())

    def test_project_copy_after_temporary_launch_uses_original_global_urls(self):
        """A real launch snapshot retains editor URLs without retaining the unused global token."""
        import curses
        import os
        from agent_box import project_config, runtime
        from agent_box.config import effective_config
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = Config()
            config.tracker.enabled = True
            config.tracker.connections['vikunja'] = TrackerConnection('https://global.example', 'GLOBAL_SECRET')
            config.tracker.provider = 'vikunja'
            project = {'tracker': {'project': '12', 'connections': {'vikunja': {'url': 'https://temporary.example'}}}}
            environment = {'VIKUNJA_TOKEN': 'TEMPORARY_SECRET'}
            with patch.dict(os.environ, environment, clear=True), \
                 patch.object(runtime, 'load_config', return_value=config), \
                 patch.object(project_config, 'load', return_value=project), \
                 patch.object(runtime, 'TRACKER_RUNTIME_DIR', root / 'runtime'), \
                 patch.object(runtime, 'container_tracker_url', side_effect=lambda url: url):
                from agent_box.launch_options import LaunchOptions
                launched = runtime.launch_config(LaunchOptions(overrides={'tracker': 'https://temporary.example'}))
                state = runtime.WorkspaceRuntimeState(root / 'workspace', root / 'git', root / 'gh', root / 'glab')
                snapshot = runtime.session_runtime(launched, runtime_state=state)
            self.assertNotIn('GLOBAL_SECRET', snapshot.read_text())
            with patch.dict(os.environ, {'AGENT_BOX_RUNTIME_CONFIG': str(snapshot)}, clear=True):
                baseline = effective_config(include_project=False)
                self.assertEqual(baseline.tracker.connection('vikunja').token, 'TEMPORARY_SECRET')
                self.assertEqual(baseline.tracker.connection('vikunja').url, 'https://temporary.example')
                result, screen = self.edit(baseline, [*select("tracker"), 'g',
                                                    curses.KEY_END, curses.KEY_UP, '\n'], project=project)
            self.assertEqual(result.project['tracker']['connections'], {'vikunja': {'url': 'https://global.example'}})
            self.assertEqual(result.project['tracker']['project'], '12')
            self.assertNotIn('TEMPORARY_SECRET', '\n'.join(screen.drawn))

    def test_project_reset_copy_help_and_exit_controls_fit_minimum_terminal(self):
        """Both distinct project actions remain discoverable at 40 columns."""
        screen = Screen(['\x1b'], sizes=[(8, 40)])
        self.edit(Config(), [], screen=screen, project={})
        visible = screen.frames[-1]
        for control in ('R inherit', 'G copy', '? help', 'Esc back'):
            self.assertIn(control, visible)

    def test_identity_copy_is_unavailable_and_reset_removes_only_the_selected_identity(self):
        """Project identity has no global counterpart to invent and pin."""
        import curses
        project = {'tracker': {'project': '12', 'recursive': True}}
        identity = [*select("tracker"), '\n', *[curses.KEY_DOWN] * 3]
        save = ['\x1b', curses.KEY_END, curses.KEY_UP, '\n']
        result, screen = self.edit(Config(), [*identity, 'g', *save], project=project)
        self.assertEqual(result.project, project)
        self.assertIn('Copy current global unavailable', '\n'.join(screen.drawn))
        reset, _ = self.edit(Config(), [*identity, 'r', *save], project=project)
        self.assertEqual(reset.project, {'tracker': {'recursive': True}})

    def test_project_save_keeps_the_menu_open_on_inherited_port_conflicts(self):
        """Saving a project must leave a chance to repair a conflict with this host."""
        import curses
        config = Config()
        config.box.network.mode = "host"
        project = {"box": {"network": {"ports": ["8080:80"]}}}
        result, screen = self.edit(config, [curses.KEY_END, curses.KEY_UP, "\n", "\x1b"], project=project)
        self.assertIsNone(result)
        self.assertIn("host network", " ".join(screen.drawn))

    def test_copy_empty_global_url_requires_correction_before_save(self):
        """A copy action cannot bypass the required project URL validation."""
        import curses
        url = [*select("tracker"), '\n', *[curses.KEY_DOWN] * 2, '\n', '\n']
        save = [*['\x1b'] * 3, curses.KEY_END, curses.KEY_UP, '\n']
        result, screen = self.edit(Config(), [*url, 'g', *save, '\x1b'], project={})
        self.assertIsNone(result)
        self.assertIn('must be an HTTP(S) URL', '\n'.join(screen.drawn))

    def test_new_project_and_cancel_do_not_persist_copies_or_path_actions(self):
        """Opening a new project starts inherited and cancellation drops copied values."""
        import curses
        result, _ = self.edit(Config(), [curses.KEY_END, curses.KEY_UP, '\n'], project={})
        self.assertEqual(result.project, {})
        project = {}
        cancelled, _ = self.edit(Config(), [*select("workflow"), 'g', '\x1b'], project=project)
        self.assertIsNone(cancelled)
        self.assertEqual(project, {})

    def test_project_can_keep_equal_override_reset_and_block_global_fields(self):
        """Explicit equality is a choice; reset removes the choice from the file."""
        import curses
        config = Config()
        browser = [*select("box"), '\n', *select("browser", ("box",)), '\n', *select("enabled", ("box", "browser"))]
        save = ['\x1b', '\x1b', curses.KEY_END, curses.KEY_UP, '\n']
        result, screen = self.edit(config, [*browser, ' ', ' ', *save], project={})
        self.assertEqual(result.project, {'box': {'browser': {'enabled': False}}})
        self.assertIn('Inherited', '\n'.join(screen.drawn))
        self.assertIn('Overridden', '\n'.join(screen.drawn))
        reset, _ = self.edit(config, [*browser, 'r', *save], project=result.project)
        self.assertEqual(reset.project, {})
        blocked, screen = self.edit(config, [*select('agents'), ' ', 'r', 'g', curses.KEY_END, curses.KEY_UP, '\n'], project={})
        self.assertEqual(blocked.project, {})
        self.assertIn('Global only', '\n'.join(screen.drawn))

    def test_project_save_and_cancel_do_not_apply_or_configure_path(self):
        from agent_box import cli, project_config
        from contextlib import redirect_stdout
        import io
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '.agent-box.json'
            result = config_menu.EditResult(Config(), project={'box': {'browser': {'enabled': False}}})
            with patch.object(project_config, 'project_path', return_value=path), \
                 patch.object(cli, 'effective_config', return_value=Config()), \
                 patch.object(config_menu, 'edit', return_value=result), \
                 patch.object(cli, 'save_config', side_effect=AssertionError('global write')), \
                 patch('agent_box.runtime.apply_config', side_effect=AssertionError('global apply')), \
                 redirect_stdout(io.StringIO()):
                cli.config_interactive(project=True)
                self.assertEqual(json.loads(path.read_text()), {"version": 2, **result.project})
                with patch.object(config_menu, 'edit', return_value=None):
                    cli.config_interactive(project=True)
                self.assertEqual(json.loads(path.read_text()), {"version": 2, **result.project})

    def test_project_cli_copy_uses_available_global_source_without_process_account(self):
        """G must not pin a temporary account, and a session snapshot outranks the host file."""
        import curses
        import io
        import os
        from contextlib import redirect_stdout
        from agent_box import cli, config as config_module, project_config
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / '.agent-box.json'
            global_path = root / 'global.json'
            runtime_path = root / 'runtime.json'
            config = Config()
            config.tracker.connections['vikunja'] = TrackerConnection('https://global.example', 'GLOBAL_SECRET')
            config_module.save_config(config, global_path)
            config.tracker.connections['vikunja'] = TrackerConnection('https://runtime.example', 'RUNTIME_SECRET')
            runtime_path.write_text(json.dumps(config.to_dict()))
            original_global = global_path.read_bytes()
            original_runtime = runtime_path.read_bytes()
            for source, expected in (('host', 'https://global.example'), ('runtime', 'https://runtime.example')):
                environment = {}
                if source == 'runtime':
                    environment['AGENT_BOX_RUNTIME_CONFIG'] = str(runtime_path)
                screen = Screen([*select("tracker"), 'g', curses.KEY_END, curses.KEY_UP, '\n'])
                with self.subTest(source=source), redirect_stdout(io.StringIO()), \
                     patch.dict(os.environ, environment, clear=True), \
                     patch.object(config_module, 'CONFIG_FILE', global_path), \
                     patch.object(project_config, 'project_path', return_value=path), \
                     patch.object(config_menu.sys.stdin, 'isatty', return_value=True), \
                     patch.object(config_menu.sys.stdout, 'isatty', return_value=True), \
                     patch.object(curses, 'wrapper', side_effect=lambda callback: callback(screen)), \
                     patch.object(curses, 'curs_set'), \
                     patch.object(config_menu, 'load_model_catalogs', return_value=BUNDLED_MODELS), \
                     patch.object(cli, 'save_config', side_effect=AssertionError('global write')), \
                     patch('agent_box.runtime.apply_config', side_effect=AssertionError('global apply')):
                    cli.config_interactive(project=True)
                    self.assertEqual(json.loads(path.read_text()), {"version": 2,
                        'tracker': {'provider': '', 'connections': {'vikunja': {'url': expected}}}})
                    for private in ('https://temporary.example', 'GLOBAL_SECRET', 'RUNTIME_SECRET', 'TEMPORARY_SECRET'):
                        self.assertNotIn(private, path.read_text())
                        self.assertNotIn(private, '\n'.join(screen.drawn))
                    self.assertEqual(global_path.read_bytes(), original_global)
                    self.assertEqual(runtime_path.read_bytes(), original_runtime)


class ProjectMenuEntryTests(unittest.TestCase):
    def test_opening_project_settings_does_not_save_a_global_draft(self):
        """Changing scope is navigation, and discarding global edits must be explicit."""
        import curses
        enter = [curses.KEY_END, *[curses.KEY_UP] * 3, '\n']
        edit = ConfigMenuTests().edit
        result, _ = edit(Config(), enter)
        self.assertTrue(result.open_project)
        result, _ = edit(Config(), [curses.KEY_END, curses.KEY_UP, curses.KEY_UP, '\n'])
        self.assertEqual((result.open_project, result.open_personal), (False, True))
        dirty = [*select('box'), '\n', *select('audio', ('box',)), ' ', '\x1b']
        kept, screen = edit(Config(), [*dirty, *enter, '\n', '\x1b'])
        self.assertIsNone(kept)
        self.assertIn('Unsaved global changes', '\n'.join(screen.drawn))
        result, _ = edit(Config(), [*dirty, *enter, curses.KEY_DOWN, '\n'])
        self.assertTrue(result.open_project)
        self.assertFalse(result.config.box.audio)

    def test_global_entry_uses_saved_globals_and_project_save_never_applies_them(self):
        """An old agent snapshot must not become the inheritance source when opening from the host menu."""
        from agent_box import cli, project_config
        from contextlib import redirect_stdout
        import io
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '.agent-box.json'
            saved = Config()
            saved.box.k3s.enabled = True
            entry = config_menu.EditResult(saved, open_project=True)
            for result in (None, config_menu.EditResult(saved, project={'box': {'k3s': {'enabled': False}}})):
                with self.subTest(save=result is not None), \
                     patch.object(cli, 'session_snapshot_only', return_value=False), \
                     patch.object(cli, 'load_config', return_value=saved), \
                     patch.object(cli, 'effective_config', side_effect=AssertionError('stale snapshot')), \
                     patch('agent_box.config.effective_config_source', return_value={'kind': 'runtime'}), \
                     patch.object(project_config, 'project_path', return_value=path), \
                     patch.object(config_menu, 'edit', side_effect=[entry, result]) as edit, \
                     patch.object(cli, 'save_config', side_effect=AssertionError('global write')), \
                     patch('agent_box.runtime.apply_config', side_effect=AssertionError('integration write')), \
                     redirect_stdout(io.StringIO()) as output:
                    cli.config_interactive()
                self.assertIs(edit.call_args.args[0], saved)
                self.assertNotIn("this session's settings", output.getvalue())
                if result:
                    self.assertEqual(project_config.load(path), result.project)
                else:
                    self.assertFalse(path.exists())
