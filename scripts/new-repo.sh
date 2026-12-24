#!/usr/bin/env bash
# Bring the GitHub repo of the git checkout containing the current directory in
# line with the other jluszcz repos: merge settings, standard workflows,
# Dependabot config, secrets, and the `main` ruleset. Safe to re-run: existing
# files are left alone and the ruleset is updated in place.
# Usage: new-repo.sh [-l rust|node|python] [-C] [-h]
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
templates="$script_dir/../templates/new-repo"
prog="$(basename "$0")"

usage() {
  echo "Usage: $prog [-l rust|node|python] [-C] [-h]"
  echo
  echo "Configure the GitHub repo of the current directory's git checkout like the"
  echo "other jluszcz repos. The language is detected from Cargo.toml, package.json"
  echo "or pyproject.toml unless -l is given. Set GH_REPO=owner/repo to target a"
  echo "different repo's settings (files are still written to the current checkout)."
  echo
  echo "  -C  leave Claude out: no Claude workflows, token or required review check"
}

lang=""
claude=true
while getopts ":l:Ch" opt; do
  case "$opt" in
    l) lang="$OPTARG" ;;
    C) claude=false ;;
    h)
      usage
      exit 0
      ;;
    *)
      usage >&2
      exit 2
      ;;
  esac
done
shift $((OPTIND - 1))
if (($# > 0)); then
  usage >&2
  exit 2
fi

if [[ "$(git rev-parse --is-inside-work-tree 2>/dev/null)" != true ]]; then
  echo "$prog: must be run from within a git repository" >&2
  exit 1
fi
root="$(git rev-parse --show-toplevel)"

if [[ -z "$lang" ]]; then
  if [[ -f "$root/Cargo.toml" ]]; then
    lang=rust
  elif [[ -f "$root/package.json" ]]; then
    lang=node
  elif [[ -f "$root/pyproject.toml" ]]; then
    lang=python
  else
    echo "$prog: can't detect the language; pass -l rust|node|python" >&2
    exit 2
  fi
fi
case "$lang" in
  rust) ecosystem=cargo ;;
  node) ecosystem=npm ;;
  python) ecosystem=uv ;;
  *)
    echo "$prog: unknown language '$lang'" >&2
    exit 2
    ;;
esac

# Resolved from the git remote rather than the directory name so a worktree
# checked out under a different name still targets the right repo.
read -r repo visibility default_branch < <(gh repo view \
  --json nameWithOwner,visibility,defaultBranchRef \
  --jq '[.nameWithOwner, .visibility, .defaultBranchRef.name] | @tsv')
echo "Configuring $repo ($lang, $visibility)"

# The workflow templates trigger on `main` by name.
if [[ -n "$default_branch" && "$default_branch" != main ]]; then
  echo "$prog: default branch is '$default_branch'; the templates assume 'main'" >&2
  exit 1
fi

echo "==> Merge settings"
gh api --method PATCH "repos/$repo" --silent \
  -F allow_squash_merge=true \
  -F allow_merge_commit=false \
  -F allow_rebase_merge=false \
  -F allow_auto_merge=true \
  -F allow_update_branch=true \
  -F delete_branch_on_merge=true \
  -f squash_merge_commit_title=COMMIT_OR_PR_TITLE \
  -f squash_merge_commit_message=COMMIT_MESSAGES

echo "==> Workflow and Dependabot files"
# Never overwrite: a re-run must not clobber a repo's customizations.
install_file() {
  local src="$1" dest="$root/$2"
  if [[ -e "$dest" ]]; then
    echo "  skip $2 (exists)"
  else
    mkdir -p "$(dirname "$dest")"
    cp "$src" "$dest"
    echo "  wrote $2"
  fi
}
for f in "$templates"/.github/workflows/*.yml; do
  if [[ "$claude" == false && "$(basename "$f")" == claude*.yml ]]; then
    continue
  fi
  install_file "$f" ".github/workflows/$(basename "$f")"
done
install_file "$templates/ci/$lang.yml" .github/workflows/ci.yml

dependabot_entry() {
  cat <<EOF
  - package-ecosystem: "$1"
    directory: "${3:-/}"
    schedule:
      interval: "monthly"
    groups:
      $2:
        patterns:
          - "*"
    assignees:
      - "jluszcz"
EOF
}
dependabot="$(mktemp)"
ruleset="$(mktemp)"
trap 'rm -f "$dependabot" "$ruleset"' EXIT
{
  echo "version: 2"
  echo "updates:"
  dependabot_entry "$ecosystem" all-dependencies
  dependabot_entry github-actions all-actions
  # Dependabot only reads .tf files in the directory it's pointed at, so each
  # directory holding Terraform gets its own entry.
  while IFS= read -r dir; do
    dependabot_entry terraform all-terraform "/$dir"
  done < <(cd "$root" && git ls-files -z --cached --others --exclude-standard '*.tf' |
    while IFS= read -r -d '' f; do
      if [[ "$f" == */* ]]; then echo "${f%/*}"; else echo; fi
    done | sort -u)
  if [[ -f "$root/.pre-commit-config.yaml" ]]; then
    dependabot_entry pre-commit all-pre-commit
  fi
} >"$dependabot"
install_file "$dependabot" .github/dependabot.yml

if gh actions-lock --help >/dev/null 2>&1; then
  (cd "$root" && gh actions-lock)
  echo "  wrote .github/workflows/actions.lock"
else
  echo "  gh-actions-lock not installed; run 'gh extension install github/gh-actions-lock --pin v0.4.1' then 'gh actions-lock'" >&2
fi

echo "==> Secrets"
GH_REPO="$repo" "$script_dir/setup-automerge.sh"
echo "  set APP_ID, APP_PRIVATE_KEY"
if [[ "$claude" == true ]]; then
  # Captured first: under pipefail, `grep -q` exiting early can SIGPIPE `gh` and
  # read as "unset", which would prompt to replace a token that exists.
  secrets="$(gh secret list -R "$repo" --json name --jq '.[].name')"
  if grep -qx CLAUDE_CODE_OAUTH_TOKEN <<<"$secrets"; then
    echo "  skip CLAUDE_CODE_OAUTH_TOKEN (exists)"
  else
    echo "  CLAUDE_CODE_OAUTH_TOKEN is not set; paste one from 'claude setup-token':"
    gh secret set CLAUDE_CODE_OAUTH_TOKEN -R "$repo"
  fi
fi

echo "==> Ruleset"
if [[ "$visibility" != PUBLIC ]]; then
  echo "  skip: rulesets need a public repo on this plan"
elif ! gh api "repos/$repo/branches/main" --silent 2>/dev/null; then
  # The ruleset's required checks would block pushing the first commit.
  echo "  skip: 'main' doesn't exist yet; push the initial commit, then re-run"
else
  # A required check that no workflow reports would block every PR.
  jq --argjson claude "$claude" '
    if $claude then . else
      del(.rules[].parameters.required_status_checks[]? | select(.context == "claude-review / claude-review"))
    end' "$templates/ruleset.json" >"$ruleset"
  name="$(jq -r .name "$ruleset")"
  ids="$(gh api --paginate "repos/$repo/rulesets" --jq ".[] | select(.name == \"$name\") | .id")"
  id="${ids%%$'\n'*}"
  if [[ -n "$id" ]]; then
    gh api --method PUT "repos/$repo/rulesets/$id" --input "$ruleset" --silent
    echo "  updated ruleset '$name' ($id)"
  else
    gh api --method POST "repos/$repo/rulesets" --input "$ruleset" --silent
    echo "  created ruleset '$name'"
  fi
fi

echo
echo "Done. Commit the new .github files on a branch and open a PR; its checks"
echo "satisfy the ruleset's required contexts."
