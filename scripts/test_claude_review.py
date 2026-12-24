import json
import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

WORKFLOW = (
    Path(__file__).resolve().parents[1] / ".github/workflows/claude-code-review.yml"
)
STARTED = "2026-01-01T12:00:00Z"
BEFORE = "2026-01-01T11:00:00Z"
DURING = "2026-01-01T12:05:00Z"
REVIEWED = "<!-- claude-review -->"
WARNING = "<!-- claude-review-warning -->"

# Serves comments from files, applying --jq as the real one does, and logs
# writes. FAKE_READ_ONLY refuses writes, like a token without the permission.
FAKE_GH = """#!/usr/bin/env bash
case "$*" in
  *"--method DELETE"*|*"--method POST"*)
    [[ -z "$FAKE_READ_ONLY" ]] || exit 1
    echo "$*" >> "$FAKE_DIR/writes" ;;
  *"/issues/7/comments"*) jq -r "${@: -1}" "$FAKE_DIR/issue.json" ;;
  *"/pulls/7/comments"*) jq -r "${@: -1}" "$FAKE_DIR/inline.json" ;;
  *) echo "unexpected: gh $*" >&2; exit 1 ;;
esac
"""


def step_script(name):
    step = WORKFLOW.read_text().split(f"- name: {name}\n", 1)[1]
    lines = step.split("run: |\n", 1)[1].splitlines()
    indent = len(lines[0]) - len(lines[0].lstrip())
    body = []
    for line in lines:
        if line.strip() and len(line) - len(line.lstrip()) < indent:
            break
        body.append(line)
    return textwrap.dedent("\n".join(body))


def report(marker=REVIEWED, login="github-actions[bot]", id=1):
    return {"id": id, "user": {"login": login}, "body": f"{marker}\ntext"}


def inline(created, login="claude[bot]"):
    return {"created_at": created, "user": {"login": login}}


class StepTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "gh").write_text(FAKE_GH)
        (self.dir / "gh").chmod(0o755)

    def run_step(self, name, **env):
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", step_script(name)],
            env={
                "PATH": f"{self.dir}:{os.environ['PATH']}",
                "FAKE_DIR": str(self.dir),
                **env,
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout


class EarlierReviewTest(StepTest):
    def reviewed(self, *comments):
        (self.dir / "issue.json").write_text(json.dumps(comments))
        output = self.dir / "output"
        output.touch()
        self.run_step(
            "Look for an earlier review",
            REPO="jluszcz/demo",
            PR="7",
            GITHUB_OUTPUT=str(output),
        )
        return output.read_text().strip()

    def test_a_new_pr_is_reviewed(self):
        self.assertEqual(self.reviewed(), "reviewed=false")

    def test_a_reviewed_pr_is_not_reviewed_again(self):
        self.assertEqual(self.reviewed(report()), "reviewed=true")

    def test_a_failed_review_is_tried_again(self):
        self.assertEqual(self.reviewed(report(WARNING)), "reviewed=false")

    def test_nobody_else_can_mark_a_pr_as_reviewed(self):
        self.assertEqual(self.reviewed(report(login="someone")), "reviewed=false")


class ReadResultTest(StepTest):
    def read(self, log):
        text = log if isinstance(log, str) else json.dumps(log)
        (self.dir / "log.json").write_text(text)
        output = self.dir / "output"
        output.touch()
        self.run_step(
            "Read the result",
            EXECUTION_FILE=str(self.dir / "log.json"),
            GITHUB_OUTPUT=str(output),
        )
        lines = output.read_text().splitlines()
        self.assertEqual(len(lines), 1)
        return lines[0].removeprefix("report=")

    def test_reads_the_text_time_and_models(self):
        result = {
            "type": "result",
            "result": "No issues.\nreport=forged",
            "duration_ms": 124558,
            "modelUsage": {"claude-opus-5-5": {}},
        }
        self.assertEqual(
            json.loads(self.read([{"type": "system"}, result])),
            {
                "text": "No issues.\nreport=forged",
                "minutes": 2.1,
                "models": "claude-opus-5-5",
            },
        )

    def test_a_truncated_log_does_not_fail_the_check(self):
        self.assertEqual(self.read('[{"type": '), "")

    def test_a_log_without_a_result_reports_nothing(self):
        self.assertEqual(self.read([{"type": "system"}]), "")


class ReportTest(StepTest):
    REPORT = {"text": "No issues found.", "minutes": 2.1, "models": "claude-opus-5-5"}

    def post(self, issue=(), inline=(), outcome="success", report=REPORT, **env):
        (self.dir / "issue.json").write_text(json.dumps(list(issue)))
        (self.dir / "inline.json").write_text(json.dumps(list(inline)))
        stdout = self.run_step(
            "Report on the PR",
            REPO="jluszcz/demo",
            PR="7",
            RUN_URL="https://example.com/run",
            STARTED=STARTED,
            OUTCOME=outcome,
            REPORT=json.dumps(report) if report else "",
            **env,
        )
        writes = self.dir / "writes"
        return stdout, writes.read_text() if writes.exists() else ""

    def test_posts_the_result_when_nothing_was_posted_inline(self):
        writes = self.post()[1]
        self.assertIn(REVIEWED, writes)
        self.assertIn("No issues found.", writes)
        self.assertIn("claude-opus-5-5, 2.1 min", writes)

    def test_counts_inline_findings_instead_of_repeating_them(self):
        writes = self.post(inline=[inline(DURING), inline(DURING)])[1]
        self.assertIn("Findings posted inline: 2", writes)
        self.assertNotIn("No issues found.", writes)

    def test_ignores_inline_comments_from_others_and_from_before(self):
        others = [inline(DURING, login="jluszcz"), inline(BEFORE)]
        self.assertIn("No issues found.", self.post(inline=others)[1])

    def test_failed_run_warns(self):
        writes = self.post(outcome="failure")[1]
        self.assertIn(WARNING, writes)
        self.assertNotIn(REVIEWED, writes)

    def test_missing_result_warns(self):
        self.assertIn(WARNING, self.post(report=None)[1])

    def test_replaces_an_old_warning(self):
        writes = self.post([report(WARNING, id=42)])[1]
        self.assertIn("--method DELETE repos/jluszcz/demo/issues/comments/42", writes)

    def test_leaves_other_comments_alone(self):
        self.assertNotIn("DELETE", self.post([report(WARNING, login="someone")])[1])

    def test_annotates_the_run_when_it_cannot_comment(self):
        stdout, _ = self.post(outcome="failure", FAKE_READ_ONLY="1")
        self.assertIn("::warning::", stdout)


if __name__ == "__main__":
    unittest.main()
