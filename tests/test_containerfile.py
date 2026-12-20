"""The image must not be buildable with an invented fallback identity.

An earlier Containerfile defaulted the identity args to
``agent``/``1000``/``1000``/``/home/agent``. A plain ``podman build`` (a
manual build, a CI job, a copy-paste from the README) then produced an image
whose user, UID/GID and ``$HOME`` matched nobody: bind mounts landed at paths
the container user could not own, ``$HOME`` pointed somewhere nothing was
mounted, and the mismatch only surfaced later as confusing runtime failures.
The build must fail immediately and say what to pass instead.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tarfile
import unittest
from pathlib import Path

CONTAINERFILE = Path(__file__).resolve().parent.parent / "agent_box/Containerfile"
REQUIRED_ARGS = ("USER_NAME", "USER_UID", "USER_GID", "USER_HOME")


def containerfile_text() -> str:
    return CONTAINERFILE.read_text()


class IdentityArgsTests(unittest.TestCase):
    maxDiff = 2000

    def test_identity_args_have_no_defaults(self):
        text = containerfile_text()
        for name in REQUIRED_ARGS:
            declarations = re.findall(rf"^ARG {name}(=.*)?$", text, re.MULTILINE)
            self.assertEqual(
                declarations, [""],
                msg=f"ARG {name} must be declared exactly once, without a default value",
            )

    def test_no_hardcoded_agent_identity_remains(self):
        instructions = "\n".join(
            line for line in containerfile_text().splitlines() if not line.lstrip().startswith("#")
        )
        self.assertNotIn("/home/agent", instructions)
        self.assertNotIn("USER_NAME=agent", instructions)
        self.assertNotIn("USER_UID=1000", instructions)
        self.assertNotIn("USER_GID=1000", instructions)

    def test_build_args_are_validated_before_the_user_is_created(self):
        text = containerfile_text()
        validation = text.index("missing required --build-arg")
        creation = text.index("existing_group=")
        self.assertLess(validation, creation, "validation must run before useradd/usermod")

    def test_existing_user_gets_the_host_passwd_home(self):
        """A matching Ubuntu login still needs the host home for passwd-based state lookup."""
        layer = next(section for section in containerfile_text().split("\n\n")
                     if section.startswith("RUN ") and "existing_user=" in section)
        stubs = """
getent() {
    case "$1:$2" in
        group:1000) printf '%s\\n' 'ubuntu:x:1000:' ;;
        passwd:1000) printf '%s\\n' 'ubuntu:x:1000:1000::/home/ubuntu:/bin/bash' ;;
        *) return 1 ;;
    esac
}
usermod() { printf '%s\\n' "$@"; }
groupmod() { return 1; }
groupadd() { return 1; }
useradd() { return 1; }
mkdir() { :; }
chown() { :; }
install() { :; }
"""
        result = subprocess.run(
            ["/bin/sh", "-c", stubs + layer.removeprefix("RUN ")],
            env={"PATH": os.defpath, "USER_NAME": "ubuntu", "USER_UID": "1000",
                 "USER_GID": "1000", "USER_HOME": "/var/home/ubuntu"},
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.splitlines(),
            ["--home", "/var/home/ubuntu", "--shell", "/bin/bash", "--gid", "1000", "ubuntu"],
        )

    def test_runtime_command_still_passes_every_required_arg(self):
        from agent_box import runtime
        source = Path(runtime.__file__).read_text()
        for name in REQUIRED_ARGS:
            self.assertIn(f'f"{name}={{identity.', source)


class SessionToolingTests(unittest.TestCase):
    def test_image_ships_tmux(self):
        """Detachable sessions run under a tmux server inside the box."""
        text = containerfile_text()
        self.assertRegex(text, r"(?m)^\s+tmux \\$")
        self.assertRegex(text, r"(?m)^\s+tmux -V$")


class ToolGroupTests(unittest.TestCase):
    def test_every_configured_group_is_built_and_verified_with_its_default(self):
        """A group the configuration offers but the image ignores would build
        nothing while its label claims it, and a different Containerfile default
        would make a plain ``podman build`` disagree with ``agent-box build``."""
        from agent_box.config import TOOL_GROUPS
        text = containerfile_text()
        checks = text[text.index("# Sanity checks"):]
        for group, default in TOOL_GROUPS.items():
            flag = f"TOOLS_{group.upper()}"
            with self.subTest(group=group):
                self.assertEqual(re.findall(rf"^ARG {flag}=(.*)$", text, re.MULTILINE),
                                 ["1" if default else "0"])
                self.assertIn(f'if [ "${{{flag}}}" != "1" ]; then exit 0; fi;', checks)


class CodexBwrapCapabilitiesTests(unittest.TestCase):
    """Exercise the image step without changing installed binaries or xattrs."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        text = containerfile_text()
        layer = text[text.index("# An empty file-capability set"):]
        self.script = layer[layer.index("RUN ") + 4:layer.index("\n\n#")].replace("\\\n", "")
        for name, body in {
            "npm": 'printf "%s\\n" "$PROBE_ROOT"',
            "setcap": 'printf "%s\\n" "$@" > "$PROBE_ROOT/calls"',
            "getcap": 'printf "%s =\\n" "$1"',
        }.items():
            executable = self.root / name
            executable.write_text("#!/bin/sh\n" + body + "\n")
            executable.chmod(0o755)

    def run_layer(self, enabled):
        return subprocess.run(["/bin/sh", "-c", self.script], capture_output=True, text=True,
                              env={"PATH": str(self.root), "PROBE_ROOT": str(self.root),
                                   "TOOLS_PODMAN": "1" if enabled else "0"})

    def binary(self, arch):
        binary = self.root / f"@openai/codex/node_modules/@openai/codex-{arch}/vendor/triple/codex-resources/bwrap"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"bundled binary")
        binary.chmod(0o755)
        return binary

    def test_disabled_group_never_resolves_or_changes_codex(self):
        """No Podman must also mean no dependency on capability tooling."""
        for executable in self.root.iterdir():
            executable.unlink()
        result = self.run_layer(False)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_only_bwrap_receives_an_empty_capability_set(self):
        """The Codex parent must retain capabilities for ordinary Podman commands."""
        binary = self.binary("linux-x64")
        result = self.run_layer(True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "calls").read_text().splitlines(), ["=", str(binary)])
        self.assertEqual(binary.read_bytes(), b"bundled binary")

    def test_missing_or_ambiguous_bwrap_fails_before_changing_files(self):
        """A changed npm layout must fail the build instead of shipping the conflict."""
        self.assertNotEqual(self.run_layer(True).returncode, 0)
        self.binary("linux-x64")
        self.binary("linux-arm64")
        self.assertNotEqual(self.run_layer(True).returncode, 0)
        self.assertFalse((self.root / "calls").exists())


class GitHubCliTests(unittest.TestCase):
    """`gh` comes from GitHub's apt repository, not Ubuntu's archive.

    Ubuntu 24.04 froze gh at 2.45.0. Tools that *drive* `gh` rather than run
    it break on that: Claude Code's /install-github-app probes
    `gh auth status -a`, a flag that landed in 2.57.0, and calls a working
    login "GitHub CLI not authenticated" when the flag is absent. Falling back
    to the distribution package would silently reintroduce that.
    """

    def gh_layer(self) -> str:
        text = containerfile_text()
        layer = text[text.index("# GitHub CLI"):]
        return layer[:layer.index("# Analysis tooling")]

    def test_gh_is_not_taken_from_the_ubuntu_archive(self):
        text = containerfile_text()
        base = text[text.index("# Base OS / development packages"):text.index("# GitHub CLI")]
        self.assertNotRegex(base, r"(?m)^\s+gh \\$")

    def test_gh_comes_from_githubs_signed_repository(self):
        """Signed by GitHub's own keyring: an unsigned or `trusted=yes` entry
        would let anything on that host's path into the base image."""
        layer = self.gh_layer()
        self.assertIn("https://cli.github.com/packages", layer)
        self.assertIn("signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg", layer)
        self.assertNotIn("trusted=yes", layer)

    def test_the_build_proves_the_active_flag_exists(self):
        """A version number in a comment is not a check. Assert the capability
        the tooling actually needs, so a repository that regresses fails the
        build instead of the user's first /install-github-app."""
        self.assertIn("gh auth status --help | grep -q -- '--active'", self.gh_layer())


class GitLabCliTests(unittest.TestCase):
    def test_release_install_checks_architecture_and_checksum_before_installing(self):
        """A wrong architecture or damaged/missing checksum must fail before a binary reaches PATH."""
        section = containerfile_text().split("# GitLab CLI\n", 1)[1].split("# Analysis tooling", 1)[0]
        instruction = section[section.index("RUN ") + 4:].replace("\\\n", "")
        for arch, checksum in (("amd64", "valid"), ("arm64", "valid"),
                               ("amd64", "corrupt"), ("amd64", "missing"), ("s390x", "valid")):
            with self.subTest(arch=arch, checksum=checksum), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                fixtures = root / "fixtures"
                fixtures.mkdir()
                payload = root / "payload"
                payload.write_text("#!/bin/sh\necho 'glab fixture'\n")
                archive = fixtures / f"glab_1.2.3_linux_{arch}.tar.gz"
                with tarfile.open(archive, "w:gz") as tar:
                    tar.add(payload, arcname="bin/glab")
                digest = hashlib.sha256(archive.read_bytes()).hexdigest()
                manifest = "" if checksum == "missing" else f"{digest if checksum == 'valid' else '0' * 64}  {archive.name}\n"
                (fixtures / "checksums.txt").write_text(manifest)
                (fixtures / "release.json").write_text('{"tag_name":"v1.2.3"}')
                commands = root / "commands"
                commands.mkdir()
                stubs = {
                    "dpkg": f"#!/bin/sh\necho {arch}\n",
                    "jq": "#!/bin/sh\necho v1.2.3\n",
                    "curl": '#!/bin/sh\ncase "$2" in */latest) file=release.json;; *) file=${2##*/};; esac\ncp "$GLAB_FIXTURES/$file" "$4"\n',
                }
                for name, text in stubs.items():
                    target = commands / name
                    target.write_text(text)
                    target.chmod(0o755)
                installed = commands / "glab"
                script = instruction.replace("/usr/local/bin/glab", str(installed))
                env = {**os.environ, "PATH": str(commands) + os.pathsep + os.defpath,
                       "TMPDIR": tmp, "GLAB_FIXTURES": str(fixtures)}
                result = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True)
                if arch in ("amd64", "arm64") and checksum == "valid":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("glab fixture", result.stdout)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(installed.exists())


class MiniMaxCliTests(unittest.TestCase):
    def test_image_verifies_the_exact_release_before_accepting_the_cli(self):
        """A compatible patch alone cannot establish which tarball the image installed."""
        from agent_box import mcode

        layer = next(part for part in containerfile_text().split("\n\n") if "@minimax-ai/code/-/" in part)
        self.assertIn(f"version={mcode.IMAGE_VERSION};", layer)
        self.assertEqual(mcode.version_status(mcode.IMAGE_VERSION), "compatible")
        self.assertIn("code-${version}.tgz", layer)
        self.assertRegex(layer, r'echo "[0-9a-f]{128}  /tmp/mcode.tgz" \| sha512sum -c -')
        self.assertLess(layer.index("sha512sum -c -"), layer.index("npm install"))
        self.assertIn('test "$(mcode --version)" = "$version"', layer)


class AntigravityCliTests(unittest.TestCase):
    def test_release_manifest_selects_architecture_and_verifies_payload(self):
        """Only verified Linux artifacts may reach the image-owned install prefix."""
        section = containerfile_text().split("# Refresh from the Linux release manifest", 1)[1]
        instruction = section.split("\n\n", 1)[0].split("RUN ", 1)[1].replace("\\\n", "")
        for arch, archive, checksum in (("amd64", True, "valid"), ("arm64", False, "valid"),
                                        ("arm64", True, "corrupt"), ("amd64", False, "missing"),
                                        ("s390x", False, "valid")):
            with self.subTest(arch=arch, archive=archive, checksum=checksum), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                commands = root / "bin"
                commands.mkdir()
                payload = root / "antigravity"
                payload.write_text(
                    '#!/bin/sh\n'
                    '[ "$HOME" = "$FIXTURE_HOME" ] || exit 11\n'
                    '[ "$AGY_CLI_DISABLE_AUTO_UPDATE:$AGY_CLI_FORCE_FILE_TOKEN_STORAGE" = "1:1" ] || exit 12\n'
                    '[ "$1" = --version ] || exit 13\n'
                    'echo 1.5.30\n'
                )
                artifact = root / "artifact"
                if archive:
                    with tarfile.open(artifact, "w:gz") as tar:
                        tar.add(payload, arcname="antigravity")
                else:
                    shutil.copyfile(payload, artifact)
                suffix = ".tar.gz" if archive else ""
                manifest = {"version": "1.5.30", "url": f"https://fixture.example/download{suffix}?release=1"}
                if checksum != "missing":
                    manifest["sha512"] = (hashlib.sha512(artifact.read_bytes()).hexdigest()
                                          if checksum == "valid" else "0" * 128)
                (root / "manifest").write_text(json.dumps(manifest))
                stubs = {
                    "dpkg": f"#!/bin/sh\necho {arch}\n",
                    "jq": (f"#!{sys.executable}\nimport json, pathlib, sys\n"
                           "value = json.loads(pathlib.Path(sys.argv[3]).read_bytes()).get(sys.argv[2].split()[0][1:])\n"
                           "if not value:\n    sys.exit(1)\n"
                           "print(value)\n"),
                    "curl": (
                        '#!/bin/sh\nwhile [ "$1" != "-o" ]; do url=$1; shift; done\n'
                        f'case "$url" in */manifests/linux_{arch}.json) file=manifest;;\n'
                        'https://fixture.example/download*) file=artifact;; *) exit 14;; esac\n'
                        'cp "$AGY_FIXTURES/$file" "$2"\n'
                    ),
                    "getent": '#!/bin/sh\nprintf "fixture:x:1000:1000:fixture:%s:/bin/sh\\n" "$FIXTURE_HOME"\n',
                }
                for name, body in stubs.items():
                    target = commands / name
                    target.write_text(body)
                    target.chmod(0o755)
                wrapper = commands / "agy"
                script = (instruction.replace("/usr/local/bin/agy", str(wrapper))
                          .replace("/opt/agent-box-agy", str(root / "opt"))
                          .replace("/usr/bin/getent", str(commands / "getent")))
                env = {**os.environ, "PATH": str(commands) + os.pathsep + os.defpath, "TMPDIR": tmp,
                       "HOME": "/poisoned", "AGY_FIXTURES": tmp, "FIXTURE_HOME": str(root / "home")}
                result = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True)
                if arch in {"amd64", "arm64"} and checksum == "valid":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(wrapper.is_file())
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(wrapper.exists())
                    self.assertFalse((root / "opt" / "agy").exists())


class BrowserToolingTests(unittest.TestCase):
    def test_workspace_image_does_not_duplicate_the_managed_browser_runtime(self):
        """Browser enablement must not add a second Chromium download/build path."""
        text = containerfile_text()
        for removed in ('TOOLS_BROWSER', '@playwright/mcp', 'PLAYWRIGHT_BROWSERS_PATH',
                        'agent-box-browser-smoke'):
            self.assertNotIn(removed, text)
        self.assertIn('apt-get install -y --no-install-recommends nodejs', text)
        self.assertIn('jscpd@5.0.16', text)

    def test_package_download_cache_survives_layer_refresh(self):
        """Build caches must survive installs without entering image layers."""
        text = containerfile_text()
        self.assertNotIn("npm cache clean", text)
        self.assertNotIn("apt-get clean", text)
        instructions = re.split(r"\n(?=[A-Z]+ )", text)
        for instruction in instructions:
            if "npm install --global" in instruction:
                self.assertIn("type=cache,id=agent-box-npm,target=/root/.npm", instruction)
            if "apt-get update;" in instruction or "install --with-deps chromium" in instruction:
                self.assertIn("type=cache,id=agent-box-apt,target=/var/cache/apt,sharing=locked", instruction)
        self.assertIn("rm -f /etc/apt/apt.conf.d/docker-clean", text)


class ImageSurfaceTests(unittest.TestCase):
    def test_update_installs_current_npm_over_the_bundled_one(self):
        """Node.js 22 bundles an npm whose own dependencies lag behind their
        fixes; upgrading npm before the Node.js refresh would be undone by it,
        and upgrading it after the agents would leave them installed by the
        old one."""
        text = containerfile_text()
        upgrade = text.index("npm install --global npm@latest")
        self.assertLess(text.index("ARG TOOLS_REFRESH="), upgrade)
        self.assertLess(text.rindex("apt-get install -y --no-install-recommends nodejs"), upgrade)
        self.assertLess(upgrade, text.index("@openai/codex@latest"))

    def test_current_npm_still_runs_claude_codes_postinstall(self):
        """Current npm blocks install scripts that are not allowed by name;
        Claude Code's postinstall places its native binary, and without it
        `claude --version` fails the build."""
        install = next(i for i in re.split(r"\n(?=[A-Z]+ )", containerfile_text())
                       if "@anthropic-ai/claude-code@latest" in i)
        self.assertIn("--allow-scripts=@anthropic-ai/claude-code", install)

    def test_the_image_records_its_nested_podman_ranges(self):
        """A launch compares them with what its own Podman can delegate."""
        from agent_box import runtime
        text = containerfile_text()
        for kind, label in runtime.IMAGE_ID_RANGE_LABELS.items():
            self.assertIn(f'{label}="${{PODMAN_{kind.upper()}_RANGES}}"', text)

    def test_pebble_is_removed_without_invalidating_stable_layers(self):
        """The base's unpackaged Pebble is never run and carries its own Go
        advisories; removing it above the browser or jscpd layers would
        rebuild them, and the sanity check catches a base that moves it."""
        text = containerfile_text()
        removal = text.index("rm -rf /usr/bin/pebble /var/lib/pebble")
        for stable in ("jscpd@5.0.16"):
            self.assertLess(text.index(stable), removal)
        self.assertLess(removal, text.index("ARG TOOLS_REFRESH="))
        self.assertIn("test ! -e /usr/bin/pebble", text)

    def test_no_binfmt_entry_can_hide_the_hosts_emulation(self):
        """Rootless podman build registers any binfmt.d entry in a fresh
        binfmt_misc instance for the nested user namespace, which hides the
        host's qemu registrations: python3.14-minimal's entry made arm64
        builds and later runs fail with "Exec format error". dpkg must keep
        later installs from adding one, the removal must not rebuild the
        stable layers, and the sanity check must catch a base that ships one."""
        text = containerfile_text()
        exclusion = text.index("> /etc/dpkg/dpkg.cfg.d/agent-box-binfmt")
        self.assertIn("printf 'path-exclude=%s/*\\n' /etc/binfmt.d /run/binfmt.d /usr/lib/binfmt.d", text)
        for stable in ("jscpd@5.0.16"):
            self.assertLess(text.index(stable), exclusion)
        self.assertLess(exclusion, text.index("ARG TOOLS_REFRESH="))
        self.assertIn("rm -f /etc/binfmt.d/*.conf /run/binfmt.d/*.conf /usr/lib/binfmt.d/*.conf", text)
        self.assertIn("""test -z "$(find /etc/binfmt.d /run/binfmt.d /usr/lib/binfmt.d -name '*.conf' 2>/dev/null)\"""", text)


class IdentityValidationShellTests(unittest.TestCase):
    """Run the Containerfile's own validation snippet through /bin/sh.

    Extracting and executing the real snippet keeps this honest: it tests the
    shipped shell logic, not a paraphrase of it.
    """

    @classmethod
    def setUpClass(cls):
        text = containerfile_text()
        start = text.index("RUN set -eu; \\\n    missing=\"\";")
        end = text.index("\n\nRUN set -eux;", start)
        snippet = text[start:end]
        snippet = snippet[len("RUN "):]
        # Un-escape the Containerfile line continuations into a shell script.
        cls.script = re.sub(r"\\\n\s*", " ", snippet)

    def _run(self, env):
        if not shutil.which("sh"):  # pragma: no cover - POSIX hosts only
            self.skipTest("no POSIX shell available")
        return subprocess.run(
            ["sh", "-c", self.script], env=env, capture_output=True, text=True,
        )

    def test_missing_args_fail_with_actionable_message(self):
        result = self._run({"PATH": "/usr/bin:/bin"})
        self.assertNotEqual(result.returncode, 0)
        for name in REQUIRED_ARGS:
            self.assertIn(name, result.stderr)
        self.assertIn("agent-box build", result.stderr)

    def test_complete_args_succeed(self):
        result = self._run({
            "PATH": "/usr/bin:/bin", "USER_NAME": "alex", "USER_UID": "1000",
            "USER_GID": "1000", "USER_HOME": "/home/alex",
        })
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("alex", result.stdout)

    def test_non_numeric_uid_rejected(self):
        result = self._run({
            "PATH": "/usr/bin:/bin", "USER_NAME": "alex", "USER_UID": "root",
            "USER_GID": "1000", "USER_HOME": "/home/alex",
        })
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("USER_UID must be numeric", result.stderr)

    def test_relative_home_rejected(self):
        result = self._run({
            "PATH": "/usr/bin:/bin", "USER_NAME": "alex", "USER_UID": "1000",
            "USER_GID": "1000", "USER_HOME": "home/alex",
        })
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("USER_HOME must be an absolute path", result.stderr)

    def test_partial_args_still_fail(self):
        result = self._run({"PATH": "/usr/bin:/bin", "USER_NAME": "alex", "USER_UID": "1000"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("USER_GID", result.stderr)
        self.assertIn("USER_HOME", result.stderr)
        self.assertNotIn(" USER_NAME", result.stderr.split("\n")[0])


if __name__ == "__main__":
    sys.exit(unittest.main())
