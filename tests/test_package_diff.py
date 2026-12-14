"""Tests for container/cosmic-atomic-nix-diff and scripts/add-package-label.sh.

skopeo, cosign, rpm-ostree and podman are replaced by small fake commands
(see MOCK below), so the tests need no network, registry or container
runtime. Run with:

  nix flake check                          # sandboxed, as CI does
  python3 -m unittest discover -s tests -v # from the repo root
"""

import base64
import contextlib
import gzip
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
from unittest import mock

sys.dont_write_bytecode = True

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIFF_TOOL = os.path.join(ROOT, "container", "cosmic-atomic-nix-diff")
LABEL_SCRIPT = os.path.join(ROOT, "scripts", "add-package-label.sh")
CONTAINERFILE = os.path.join(ROOT, "container", "Containerfile")

DIGEST = "sha256:" + "a" * 64
LABEL = "io.github.cosmic-atomic-nix.packages"

# When the booted deployment was built, and the `pushed_since` bound that
# gives the Bodhi query: BODHI_MARGIN (30 days) earlier.
BOOTED_TIMESTAMP = 1794268800  # 2026-11-10 00:00:00 UTC
BOOTED_WINDOW = "2026-10-11 00:00:00"

LOCAL_LIST = (
    "bash.x86_64\t5.3.0-1.fc45\n"
    "kernel.x86_64\t6.17.0-300.fc45\n"
    "kernel.x86_64\t6.17.1-300.fc45\n"
    "old.noarch\t1.0-1.fc45\n"
    "same.x86_64\t1.0-1.fc45\n"
)
REMOTE_LIST = (
    "bash.x86_64\t5.3.0-2.fc45\n"
    "kernel.x86_64\t6.17.4-300.fc45\n"
    "new.x86_64\t2:1.0-1.fc45\n"
    "same.x86_64\t1.0-1.fc45\n"
)

# `rpm -qa --qf '%{NAME}.%{ARCH}\t%{SOURCERPM}\n'` on the booted system, used
# to turn binary package names into the source names Bodhi knows.
RPM_QA = (
    "bash.x86_64\tbash-5.3.0-1.fc45.src.rpm\n"
    "kernel.x86_64\tkernel-6.17.1-300.fc45.src.rpm\n"
    "old.noarch\told-1.0-1.fc45.src.rpm\n"
    "same.x86_64\tsame-1.0-1.fc45.src.rpm\n"
    "gpg-pubkey.(none)\t(none)\n"
)


def bodhi_update(alias, nvrs, severity="low", cves=(), extra_bugs=()):
    """One Bodhi update as the /updates/ endpoint returns it."""
    bugs = [{"bug_id": 1, "title": f"{cve} pkg: a flaw [fedora-all]"}
            for cve in cves]
    bugs += [{"bug_id": 2, "title": title} for title in extra_bugs]
    return {"alias": alias, "type": "security", "severity": severity,
            "bugs": bugs, "builds": [{"nvr": nvr} for nvr in nvrs]}

# One fake for every external command. It logs its arguments as a JSON line
# to $MOCK_LOG and behaves according to MOCK_* environment variables.
MOCK = r'''
import json, os, re, sys
name = os.path.basename(sys.argv[0])
args = sys.argv[1:]
with open(os.environ["MOCK_LOG"], "a") as f:
    f.write(json.dumps([name] + args) + "\n")

def read(var):
    with open(os.environ[var]) as f:
        return f.read()

if name == "skopeo":
    if os.environ.get("MOCK_SKOPEO_FAIL"):
        sys.stderr.write("manifest unknown\n")
        sys.exit(1)
    sys.stdout.write(read("MOCK_SKOPEO_JSON"))
elif name == "cosign":
    if os.environ.get("MOCK_COSIGN_FAIL"):
        sys.stderr.write("Error: no matching signatures\x1b[2J\n")
        sys.exit(1)
    sys.stdout.write("[]\n")
elif name == "nix":
    if os.environ.get("MOCK_NIX_FAIL"):
        sys.stderr.write("error: unable to download nixpkgs\x1b[2J\n")
        sys.exit(1)
    sys.stdout.write(os.environ["MOCK_NIX_OUT"] + "\n")
elif name == "rpm-ostree":
    sys.stdout.write(read("MOCK_RPMOSTREE_JSON"))
elif name == "rpm":
    if os.environ.get("MOCK_RPM_FAIL"):
        sys.stderr.write("rpmdb: damaged header\n")
        sys.exit(1)
    sys.stdout.write(read("MOCK_RPM_QA"))
elif name == "podman":
    state = os.environ["MOCK_PODMAN_STATE"]
    if args[0] == "run":
        sys.stdout.write(read("MOCK_PODMAN_LIST"))
    elif args[0] == "build":
        cfile = args[args.index("-f") + 1]
        with open(cfile) as f:
            m = re.search(r'^LABEL (\S+)="([^"]*)"$', f.read(), re.M)
        with open(state, "w") as f:
            json.dump({m[1]: m[2]}, f)
    elif args[:2] == ["image", "inspect"]:
        key = re.search(r'index \.Labels "([^"]+)"', args[args.index("--format") + 1])[1]
        with open(state) as f:
            sys.stdout.write(json.load(f).get(key, "") + "\n")
    else:
        sys.exit("unexpected podman call: %r" % args)
else:
    sys.exit("unknown mock " + name)
'''


def load_tool():
    loader = importlib.machinery.SourceFileLoader("cand_diff", DIFF_TOOL)
    spec = importlib.util.spec_from_loader("cand_diff", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def encode(text, compress=None):
    data = (compress or (lambda b: gzip.compress(b, mtime=0)))(text.encode())
    return base64.b64encode(data).decode()


class MockEnv:
    """Temp dir with fake commands, fixtures and a call log."""

    def __init__(self, commands):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.bin = os.path.join(self.dir, "bin")
        os.mkdir(self.bin)
        self.script = os.path.join(self.dir, "mock.py")
        with open(self.script, "w") as f:
            f.write(MOCK)
        for name in commands:
            self.add_command(self.bin, name)
        # What the fake `nix build` prints: a store path with bin/cosign.
        self.nix_out = os.path.join(self.dir, "nix-store-cosign")
        os.makedirs(os.path.join(self.nix_out, "bin"))
        self.add_command(os.path.join(self.nix_out, "bin"), "cosign")
        self.log = self.path("calls.log")
        open(self.log, "w").close()
        self.env = {
            "MOCK_LOG": self.log,
            "MOCK_PODMAN_STATE": self.path("podman-state.json"),
            "MOCK_NIX_OUT": self.nix_out,
        }

    def add_command(self, directory, name):
        path = os.path.join(directory, name)
        with open(path, "w") as f:
            f.write(f"#!{sys.executable}\n"
                    f"exec(open({self.script!r}).read())\n")
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)

    def remove_command(self, name):
        os.remove(os.path.join(self.bin, name))

    def path(self, name):
        return os.path.join(self.dir, name)

    def write(self, name, content):
        with open(self.path(name), "w") as f:
            f.write(content)
        return self.path(name)

    def calls(self, name=None):
        with open(self.log) as f:
            calls = [json.loads(line) for line in f]
        return [c for c in calls if name is None or c[0] == name]

    def cleanup(self):
        self.tmp.cleanup()


class DiffToolTest(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()
        self.mocks = MockEnv(["skopeo", "cosign", "nix", "rpm-ostree", "rpm"])
        self.addCleanup(self.mocks.cleanup)
        self.local = self.mocks.write("packages.tsv", LOCAL_LIST)
        self.mocks.env["MOCK_RPM_QA"] = self.mocks.write("rpm-qa.txt", RPM_QA)
        self.set_remote(labels={LABEL: encode(REMOTE_LIST)})
        self.set_booted(
            "ostree-image-signed:docker://ghcr.io/me/cosmic-atomic-nix:latest")
        # No test reaches the network: Bodhi answers from this list instead.
        self.bodhi_updates = []
        self.bodhi_error = None
        # Raised by the first requests, one entry each, then exhausted; None
        # lets a request through. Used to fail some requests but not others.
        self.bodhi_errors = []
        self.bodhi_urls = []

    def fake_bodhi(self, url):
        """Stand in for http_json: filter, paginate and serve updates."""
        self.bodhi_urls.append(url)
        if self.bodhi_errors:
            error = self.bodhi_errors.pop(0)
            if error is not None:
                raise error
        if self.bodhi_error is not None:
            raise self.bodhi_error
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        wanted = set(query.get("packages", []))

        def keep(update):
            # Malformed entries are passed through: coping with them is the
            # tool's job, not the server's.
            if not isinstance(update, dict):
                return True
            return any(str(b.get("nvr", "")).rsplit("-", 2)[0] in wanted
                       for b in update.get("builds") or []
                       if isinstance(b, dict))

        matching = [u for u in self.bodhi_updates if keep(u)]
        rows = int(query["rows_per_page"][0])
        page = int(query["page"][0])
        return {"page": page,
                "pages": max(1, -(-len(matching) // rows)),
                "total": len(matching),
                "updates": matching[(page - 1) * rows:page * rows]}

    def set_remote(self, labels, digest=DIGEST, created="2026-11-17T04:10:00Z"):
        self.mocks.env["MOCK_SKOPEO_JSON"] = self.mocks.write(
            "skopeo.json",
            json.dumps({"Digest": digest, "Created": created, "Labels": labels}))

    def set_booted(self, ref, timestamp=BOOTED_TIMESTAMP):
        booted = {"booted": True, "container-image-reference": ref}
        if timestamp is not None:
            booted["timestamp"] = timestamp
        self.mocks.env["MOCK_RPMOSTREE_JSON"] = self.mocks.write(
            "status.json", json.dumps({"deployments": [
                {"booted": False,
                 "container-image-reference": "ostree-image-signed:docker://x/old:1"},
                booted,
            ]}))

    def run_tool(self, *args, cosign=True, nix=True, env=None):
        """Run main() in-process; returns (exit code, stdout, stderr).

        cosign/nix=False remove that command from PATH.
        """
        if not cosign:
            self.mocks.remove_command("cosign")
        if not nix:
            self.mocks.remove_command("nix")
        environ = {"PATH": self.mocks.bin, **self.mocks.env, **(env or {})}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True), \
                mock.patch.object(self.tool, "LOCAL_LIST", self.local), \
                mock.patch.object(self.tool, "http_json", self.fake_bodhi), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = self.tool.main(["cosmic-atomic-nix-diff", *args])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def assert_failed(self, result, message):
        code, out, err = result
        self.assertEqual(code, 2, (out, err))
        self.assertIn(message, err)
        self.assertNotIn("Changed", out)
        self.assertNotIn("\x1b", out + err)

    # --- normal operation ------------------------------------------------

    def test_verified_diff(self):
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        self.assertIn("Signature: verified with /etc/pki/containers/cosign.pub", out)
        self.assertIn("Changed (2):\n"
                      "  bash.x86_64 5.3.0-1.fc45 -> 5.3.0-2.fc45\n"
                      "  kernel.x86_64 6.17.0-300.fc45, 6.17.1-300.fc45"
                      " -> 6.17.4-300.fc45\n", out)
        self.assertIn("Removed (1):\n  old.noarch 1.0-1.fc45\n", out)
        self.assertIn("Added (1):\n  new.x86_64 2:1.0-1.fc45\n", out)
        self.assertNotIn("same.x86_64", out)

    def test_follows_booted_image_and_verifies_inspected_digest(self):
        self.run_tool()
        self.assertEqual(self.mocks.calls("skopeo"), [[
            "skopeo", "inspect", "--no-tags",
            "docker://ghcr.io/me/cosmic-atomic-nix:latest"]])
        self.assertEqual(self.mocks.calls("cosign"), [[
            "cosign", "verify", "--key", "/etc/pki/containers/cosign.pub",
            f"ghcr.io/me/cosmic-atomic-nix@{DIGEST}"]])

    def test_explicit_image(self):
        code, _, err = self.run_tool("ghcr.io/me/other:testing")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.mocks.calls("skopeo")[0][-1],
                         "docker://ghcr.io/me/other:testing")
        # rpm-ostree is only read to date the booted system for the security
        # window, never to choose the image. With --no-cve it is not run at
        # all, which test_no_cve_with_an_explicit_image checks.
        self.assertEqual(self.mocks.calls("rpm-ostree"),
                         [["rpm-ostree", "status", "--booted", "--json"]])

    def test_no_changes(self):
        self.set_remote(labels={LABEL: encode(LOCAL_LIST)})
        code, out, _ = self.run_tool()
        self.assertEqual(code, 0)
        self.assertTrue(out.endswith("No package changes.\n"))

    def test_without_cosign_or_nix_marks_output_unverified(self):
        code, out, err = self.run_tool(cosign=False, nix=False)
        self.assertEqual(code, 0, err)
        self.assertIn("NOT VERIFIED (cosign not found and nix not available)", out)
        self.assertIn("cosign verify --key /etc/pki/containers/cosign.pub "
                      f"ghcr.io/me/cosmic-atomic-nix@{DIGEST}", out)
        self.assertIn("Changed (2):", out)

    # --- cosign from nix ------------------------------------------------------

    def test_cosign_on_path_does_not_use_nix(self):
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.mocks.calls("nix"), [])
        self.assertNotIn("building nixpkgs#cosign", err)

    def test_cosign_built_with_nix_when_not_on_path(self):
        code, out, err = self.run_tool(cosign=False)
        self.assertEqual(code, 0, err)
        self.assertIn("building nixpkgs#cosign with nix", err)
        self.assertEqual(self.mocks.calls("nix"), [[
            "nix", "build", "--no-link", "--print-out-paths",
            "nixpkgs#cosign"]])
        # The cosign from the nix output path did the verification.
        self.assertEqual(self.mocks.calls("cosign"), [[
            "cosign", "verify", "--key", "/etc/pki/containers/cosign.pub",
            f"ghcr.io/me/cosmic-atomic-nix@{DIGEST}"]])
        self.assertIn("Signature: verified", out)
        self.assertIn("Changed (2):", out)

    def test_nix_built_cosign_failure_shows_nothing(self):
        code, out, err = self.run_tool(cosign=False, env={"MOCK_COSIGN_FAIL": "1"})
        self.assert_failed((code, out, err), "signature verification failed")
        self.assertEqual(out, "")

    def test_nix_build_failure_marks_output_unverified(self):
        code, out, err = self.run_tool(cosign=False, env={"MOCK_NIX_FAIL": "1"})
        self.assertEqual(code, 0, err)
        self.assertIn("NOT VERIFIED (nix build nixpkgs#cosign failed)", out)
        self.assertIn("unable to download nixpkgs", err)
        self.assertNotIn("\x1b", out + err)
        self.assertEqual(self.mocks.calls("cosign"), [])

    def test_nix_output_without_cosign_marks_output_unverified(self):
        empty = self.mocks.path("empty-out")
        os.mkdir(empty)
        code, out, err = self.run_tool(cosign=False, env={"MOCK_NIX_OUT": empty})
        self.assertEqual(code, 0, err)
        self.assertIn("NOT VERIFIED (nix build nixpkgs#cosign did not produce "
                      "bin/cosign)", out)

    def test_nix_not_used_for_non_registry_image(self):
        self.run_tool("containers-storage:localhost/x:latest", cosign=False)
        self.assertEqual(self.mocks.calls("nix"), [])

    def test_non_registry_image_is_unverified(self):
        code, out, _ = self.run_tool("containers-storage:localhost/x:latest")
        self.assertEqual(code, 0)
        self.assertIn("NOT VERIFIED (not a registry image)", out)
        self.assertEqual(self.mocks.calls("cosign"), [])

    def test_reference_conversion(self):
        cases = {
            "ostree-image-signed:docker://ghcr.io/a/b:latest":
                "docker://ghcr.io/a/b:latest",
            "ostree-unverified-image:docker://ghcr.io/a/b:1":
                "docker://ghcr.io/a/b:1",
            "ostree-unverified-registry:quay.io/a/b:45":
                "docker://quay.io/a/b:45",
            "ostree-remote-registry:fedora:quay.io/a/b:45":
                "docker://quay.io/a/b:45",
            "ostree-remote-image:fedora:docker://quay.io/a/b:45":
                "docker://quay.io/a/b:45",
            "ostree-unverified-image:containers-storage:localhost/x:1":
                "containers-storage:localhost/x:1",
            "ghcr.io/a/b": "docker://ghcr.io/a/b",
            "-rf": "docker://-rf",
        }
        for ref, want in cases.items():
            self.assertEqual(self.tool.to_skopeo_ref(ref), want, ref)

    def test_repository(self):
        cases = {
            "docker://ghcr.io/a/b": "ghcr.io/a/b",
            "docker://ghcr.io/a/b:latest": "ghcr.io/a/b",
            f"docker://ghcr.io/a/b@{DIGEST}": "ghcr.io/a/b",
            "docker://localhost:5000/a/b:tag": "localhost:5000/a/b",
            f"docker://localhost:5000/a/b@{DIGEST}": "localhost:5000/a/b",
        }
        for ref, want in cases.items():
            self.assertEqual(self.tool.repository(ref), want, ref)

    # --- security summary ---------------------------------------------------

    def test_security_summary_counts_advisories_in_the_version_range(self):
        # bash moves 5.3.0-1 -> 5.3.0-2, kernel 6.17.1 -> 6.17.4. The -1 build
        # is what the booted system already has and 6.17.5 is newer than the
        # image, so neither may be counted.
        self.bodhi_updates = [
            bodhi_update("FEDORA-1", ["bash-5.3.0-1.fc45"], "urgent",
                         ["CVE-2026-1111"]),
            bodhi_update("FEDORA-2", ["bash-5.3.0-2.fc45"], "high",
                         ["CVE-2026-2222", "CVE-2026-3333"]),
            bodhi_update("FEDORA-3", ["kernel-6.17.2-300.fc45"], "medium",
                         ["CVE-2026-4444"]),
            bodhi_update("FEDORA-4", ["kernel-6.17.4-300.fc45"], "low",
                         ["CVE-2026-4444"]),  # same CVE, counted once
            bodhi_update("FEDORA-5", ["kernel-6.17.5-300.fc45"], "urgent",
                         ["CVE-2026-5555"]),
        ]
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        self.assertIn("Security:  3 security updates in 2 packages "
                      "(1 high, 1 medium, 1 low), 3 CVEs\n", out)
        self.assertIn("  bash.x86_64 5.3.0-1.fc45 -> 5.3.0-2.fc45"
                      "  (1 security update, high)\n", out)
        self.assertIn("  kernel.x86_64 6.17.0-300.fc45, 6.17.1-300.fc45"
                      " -> 6.17.4-300.fc45  (2 security updates, medium)\n",
                      out)

    def test_no_security_updates(self):
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        self.assertIn("Security:  no security updates among the changed "
                      "packages\n", out)
        self.assertNotIn("security update,", out)

    def test_only_security_stable_updates_of_the_image_release_are_asked_for(self):
        self.run_tool()
        query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.bodhi_urls[0]).query)
        self.assertEqual(query["type"], ["security"])
        self.assertEqual(query["status"], ["stable"])
        self.assertEqual(query["releases"], ["F45"])
        # Source names, not the binary name.arch from the package list, and
        # only the packages that actually changed.
        self.assertEqual(sorted(query["packages"]), ["bash", "kernel"])

    def test_source_names_come_from_the_rpm_database(self):
        self.local = self.mocks.write(
            "sub-local.tsv", "glibc-common.x86_64\t2.42-1.fc45\n")
        self.set_remote(labels={LABEL: encode(
            "glibc-common.x86_64\t2.42-2.fc45\n")})
        self.mocks.write("rpm-qa.txt",
                         "glibc-common.x86_64\tglibc-2.42-1.fc45.src.rpm\n")
        self.bodhi_updates = [bodhi_update("FEDORA-9", ["glibc-2.42-2.fc45"],
                                           "medium", ["CVE-2026-7777"])]
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.bodhi_urls[0]).query)
        self.assertEqual(query["packages"], ["glibc"])
        self.assertIn("Security:  1 security update in 1 package "
                      "(1 medium), 1 CVE\n", out)

    def test_without_rpm_the_arch_suffix_is_dropped(self):
        code, out, err = self.run_tool(env={"MOCK_RPM_FAIL": "1"})
        self.assertEqual(code, 0, err)
        query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.bodhi_urls[0]).query)
        self.assertEqual(sorted(query["packages"]), ["bash", "kernel"])

    def test_failed_lookup_never_reports_a_clean_result(self):
        self.bodhi_error = OSError("Name or service not known")
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        self.assertIn("Security:  not checked (bodhi lookup failed: "
                      "Name or service not known)\n", out)
        self.assertIn("Changed (2):", out)  # the diff still prints

    def test_lookup_failure_is_never_fatal(self):
        self.bodhi_error = RuntimeError("boom\x1b[2J")
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        self.assertIn("Security:  not checked (", out)
        self.assertNotIn("\x1b", out + err)
        self.assertIn("Changed (2):", out)

    def test_no_cve_skips_the_lookup(self):
        self.bodhi_updates = [bodhi_update("FEDORA-2", ["bash-5.3.0-2.fc45"])]
        code, out, err = self.run_tool("--no-cve")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.bodhi_urls, [])
        self.assertNotIn("Security:", out)
        self.assertIn("Changed (2):", out)
        self.assertIn("  bash.x86_64 5.3.0-1.fc45 -> 5.3.0-2.fc45\n", out)

    def test_no_cve_with_an_explicit_image(self):
        code, _, err = self.run_tool("--no-cve", "ghcr.io/me/other:testing")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.mocks.calls("skopeo")[0][-1],
                         "docker://ghcr.io/me/other:testing")
        self.assertEqual(self.bodhi_urls, [])

    def test_unchanged_image_asks_nothing(self):
        self.set_remote(labels={LABEL: encode(LOCAL_LIST)})
        self.run_tool()
        self.assertEqual(self.bodhi_urls, [])

    def test_pagination(self):
        self.bodhi_updates = [
            bodhi_update(f"FEDORA-{i}", [f"bash-5.3.0-2.fc45"])
            for i in range(3)
        ]
        with mock.patch.object(self.tool, "BODHI_ROWS", 1):
            code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.bodhi_urls), 3)
        self.assertIn("Security:  3 security updates in 1 package (3 low)\n",
                      out)

    def test_request_budget_marks_the_result_incomplete(self):
        self.bodhi_updates = [
            bodhi_update("FEDORA-1", ["bash-5.3.0-2.fc45"], "high"),
            bodhi_update("FEDORA-2", ["kernel-6.17.4-300.fc45"], "low"),
        ]
        with mock.patch.object(self.tool, "BODHI_PACKAGES", 1), \
                mock.patch.object(self.tool, "BODHI_REQUESTS", 1):
            code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.bodhi_urls), 1)
        self.assertIn("Security:  at least 1 security update in 1 package "
                      "(1 high); lookup cut short", out)

    def test_the_lookup_is_bounded_by_the_booted_build_date(self):
        # Without this bound Bodhi returns the release's whole security
        # history for every package asked about, which cannot arrive inside
        # any sensible timeout.
        self.run_tool()
        query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.bodhi_urls[0]).query)
        self.assertEqual(query["pushed_since"], [BOOTED_WINDOW])

    def test_without_a_booted_timestamp_the_whole_history_is_asked_for(self):
        self.set_booted(
            "ostree-image-signed:docker://ghcr.io/me/cosmic-atomic-nix:latest",
            timestamp=None)
        self.bodhi_updates = [bodhi_update("FEDORA-1", ["bash-5.3.0-2.fc45"],
                                           "high")]
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.bodhi_urls[0]).query)
        self.assertNotIn("pushed_since", query)
        # Slower, but still a complete answer.
        self.assertIn("Security:  1 security update in 1 package (1 high)\n",
                      out)

    def test_a_timestamp_in_the_future_is_ignored(self):
        # A skewed clock must not shrink the window to nothing and make the
        # image look clean.
        self.set_booted(
            "ostree-image-signed:docker://ghcr.io/me/cosmic-atomic-nix:latest",
            timestamp=int(time.time()) + 86400)
        self.run_tool()
        query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.bodhi_urls[0]).query)
        self.assertNotIn("pushed_since", query)

    def test_a_timed_out_batch_does_not_abandon_the_others(self):
        self.bodhi_updates = [
            bodhi_update("FEDORA-1", ["bash-5.3.0-2.fc45"], "high"),
            bodhi_update("FEDORA-2", ["kernel-6.17.4-300.fc45"], "low"),
        ]
        self.bodhi_errors = [TimeoutError("The read operation timed out")]
        with mock.patch.object(self.tool, "BODHI_PACKAGES", 1):
            code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        # Two requests: the timed-out batch is not retried, because the query
        # was already too slow, and kernel is still asked about after bash
        # failed.
        self.assertEqual(len(self.bodhi_urls), 2)
        self.assertIn("packages=bash", self.bodhi_urls[0])
        self.assertIn("packages=kernel", self.bodhi_urls[1])
        self.assertIn("Security:  at least 1 security update in 1 package "
                      "(1 low); bodhi lookup failed: "
                      "The read operation timed out\n", out)
        self.assertIn("Changed (2):", out)

    def test_a_connection_error_is_retried_once(self):
        self.bodhi_updates = [
            bodhi_update("FEDORA-1", ["bash-5.3.0-2.fc45"], "high")]
        self.bodhi_errors = [OSError("connection reset by peer")]
        with mock.patch.object(self.tool, "BODHI_BACKOFF", 0):
            code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.bodhi_urls), 2)
        self.assertEqual(self.bodhi_urls[0], self.bodhi_urls[1])
        # The retry succeeded, so the result is complete.
        self.assertIn("Security:  1 security update in 1 package (1 high)\n",
                      out)

    def test_hostile_bodhi_answer_is_ignored_or_escaped(self):
        self.bodhi_updates = [
            {"alias": "FEDORA-\x1b[2J", "severity": "high",
             "builds": [{"nvr": "bash-5.3.0-2.fc45"}], "bugs": []},
            {"alias": "FEDORA-OK", "severity": "\x1b[2Jcritical",
             "builds": [{"nvr": "bash-5.3.0-2.fc45"},
                        {"nvr": "evil\x1b[2J-1-1"}, {"nvr": 7}, "not a dict"],
             "bugs": [{"title": "CVE-2026-0001 x"}, "not a dict", None]},
            "not a dict",
        ]
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        self.assertNotIn("\x1b", out + err)
        # The escaped alias is dropped, the bad severity falls back, and the
        # malformed NVRs never match a package.
        self.assertIn("Security:  1 security update in 1 package "
                      "(1 unspecified), 1 CVE\n", out)

    def test_cve_ids_are_only_taken_from_bug_titles_that_have_them(self):
        self.bodhi_updates = [
            bodhi_update("FEDORA-1", ["bash-5.3.0-2.fc45"], "high",
                         extra_bugs=["bash-5.3.0 is broken"]),
        ]
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        # A security update with no CVE in its bugs still counts as one.
        self.assertIn("Security:  1 security update in 1 package (1 high)\n",
                      out)

    def test_unknown_release_is_not_looked_up(self):
        self.local = self.mocks.write("el-local.tsv", "a.x86_64\t1.0-1.el9\n")
        self.set_remote(labels={LABEL: encode("a.x86_64\t1.0-2.el9\n")})
        code, out, err = self.run_tool()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.bodhi_urls, [])
        self.assertIn("Security:  not checked (cannot tell which Fedora "
                      "release the image is)\n", out)

    def test_rpmvercmp(self):
        cases = [
            ("1.0", "1.0", 0), ("1.0", "1.1", -1), ("1.1", "1.0", 1),
            ("1.0", "1.0.1", -1), ("2.0", "10.0", -1), ("1.0a", "1.0", 1),
            ("1.0~rc1", "1.0", -1), ("1.0~rc1", "1.0~rc2", -1),
            ("1.0^", "1.0", 1), ("1.0^1", "1.0^2", -1), ("007", "7", 0),
            ("1.fc45", "1.fc45", 0), ("a", "1", -1), ("1b", "1", 1),
        ]
        for a, b, want in cases:
            self.assertEqual(self.tool.rpmvercmp(a, b), want, (a, b))
            self.assertEqual(self.tool.rpmvercmp(b, a), -want, (b, a))

    def test_evr_cmp_and_newest(self):
        self.assertEqual(
            self.tool.evr_cmp("8.21.0-9.fc45", "8.21.0-13.fc45"), -1)
        self.assertEqual(self.tool.evr_cmp("2:1.0-1.fc45", "1:9.0-1.fc45"), 1)
        # Bodhi reports plain NVRs, so an epoch with no counterpart is ignored.
        self.assertEqual(self.tool.evr_cmp("2:1.0-1.fc45", "1.0-1.fc45"), 0)
        self.assertEqual(
            self.tool.newest(["6.17.0-300.fc45", "6.17.1-300.fc45"]),
            "6.17.1-300.fc45")

    # --- errors ----------------------------------------------------------

    def test_digest_pinned_booted_image(self):
        self.set_booted(f"ostree-image-signed:docker://ghcr.io/a/b@{DIGEST}")
        self.assert_failed(self.run_tool(), "pinned to a digest")

    def test_missing_label(self):
        self.set_remote(labels={"other": "x"})
        self.assert_failed(self.run_tool(), "has no " + LABEL)

    def test_skopeo_failure(self):
        self.assert_failed(self.run_tool(env={"MOCK_SKOPEO_FAIL": "1"}),
                           "skopeo inspect")

    def test_invalid_local_list(self):
        self.local = self.mocks.write("bad-local.tsv", "not a package line\n")
        self.assert_failed(self.run_tool(), "not a valid package entry")

    # --- 1: signature verification ----------------------------------------

    def test_failed_signature_shows_nothing(self):
        code, out, err = self.run_tool(env={"MOCK_COSIGN_FAIL": "1"})
        self.assert_failed((code, out, err), "signature verification failed")
        self.assertIn("\\x1b[2J", err)  # cosign's stderr is escaped too
        self.assertEqual(out, "")

    def test_signature_checked_before_label_is_decoded(self):
        # A forged, malformed label must be rejected for its signature, not
        # parsed first.
        self.set_remote(labels={LABEL: encode("evil\x1b[2J\tx\n")})
        self.assert_failed(self.run_tool(env={"MOCK_COSIGN_FAIL": "1"}),
                           "signature verification failed")

    def test_invalid_digest_is_not_verified(self):
        self.set_remote(labels={LABEL: encode(REMOTE_LIST)},
                        digest="sha256:zz\x1b[2J")
        self.assert_failed(self.run_tool(), "invalid digest")
        self.assertEqual(self.mocks.calls("cosign"), [])

    # --- 3: size limits -----------------------------------------------------

    def test_gzip_bomb(self):
        bomb = encode("\0" * (64 * 1024 * 1024),
                      compress=lambda b: gzip.compress(b, 9, mtime=0))
        self.assertLess(len(bomb), 200_000)
        self.set_remote(labels={LABEL: bomb})
        start = time.monotonic()
        self.assert_failed(self.run_tool(), "expands to more than")
        self.assertLess(time.monotonic() - start, 10)

    def test_oversized_encoded_label(self):
        self.set_remote(labels={LABEL: "A" * (self.tool.MAX_ENCODED + 4)})
        self.assert_failed(self.run_tool(), "label is too large")

    def test_trailing_data(self):
        raw = gzip.compress(REMOTE_LIST.encode(), mtime=0) + b"junk"
        self.set_remote(labels={LABEL: base64.b64encode(raw).decode()})
        self.assert_failed(self.run_tool(), "not a single complete gzip stream")

    def test_concatenated_gzip_streams(self):
        part = gzip.compress(REMOTE_LIST.encode(), mtime=0)
        self.set_remote(labels={LABEL: base64.b64encode(part + part).decode()})
        self.assert_failed(self.run_tool(), "not a single complete gzip stream")

    def test_truncated_gzip(self):
        raw = gzip.compress(REMOTE_LIST.encode(), mtime=0)[:-8]
        self.set_remote(labels={LABEL: base64.b64encode(raw).decode()})
        self.assert_failed(self.run_tool(), "not a single complete gzip stream")

    def test_not_base64(self):
        self.set_remote(labels={LABEL: "!!!not base64"})
        self.assert_failed(self.run_tool(), "cannot decode")

    def test_not_gzip(self):
        self.set_remote(labels={LABEL: base64.b64encode(b"plain").decode()})
        self.assert_failed(self.run_tool(), "cannot decode")

    # --- 4: escape sequences ------------------------------------------------

    def test_escape_sequence_in_label_rejects_list(self):
        self.set_remote(labels={LABEL: encode(
            REMOTE_LIST + "evil\x1b[2K.x86_64\t1-1\n")})
        code, out, err = self.run_tool()
        self.assert_failed((code, out, err), "line 5 is not a valid package entry")
        self.assertIn("\\x1b[2K", err)

    def test_invalid_entries_rejected(self):
        bad_lines = [
            "bash.x86_64 5.3.0-1.fc45",       # space instead of tab
            "bash.x86_64\t5.3.0",             # no release
            "bash.x86_64\t5.3.0-1-\x07",      # control character
            "bash.x86_64\tx:5.3.0-1",         # non-numeric epoch
            "b\u00e4sh.x86_64\t5.3.0-1",      # non-ASCII
            "\t5.3.0-1",                      # no name
        ]
        for line in bad_lines:
            with self.subTest(line=line):
                self.mocks.env.pop("MOCK_COSIGN_FAIL", None)
                self.set_remote(labels={LABEL: encode(REMOTE_LIST + line + "\n")})
                code, _, err = self.run_tool()
                self.assertEqual(code, 2, err)

    def test_escape_sequence_in_created_is_escaped(self):
        self.set_remote(labels={LABEL: encode(REMOTE_LIST)},
                        created="\x1b[31mRED\x1b[0m\nSignature: verified")
        code, out, _ = self.run_tool()
        self.assertEqual(code, 0)
        self.assertNotIn("\x1b", out)
        self.assertIn("Created:   \\x1b[31mRED\\x1b[0m\\nSignature: verified\n", out)


class LabelScriptTest(unittest.TestCase):
    def setUp(self):
        self.mocks = MockEnv(["podman"])
        self.addCleanup(self.mocks.cleanup)

    def run_script(self, package_list, *args):
        self.mocks.env["MOCK_PODMAN_LIST"] = self.mocks.write("list.tsv", package_list)
        env = {**os.environ, **self.mocks.env,
               "PATH": self.mocks.bin + os.pathsep + os.environ.get("PATH", "")}
        args = args or ("ghcr.io/me/cosmic-atomic-nix:latest",)
        return subprocess.run(["bash", LABEL_SCRIPT, *args], env=env,
                              capture_output=True, text=True)

    def label(self):
        with open(self.mocks.env["MOCK_PODMAN_STATE"]) as f:
            return json.load(f)[LABEL]

    def test_label_round_trips_through_diff_tool(self):
        result = self.run_script(REMOTE_LIST)
        self.assertEqual(result.returncode, 0, result.stderr)
        tool = load_tool()
        self.assertEqual(tool.decode_label(self.label()), REMOTE_LIST)
        self.assertIn("Added io.github.cosmic-atomic-nix.packages label", result.stdout)

    def test_rebuilds_from_local_image_only(self):
        self.run_script(REMOTE_LIST)
        builds = [c for c in self.mocks.calls("podman") if c[1] == "build"]
        self.assertEqual(len(builds), 1)
        self.assertIn("--pull=never", builds[0])
        self.assertEqual(builds[0][builds[0].index("-t") + 1],
                         "ghcr.io/me/cosmic-atomic-nix:latest")

    def test_label_is_deterministic(self):
        self.run_script(REMOTE_LIST)
        first = self.label()
        self.run_script(REMOTE_LIST)
        self.assertEqual(self.label(), first)
        # gzip -n: no file name flag (FLG byte 3) and a zero MTIME (bytes 4-7),
        # so the label does not depend on when the build ran.
        header = base64.b64decode(first)[:8]
        self.assertEqual(header[3] & 0x08, 0)
        self.assertEqual(header[4:8], b"\0\0\0\0")

    def test_rejects_invalid_entries_before_building(self):
        result = self.run_script(REMOTE_LIST + "evil\x1b[2K.x86_64\t1-1\n")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unexpected package entries", result.stderr)
        self.assertFalse([c for c in self.mocks.calls("podman") if c[1] == "build"])

    def test_rejects_empty_list(self):
        result = self.run_script("")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("empty", result.stderr)

    def test_requires_image_argument(self):
        self.assertNotEqual(self.run_script(REMOTE_LIST, "a", "b").returncode, 0)
        self.assertEqual(self.mocks.calls("podman"), [])


class ConsistencyTest(unittest.TestCase):
    """The three files must agree on the label name, path and format."""

    def read(self, path):
        with open(path) as f:
            return f.read()

    def test_label_name_matches(self):
        tool = load_tool()
        script = re.search(r'^label="([^"]+)"$', self.read(LABEL_SCRIPT), re.M)[1]
        self.assertEqual(tool.LABEL, script)
        self.assertEqual(tool.LABEL, LABEL)

    def test_list_path_matches(self):
        tool = load_tool()
        script = re.search(r'^list_path="([^"]+)"$', self.read(LABEL_SCRIPT), re.M)[1]
        self.assertEqual(tool.LOCAL_LIST, script)
        self.assertIn(f"> {tool.LOCAL_LIST}", self.read(CONTAINERFILE))

    def test_containerfile_writes_expected_format(self):
        self.assertIn(r"rpm -qa --qf '%{NAME}.%{ARCH}\t%{EVR}\n'",
                      self.read(CONTAINERFILE))

    def test_shell_and_python_line_formats_agree(self):
        tool = load_tool()
        script = re.search(r"grep -Evn \$'([^']+)'", self.read(LABEL_SCRIPT))[1]
        shell_re = re.compile(script.replace("\\t", "\t"))
        samples = [
            "bash.x86_64\t5.3.0-1.fc45", "new.x86_64\t2:1.0-1.fc45",
            "python3.13-libs.x86_64\t3.13.1-1.fc45", "a+b.noarch\t1.0~rc1^g1-1",
            "bad line", "x\t1", "evil\x1b.x\t1-1", "x\ta:1-1",
        ]
        for line in samples:
            with self.subTest(line=line):
                self.assertEqual(bool(shell_re.fullmatch(line)),
                                 bool(tool.LINE_RE.fullmatch(line)))


if __name__ == "__main__":
    unittest.main()
