"""The pipeline's job graph, read from .gitlab-ci.yml as text (no YAML library in the CI image): send never
waits for a scan, send-gated waits for report, exactly one of them runs, and the gate always scans."""
import re
import unittest
from pathlib import Path

PIPELINE = (Path(__file__).resolve().parent.parent / ".gitlab-ci.yml").read_text()


def job(name):
    """The text of one top-level key, from its line to the next top-level key."""
    match = re.search(rf"^{re.escape(name)}:[^\n]*\n(.*?)(?=^\S)", PIPELINE + "\nend:\n", re.M | re.S)
    if not match:
        raise AssertionError(f"no job {name} in .gitlab-ci.yml")
    return match.group(1)


def needs(name):
    return re.findall(r"^\s+- job: (\S+)", job(name).split("needs:", 1)[1].split("rules:", 1)[0], re.M)


class PipelineGraph(unittest.TestCase):
    def test_send_needs_only_sync_so_a_scan_never_delays_or_stops_it(self):
        self.assertEqual(needs("send"), ["sync"])

    def test_send_gated_waits_for_the_report_and_its_hold_lists(self):
        self.assertEqual(needs("send-gated"), ["sync", "report"])
        self.assertNotIn("optional", job("send-gated"), "the gate must not run without the scan it reads")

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

    def test_scan_settings_are_checked_before_any_scan_starts(self):
        before = job(".gate").split("start() {", 1)[0]
        self.assertIn("MIRROR_SCAN_JOBS must be a whole number", before)
        self.assertIn("GRYPE_FAIL_ON must be negligible, low, medium, high or critical", before)

    def test_a_failed_image_still_frees_its_worker_slot_under_set_e(self):
        self.assertIn('|| echo "exit $?: $*" >> "$log.log"; mv "$log.log" "$log.done"; } &', job(".gate"))

    def test_only_the_gate_reads_the_hold_lists(self):
        script = job(".send")
        self.assertIn(': > held.txt\n      if [ "$MIRROR_VULN_GATE" = true ]; then', script)
        self.assertEqual(script.count("cat sbom/blocked.txt sbom/missing.txt > held.txt"), 1)
        self.assertLess(script.index('[ "$MIRROR_VULN_GATE" = true ]'), script.index("cat sbom/blocked.txt"))

    def test_the_gate_sends_nothing_without_the_scan_result(self):
        self.assertIn('if [ ! -e sbom/blocked.txt ]; then echo "no sbom/blocked.txt from scan: nothing sent"; exit 1; fi',
                      job(".send"))

    def test_grype_counts_findings_with_and_without_a_fix(self):
        self.assertNotIn("GRYPE_ONLY_FIXED:", PIPELINE, "no variable to switch findings off")
        self.assertNotIn("--only-fixed", PIPELINE)
        for name in ("GRYPE_ONLY_FIXED", "GRYPE_ONLY_NOTFIXED", "GRYPE_IGNORE_WONTFIX", "GRYPE_CONFIG"):
            self.assertIn(name, job("scan"), f"scan unsets {name}, which Grype reads from the environment")
        grype_config = (Path(__file__).resolve().parent.parent / ".grype.yaml").read_text()
        for key in ("only-fixed", "only-notfixed", "ignore-wontfix"):
            self.assertNotIn(key, grype_config, f".grype.yaml must not set {key}: accept one finding at a time")


if __name__ == "__main__":
    unittest.main()
