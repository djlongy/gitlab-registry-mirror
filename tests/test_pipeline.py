"""The pipeline's job graph, read from .gitlab-ci.yml as text (no YAML library in the CI image): send never
waits for a scan, send-gated waits for report, exactly one of them runs, and the gate always scans."""
import os
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PIPELINE = (ROOT / ".gitlab-ci.yml").read_text()


def job(name):
    """The text of one top-level key, from its line to the next top-level key."""
    match = re.search(rf"^{re.escape(name)}:[^\n]*\n(.*?)(?=^\S)", PIPELINE + "\nend:\n", re.M | re.S)
    if not match:
        raise AssertionError(f"no job {name} in .gitlab-ci.yml")
    return match.group(1)


def needs(name):
    return re.findall(r"^\s+- job: (\S+)", job(name).split("needs:", 1)[1].split("rules:", 1)[0], re.M)


class PipelineGraph(unittest.TestCase):
    def test_a_shell_runner_passes_exit_3_through_so_a_warning_is_not_a_failure(self):
        self.assertIn("exit_codes: [3]", PIPELINE)
        self.assertRegex(job("variables"), r"(?m)^  FF_USE_NEW_BASH_EVAL_STRATEGY: 'true'$")

    def test_send_needs_only_sync_so_a_scan_never_delays_or_stops_it(self):
        self.assertEqual(needs("send"), ["sync"])

    def test_send_gated_waits_for_the_report_and_its_hold_lists(self):
        self.assertEqual(needs("send-gated"), ["sync", "report"])
        self.assertNotIn("optional", job("send-gated"), "the gate must not run without the scan it reads")

    def test_a_person_pressing_play_can_hold_more_with_or_without_the_gate(self):
        script = job(".send")
        self.assertLess(script.index("fi\n      # A person pressing play"), script.index("MIRROR_HOLD_IMAGES"),
                        "outside the MIRROR_VULN_GATE branch")
        line = next(row for row in script.splitlines() if "MIRROR_HOLD_IMAGES\" |" in row)
        command = line.strip().split("then ", 1)[1].removesuffix("; fi").replace(">> held.txt", "")
        out = subprocess.run(["sh", "-c", command], env={"MIRROR_HOLD_IMAGES": "a:1 b:2,c:3\nd:4", "PATH": os.environ["PATH"]},
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual([row for row in out.splitlines() if row], ["a:1", "b:2", "c:3", "d:4"])

    def test_exactly_one_send_job_runs_for_either_gate_setting(self):
        self.assertIn("if: '$MIRROR_VULN_GATE == \"true\"'\n      when: never", job("send"))
        self.assertIn("if: '$MIRROR_VULN_GATE != \"true\"'\n      when: never", job("send-gated"))
        for name in ("send", "send-gated"):
            self.assertIn("extends: .send", job(name))
            self.assertIn("!reference [.send, rules]", job(name))

    def test_the_gate_turns_on_every_scan_job_even_with_mirror_scan_off(self):
        wanted = '$MIRROR_SCAN == "true" || $MIRROR_VULN_GATE == "true" || $MIRROR_RESCAN == "true"'
        for name in (".gate", "report"):
            self.assertIn(wanted, job(name), name)
        self.assertIn("<<: *gate", job("sbom"))
        self.assertIn("<<: *gate", job("scan"))
        self.assertIn('[ "$MIRROR_VULN_GATE" = true ]', job("sync"), "sync must write scan.txt for the gate")

    def test_the_scan_jobs_run_the_scripts_through_sh(self):
        # The scanner debug images have /busybox/sh and no /bin/sh, so a shebang alone does not run there.
        self.assertIn("- sh scripts/sbom.sh", job("sbom"))
        self.assertIn("- sh scripts/scan.sh", job("scan"))
        self.assertIn("- sh scripts/dtrack.sh", job("report"))

    def test_no_one_line_script_is_read_as_a_mapping(self):
        # In YAML "- cmd: text" is a mapping, and GitLab refuses the whole pipeline before any job runs.
        bad = [line for line in PIPELINE.splitlines()
               if re.match(r"\s+- (sh|python3|echo|curl|printf|cat|rm) ", line) and ": " in line]
        self.assertEqual(bad, [])

    def test_any_protected_branch_deploys_and_a_merge_request_pipeline_never_does(self):
        # mirror.py keeps a branch other than the default one off main's ledger and NiFi.
        self.assertIn("""- if: '$CI_COMMIT_BRANCH == null || $CI_COMMIT_REF_PROTECTED != "true"'""", job(".deployment"))

    def test_only_send_records_a_deployment_and_a_test_branch_deploys_to_dev(self):
        # The names are a deployment's to choose: only that a test branch gets one apart from main's.
        main = re.search(r"^  MIRROR_ENVIRONMENT: '([^']+)'$", PIPELINE, re.M).group(1)
        branch = re.search(r"^        MIRROR_ENVIRONMENT: '([^']+)'$", PIPELINE, re.M).group(1)
        self.assertNotEqual(main, branch)
        self.assertEqual(PIPELINE.count("name: $MIRROR_ENVIRONMENT"), 5)
        self.assertNotIn("action:", job(".send"))
        for name in (".gate", "report", "report-junit", "sync"):
            self.assertIn("action: prepare", job(name), name)

    def test_the_junit_report_is_a_job_of_its_own_that_only_mirror_junit_true_runs(self):
        self.assertIn("  MIRROR_JUNIT:\n    value: '", PIPELINE)
        self.assertIn("options: ['false', 'true']", job("variables").split("MIRROR_JUNIT:", 1)[1].split("description", 1)[0])
        self.assertNotIn("junit", job("report").lower(), "report never names a JUnit file the runner would miss")
        junit = job("report-junit")
        self.assertIn("python3 mirror.py report scan.txt --sbom-dir sbom --junit scan-junit.xml > /dev/null", junit)
        self.assertIn("junit: scan-junit.xml", junit)
        self.assertIn("""- if: '$MIRROR_JUNIT != "true"'\n      when: never\n    - !reference [report, rules]""", junit)
        self.assertIn("needs: [report]", junit)

    def test_report_uploads_no_sbom_sync_downloaded_and_prints_no_api_reply(self):
        script = job("report")
        self.assertIn('if grep -qxF "$base" sbom/kept.txt 2>/dev/null; then continue; fi', script)
        self.assertIn("--output /dev/null", script)

    def test_verify_can_be_skipped_and_sync_still_runs(self):
        self.assertIn("""- if: '$MIRROR_VERIFY == "false"'\n      when: never""", job("verify"))
        self.assertIn("- job: verify\n      artifacts: false\n      optional: true", job("sync"))

    def test_flipping_any_true_false_default_breaks_none_of_these_tests(self):
        # A deployment sets its own defaults (MIRROR_JUNIT: 'true', say): the tests check the graph, not the choice.
        global PIPELINE
        original = PIPELINE
        flags = [(name, value) for name, value in re.findall(r"^  ([A-Z_]+):(?:\n    value:)? '(true|false)'$", original, re.M)
                 if not name.startswith("FF_")]  # runner feature flags are not a deployment choice
        self.assertIn("MIRROR_JUNIT", [name for name, _ in flags])
        others = [name for name in unittest.defaultTestLoader.getTestCaseNames(PipelineGraph)
                  if name != "test_flipping_any_true_false_default_breaks_none_of_these_tests"]
        try:
            for name, value in flags:
                flipped = "false" if value == "true" else "true"
                PIPELINE = re.sub(rf"^(  {name}:(?:\n    value:)? )'{value}'$", rf"\g<1>'{flipped}'", original, count=1, flags=re.M)
                result = unittest.TestResult()
                unittest.TestSuite(PipelineGraph(test) for test in others).run(result)
                self.assertEqual([str(test) for test, _ in result.failures + result.errors], [], f"{name}: '{flipped}'")
        finally:
            PIPELINE = original

    def test_only_the_gate_reads_the_hold_lists_and_pressing_play_cannot_switch_it_off(self):
        script = job(".send")
        self.assertIn('if [ "$CI_JOB_NAME" = send-gated ]; then', script)
        self.assertNotIn('"$MIRROR_VULN_GATE"', script, "a manual job's variable box could set it to false")
        self.assertEqual(script.count("cat sbom/blocked.txt sbom/missing.txt > held.txt"), 1)
        self.assertLess(script.index('[ "$CI_JOB_NAME" = send-gated ]'), script.index("cat sbom/blocked.txt"))

    def test_sync_keeps_its_scan_list_on_exit_3_and_stops_on_a_flag_that_is_not_true_or_false(self):
        sync = job("sync")
        self.assertIn("when: always  # exit 3", sync)
        check = sync.split("- |\n", 1)[1].split("    - python3 mirror.py login", 1)[0]
        for value, code in (("true", 0), ("false", 0), ("", 0), ("True", 1), ("1", 1)):
            run = subprocess.run(["sh", "-c", check], env={"MIRROR_VULN_GATE": value, "PATH": os.environ["PATH"]},
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, code, value)

    def test_no_deployment_job_runs_where_sync_cannot(self):
        self.assertIn("""- if: '$CI_PIPELINE_SOURCE !~ /^(schedule|web|api|push)$/'\n      when: never""", job(".deployment"))

    def test_the_gate_sends_nothing_without_the_scan_result(self):
        self.assertIn('if [ ! -e sbom/blocked.txt ]; then echo "no sbom/blocked.txt from scan: nothing sent"; exit 1; fi',
                      job(".send"))

    def test_grype_counts_findings_with_and_without_a_fix(self):
        self.assertNotIn("GRYPE_ONLY_FIXED:", PIPELINE, "no variable to switch findings off")
        self.assertNotIn("--only-fixed", PIPELINE)
        scan = (ROOT / "scripts" / "scan.sh").read_text()
        self.assertNotIn("--only-fixed", scan)
        for name in ("GRYPE_ONLY_FIXED", "GRYPE_ONLY_NOTFIXED", "GRYPE_IGNORE_WONTFIX", "GRYPE_CONFIG"):
            self.assertIn(name, scan, f"scan.sh unsets {name}, which Grype reads from the environment")
        grype_config = (ROOT / ".grype.yaml").read_text()
        for key in ("only-fixed", "only-notfixed", "ignore-wontfix"):
            self.assertNotIn(key, grype_config, f".grype.yaml must not set {key}: accept one finding at a time")


if __name__ == "__main__":
    unittest.main()
