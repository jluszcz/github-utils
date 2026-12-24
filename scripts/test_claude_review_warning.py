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


def comment(created, login="claude[bot]", body="## Code review", id=1):
    return {"id": id, "created_at": created, "user": {"login": login}, "body": body}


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


class ReadRunTest(StepTest):
    def read(self, log):
        text = log if isinstance(log, str) else json.dumps(log)
        (self.dir / "log.json").write_text(text)
        output = self.dir / "output"
        output.touch()
        self.run_step(
            "Read which models ran",
            EXECUTION_FILE=str(self.dir / "log.json"),
            GITHUB_OUTPUT=str(output),
        )
        return output.read_text().split()

    def test_reports_an_opus_run(self):
        models = {"claude-sonnet-5-5": {}, "claude-opus-5-5": {}}
        log = [{"type": "system"}, {"type": "result", "modelUsage": models}]
        self.assertEqual(self.read(log), ["opus=true"])

    def test_reports_a_run_without_opus(self):
        log = [{"type": "result", "modelUsage": {"claude-sonnet-5-5": {}}}]
        self.assertEqual(self.read(log), ["opus=false"])

    def test_a_truncated_log_does_not_fail_the_check(self):
        self.assertEqual(self.read('[{"type": '), ["opus=false"])

    def test_reports_a_log_without_a_result(self):
        self.assertEqual(self.read([{"type": "system"}]), ["opus=false"])


class WarnTest(StepTest):
    def warn(self, issue=(), inline=(), opus="true", outcome="success", **env):
        (self.dir / "issue.json").write_text(json.dumps(list(issue)))
        (self.dir / "inline.json").write_text(json.dumps(list(inline)))
        stdout = self.run_step(
            "Warn on the PR",
            REPO="jluszcz/demo",
            PR="7",
            RUN_URL="https://example.com/run",
            STARTED=STARTED,
            OPUS=opus,
            OUTCOME=outcome,
            **env,
        )
        writes = self.dir / "writes"
        return stdout, writes.read_text() if writes.exists() else ""

    def test_full_review_posts_nothing(self):
        self.assertEqual(self.warn([comment(DURING)])[1], "")

    def test_inline_findings_count_as_a_posted_review(self):
        self.assertEqual(self.warn(inline=[comment(DURING)])[1], "")

    def test_failed_run_warns(self):
        self.assertIn("run failed", self.warn(outcome="failure")[1])

    def test_failed_run_warns_despite_an_earlier_review(self):
        writes = self.warn([comment(BEFORE)], outcome="failure")[1]
        self.assertIn("run failed", writes)

    def test_review_without_opus_warns(self):
        writes = self.warn([comment(DURING)], opus="false")[1]
        self.assertIn("without its Opus reviewers", writes)

    def test_run_that_posts_nothing_warns(self):
        self.assertIn("without posting", self.warn()[1])

    def test_other_peoples_comments_are_not_a_review(self):
        writes = self.warn([comment(DURING, login="jluszcz")])[1]
        self.assertIn("without posting", writes)

    def test_skipping_an_already_reviewed_pr_is_not_a_problem(self):
        self.assertEqual(self.warn([comment(BEFORE)], opus="false")[1], "")

    def warning(self):
        return comment(
            BEFORE, login="app[bot]", body="<!-- claude-review-warning -->", id=42
        )

    def test_new_warning_replaces_the_old_one(self):
        writes = self.warn([self.warning()], outcome="failure")[1]
        self.assertIn("--method DELETE repos/jluszcz/demo/issues/comments/42", writes)
        self.assertIn("--method POST", writes)

    def test_full_review_clears_the_warning(self):
        writes = self.warn([self.warning(), comment(DURING)])[1]
        self.assertIn("comments/42", writes)
        self.assertNotIn("--method POST", writes)

    def test_skipped_rereview_keeps_the_warning(self):
        writes = self.warn([self.warning(), comment(BEFORE)], opus="false")[1]
        self.assertEqual(writes, "")

    def test_annotates_the_run_when_it_cannot_comment(self):
        stdout, _ = self.warn(outcome="failure", FAKE_READ_ONLY="1")
        self.assertIn("::warning::", stdout)

    def test_warning_does_not_mention_claude_with_an_at_sign(self):
        self.assertNotIn("@claude", self.warn(outcome="failure")[1])


if __name__ == "__main__":
    unittest.main()
