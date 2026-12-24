import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "new-repo.sh"

# Stands in for `gh` and `op`: logs each invocation and answers the queries
# new-repo.sh makes from FAKE_* environment variables.
FAKE_GH = """#!/usr/bin/env bash
echo "gh $*" >> "$FAKE_LOG"
case "$*" in
  "repo view --json nameWithOwner --jq"*) echo jluszcz/demo ;;
  "repo view"*) printf 'jluszcz/demo\\t%s\\tmain\\n' "$FAKE_VISIBILITY" ;;
  "actions-lock --help") exit 1 ;;
  "secret list"*) [[ -z "$FAKE_HAS_CLAUDE_TOKEN" ]] || echo CLAUDE_CODE_OAUTH_TOKEN ;;
  "secret set"*) cat > /dev/null ;;
  "api repos/jluszcz/demo/branches/main"*) [[ -n "$FAKE_HAS_MAIN" ]] ;;
  "api --paginate repos/jluszcz/demo/rulesets --jq"*) echo "$FAKE_RULESET_ID" ;;
  "api --method POST repos/jluszcz/demo/rulesets --input"*)
    cp "$6" "$FAKE_LOG.ruleset" ;;
esac
"""
FAKE_OP = """#!/usr/bin/env bash
echo "op $*" >> "$FAKE_LOG"
echo secret
"""


class NewRepoTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for name, body in (("gh", FAKE_GH), ("op", FAKE_OP)):
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.log = tmp / "calls.log"
        self.repo = tmp / "demo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        (self.repo / "Cargo.toml").touch()
        (self.repo / ".pre-commit-config.yaml").touch()

    def tearDown(self):
        self._tmp.cleanup()

    def run_script(self, *args, **env):
        defaults = {
            "FAKE_VISIBILITY": "PUBLIC",
            "FAKE_HAS_MAIN": "1",
            "FAKE_RULESET_ID": "",
            "FAKE_HAS_CLAUDE_TOKEN": "",
        }
        return subprocess.run(
            [str(SCRIPT), *args],
            cwd=self.repo,
            env={
                **os.environ,
                **defaults,
                **env,
                "PATH": f"{self.bin}:{os.environ['PATH']}",
                "FAKE_LOG": str(self.log),
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )

    def calls(self):
        return self.log.read_text().splitlines()

    def test_writes_standard_files_for_detected_language(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        workflows = self.repo / ".github" / "workflows"
        self.assertEqual(
            sorted(p.name for p in workflows.iterdir()),
            [
                "actions-lock.yml",
                "auto-merge.yml",
                "ci.yml",
                "claude-code-review.yml",
                "claude.yml",
            ],
        )
        self.assertIn("rust-ci.yml@v2", (workflows / "ci.yml").read_text())
        dependabot = (self.repo / ".github" / "dependabot.yml").read_text()
        for ecosystem in ("cargo", "github-actions", "pre-commit"):
            self.assertIn(f'package-ecosystem: "{ecosystem}"', dependabot)

    def test_language_flag_overrides_detection(self):
        result = self.run_script("-l", "node")
        self.assertEqual(result.returncode, 0, result.stderr)
        ci = (self.repo / ".github" / "workflows" / "ci.yml").read_text()
        self.assertIn("node-ci.yml@v2", ci)
        dependabot = (self.repo / ".github" / "dependabot.yml").read_text()
        self.assertIn('package-ecosystem: "npm"', dependabot)

    def test_adds_terraform_ecosystem_per_directory(self):
        for d in ("", "shared", "site-module"):
            (self.repo / d).mkdir(exist_ok=True)
            (self.repo / d / "main.tf").touch()
        self.run_script()
        dependabot = (self.repo / ".github" / "dependabot.yml").read_text()
        self.assertEqual(dependabot.count('package-ecosystem: "terraform"'), 3)
        for d in ('"/"', '"/shared"', '"/site-module"'):
            self.assertIn(f"""terraform"\n    directory: {d}""", dependabot)

    def test_keeps_leading_dot_of_hidden_terraform_directory(self):
        (self.repo / ".infra").mkdir()
        (self.repo / ".infra" / "main.tf").touch()
        self.run_script()
        dependabot = (self.repo / ".github" / "dependabot.yml").read_text()
        self.assertIn('directory: "/.infra"', dependabot)

    def test_omits_terraform_ecosystem_without_tf_files(self):
        self.run_script()
        dependabot = (self.repo / ".github" / "dependabot.yml").read_text()
        self.assertNotIn("terraform", dependabot)

    def test_omits_pre_commit_ecosystem_without_config(self):
        (self.repo / ".pre-commit-config.yaml").unlink()
        self.run_script()
        dependabot = (self.repo / ".github" / "dependabot.yml").read_text()
        self.assertNotIn("pre-commit", dependabot)

    def test_keeps_existing_files(self):
        ci = self.repo / ".github" / "workflows" / "ci.yml"
        ci.parent.mkdir(parents=True)
        ci.write_text("custom\n")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ci.read_text(), "custom\n")
        self.assertIn("skip .github/workflows/ci.yml (exists)", result.stdout)

    def test_fails_without_detectable_language(self):
        (self.repo / "Cargo.toml").unlink()
        result = self.run_script()
        self.assertEqual(result.returncode, 2)
        self.assertIn("can't detect the language", result.stderr)

    def test_rejects_unknown_language(self):
        result = self.run_script("-l", "go")
        self.assertEqual(result.returncode, 2)

    def test_sets_merge_settings_and_automerge_secrets(self):
        self.run_script()
        calls = self.calls()
        patch = next(c for c in calls if "--method PATCH" in c)
        self.assertIn("allow_merge_commit=false", patch)
        self.assertIn("allow_auto_merge=true", patch)
        self.assertIn("delete_branch_on_merge=true", patch)
        for scope in ("actions", "dependabot"):
            self.assertIn(
                f"gh secret set APP_ID -r jluszcz/demo --app {scope} -b secret", calls
            )

    def test_prompts_for_missing_claude_token(self):
        self.run_script()
        self.assertIn(
            "gh secret set CLAUDE_CODE_OAUTH_TOKEN -R jluszcz/demo", self.calls()
        )

    def test_keeps_existing_claude_token(self):
        self.run_script(FAKE_HAS_CLAUDE_TOKEN="1")
        self.assertFalse(
            any("secret set CLAUDE_CODE_OAUTH_TOKEN" in c for c in self.calls())
        )

    def test_creates_ruleset_when_absent(self):
        self.run_script()
        self.assertTrue(
            any(
                c.startswith("gh api --method POST repos/jluszcz/demo/rulesets")
                for c in self.calls()
            )
        )

    def required_checks(self):
        ruleset = json.loads(Path(f"{self.log}.ruleset").read_text())
        rule = next(
            r for r in ruleset["rules"] if r["type"] == "required_status_checks"
        )
        return [c["context"] for c in rule["parameters"]["required_status_checks"]]

    def test_requires_claude_review_by_default(self):
        self.run_script()
        self.assertIn("claude-review / claude-review", self.required_checks())

    def test_no_claude_flag_omits_workflows_token_and_check(self):
        result = self.run_script("-C")
        self.assertEqual(result.returncode, 0, result.stderr)
        workflows = self.repo / ".github" / "workflows"
        self.assertEqual(
            sorted(p.name for p in workflows.iterdir()),
            ["actions-lock.yml", "auto-merge.yml", "ci.yml"],
        )
        self.assertFalse(any("CLAUDE_CODE_OAUTH_TOKEN" in c for c in self.calls()))
        self.assertEqual(
            self.required_checks(),
            ["ci / Build, Test & Lint", "actions-lock / Verify Lockfile"],
        )

    def test_updates_existing_ruleset(self):
        self.run_script(FAKE_RULESET_ID="42")
        self.assertTrue(
            any(
                c.startswith("gh api --method PUT repos/jluszcz/demo/rulesets/42")
                for c in self.calls()
            )
        )

    def test_skips_ruleset_for_private_repo(self):
        result = self.run_script(FAKE_VISIBILITY="PRIVATE")
        self.assertIn("rulesets need a public repo", result.stdout)
        self.assertFalse(any("rulesets" in c for c in self.calls()))

    def test_skips_ruleset_before_first_push(self):
        result = self.run_script(FAKE_HAS_MAIN="")
        self.assertIn("push the initial commit, then re-run", result.stdout)
        self.assertFalse(any("rulesets" in c for c in self.calls()))


if __name__ == "__main__":
    unittest.main()
