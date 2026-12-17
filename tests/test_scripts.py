"""scripts/sbom.sh and scripts/scan.sh run with stand-in syft and grype binaries (SYFT_BIN, GRYPE_BIN): what
each writes, and the exit codes the pipeline's allow_failure and the gate depend on."""
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
GOOD = "registry.example.com/team/app:1@sha256:" + "a" * 64
BAD = "registry.example.com/team/db:1@sha256:" + "b" * 64
GONE = "registry.example.com/team/gone:1@sha256:" + "c" * 64
CHART = "registry.example.com/team/chart:1@sha256:" + "d" * 64

# syft scan registry:REF ... -o cyclonedx-json=FILE. "gone" cannot be read, "chart" is a Helm chart.
SYFT = """#!/bin/sh
for arg; do case $arg in registry:*) ref=${arg#registry:} ;; cyclonedx-json=*) out=${arg#cyclonedx-json=} ;; esac; done
case $ref in
  *gone*) echo "GET $ref: MANIFEST_UNKNOWN" >&2; exit 1 ;;
  *chart*) echo "unsupported media type application/vnd.cncf.helm.config.v1+json" >&2; exit 1 ;;
esac
echo '{"bomFormat":"CycloneDX"}' > "$out"
"""
# grype db update|status, or grype sbom:FILE ... -o json=OUT. The SBOM of digest bbbb... has a finding.
GRYPE = """#!/bin/sh
case $1 in db) [ "$2" = update ] && [ -n "${NO_DB:-}" ] && exit 1; exit 0 ;; esac
for arg; do case $arg in json=*) out=${arg#json=} ;; esac; done
echo '{"matches":[]}' > "$out"
case $1 in *bbbb*) echo "ERROR discovered vulnerabilities at or above the severity threshold" >&2; exit 2 ;; esac
case $1 in *eeee*) echo "ERROR failed to load SBOM" >&2; exit 1 ;; esac
"""


class ScanScripts(unittest.TestCase):
    def setUp(self):
        # In the checkout, not /tmp: a runner may mount /tmp noexec, and the stand-ins must run.
        self.dir = Path(tempfile.mkdtemp(prefix=".e2e-scripts-", dir=SCRIPTS.parent))
        self.addCleanup(shutil.rmtree, self.dir)
        for name, body in (("syft", SYFT), ("grype", GRYPE)):
            (self.dir / name).write_text(textwrap.dedent(body))
            (self.dir / name).chmod(0o755)
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.dir), "SYFT_BIN": str(self.dir / "syft"),
                    "GRYPE_BIN": str(self.dir / "grype"), "MIRROR_SCAN_JOBS": "1"}

    def run_script(self, name, *args, **env):
        return subprocess.run(["sh", str(SCRIPTS / name), *args], cwd=self.dir, env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def write_list(self, *lines):
        (self.dir / "scan.txt").write_text("".join(f"{line}\n" for line in lines))

    def test_sbom_writes_one_per_digest_lists_the_unreadable_and_skips_charts(self):
        self.write_list(GOOD, GOOD.replace(":1@", ":latest@"), GONE, CHART)
        result = self.run_script("sbom.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(sorted(p.name for p in (self.dir / "sbom").glob("*.cdx.json")),
                         [f"sha256-{'a' * 64}.cdx.json"])
        self.assertEqual((self.dir / "sbom" / "missing.txt").read_text(), f"{GONE}\n")
        self.assertIn("shares its digest, one SBOM", result.stdout)
        self.assertIn("chart, no packages to list", result.stdout)

    def test_sbom_remakes_an_empty_sbom_and_a_failed_syft_leaves_none(self):
        (self.dir / "sbom").mkdir()
        empty = self.dir / "sbom" / f"sha256-{'a' * 64}.cdx.json"
        empty.write_text("")  # what a stopped Syft leaves
        self.write_list(GOOD, GONE)
        self.assertEqual(self.run_script("sbom.sh").returncode, 0)
        self.assertEqual(empty.read_text(), '{"bomFormat":"CycloneDX"}\n')
        self.assertEqual(sorted(p.name for p in (self.dir / "sbom").iterdir()),
                         ["missing.txt", f"sha256-{'a' * 64}.cdx.json"], "no .partial left behind")

    def test_a_slow_image_is_named_while_the_run_waits_for_it(self):
        slow = self.dir / "syft-slow"
        slow.write_text(f"#!/bin/sh\nsleep 3\nexec {self.dir / 'syft'} \"$@\"\n")
        slow.chmod(0o755)
        self.write_list(GOOD)
        result = self.run_script("sbom.sh", SYFT_BIN=str(slow), MIRROR_PROGRESS_EVERY="1")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"still running: {GOOD} (0 min)", result.stdout)
        self.assertLess(result.stdout.index("still running"), result.stdout.index(f"sbom: {GOOD}"))

    def test_sbom_dry_run_scans_nothing(self):
        self.write_list(GOOD)
        result = self.run_script("sbom.sh", "-n")
        self.assertEqual(result.returncode, 0)
        self.assertIn(f"would scan: {GOOD}", result.stdout)
        self.assertEqual(list((self.dir / "sbom").glob("*.cdx.json")), [])

    def test_scan_blocks_by_list_line_and_exits_3_while_a_failed_image_frees_its_slot(self):
        self.write_list(GOOD, BAD)
        self.assertEqual(self.run_script("sbom.sh").returncode, 0)
        result = self.run_script("scan.sh", GRYPE_ONLY_FIXED="true")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual((self.dir / "sbom" / "blocked.txt").read_text(), f"{BAD}\n")
        self.assertIn("GRYPE_ONLY_FIXED is ignored", result.stdout)
        self.assertEqual(len(list((self.dir / "sbom").glob("*.grype.json"))), 2)

    def test_scan_exits_3_for_a_missing_sbom_and_0_when_all_pass(self):
        self.write_list(GOOD, GONE)
        self.run_script("sbom.sh")
        self.assertEqual(self.run_script("scan.sh").returncode, 3)
        (self.dir / "sbom" / "missing.txt").unlink()
        self.assertEqual(self.run_script("scan.sh").returncode, 0)

    def test_scan_fails_without_a_database_and_leaves_an_sbom_not_in_the_list_alone(self):
        self.write_list(GOOD, BAD)
        self.run_script("sbom.sh")
        result = self.run_script("scan.sh", NO_DB="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no vulnerability database", result.stdout)
        self.write_list(GOOD)  # BAD's SBOM stays in sbom/, as a runner's reused build folder would keep it
        result = self.run_script("scan.sh")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("team/db", result.stdout)

    def test_each_grype_exit_code_is_logged_and_a_failed_scan_is_held_but_named_apart_from_a_finding(self):
        error = "registry.example.com/team/err:1@sha256:" + "e" * 64
        self.write_list(GOOD, BAD, error, GONE)
        self.run_script("sbom.sh")
        result = self.run_script("scan.sh", MIRROR_SCAN_JOBS="4")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertEqual(sorted((self.dir / "sbom" / "blocked.txt").read_text().splitlines()), sorted([BAD, error]))
        self.assertIn(f"grype exit 2: a finding at critical or worse, held: {BAD}", result.stdout)
        self.assertIn(f"grype exit 1: the scan itself failed (not a finding), held: {error}", result.stdout)
        tail = result.stdout.rstrip().splitlines()[-4:]
        self.assertEqual(tail, ["scan: 4 image digest(s) in scan.txt, 2 image line(s) held",
                                "of those, Grype could not check these (held, not a finding; see each image's lines above):",
                                f"  {error}",
                                "no SBOM, held: 1 image line(s), see sbom/missing.txt"])

    def test_installed_tools_on_path_run_without_podman_or_docker(self):
        # A shell runner with syft and grype installed and no container engine: no SYFT_BIN or GRYPE_BIN.
        tools = self.dir / "tools"
        tools.mkdir()
        for name in ("sh", "cat", "grep", "sed", "tr", "find", "wc", "mkdir", "rm", "mv", "sleep", "basename",
                     "head", "env", "dirname", "id", "date"):
            (tools / name).symlink_to(shutil.which(name))
        for name in ("syft", "grype"):
            (tools / name).symlink_to(self.dir / name)
        env = {"PATH": str(tools), "HOME": str(self.dir), "MIRROR_SCAN_JOBS": "1"}
        self.write_list(GOOD, BAD)
        for name, code in (("sbom.sh", 0), ("scan.sh", 3)):
            result = subprocess.run([str(tools / "sh"), str(SCRIPTS / name)], cwd=self.dir, env=env,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertEqual((self.dir / "sbom" / "blocked.txt").read_text(), f"{BAD}\n")

    def test_a_failed_worker_still_frees_its_slot(self):
        # With one slot, a worker that fails under set -e must still finish, or the next one waits for ever.
        common = SCRIPTS / "common.sh"
        script = (f". '{common}'; set -e; mkdir -p .scan-logs; MIRROR_SCAN_JOBS=1; "
                  "start false; start echo second; finish")
        result = subprocess.run(["sh", "-c", script], cwd=self.dir, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("exit 1: false", result.stdout)
        self.assertIn("second", result.stdout)

    def dtrack(self, *args, **env):
        """Run dtrack.sh with a stand-in curl that logs its arguments and answers PUT with $PARENT_CODE."""
        bin_dir = self.dir / "bin"
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "curl").write_text(textwrap.dedent("""\
            #!/bin/sh
            printf '%s\\n' "$*" >> curl.log
            for arg; do case $arg in @*) cat "${arg#@}" >> headers.log ;; esac; done
            case "$*" in *"--request PUT"*) printf '%s' "${PARENT_CODE:-201}" ;; *bom=@*cccc*) exit 22 ;; esac
            """))
        (bin_dir / "curl").chmod(0o755)
        env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "DTRACK_URL": "https://dt.example.com/",
               "DTRACK_API_KEY": "s3cret", **env}
        return self.run_script("dtrack.sh", *args, **env)

    def test_dtrack_nests_each_image_under_its_organization_and_keeps_the_key_off_the_command_line(self):
        other = "registry.example.com/infra/db:2@sha256:" + "e" * 64
        self.write_list(GOOD, GOOD.replace(":1@", ":latest@"), other, CHART)
        sbom = self.dir / "sbom"
        sbom.mkdir()
        for digest in ("a", "e"):
            (sbom / f"sha256-{digest * 64}.cdx.json").write_text("{}")
        result = self.dtrack()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = (self.dir / "curl.log").read_text().splitlines()
        self.assertEqual(len([c for c in calls if "--request PUT" in c]), 2)  # one parent per organization
        posts = [c for c in calls if "/api/v1/bom" in c]
        self.assertEqual(len(posts), 3)  # the chart has no SBOM
        self.assertIn("projectName=team/app", posts[0])
        self.assertIn("projectVersion=latest@sha256:" + "a" * 64, posts[1])
        self.assertIn("parentName=infra", posts[2])
        self.assertNotIn("s3cret", "".join(calls) + result.stdout + result.stderr)
        self.assertIn("X-Api-Key: s3cret", (self.dir / "headers.log").read_text())

    def test_dtrack_uploads_without_a_parent_it_cannot_make_and_warns_on_a_failed_upload(self):
        self.write_list(GOOD, GONE)
        (self.dir / "sbom").mkdir()
        for digest in ("a", "c"):
            (self.dir / "sbom" / f"sha256-{digest * 64}.cdx.json").write_text("{}")
        result = self.dtrack(PARENT_CODE="403")
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("HTTP 403, uploading without it", result.stdout)
        self.assertNotIn("parentName", (self.dir / "curl.log").read_text())
        self.assertIn("upload failed for " + GONE, result.stdout)

    def test_dtrack_dry_run_and_settings(self):
        self.write_list(GOOD)
        (self.dir / "sbom").mkdir()
        (self.dir / "sbom" / f"sha256-{'a' * 64}.cdx.json").write_text("{}")
        result = self.dtrack("-n", DTRACK_API_KEY="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("would upload: team/app 1@sha256:", result.stdout)
        self.assertFalse((self.dir / "curl.log").exists())
        self.assertEqual(self.dtrack(DTRACK_URL="").returncode, 0)
        self.assertEqual(self.dtrack(DTRACK_API_KEY="").returncode, 1)
        self.assertFalse((self.dir / "curl.log").exists())

    def test_bad_settings_and_usage(self):
        self.write_list(GOOD)
        for name in ("sbom.sh", "scan.sh"):
            self.assertEqual(self.run_script(name, MIRROR_SCAN_JOBS="0").returncode, 1, name)
            self.assertEqual(self.run_script(name, "-x").returncode, 2, name)
            self.assertEqual(self.run_script(name, "no-such-list").returncode, 2, name)
            self.assertIn("Usage:", self.run_script(name, "-h").stdout, name)
        self.assertEqual(self.run_script("scan.sh", GRYPE_FAIL_ON="severe").returncode, 1)


if __name__ == "__main__":
    unittest.main()
