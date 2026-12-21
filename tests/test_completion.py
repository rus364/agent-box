import argparse
import ast
import contextlib
import inspect
import io
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
import unittest.mock
from pathlib import Path

from agent_box import cli, completion
from agent_box.errors import AgentBoxError
from agent_box.launch_options import FLAGS



def words(line, environ=None):
    """Candidate words for a command line, as `_complete` would print them after the mode line."""
    output = io.StringIO()
    completion.main(line.split(" "), environ or {}, output)
    mode, *lines = output.getvalue().splitlines()
    return mode, [entry.split("\t")[0] for entry in lines]


class CandidateTests(unittest.TestCase):
    def test_every_launch_option_is_offered_in_each_accepted_spelling(self):
        """The option table is the source, so a new option completes without a completion change."""
        self.assertEqual(set(words("-")[1]), set(FLAGS))

    def test_every_dispatched_command_has_a_completion_entry(self):
        """A command added to cli.main without an entry here would silently never complete.

        The names are read from main's own `args[0]` comparisons, so a new dispatch
        branch counts even when it is not in NON_RUNTIME, as `ext` is not.
        """
        dispatched = set(cli.LAUNCH_AGENTS)
        for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(cli.main)))):
            if isinstance(node, ast.Compare) and ast.unparse(node.left) == "args[0]":
                for part in (part for comparator in node.comparators for part in ast.walk(comparator)):
                    if isinstance(part, ast.Constant) and isinstance(part.value, str):
                        dispatched.add(part.value)
                    elif isinstance(part, ast.Name):
                        dispatched |= set(getattr(cli, part.id))
        self.assertTrue({"ext", "shell", "attach", "completion"} <= dispatched)
        self.assertEqual(dispatched - set(completion.COMMANDS) - completion.HIDDEN, set())
        offered = set(words("")[1])
        self.assertEqual(offered & completion.HIDDEN, set())
        self.assertIn("completion", offered)
        self.assertEqual(words("--host ag")[1], ["agy"])
        self.assertEqual(words("--agy-st")[1], ["--agy-state"])
        self.assertEqual(words("--host free")[1], ["freehand"])
        self.assertEqual(words("--freehand-st")[1], ["--freehand-state"])

    def test_option_values_come_from_their_choices_never_placeholders(self):
        self.assertEqual(words("--review ")[1], ["off", "auto", "always"])
        self.assertEqual(words("--worker ")[1], [])
        self.assertEqual(words("--review=al")[1], ["--review=always"])
        self.assertEqual(words("--tracker ")[1], [])
        self.assertEqual(words("--workspace ")[0], "dirs")
        self.assertEqual(words("--env TO", {"TOKEN": "x", "PATH": "/bin"})[1], ["TOKEN"])

    def test_options_after_their_values_still_complete(self):
        self.assertEqual(words("--mount /x --review a")[1], ["auto", "always"])
        self.assertEqual(words("--host --no-push co")[1], ["codex", "config", "completion"])

    def test_agent_arguments_complete_as_files(self):
        """The launcher leaves completion after an agent name to the selected CLI."""
        for line in ("claude -", "--host codex exec ", "agy --settings ", "--model ", "-- claude "):
            with self.subTest(line=line):
                self.assertEqual(words(line), ("files", []))

    def test_an_unknown_command_offers_nothing(self):
        """agent-box refuses a word that names no command, so Tab must not suggest files after it."""
        self.assertEqual(words("fix-the-bug ")[1], [])

    def test_tracker_and_workflow_offer_every_subcommand_of_their_parsers(self):
        """Subcommands added without help= are still commands a person types."""
        for command, load in (("tracker", completion.tracker_parser), ("workflow", completion.workflow_parser)):
            with self.subTest(command=command):
                sub = next(action for action in load()._actions if isinstance(action, argparse._SubParsersAction))
                self.assertEqual(words(f"{command} ")[1], list(sub.choices))
        self.assertEqual(words("workflow lan")[1], ["land"])

    def test_tracker_and_workflow_complete_from_their_parsers(self):
        self.assertEqual(words("tracker state 374 Re")[1], ["Ready"])
        self.assertEqual(words("tracker state 374 In")[1], ["In progress", "In review"])
        # A repeated positional gives way to the next one only once it has a value:
        # before any task ID, a lifecycle state would be parsed as the task.
        self.assertEqual(words("tracker state ")[1], [])
        # ... and gives way once the following positional has been typed.
        self.assertEqual(words("tracker state 374 Done ")[1], [])
        self.assertEqual(words("--no-tmux workflow land 374 ")[1], ["inspect", "merge", "cleanup"])
        self.assertEqual(words("workflow delegate 374 --role ")[1], ["worker", "scout"])
        self.assertIn("--brief", words("workflow delegate 374 --role scout --")[1])
        self.assertEqual(words("workflow delegate 374 --mo")[1], ["--model"])
        self.assertEqual(words("workflow delegate 374 --model ")[1], [])
        self.assertIn("--brief", words("workflow delegate 374 --model codex:gpt-6.1-sol:high --")[1])
        self.assertEqual(words("workflow validate 374 -- python3 ")[0], "files")
        self.assertIn("--help", words("workflow validate 374 --")[1])

    def test_a_new_argparse_subcommand_completes_without_a_completion_change(self):
        """Any command that parses with argparse gets its subcommands, options and choices for free."""
        parser = argparse.ArgumentParser()
        parser.add_argument("--verbose", action="store_true")
        sub = parser.add_subparsers()
        fresh = sub.add_parser("fresh", help="A command added later")
        fresh.add_argument("task")
        fresh.add_argument("--mode", choices=("fast", "slow"))
        fresh.add_argument("--file")
        sub.add_parser("quiet")
        self.assertEqual(completion.parser_candidates(parser, ["--verbose", ""]),
                         ("words", [("fresh", "A command added later"), ("quiet", "")]))
        self.assertEqual(completion.parser_candidates(parser, ["fresh", "1", "--mode", ""])[1], [("fast", ""), ("slow", "")])
        self.assertEqual(completion.parser_candidates(parser, ["fresh", "1", "--mode=s"])[1],
                         [("--mode=fast", ""), ("--mode=slow", "")])
        self.assertEqual(completion.parser_candidates(parser, ["fresh", "1", "--file", ""]), ("files", []))

    def test_ext_offers_only_enabled_external_providers(self):
        config = unittest.mock.Mock()
        config.agents.external_apis = {
            "deepseek": unittest.mock.Mock(enabled=True), "idle": unittest.mock.Mock(enabled=False)}
        with unittest.mock.patch("agent_box.config.effective_config", return_value=config):
            self.assertEqual(words("ext ")[1], ["deepseek"])
            self.assertEqual(words("ext deepseek ")[1], ["claude", "codex", "mcode", "agy", "freehand"])

    def test_panel_completion_offers_a_standalone_usage_mode(self):
        """Widget invocations accept the panel option by itself."""
        self.assertEqual(words("usage --pa")[1], ["--panel"])
        self.assertEqual(words("usage all --pa")[1], [])
        self.assertEqual(words("usage --panel ")[1], [])

    def test_simple_commands_do_not_offer_a_word_twice(self):
        self.assertEqual(words("uninstall --purge --")[1], ["--yes"])

    def test_notify_menu_completes_from_its_prefix(self):
        """Users can discover the private-chat menu setup command through shell completion."""
        self.assertEqual(words("notify m"), ("words", ["menu"]))


class CompleteEntryPointTests(unittest.TestCase):
    def run_main(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with unittest.mock.patch("sys.argv", ["agent-box", *argv]), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            cli.main()
        return stdout.getvalue(), stderr.getvalue()

    def test_tab_never_reads_the_project_configuration_or_leaves_the_process(self):
        """A broken .agent-box.json, the network or Podman must not make Tab slow or noisy."""
        from agent_box import project_config
        with unittest.mock.patch.object(project_config, "load", side_effect=AgentBoxError("broken")) as load, \
             unittest.mock.patch("subprocess.run") as run, unittest.mock.patch("subprocess.Popen") as popen, \
             unittest.mock.patch("urllib.request.urlopen") as urlopen:
            for line in (["--review", ""], ["tracker", "get", ""], ["workflow", ""], ["attach", ""]):
                with self.subTest(line=line):
                    stdout, stderr = self.run_main("_complete", *line)
                    self.assertTrue(stdout.startswith("words\n"))
                    self.assertEqual(stderr, "")
        for mock in (load, run, popen, urlopen):
            mock.assert_not_called()

    def test_a_failure_while_completing_prints_nothing(self):
        for failure in (RuntimeError("bug"), AgentBoxError("Cannot read rendered workflow configuration")):
            with self.subTest(failure=failure), \
                 unittest.mock.patch("agent_box.config.effective_config", side_effect=failure):
                self.assertEqual(self.run_main("_complete", "ext", ""), ("", ""))


class CompletionCommandTests(unittest.TestCase):
    def run_command(self, *argv):
        from agent_box import project_config
        stdout = io.StringIO()
        with unittest.mock.patch.object(project_config, "load", return_value={}), \
             unittest.mock.patch("sys.argv", ["agent-box", *argv]), \
             unittest.mock.patch.object(cli, "die", side_effect=SystemExit(1)) as die, \
             contextlib.redirect_stdout(stdout):
            try:
                cli.main()
            except SystemExit:
                pass
        return stdout.getvalue(), die

    def test_scripts_register_for_their_shell(self):
        with unittest.mock.patch.object(completion, "public_launcher", return_value=Path("/installer/bin/agent-box")):
            self.assertIn("complete -F _agent_box agent-box", self.run_command("completion", "bash")[0])
            self.assertIn("compdef _agent_box agent-box", self.run_command("completion", "zsh")[0])

    def test_help_explains_loading_for_both_shells(self):
        for argv in ([], ["--help"], ["-h"], ["bash", "--help"], ["zsh", "-h"]):
            with self.subTest(argv=argv):
                output, die = self.run_command("completion", *argv)
                die.assert_not_called()
                self.assertIn("source <(agent-box completion bash)", output)
                self.assertIn("source <(agent-box completion zsh)", output)
                self.assertIn("complete -F _agent_box NAME", output)
                self.assertIn("compdef _agent_box NAME", output)

    def test_unknown_shells_extra_arguments_and_launch_options_are_refused(self):
        for argv, message in ((["completion", "fish"], "expected: agent-box completion bash|zsh"),
                              (["completion", "bash", "zsh"], "expected: agent-box completion bash|zsh"),
                              (["--review", "off", "completion", "bash"], "not valid before completion")):
            with self.subTest(argv=argv):
                output, die = self.run_command(*argv)
                self.assertIn(message, die.call_args.args[0])
                self.assertEqual(output, "")


class ShellScriptTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.launcher = Path(directory.name) / "agent-box"
        self.target = Path(directory.name) / "tool-venv/bin/agent-box"
        self.target.parent.mkdir(parents=True)
        self.target.write_text(f"#!{sys.executable}\nfrom agent_box.cli import main\nmain()\n")
        self.target.chmod(0o755)
        self.launcher.symlink_to(self.target)
        self.env = {name: value for name, value in os.environ.items() if not name.startswith("AGENT_BOX_")}
        self.env["PATH"] = f"{directory.name}:{self.env.get('PATH', '/usr/bin:/bin')}"

    @unittest.skipUnless(shutil.which("bash"), "bash is not installed")
    def test_loaded_completion_uses_reinstalled_command_after_venv_is_removed(self):
        """A sourced completion must follow the stable symlink after an upgrade."""
        loaded = subprocess.run([str(self.launcher), "completion", "bash"],
                                capture_output=True, text=True, env=self.env, check=True)
        replacement = self.launcher.parent / "new-venv/bin/agent-box"
        replacement.parent.mkdir(parents=True)
        replacement.write_text(f"#!{sys.executable}\nprint('words\\nnew-install')\n")
        replacement.chmod(0o755)
        self.launcher.unlink()
        self.launcher.symlink_to(replacement)
        self.target.unlink()
        script = loaded.stdout + "\nCOMP_LINE='agent-box '; COMP_POINT=10; _agent_box; printf '%s' \"${COMPREPLY[*]}\"\n"
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=self.env)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "new-install", ""))

    @unittest.skipUnless(shutil.which("bash"), "bash is not installed")
    def test_bash_completes_through_the_real_script(self):
        """Readline replaces only the text between the last = or : and the cursor, so candidates must too."""
        script = r"""
source <(agent-box completion bash)
ask() { COMP_LINE=$1; COMP_POINT=${2:-${#1}}; _agent_box; printf '%s,' "${COMPREPLY[@]}"; echo; }
ask 'agent-box --rev'
ask 'agent-box --review=al'
ask 'agent-box --review='
ask 'agent-box --review' 15
ask 'agent-box tracker st'
"""
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=self.env, timeout=60)
        self.assertEqual((result.stderr, result.stdout.splitlines()),
                         ("", ["--reviewer,--review,", "always,", "off,auto,always,", "--reviewer,--review,",
                               "status,state,"]))

    def alias_env(self):
        """The environment plus agent-box's directory and a PATH that has python3 but no agent-box."""
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (directory / "python3").symlink_to(shutil.which("python3"))
        return {**self.env, "AB_DIR": str(self.launcher.parent), "NO_AB_PATH": str(directory)}

    @unittest.skipUnless(shutil.which("bash"), "bash is not installed")
    def test_bash_completes_aliases_defined_before_the_script(self):
        """Bash looks a completion up by the typed word and never expands an alias, so the script
        registers aliases of agent-box itself and completes after their prefix arguments, quoted
        ones parsed as the shell would; an alias naming agent-box by a path it has not expanded yet
        completes without agent-box on PATH, a wrapper registered by hand passes its arguments
        unchanged, an alias of agent-box itself is expanded once, and an unrelated alias is left alone."""
        script = r"""
alias ab=agent-box abw='agent-box workflow' abn=abw abq='agent-box "workflow"' ll='ls -l'
alias abs='agent-box --workspace "/tmp/my project"' abp='$AB_DIR/agent-box'
abf() { agent-box "$@"; }
source <(agent-box completion bash)
complete -F _agent_box abf
complete -p ab abw abn abp
complete -p ll 2>/dev/null
ask() { COMP_LINE=$1; COMP_POINT=${#1}; _agent_box; printf '%s,' "${COMPREPLY[@]}"; echo; }
ask 'ab tracker st'
ask 'abw ins'
ask 'abn ins'
ask 'abq ins'
ask 'abs co'
ask 'abf tracker st'
ask 'ab --review=al'
PATH=$NO_AB_PATH
ask 'abp tracker st'
alias agent-box="agent-box workflow" abx=agent-box
ask 'abx ins'
"""
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=self.alias_env(), timeout=60)
        self.assertEqual((result.stderr, result.stdout.splitlines()),
                         ("", ["complete -F _agent_box ab", "complete -F _agent_box abw", "complete -F _agent_box abn",
                               "complete -F _agent_box abp", "status,state,", "inspect,", "inspect,", "inspect,",
                               "codex,config,completion,", "status,state,", "always,", "status,state,",
                               "inspect,"]))

    @unittest.skipUnless(shutil.which("bash"), "bash is not installed")
    def test_bash_inserts_a_lifecycle_state_with_a_space_as_one_argument(self):
        """Readline inserts a candidate verbatim, so an unquoted In progress would become two arguments."""
        script = r"""
source <(agent-box completion bash)
COMP_LINE='agent-box tracker state 374 In'; COMP_POINT=${#COMP_LINE}; _agent_box; printf '%s,' "${COMPREPLY[@]}"
"""
        result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=self.alias_env(), timeout=60)
        self.assertEqual((result.stderr, result.stdout), ("", "In\\ progress,In\\ review,"))

    @unittest.skipUnless(shutil.which("zsh"), "zsh is not installed")
    def test_zsh_completes_aliases_with_and_without_complete_aliases(self):
        """zsh expands an alias before completing by default, but with complete_aliases it looks the
        alias name up, so the script registers aliases of agent-box and expands their prefix
        arguments; an alias naming agent-box by a path it has not expanded yet completes in both
        modes without agent-box on PATH, and an alias of agent-box itself is expanded exactly once.

        A real interactive zsh under zpty presses Tab; a stub _describe records what reached it.
        """
        output = Path(self.enterContext(tempfile.TemporaryDirectory())) / "candidates"
        driver = r"""
zmodload zsh/zpty
zpty z 'zsh -f -i'
run() { zpty -w z "$1; print RE''ADY$2"; zpty -r z _ "*READY$2*" }
count() { local -a seen=(${(f)"$(<$OUT)"}); print ${#seen} }
tab() {
    local n=$(( $(count) + 1 ))
    zpty -w -n z "$1"$'\t'
    repeat 200 { (( $(count) >= n )) && break; sleep 0.05 }
    zpty -w -n z $'\C-u'
}
: > $OUT
run 'autoload -Uz compinit && compinit -u -D' 1
run 'alias ab=agent-box abw="agent-box workflow" abn=abw abq="agent-box \"workflow\"" abp=\$AB_DIR/agent-box' 2
run 'alias abs="agent-box --workspace \"/tmp/my project\""; abf() { agent-box "$@" }' 3
run 'source <(agent-box completion zsh); compdef _agent_box abf' 4
run '_describe() { local -a c=("${(@P)${@[-1]}}"); print -r -- "$BUFFER: ${(j:,:)${(@)c%%:*}}" >> $OUT }' 5
for line in 'agent-box tracker st' 'ab tracker st' 'abw ins' 'abn ins' 'abq ins' 'abs co' 'abf tracker st'; tab $line
run 'setopt complete_aliases' 6
for line in 'ab tracker st' 'abw ins' 'abn ins' 'abq ins' 'abs co'; tab $line
run 'PATH=$NO_AB_PATH' 7
tab 'abp tracker st'
run 'unsetopt complete_aliases' 8
tab 'abp tracker st'
run 'alias agent-box="agent-box workflow" abx=agent-box; compdef _agent_box abx' 9
tab 'abx ins'
run 'setopt complete_aliases' 10
tab 'abx ins'
zpty -d z
"""
        result = subprocess.run(["zsh", "-f", "-c", driver], capture_output=True, text=True,
                                env={**self.alias_env(), "OUT": str(output)}, timeout=120)
        expected = ["ab tracker st: status,state", "abw ins: inspect", "abn ins: inspect", "abq ins: inspect",
                    "abs co: codex,config,completion"]
        self.assertEqual((result.returncode, output.read_text().splitlines()),
                         (0, ["agent-box tracker st: status,state", *expected, "abf tracker st: status,state",
                              *expected, "abp tracker st: status,state", "abp tracker st: status,state",
                              "abx ins: inspect", "abx ins: inspect"]),
                         result.stderr)

    def test_loading_succeeds_when_the_last_alias_is_not_agent_box(self):
        """A leaked alias check fails the rc file's source line, and under set -e bash exits on it."""
        for shell, script in (("bash", "set -e; alias ll='ls -l'; source <(agent-box completion bash); echo loaded $?"),
                              ("zsh", "set -e; autoload -Uz compinit; compinit -u -D; alias ll='ls -l'; "
                                      "source <(agent-box completion zsh); echo loaded $?")):
            if not shutil.which(shell):
                continue
            with self.subTest(shell=shell):
                result = subprocess.run([shell, "-f" if shell == "zsh" else "--norc", "-c", script],
                                        capture_output=True, text=True, env=self.env, timeout=60)
                self.assertEqual((result.returncode, result.stdout), (0, "loaded 0\n"), result.stderr)

    @unittest.skipUnless(shutil.which("zsh"), "zsh is not installed")
    def test_zsh_script_parses(self):
        script = subprocess.run([str(self.launcher), "completion", "zsh"], capture_output=True, text=True, env=self.env, timeout=60)
        result = subprocess.run(["zsh", "-n"], input=script.stdout, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
