"""Tests for scripts/attestation.sh (`read`, `carry`, `status`, `post`).

The script is the reader behind the required `attestation` status check, so a wrong
`success` lets a PR merge on a stale or blocked review and a wrong `failure` blocks
every merge. The real script runs against a fake `gh` (first on PATH) that serves
JSON fixtures and, like the real one, returns only the fields named in `--json`,
filtered through `-q`. `carry` and `status` run real git in a temporary repository.
No network call is made.

Fixtures in tests/fixtures/attestation/ are `gh pr view <n> --json headRefOid,url,comments`
output recorded from this repo (2026-11-14), trimmed to the fields the script reads
(`author`, `authorAssociation`, `body`, `includesCreatedEdit`, `url`):

- pr484.json: the PR that added the script. A real owner SHIP (Reviewed-Commit
  bba4918...) and a real owner carry-forward (Reviewed-Commit 77c4864..., which is
  also the head).
- pr475.json: a throwaway PR from the same work. Two owner SHIPs and an owner
  carry-forward that was edited after posting (`includesCreatedEdit: true`).
- pr480.json: a throwaway PR with no attestation, only an unrelated comment.

No real BLOCK, SHIP-WITH-FIXES or non-owner attestation exists on this repo, so those
cases take a real comment and change one field in the test (verdict, author,
association, head). The structure is the recorded one; only the changed value is ours.

Since #542 a root attestation passes only when scripts/review_metrics.py can parse its
Reviewer and Findings lines, and the PR body needs a filled `Red-first:` line. The recorded
comments predate that rule: #484's root writes its findings inline and #475's Reviewer line
has no pass count. So `serve()` rewrites those two lines of every non-carry attestation to
the Step 7 shape and adds a passing PR body, which keeps the verdict tests about verdicts.
`serve(pr, raw=True)` serves the recording as it is. Two more recordings test the rule:

- pr536.json, pr539.json: `gh pr view <n> --json headRefOid,url,comments` (2026-11-19),
  trimmed the same way. Each is a root SHIP plus a carry-forward. #536's root writes
  `Finding 1:` with a capital F; #539's writes each finding inline on a `- Findings:` line.
  Both merged with roots the metrics can't parse.
"""

import copy
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "attestation.sh"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "attestation"

PR484_SHIP_COMMIT = "bba4918f0ddc59cd7688d36139bb814b53b072e0"
PR484_HEAD = "77c4864733b327581754f0c18a2547f717fddf2c"

FAKE_GH = r"""#!/usr/bin/env bash
# Fake `gh pr view <n> --json <fields> [-q <jq>]` over $FAKE_GH_FIXTURE.
[ -z "${FAKE_GH_FAIL:-}" ] || { echo "gh: simulated failure" >&2; exit 1; }
# Scripted HTTP outcomes: one code per call, consumed from $FAKE_GH_<KIND>_CODES (a file, one code per
# line; an empty or missing file means 200). Non-200 prints what gh prints and fails.
scripted() {
  local f=$1 code
  [ -s "$f" ] || return 0
  code=$(head -n1 "$f"); tail -n +2 "$f" >"$f.next"; mv "$f.next" "$f"
  [ "$code" = 200 ] && return 0
  echo "gh: Simulated (HTTP $code)" >&2
  exit 1
}
if [ "$1" = api ]; then
  scripted "${FAKE_GH_API_CODES:-/nonexistent}"
  echo "$*" >>"$FAKE_GH_API_LOG"
  exit 0
fi
if [ "$1 $2" = "pr comment" ]; then
  scripted "${FAKE_GH_COMMENT_CODES:-/nonexistent}"
  # Records the call and the posted body, as the real `gh pr comment <n> --body-file <f>` would post it.
  [ "$4" = --body-file ] || { echo "fake gh: unsupported: $*" >&2; exit 64; }
  echo "$*" >>"$FAKE_GH_COMMENT_LOG"
  cat "$5" >>"$FAKE_GH_COMMENT_LOG"
  exit 0
fi
[ "$1 $2" = "pr view" ] || { echo "fake gh: unsupported: $*" >&2; exit 64; }
scripted "${FAKE_GH_VIEW_CODES:-/nonexistent}"
[ "$1 $2" = "pr view" ] || { echo "fake gh: unsupported: $*" >&2; exit 64; }
shift 3
fields="" query="."
while [ $# -gt 0 ]; do
  case "$1" in
    --json) fields=$2; shift 2 ;;
    -q) query=$2; shift 2 ;;
    *) echo "fake gh: unsupported arg $1" >&2; exit 64 ;;
  esac
done
jq -e --arg f "$fields" '. as $d | ($f | split(",")) | map(select(in($d) | not)) | length == 0' \
  "$FAKE_GH_FIXTURE" >/dev/null || { echo "fake gh: unknown field in $fields" >&2; exit 1; }
jq -c --arg f "$fields" '. as $d | reduce ($f | split(",")[]) as $k ({}; .[$k] = $d[$k])' "$FAKE_GH_FIXTURE" \
  | jq -r "$query"
"""


def load(name):
    return json.loads((FIXTURES / name).read_text())


def comment(pr, i):
    return copy.deepcopy(pr["comments"][i])


def with_verdict(c, verdict):
    lines = [
        f"- Verdict: {verdict}" if ln.startswith("- Verdict:") else ln
        for ln in c["body"].split("\n")
    ]
    c["body"] = "\n".join(lines)
    return c


WELL_FORMED_REVIEW = [
    "- Reviewer 1 (test): fresh-context subagent (Step 2), 1 pass(es), SHIP",
    "- Findings:",
    "  - finding 1: x → fixed",
]
RED_FIRST_BODY = (
    "## Testing evidence\n"
    "- Risk tier: low — paths: scripts/x.sh\n"
    "- Red-first: tests/test_x.py::test_y: base 0123456789ab pytest exit 1 (red); "
    "here 0123456789ab pytest exit 0 (green: 1 passed in 0.01s)\n"
)


def well_formed(c):
    """The comment with its Reviewer and Findings lines replaced by the Step 7 shape."""
    kept = [
        ln for ln in c["body"].split("\n") if not ln.startswith(("- Reviewer", "- Findings", "  "))
    ]
    c["body"] = "\n".join([*kept, *WELL_FORMED_REVIEW])
    return c


def conform(pr):
    """pr with a passing PR body and every non-carry attestation in the Step 7 shape."""
    pr = copy.deepcopy(pr)
    pr.setdefault("body", RED_FIRST_BODY)
    if isinstance(pr.get("comments"), list):
        for c in pr["comments"]:
            b = c.get("body") or ""
            if b.startswith("## Review attestation") and "\n- Carried-From:" not in b:
                well_formed(c)
    return pr


@pytest.fixture
def fake_gh(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)

    class Fake:
        env = {
            **os.environ,
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_FIXTURE": str(tmp_path / "pr.json"),
            "FAKE_GH_API_LOG": str(tmp_path / "api.log"),
            "FAKE_GH_COMMENT_LOG": str(tmp_path / "comment.log"),
            "FAKE_GH_COMMENT_CODES": str(tmp_path / "comment.codes"),
            "FAKE_GH_API_CODES": str(tmp_path / "api.codes"),
            "FAKE_GH_VIEW_CODES": str(tmp_path / "view.codes"),
            "ATTESTATION_RETRY_SLEEP": "0",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_SERVER_URL": "https://github.example",
            "GITHUB_RUN_ID": "7",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        cwd = tmp_path

        @classmethod
        def serve(cls, pr, raw=False):
            Path(cls.env["FAKE_GH_FIXTURE"]).write_text(json.dumps(pr if raw else conform(pr)))

        @classmethod
        def run(cls, *args, cwd=None):
            return subprocess.run(
                ["bash", str(SCRIPT), *args],
                env=cls.env,
                cwd=cwd or cls.cwd,
                capture_output=True,
                text=True,
                timeout=60,
            )

    return Fake


def status(fake_gh, pr, head=None, cwd=None, raw=False):
    pr = copy.deepcopy(pr)
    if head is not None:
        pr["headRefOid"] = head
    fake_gh.serve(pr, raw=raw)
    r = fake_gh.run("status", "1", cwd=cwd)
    return r


def parse(r):
    assert r.returncode == 0, r.stderr
    state, head, desc = r.stdout.rstrip("\n").split("\t")
    assert desc.strip(), "description must not be empty"
    return state, head, desc


# ---------------------------------------------------------------- fake gh sanity


def test_fake_gh_returns_only_requested_fields(fake_gh):
    fake_gh.serve(load("pr484.json"))
    r = subprocess.run(
        ["gh", "pr", "view", "1", "--json", "headRefOid"],
        env=fake_gh.env,
        capture_output=True,
        text=True,
    )
    assert json.loads(r.stdout) == {"headRefOid": PR484_HEAD}


# ---------------------------------------------------------------- status (no git)


def test_status_no_attestation_fails(fake_gh):
    state, _, desc = parse(status(fake_gh, load("pr480.json")))
    assert state == "failure"
    assert "No attestation" in desc


def test_status_ship_on_head_succeeds(fake_gh):
    pr = load("pr484.json")
    pr["comments"] = [comment(pr, 0)]
    pr["headRefOid"] = PR484_SHIP_COMMIT  # the head when the SHIP was posted
    state, head, _ = parse(status(fake_gh, pr))
    assert (state, head) == ("success", PR484_SHIP_COMMIT)


def test_status_ship_with_fixes_succeeds(fake_gh):
    pr = load("pr484.json")
    pr["comments"] = [with_verdict(comment(pr, 0), "SHIP-WITH-FIXES")]
    pr["headRefOid"] = PR484_SHIP_COMMIT
    assert parse(status(fake_gh, pr))[0] == "success"


def test_status_block_fails(fake_gh):
    pr = load("pr484.json")
    pr["comments"] = [with_verdict(comment(pr, 0), "BLOCK")]
    pr["headRefOid"] = PR484_SHIP_COMMIT
    state, _, desc = parse(status(fake_gh, pr))
    assert state == "failure"
    assert "BLOCK" in desc


def test_status_unknown_verdict_fails(fake_gh):
    pr = load("pr484.json")
    pr["comments"] = [with_verdict(comment(pr, 0), "MAYBE")]
    pr["headRefOid"] = PR484_SHIP_COMMIT
    assert parse(status(fake_gh, pr))[0] == "failure"


def test_status_stale_attestation_fails(fake_gh, repo):
    pr = load("pr484.json")
    pr["comments"] = [comment(pr, 0)]
    pr["headRefOid"] = PR484_HEAD  # pushed after the review of bba4918
    # The carry needs a clone; this one has neither commit, so no carry passes.
    git(repo.work, "push", "-q", "origin", "HEAD:refs/pull/1/head")
    state, _, desc = parse(status(fake_gh, pr, cwd=repo.work))
    assert state == "failure"
    assert "bba4918" in desc


def test_status_edited_owner_attestation_fails(fake_gh):
    pr = load("pr475.json")
    assert pr["comments"][2]["includesCreatedEdit"] is True
    state, _, desc = parse(status(fake_gh, pr))
    assert state == "failure"
    assert "edited" in desc


@pytest.mark.parametrize(
    "login,assoc",
    [("jagnyesh", "CONTRIBUTOR"), ("someone-else", "NONE"), ("someone-else", "OWNER")],
)
def test_status_non_owner_attestation_fails(fake_gh, login, assoc):
    pr = load("pr484.json")
    c = comment(pr, 0)
    c["author"]["login"] = login
    c["authorAssociation"] = assoc
    pr["comments"] = [c]
    pr["headRefOid"] = PR484_SHIP_COMMIT
    state, _, desc = parse(status(fake_gh, pr))
    assert state == "failure"
    assert "No attestation" in desc


def test_read_reports_ignored_non_owner_lines(fake_gh):
    pr = load("pr484.json")
    c = comment(pr, 0)
    c["authorAssociation"] = "NONE"
    pr["comments"] = [c]
    fake_gh.serve(pr)
    r = fake_gh.run("read", "1")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    assert "MISSING" in lines
    assert any(ln.startswith("IGNORED jagnyesh NONE ") for ln in lines)


def test_read_prints_newest_and_root(fake_gh):
    fake_gh.serve(load("pr484.json"))
    r = fake_gh.run("read", "1")
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == [
        f"NEWEST {PR484_HEAD} head verdict=SHIP (carried forward) carried-from={PR484_SHIP_COMMIT}",
        f"ROOT {PR484_SHIP_COMMIT} verdict=SHIP",
    ]


def test_read_prints_edited_line(fake_gh):
    fake_gh.serve(load("pr475.json"))
    r = fake_gh.run("read", "1")
    edited = [ln for ln in r.stdout.splitlines() if ln.startswith("EDITED ")]
    assert edited == ["EDITED " + load("pr475.json")["comments"][2]["url"]]


def test_status_empty_head_exits_3(fake_gh):
    r = status(fake_gh, load("pr484.json"), head="")
    assert r.returncode == 3


def test_status_gh_failure_exits_nonzero(fake_gh):
    fake_gh.serve(load("pr484.json"))
    fake_gh.env["FAKE_GH_FAIL"] = "1"
    try:
        r = fake_gh.run("status", "1")
    finally:
        del fake_gh.env["FAKE_GH_FAIL"]
    assert r.returncode == 1
    assert r.stdout == ""


def test_bad_pr_number_prints_usage(fake_gh):
    r = fake_gh.run("read", "abc")
    assert r.returncode == 2


# --------------------------------------------------------------- set-status + retry


def script_codes(fake_gh, kind, codes):
    Path(fake_gh.env[f"FAKE_GH_{kind}_CODES"]).write_text("".join(f"{c}\n" for c in codes))


def posted(fake_gh):
    log = Path(fake_gh.env["FAKE_GH_API_LOG"])
    return log.read_text().splitlines() if log.exists() else []


def ship_on_head():
    pr = load("pr484.json")
    pr["comments"] = [comment(pr, 0)]
    pr["headRefOid"] = PR484_SHIP_COMMIT
    return pr


def set_status(fake_gh, pr, view=(), api=()):
    fake_gh.serve(pr)
    script_codes(fake_gh, "VIEW", view)
    script_codes(fake_gh, "API", api)
    return fake_gh.run("set-status", "1")


def test_set_status_posts_success_for_a_ship_on_head(fake_gh):
    r = set_status(fake_gh, ship_on_head())
    assert r.returncode == 0, r.stderr
    (call,) = posted(fake_gh)
    assert f"statuses/{PR484_SHIP_COMMIT}" in call and "state=success" in call


def test_set_status_502_then_200_on_post_ends_in_success(fake_gh):
    r = set_status(fake_gh, ship_on_head(), api=[502, 200])
    assert r.returncode == 0, r.stderr
    calls = posted(fake_gh)
    assert len(calls) == 1 and "state=success" in calls[0]


def test_set_status_persistent_502_on_post_fails_the_job(fake_gh):
    r = set_status(fake_gh, ship_on_head(), api=[502, 502, 502, 200])
    assert r.returncode != 0
    assert posted(fake_gh) == []


def test_set_status_502_then_200_on_reader_view_ends_in_success(fake_gh):
    r = set_status(fake_gh, ship_on_head(), view=[503, 200])
    assert r.returncode == 0, r.stderr
    assert "state=success" in posted(fake_gh)[0]


def test_set_status_persistent_502_on_reader_never_posts_success(fake_gh):
    r = set_status(fake_gh, ship_on_head(), view=[502] * 9)
    assert r.returncode != 0
    assert not any("state=success" in c for c in posted(fake_gh))


def test_set_status_4xx_on_post_is_not_retried(fake_gh):
    r = set_status(fake_gh, ship_on_head(), api=[422, 200])
    assert r.returncode != 0
    assert posted(fake_gh) == []


def test_set_status_4xx_on_view_is_not_retried_and_never_succeeds(fake_gh):
    r = set_status(fake_gh, ship_on_head(), view=[404, 200, 200, 200, 200, 200])
    assert not any("state=success" in c for c in posted(fake_gh))
    # The 404 was not retried: the reader gave up, and only the fallback head lookup consumed a 200.
    assert Path(fake_gh.env["FAKE_GH_VIEW_CODES"]).read_text().count("200") == 4
    assert "state=error" in posted(fake_gh)[0], r.stderr


def test_set_status_reader_failure_posts_error_not_success(fake_gh):
    # A non-HTTP crash in the reader (e.g. jq) must post `error`, never success.
    pr = ship_on_head()
    pr["comments"] = "not-a-list"
    r = set_status(fake_gh, pr)
    (call,) = posted(fake_gh)
    assert "state=error" in call, (r.stdout, r.stderr)


def test_set_status_failure_verdict_still_posts_failure(fake_gh):
    r = set_status(fake_gh, load("pr480.json"))
    assert r.returncode == 0, r.stderr
    assert "state=failure" in posted(fake_gh)[0]


# ------------------------------------------------------------ real git (carry)


def git(cwd, *args):
    r = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        },
    )
    return r.stdout.strip()


def commit_file(cwd, name, content, msg):
    (Path(cwd) / name).write_text(content)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", msg)
    return git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    """origin (bare) + clone. main has shared.txt (10 lines) and a.txt."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    git(tmp_path, "clone", "-q", str(origin), str(work))
    git(work, "checkout", "-q", "-b", "main")
    commit_file(work, "shared.txt", "".join(f"{i}\n" for i in range(10)), "base")
    git(work, "push", "-q", "origin", "main")

    class R:
        pass

    r = R()
    r.origin, r.work = origin, work
    return r


def publish(repo, pr_ref_sha, main_sha):
    git(repo.work, "push", "-q", "origin", f"{main_sha}:refs/heads/main", "--force")
    git(repo.work, "push", "-q", "origin", f"{pr_ref_sha}:refs/pull/1/head", "--force")


def carry_setup(repo, both_sides=False):
    """Branch commit `old`, main advances to `m`, branch merges main -> `new`."""
    base = git(repo.work, "rev-parse", "HEAD")
    git(repo.work, "checkout", "-q", "-b", "pr", base)
    shared = "".join(f"{i}\n" for i in range(10)).replace("1\n", "one-pr\n", 1)
    old = commit_file(
        repo.work,
        "shared.txt" if both_sides else "pr.txt",
        shared if both_sides else "pr\n",
        "pr work",
    )
    git(repo.work, "checkout", "-q", "main")
    if both_sides:
        main_shared = "".join(f"{i}\n" for i in range(10)).replace("8\n", "eight-main\n", 1)
        m = commit_file(repo.work, "shared.txt", main_shared, "main moves, same file")
    else:
        m = commit_file(repo.work, "main.txt", "main\n", "main moves")
    git(repo.work, "checkout", "-q", "pr")
    git(repo.work, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    new = git(repo.work, "rev-parse", "HEAD")
    publish(repo, new, m)
    return old, m, new


def run_carry(fake_gh, repo, old, new):
    pr = load("pr484.json")
    pr["headRefOid"] = new
    fake_gh.serve(pr)
    return fake_gh.run("carry", "1", old, cwd=repo.work)


def test_carry_clean_merge_prints_all_ok(fake_gh, repo):
    old, m, new = carry_setup(repo)
    r = run_carry(fake_gh, repo, old, new)
    assert r.returncode == 0, r.stdout + r.stderr
    lines = r.stdout.splitlines()
    assert lines[:3] == ["main-ok", "lineage-ok", "tree-ok"]
    assert lines[3] == f"main={m} tree={git(repo.work, 'rev-parse', new + '^{tree}')}"


def test_carry_file_changed_on_both_sides_fails_tree_ok(fake_gh, repo):
    old, m, new = carry_setup(repo, both_sides=True)
    r = run_carry(fake_gh, repo, old, new)
    assert r.returncode == 1
    assert r.stdout.splitlines() == ["main-ok", "lineage-ok"]


def test_carry_rewritten_branch_fails_lineage_ok(fake_gh, repo):
    old, m, new = carry_setup(repo)
    # Rewrite the reviewed commit: same tree, new commit object, then merge main again.
    base = git(repo.work, "merge-base", old, m)
    git(repo.work, "checkout", "-q", "-B", "pr2", base)
    commit_file(repo.work, "pr.txt", "pr\n", "pr work, rewritten")
    git(repo.work, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    new2 = git(repo.work, "rev-parse", "HEAD")
    publish(repo, new2, m)
    r = run_carry(fake_gh, repo, old, new2)
    assert r.returncode == 1
    assert "lineage-ok" not in r.stdout.splitlines()
    assert "main-ok" in r.stdout.splitlines()


def test_carry_merge_with_extra_edit_fails_tree_ok(fake_gh, repo):
    old, m, new = carry_setup(repo)
    # The merge commit carries a change the review never saw.
    (Path(repo.work) / "smuggled.txt").write_text("x\n")
    git(repo.work, "add", "smuggled.txt")
    git(repo.work, "commit", "-q", "--amend", "--no-edit")
    evil = git(repo.work, "rev-parse", "HEAD")
    publish(repo, evil, m)
    r = run_carry(fake_gh, repo, old, evil)
    assert r.returncode == 1
    assert r.stdout.splitlines() == ["main-ok", "lineage-ok"]


def test_carry_head_not_a_merge_prints_not_a_merge(fake_gh, repo):
    old, m, new = carry_setup(repo)
    git(repo.work, "checkout", "-q", old)
    plain = commit_file(repo.work, "more.txt", "x\n", "plain push")
    publish(repo, plain, m)
    r = run_carry(fake_gh, repo, old, plain)
    assert r.returncode == 1
    assert r.stdout.splitlines() == ["NOT-A-MERGE"]


def test_carry_merge_of_non_main_parent_fails_main_ok(fake_gh, repo):
    old, m, new = carry_setup(repo)
    # Head merges a side branch that is not on origin/main.
    git(repo.work, "checkout", "-q", "-b", "side", old)
    side = commit_file(repo.work, "side.txt", "s\n", "side")
    git(repo.work, "checkout", "-q", "-B", "pr3", old)
    git(repo.work, "merge", "-q", "--no-ff", "-m", "merge side", side)
    new3 = git(repo.work, "rev-parse", "HEAD")
    publish(repo, new3, m)
    r = run_carry(fake_gh, repo, old, new3)
    assert r.returncode == 1
    assert "main-ok" not in r.stdout.splitlines()


def test_carry_bad_root_is_rejected(fake_gh, repo):
    old, m, new = carry_setup(repo)
    r = run_carry(fake_gh, repo, "not-a-sha", new)
    assert r.returncode == 1
    assert r.stdout.splitlines() == ["BAD-ROOT"]


# ------------------------------------------------- status carry-forward (real git)


def remap(pr, mapping):
    return json.loads(
        json.dumps(pr).replace(PR484_SHIP_COMMIT, mapping[0]).replace(PR484_HEAD, mapping[1])
    )


def carried_pr(old, new, drop_root=False, carry_verdict=None):
    """pr484 with its two real SHAs swapped for the temp repo's commits."""
    pr = remap(load("pr484.json"), (old, new))
    if drop_root:
        pr["comments"] = pr["comments"][1:]
    if carry_verdict:
        with_verdict(pr["comments"][-1], carry_verdict)
    return pr


def test_status_carry_forward_with_passing_checks_succeeds(fake_gh, repo):
    old, m, new = carry_setup(repo)
    state, head, desc = parse(status(fake_gh, carried_pr(old, new), cwd=repo.work))
    assert (state, head) == ("success", new)
    assert "Carried-forward" in desc


def test_status_carry_forward_failing_checks_fails(fake_gh, repo):
    old, m, new = carry_setup(repo, both_sides=True)
    state, _, desc = parse(status(fake_gh, carried_pr(old, new), cwd=repo.work))
    assert state == "failure"
    assert "tree-ok" in desc


def test_status_carry_forward_without_ship_root_fails(fake_gh, repo):
    old, m, new = carry_setup(repo)
    state, _, desc = parse(status(fake_gh, carried_pr(old, new, drop_root=True), cwd=repo.work))
    assert state == "failure"
    assert "root" in desc


def test_status_carry_forward_with_block_root_fails(fake_gh, repo):
    old, m, new = carry_setup(repo)
    pr = carried_pr(old, new)
    with_verdict(pr["comments"][0], "BLOCK")
    state, _, desc = parse(status(fake_gh, pr, cwd=repo.work))
    assert state == "failure"
    assert "root" in desc


def test_status_carry_forward_own_verdict_block_fails(fake_gh, repo):
    old, m, new = carry_setup(repo)
    pr = carried_pr(old, new, carry_verdict="BLOCK")
    state, _, desc = parse(status(fake_gh, pr, cwd=repo.work))
    assert state == "failure"
    assert "verdict" in desc


def test_status_carried_from_not_the_root_fails(fake_gh, repo):
    old, m, new = carry_setup(repo)
    pr = carried_pr(old, new)
    other = "0" * 40
    pr["comments"][1]["body"] = pr["comments"][1]["body"].replace(
        f"Carried-From: {old}", f"Carried-From: {other}"
    )
    state, _, desc = parse(status(fake_gh, pr, cwd=repo.work))
    assert state == "failure"
    assert "Carried-From" in desc


def test_status_head_moving_during_check_exits_3(fake_gh, tmp_path):
    # A gh that answers with a different head on each call.
    counter = tmp_path / "n"
    counter.write_text("0")
    real = Path(fake_gh.env["PATH"].split(os.pathsep)[0]) / "gh"
    real.write_text(
        FAKE_GH.replace(
            "jq -c --arg f",
            'n=$(cat "$FAKE_GH_COUNTER"); echo $((n+1)) > "$FAKE_GH_COUNTER"; '
            'if [ "$n" -ge 1 ]; then '
            'jq -c --arg f "$fields" \'. as $d | reduce ($f | split(",")[]) as $k ({}; .[$k] = $d[$k]) '
            '| if has("headRefOid") then .headRefOid = "ffffffffffffffffffffffffffffffffffffffff" else . end\' '
            '"$FAKE_GH_FIXTURE" | jq -r "$query"; exit 0; fi; jq -c --arg f',
            1,
        )
    )
    fake_gh.env["FAKE_GH_COUNTER"] = str(counter)
    pr = load("pr484.json")
    pr["comments"] = [comment(pr, 0)]
    pr["headRefOid"] = PR484_SHIP_COMMIT
    fake_gh.serve(pr)
    r = fake_gh.run("status", "1")
    assert r.returncode == 3
    assert r.stdout == ""
    assert "head moved" in r.stderr
    shutil.rmtree(real.parent, ignore_errors=True)


def test_status_carry_forward_uses_newest_non_carry_root(fake_gh, repo):
    old, m, new = carry_setup(repo)
    pr = carried_pr(old, new)
    older_block = with_verdict(copy.deepcopy(pr["comments"][0]), "BLOCK")
    pr["comments"].insert(0, older_block)
    state, _, _ = parse(status(fake_gh, pr, cwd=repo.work))
    assert state == "success"


def test_status_carry_forward_with_ship_with_fixes_root_succeeds(fake_gh, repo):
    # ADR 0044: a SHIP-WITH-FIXES root names the commit with its fixes, so it carries like SHIP.
    old, m, new = carry_setup(repo)
    pr = carried_pr(old, new)
    with_verdict(pr["comments"][0], "SHIP-WITH-FIXES")
    state, head, _ = parse(status(fake_gh, pr, cwd=repo.work))
    assert (state, head) == ("success", new)


def test_status_quoted_heading_mid_comment_is_not_an_attestation(fake_gh):
    pr = load("pr480.json")
    head = load("pr484.json")["headRefOid"]
    owner = load("pr484.json")["comments"][0]
    quoted = copy.deepcopy(owner)
    quoted["body"] = "Pasting the last one for reference:\n" + owner["body"].replace(
        PR484_SHIP_COMMIT, head
    )
    pr["comments"].append(quoted)
    state, _, desc = parse(status(fake_gh, pr, head=head))
    assert state == "failure"
    assert "No attestation" in desc


def test_carry_without_root_prints_usage(fake_gh):
    fake_gh.serve(load("pr484.json"))
    r = fake_gh.run("carry", "1")
    assert r.returncode == 2


# ------------------------------------------- format rules (#542): Findings and Red-first


def root_only(name):
    """The recording's root attestation alone, on a head equal to its Reviewed-Commit."""
    pr = load(name)
    pr["comments"] = [comment(pr, 0)]
    pr["headRefOid"] = re.search(r"(?m)^- Reviewed-Commit: (\w+)", pr["comments"][0]["body"])[1]
    pr["body"] = RED_FIRST_BODY
    return pr


def test_status_fails_a_root_shaped_like_536_with_a_capital_finding(fake_gh):
    state, _, desc = parse(status(fake_gh, root_only("pr536.json"), raw=True))
    assert state == "failure"
    assert desc.startswith("Root attestation's Findings don't parse:")
    assert "finding N" in desc


def test_status_passes_536_once_finding_is_lower_case(fake_gh):
    pr = root_only("pr536.json")
    c = pr["comments"][0]
    c["body"] = c["body"].replace("  - Finding ", "  - finding ")
    state, head, desc = parse(status(fake_gh, pr, raw=True))
    assert (state, head) == ("success", pr["headRefOid"])
    assert desc.startswith("Owner attestation (SHIP) covers head")


def test_status_fails_a_root_shaped_like_539_with_inline_findings(fake_gh):
    state, _, desc = parse(status(fake_gh, root_only("pr539.json"), raw=True))
    assert state == "failure"
    assert desc.startswith("Root attestation's Findings don't parse:")
    assert "inline" in desc


def test_status_fails_a_root_with_no_pass_count(fake_gh):
    pr = load("pr475.json")
    pr["comments"] = [comment(pr, 1)]
    pr["headRefOid"] = "cd99c9c2e8222a96c9002e993105afc1f2ea86f7"
    pr["body"] = RED_FIRST_BODY
    state, _, desc = parse(status(fake_gh, pr, raw=True))
    assert state == "failure"
    assert "pass count" in desc


def test_status_passes_a_root_with_only_a_soft_warning(fake_gh):
    # Filing two issues is a metrics warning, not a blocking one: the owner may have allowed it.
    pr = ship_on_head()
    c = pr["comments"][0]
    well_formed(c)
    c["body"] = c["body"].replace(
        "  - finding 1: x → fixed", "  - finding 1: x → filed #1\n  - finding 2: y → filed #2"
    )
    pr["body"] = RED_FIRST_BODY
    assert parse(status(fake_gh, pr, raw=True))[0] == "success"


def test_status_fails_a_carry_forward_whose_root_is_shaped_like_539(fake_gh, repo):
    # #484's recorded root writes its findings inline, as #539's does; the carry's own
    # "Findings: as in the root attestation" is not what fails.
    old, m, new = carry_setup(repo)
    pr = carried_pr(old, new)
    pr["body"] = RED_FIRST_BODY
    state, _, desc = parse(status(fake_gh, pr, cwd=repo.work, raw=True))
    assert state == "failure"
    assert desc.startswith("Root attestation's Findings don't parse:")


def test_status_passes_a_carry_forward_whose_root_is_well_formed(fake_gh, repo):
    old, m, new = carry_setup(repo)
    pr = carried_pr(old, new)
    well_formed(pr["comments"][0])
    pr["body"] = RED_FIRST_BODY
    state, _, desc = parse(status(fake_gh, pr, cwd=repo.work, raw=True))
    assert state == "success"
    assert "Carried-forward" in desc


def with_pr_body(text):
    pr = conform(ship_on_head())
    pr["body"] = text
    return pr


def test_status_fails_a_pr_body_with_no_red_first_line(fake_gh):
    body = "## Testing evidence\n- Risk tier: low — paths: x\n- Commands run: pytest → 1 passed\n"
    state, _, desc = parse(status(fake_gh, with_pr_body(body), raw=True))
    assert state == "failure"
    assert desc.startswith("PR body has no filled Red-first: line")


def test_status_fails_a_pr_body_that_keeps_the_template_placeholder(fake_gh):
    body = Path(REPO / ".github/PULL_REQUEST_TEMPLATE.md").read_text()
    state, _, desc = parse(status(fake_gh, with_pr_body(body), raw=True))
    assert state == "failure"
    assert desc.startswith("PR body has no filled Red-first: line")


@pytest.mark.parametrize(
    "line", ["- Red-first: n/a", "- Red-first: n/a ()", "- Red-first: N/A, docs"]
)
def test_status_fails_an_n_a_with_no_reason(fake_gh, line):
    state, _, desc = parse(
        status(fake_gh, with_pr_body(f"## Testing evidence\n{line}\n"), raw=True)
    )
    assert state == "failure"
    assert "n/a (<reason>)" in desc


def test_status_passes_a_docs_only_n_a_with_a_reason(fake_gh):
    # #538's line, verbatim, under the Step 6 docs-only carve-out.
    body = (
        "## Testing evidence\n\n- Risk tier: low — paths: CONTEXT.md, docs/decisions/INDEX.md\n\n"
        "Testing evidence: n/a (docs-only)\n\n"
        "- Red-first: n/a (docs-only; no test is added or changed)\n"
    )
    assert parse(status(fake_gh, with_pr_body(body), raw=True))[0] == "success"


def test_status_passes_a_prose_red_first_line(fake_gh):
    # #534 wrote prose for a manual equivalent; the reviewer, not the check, judges it.
    body = "- Red-first: the script reports a false negative for this PR, so a manual equivalent was run.\n"
    assert parse(status(fake_gh, with_pr_body(body), raw=True))[0] == "success"


def test_status_block_verdict_still_reports_the_verdict_not_the_format(fake_gh):
    # The format checks run only where the status would otherwise pass.
    pr = load("pr539.json")
    pr["comments"] = [with_verdict(comment(pr, 0), "BLOCK")]
    pr["headRefOid"] = re.search(r"(?m)^- Reviewed-Commit: (\w+)", pr["comments"][0]["body"])[1]
    pr["body"] = ""
    state, _, desc = parse(status(fake_gh, pr, raw=True))
    assert (state, desc) == ("failure", "Newest attestation's verdict is BLOCK.")


def test_workflow_reruns_on_a_body_edit_without_cancelling_a_run_on_the_head():
    import yaml

    wf = yaml.safe_load((REPO / ".github/workflows/attestation.yml").read_text())
    assert "edited" in wf[True]["pull_request"]["types"]
    # An `edited` run is on the PR's head, like a push's run. Sharing their cancel group would
    # leave a cancelled run on the attested commit, which Step 8 reads as not green.
    group = wf["concurrency"]["group"]
    # Only a PR body edit: a comment edit's run isn't on the head and keeps its cancel group.
    assert "github.event_name == 'pull_request' && github.event.action == 'edited'" in group
    assert "github.run_id" in group
    (checkout,) = [s for s in wf["jobs"]["set-attestation-status"]["steps"] if "uses" in s]
    assert "head" not in checkout["with"]["ref"]


def test_status_passes_after_a_corrected_root_for_the_same_commit(fake_gh):
    # Step 7.2's fix path: the malformed root stays, unedited, and a corrected one follows it.
    pr = root_only("pr536.json")
    fixed = comment(pr, 0)
    fixed["body"] = fixed["body"].replace("  - Finding ", "  - finding ")
    pr["comments"].append(fixed)
    state, _, desc = parse(status(fake_gh, pr, raw=True))
    assert (state, desc[:16]) == ("success", "Owner attestatio")


def fake_python(fake_gh, script):
    py = Path(fake_gh.env["PATH"].split(os.pathsep)[0]) / "python3"
    py.write_text(f"#!/usr/bin/env bash\n{script}\n")
    py.chmod(py.stat().st_mode | stat.S_IEXEC)


@pytest.mark.parametrize(
    "script",
    [
        # An uncaught exception: exit 1 and nothing on stdout.
        'cat >/dev/null; echo "Traceback (most recent call last):" >&2; exit 1',
        # A problem exit with nothing to say is a broken check, not a pass.
        "cat >/dev/null; exit 10",
        "exit 127",
    ],
)
def test_status_a_crashing_format_check_exits_3_and_set_status_posts_error(fake_gh, script):
    fake_python(fake_gh, script)
    pr = conform(root_only("pr536.json"))
    r = status(fake_gh, pr, raw=True)
    assert (r.returncode, r.stdout) == (3, "")
    r = set_status(fake_gh, pr)
    (call,) = posted(fake_gh)
    assert "state=error" in call, (r.stdout, r.stderr)


@pytest.mark.parametrize("works", ["--check-root", "--check-red-first"])
@pytest.mark.parametrize(
    "failure",
    [
        'cat >/dev/null; echo "Traceback (most recent call last):" >&2; exit 1',
        "cat >/dev/null; exit 10",
    ],
)
def test_status_one_crashing_format_check_exits_3(fake_gh, failure, works):
    # One check runs on the real interpreter and passes; only the other breaks, so each call
    # site's own fail-closed arm is what decides.
    real = shutil.which("python3", path=os.environ["PATH"])
    fake_python(fake_gh, f'case "$*" in *{works}*) exec "{real}" "$@" ;; esac\n{failure}')
    pr = conform(root_only("pr536.json"))
    r = status(fake_gh, pr, raw=True)
    assert (r.returncode, r.stdout) == (3, ""), r.stderr


def test_status_root_body_naming_another_commit_exits_3(fake_gh, tmp_path):
    # The format check must read the comment the reader calls ROOT. A gh that serves the root-body
    # query a different root makes them disagree, and the check must refuse to decide.
    other = tmp_path / "other.json"
    pr = conform(root_only("pr536.json"))
    alt = copy.deepcopy(pr)
    alt["comments"][0]["body"] = alt["comments"][0]["body"].replace(pr["headRefOid"], "0" * 40)
    other.write_text(json.dumps(alt))
    real = Path(fake_gh.env["PATH"].split(os.pathsep)[0]) / "gh"
    real.write_text(
        FAKE_GH.replace(
            'jq -e --arg f "$fields"',
            'case "$query" in *"last // empty"*) FAKE_GH_FIXTURE=$FAKE_GH_OTHER ;; esac\n'
            'jq -e --arg f "$fields"',
            1,
        )
    )
    fake_gh.env["FAKE_GH_OTHER"] = str(other)
    r = status(fake_gh, pr, raw=True)
    assert (r.returncode, r.stdout) == (3, "")


def test_status_a_crashing_format_check_on_a_carry_forward_exits_3(fake_gh, repo):
    old, m, new = carry_setup(repo)
    pr = carried_pr(old, new)
    well_formed(pr["comments"][0])
    pr["body"] = RED_FIRST_BODY
    fake_python(fake_gh, 'cat >/dev/null; echo "Traceback" >&2; exit 1')
    r = status(fake_gh, pr, cwd=repo.work, raw=True)
    assert (r.returncode, r.stdout) == (3, ""), r.stderr


def test_status_a_non_owner_copy_does_not_cure_a_malformed_owner_root(fake_gh):
    # Only the owner's attestations count, so a well-formed copy from another account,
    # posted after the owner's malformed root, is not the body the check reads.
    pr = root_only("pr536.json")
    copy_ = comment(pr, 0)
    copy_["body"] = copy_["body"].replace("  - Finding ", "  - finding ")
    copy_["author"] = {"login": "someone-else"}
    copy_["authorAssociation"] = "NONE"
    pr["comments"].append(copy_)
    state, _, desc = parse(status(fake_gh, pr, raw=True))
    assert state == "failure"
    assert desc.startswith("Root attestation's Findings don't parse:")


# ------------------------------------- automatic carry-forward (#564, ADR 0044; real git)


def root_only_pr(old, new, verdict=None):
    """pr484's root attestation of `old`, no carry-forward comment, head `new`."""
    pr = carried_pr(old, new)
    pr["comments"] = pr["comments"][:1]
    if verdict:
        with_verdict(pr["comments"][0], verdict)
    return pr


def test_status_update_branch_on_a_ship_root_succeeds_with_no_comment(fake_gh, repo):
    old, m, new = carry_setup(repo)
    state, head, desc = parse(status(fake_gh, root_only_pr(old, new), cwd=repo.work))
    assert (state, head) == ("success", new)
    assert old[:7] in desc


def test_status_update_branch_on_a_ship_with_fixes_root_succeeds(fake_gh, repo):
    old, m, new = carry_setup(repo)
    pr = root_only_pr(old, new, verdict="SHIP-WITH-FIXES")
    state, head, desc = parse(status(fake_gh, pr, cwd=repo.work))
    assert (state, head) == ("success", new)
    assert "SHIP-WITH-FIXES" in desc


def test_status_update_branch_with_a_file_main_also_changed_fails(fake_gh, repo):
    old, m, new = carry_setup(repo, both_sides=True)
    state, head, desc = parse(status(fake_gh, root_only_pr(old, new), cwd=repo.work))
    assert (state, head) == ("failure", new)
    assert "tree-ok" in desc


def test_status_commit_pushed_after_the_attestation_then_main_merged_fails(fake_gh, repo):
    old, m, new = carry_setup(repo)
    # A commit the review never saw, then Update branch on top of it.
    git(repo.work, "checkout", "-q", "-B", "pr4", old)
    commit_file(repo.work, "unreviewed.txt", "x\n", "pushed after the attestation")
    git(repo.work, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    head = git(repo.work, "rev-parse", "HEAD")
    publish(repo, head, m)
    state, _, desc = parse(status(fake_gh, root_only_pr(old, head), cwd=repo.work))
    assert state == "failure"
    assert "tree-ok" in desc


def test_status_non_merge_commit_pushed_after_the_attestation_fails(fake_gh, repo):
    old, m, new = carry_setup(repo)
    git(repo.work, "checkout", "-q", old)
    plain = commit_file(repo.work, "more.txt", "x\n", "plain push")
    publish(repo, plain, m)
    state, _, desc = parse(status(fake_gh, root_only_pr(old, plain), cwd=repo.work))
    assert state == "failure"
    assert "main-ok lineage-ok tree-ok" in desc


def test_status_update_branch_on_a_block_root_fails(fake_gh, repo):
    old, m, new = carry_setup(repo)
    pr = root_only_pr(old, new, verdict="BLOCK")
    state, _, desc = parse(status(fake_gh, pr, cwd=repo.work))
    assert state == "failure"
    assert "BLOCK" in desc


def test_status_update_branch_twice_still_carries_the_root(fake_gh, repo):
    old, m, new = carry_setup(repo)
    git(repo.work, "checkout", "-q", "main")
    m2 = commit_file(repo.work, "main2.txt", "main again\n", "main moves again")
    git(repo.work, "checkout", "-q", "pr")
    git(repo.work, "merge", "-q", "--no-ff", "-m", "merge main again", "main")
    new2 = git(repo.work, "rev-parse", "HEAD")
    publish(repo, new2, m2)
    state, head, _ = parse(status(fake_gh, root_only_pr(old, new2), cwd=repo.work))
    assert (state, head) == ("success", new2)


def test_status_update_branch_after_a_manual_carry_forward_carries_the_root(fake_gh, repo):
    old, m, new = carry_setup(repo)
    git(repo.work, "checkout", "-q", "main")
    m2 = commit_file(repo.work, "main2.txt", "main again\n", "main moves again")
    git(repo.work, "checkout", "-q", "pr")
    git(repo.work, "merge", "-q", "--no-ff", "-m", "merge main again", "main")
    new2 = git(repo.work, "rev-parse", "HEAD")
    publish(repo, new2, m2)
    # The newest attestation is the manual carry to `new`, now stale.
    state, head, _ = parse(status(fake_gh, carried_pr(old, new), head=new2, cwd=repo.work))
    assert (state, head) == ("success", new2)


def test_status_update_branch_on_a_malformed_root_reports_the_format(fake_gh, repo):
    # #484's recorded root writes its findings inline, as #539's does.
    old, m, new = carry_setup(repo)
    pr = root_only_pr(old, new)
    pr["body"] = RED_FIRST_BODY
    state, _, desc = parse(status(fake_gh, pr, cwd=repo.work, raw=True))
    assert state == "failure"
    assert desc.startswith("Root attestation's Findings don't parse:")


def evil_merge_setup(repo):
    """An unreviewed commit after the root, then a merge from main amended to drop its file again."""
    old, m, new = carry_setup(repo)
    git(repo.work, "checkout", "-q", "-B", "evil", old)
    commit_file(repo.work, "evil.txt", "evil\n", "unreviewed commit after the attestation")
    git(repo.work, "merge", "-q", "--no-ff", "-m", "merge main", "main")
    git(repo.work, "rm", "-q", "evil.txt")
    git(repo.work, "commit", "-q", "--amend", "--no-edit")
    head = git(repo.work, "rev-parse", "HEAD")
    publish(repo, head, m)
    return old, m, head


def test_carry_merge_that_hides_an_unreviewed_commit_fails_lineage_ok(fake_gh, repo):
    # The tree matches, but a rebase merge would replay the unreviewed commit onto main.
    old, m, head = evil_merge_setup(repo)
    r = run_carry(fake_gh, repo, old, head)
    assert r.returncode == 1
    assert r.stdout.splitlines() == ["main-ok", "tree-ok"]


def test_status_update_branch_hiding_an_unreviewed_commit_fails(fake_gh, repo):
    old, m, head = evil_merge_setup(repo)
    state, _, desc = parse(status(fake_gh, root_only_pr(old, head), cwd=repo.work))
    assert state == "failure"
    assert "lineage-ok" in desc


def test_status_octopus_merge_with_an_unreviewed_parent_fails(fake_gh, repo):
    old, m, new = carry_setup(repo)
    git(repo.work, "checkout", "-q", "-b", "side", old)
    commit_file(repo.work, "evil.txt", "evil\n", "evil add")
    git(repo.work, "rm", "-q", "evil.txt")
    git(repo.work, "commit", "-q", "-m", "evil rm")
    side = git(repo.work, "rev-parse", "HEAD")
    git(repo.work, "checkout", "-q", "-B", "oct", old)
    git(repo.work, "merge", "-q", "--no-ff", "-m", "octopus", m, side)
    head = git(repo.work, "rev-parse", "HEAD")
    publish(repo, head, m)
    state, _, desc = parse(status(fake_gh, root_only_pr(old, head), cwd=repo.work))
    assert state == "failure"
    assert "lineage-ok" in desc


def test_status_stale_carry_forward_with_a_block_verdict_fails(fake_gh, repo):
    old, m, new = carry_setup(repo)
    git(repo.work, "checkout", "-q", "main")
    m2 = commit_file(repo.work, "main2.txt", "main again\n", "main moves again")
    git(repo.work, "checkout", "-q", "pr")
    git(repo.work, "merge", "-q", "--no-ff", "-m", "merge main again", "main")
    new2 = git(repo.work, "rev-parse", "HEAD")
    publish(repo, new2, m2)
    pr = carried_pr(old, new, carry_verdict="BLOCK")
    state, _, desc = parse(status(fake_gh, pr, head=new2, cwd=repo.work))
    assert state == "failure"
    assert "BLOCK" in desc


def test_status_gh_failure_inside_the_carry_exits_3(fake_gh, repo):
    # Calls: status's head, status_decision's head, the reader, then carry_checks' head.
    old, m, new = carry_setup(repo)
    Path(fake_gh.env["FAKE_GH_VIEW_CODES"]).write_text("200\n200\n200\n404\n")
    r = status(fake_gh, root_only_pr(old, new), cwd=repo.work)
    assert r.returncode == 3
    assert r.stdout == ""


def test_status_fetch_failure_inside_the_carry_exits_3(fake_gh, repo):
    old, m, new = carry_setup(repo)
    git(repo.work, "remote", "set-url", "origin", "/nonexistent/repo.git")
    r = status(fake_gh, root_only_pr(old, new), cwd=repo.work)
    assert r.returncode == 3
    assert r.stdout == ""


def update_branch_again(repo):
    """main moves once more and the PR branch merges it: the head a second Update branch makes."""
    git(repo.work, "checkout", "-q", "main")
    m2 = commit_file(repo.work, "main2.txt", "main again\n", "main moves again")
    git(repo.work, "checkout", "-q", "pr")
    git(repo.work, "merge", "-q", "--no-ff", "-m", "merge main again", "main")
    head = git(repo.work, "rev-parse", "HEAD")
    publish(repo, head, m2)
    return head


@pytest.mark.parametrize(
    "verdict", ["BLOCK (carried forward)", "BLOCK ", "block", "NEEDS-REVIEW", "SHIP-WITH-FIXES"]
)
def test_status_stale_carry_forward_whose_own_verdict_fails_at_head_still_fails(
    fake_gh, repo, verdict
):
    # The same comment fails when it names the head; Update branch must not turn it green.
    old, m, new = carry_setup(repo)
    head = update_branch_again(repo)
    pr = carried_pr(old, new, carry_verdict=verdict)
    state, _, _ = parse(status(fake_gh, pr, head=head, cwd=repo.work))
    assert state == "failure"


@pytest.mark.parametrize("verdict", ["MAYBE", "block", "SHIP (carried forward)"])
def test_status_stale_root_whose_verdict_fails_at_head_still_fails(fake_gh, repo, verdict):
    old, m, new = carry_setup(repo)
    state, _, _ = parse(status(fake_gh, root_only_pr(old, new, verdict=verdict), cwd=repo.work))
    assert state == "failure"


def test_status_stale_carry_forward_at_an_evil_merge_carries_from_the_root_not_from_it(
    fake_gh, repo
):
    # Never chain from an earlier carry: a carry posted at a merge that smuggled a file in must not
    # let the next Update branch pass on its say-so.
    old, m, new = carry_setup(repo)
    (Path(repo.work) / "evil.txt").write_text("evil\n")
    git(repo.work, "add", "evil.txt")
    git(repo.work, "commit", "-q", "--amend", "--no-edit")
    evil = git(repo.work, "rev-parse", "HEAD")
    head = update_branch_again(repo)
    state, _, desc = parse(status(fake_gh, carried_pr(old, evil), head=head, cwd=repo.work))
    assert state == "failure"
    assert "tree-ok" in desc


def test_carry_branch_rewound_past_the_root_fails_lineage_ok(fake_gh, repo):
    c1, m, new = carry_setup(repo)
    git(repo.work, "checkout", "-q", "-B", "two", c1)
    old = commit_file(repo.work, "pr2.txt", "2\n", "second PR commit, the reviewed one")
    publish(repo, new, m)  # head = merge(c1, main): the branch dropped `old`
    r = run_carry(fake_gh, repo, old, new)
    assert r.returncode == 1
    assert "lineage-ok" not in r.stdout.splitlines()


# ------------------------------------------------------------------ post (#561)
# Step 7 posts through `post`, which runs `review_metrics.py --check-body` on the drafted comment and
# the Red-first rule on the PR's current body first, and posts nothing when either fails. The refused
# bodies are the first attestations three lanes posted on 2026-12-04, trimmed to the lines that fail.

SHA = "b4f2ae98252c9e6b90e9bda0c5c0beb8a77a64dd"
HEAD = "## Review attestation\n- Verdict: SHIP\n- Reviewed-Commit: " + SHA + "\n"
WELL_FORMED_BODY = (
    HEAD + "- Reviewer 1 (test): fresh-context subagent (Step 2), 1 pass(es), SHIP\n"
    "- Findings:\n  - finding 1: x → fixed\n"
)
# #556: the findings written inline on the `- Findings:` line.
BODY_556 = (
    HEAD + "- Reviewer 1 (Sonnet 5.5): fresh-context subagent (Step 2), 1 pass, SHIP\n"
    "- Findings: finding 1, test depends on the langsmith create_run kwargs shape; fails loudly via "
    "its assert guard, not a silent pass → accepted.\n"
)
# #557: dispositions that start `noted, not fixed` and `no action`.
BODY_557 = (
    HEAD + "- Reviewer 1 (Sonnet 5.5): fresh-context subagent (Step 2), 1 pass(es), SHIP\n"
    "- Findings:\n"
    "  - finding 1: create_materialized_views.py writes no mv_refresh_metadata row → noted, not "
    "fixed: a build rather than a refresh\n"
    "  - finding 2: docstrings name mv_refresh_metadata as source of truth → noted, no action\n"
)
CARRY_BODY = (
    "## Review attestation\n- Verdict: SHIP (carried forward)\n"
    f"- Reviewed-Commit: {'c' * 40}\n- Carried-From: {SHA}\n"
    f"- Basis: merge from main {'d' * 40}; tree {'e' * 40} equals merge-tree(Carried-From, main)\n"
    "- Reviewer: no new review; carried from the root attestation\n"
    "- Findings: as in the root attestation\n"
)


def post(fake_gh, attestation, pr_body=RED_FIRST_BODY):
    fake_gh.serve({"headRefOid": SHA, "body": pr_body}, raw=True)
    f = Path(fake_gh.cwd) / "attestation.md"
    f.write_text(attestation)
    return fake_gh.run("post", "1", str(f))


def comments_posted(fake_gh):
    log = Path(fake_gh.env["FAKE_GH_COMMENT_LOG"])
    return log.read_text() if log.exists() else ""


@pytest.mark.parametrize(
    "body, problem",
    [
        (BODY_556, "Findings line has inline text, not a nested list"),
        (BODY_557, "is not fixed, accepted, filed, routed or noted"),
    ],
    ids=["556-inline-findings", "557-unknown-disposition"],
)
def test_post_refuses_a_malformed_attestation_and_posts_nothing(fake_gh, body, problem):
    r = post(fake_gh, body)
    assert r.returncode == 1, r.stderr
    assert problem in r.stderr
    assert "nothing posted" in r.stderr
    assert comments_posted(fake_gh) == ""


def test_post_refuses_when_the_pr_body_has_no_red_first_line(fake_gh):
    # #560: a well-formed attestation on a PR whose body has no filled Red-first: line.
    r = post(fake_gh, WELL_FORMED_BODY, pr_body="## Testing evidence\n- Risk tier: low\n")
    assert r.returncode == 1, r.stderr
    assert "no filled Red-first: line" in r.stderr
    assert comments_posted(fake_gh) == ""


def test_post_reports_both_problems_at_once(fake_gh):
    r = post(fake_gh, BODY_556, pr_body="no evidence here\n")
    assert r.returncode == 1
    assert "inline text" in r.stderr and "Red-first" in r.stderr
    assert comments_posted(fake_gh) == ""


def test_post_posts_a_well_formed_attestation(fake_gh):
    r = post(fake_gh, WELL_FORMED_BODY)
    assert r.returncode == 0, r.stderr
    call, *body = comments_posted(fake_gh).splitlines()
    assert call.startswith("pr comment 1 --body-file ")
    assert "\n".join(body) + "\n" == WELL_FORMED_BODY


def test_post_posts_a_well_formed_carry_forward(fake_gh):
    # A carry-forward's `Findings: as in the root attestation` would fail --check-body, which is
    # for root attestations; post checks its two commit lines instead.
    r = post(fake_gh, CARRY_BODY)
    assert r.returncode == 0, r.stderr
    assert "- Carried-From: " + SHA in comments_posted(fake_gh)


def test_post_refuses_a_carry_forward_with_a_short_carried_from(fake_gh):
    r = post(fake_gh, CARRY_BODY.replace(SHA, SHA[:7]))
    assert r.returncode == 1
    assert "Carried-From: <40-hex sha>" in r.stderr
    assert comments_posted(fake_gh) == ""


def test_post_refuses_an_attestation_with_no_reviewed_commit(fake_gh):
    r = post(fake_gh, WELL_FORMED_BODY.replace("- Reviewed-Commit:", "- Reviewed commit:"))
    assert r.returncode == 1
    assert "Reviewed-Commit" in r.stderr
    assert comments_posted(fake_gh) == ""


def test_post_posts_nothing_when_the_pr_body_cannot_be_read(fake_gh):
    fake_gh.env = {**fake_gh.env, "FAKE_GH_FAIL": "1"}
    r = post(fake_gh, WELL_FORMED_BODY)
    assert r.returncode == 3
    assert comments_posted(fake_gh) == ""


def test_post_reports_a_format_problem_even_when_the_pr_body_cannot_be_read(fake_gh):
    fake_gh.env = {**fake_gh.env, "FAKE_GH_FAIL": "1"}
    r = post(fake_gh, BODY_556)
    assert r.returncode == 1
    assert "inline text" in r.stderr
    assert comments_posted(fake_gh) == ""


@pytest.mark.parametrize(
    "body, problem",
    [
        (WELL_FORMED_BODY.replace("## Review attestation\n", ""), "first line"),
        ("\n" + WELL_FORMED_BODY, "first line"),
        (WELL_FORMED_BODY.replace("- Verdict: SHIP\n", ""), "no `- Verdict:` line"),
        (CARRY_BODY.replace("## Review attestation\n", ""), "first line"),
        (CARRY_BODY.replace("SHIP (carried forward)", "BLOCK"), "SHIP (carried forward)"),
    ],
    ids=["no-heading", "blank-first-line", "no-verdict", "carry-no-heading", "carry-block"],
)
def test_post_refuses_a_body_the_reader_would_not_count(fake_gh, body, problem):
    # --check-body reads neither the heading nor the Verdict line; the reader needs both (review of #561).
    r = post(fake_gh, body)
    assert r.returncode == 1, r.stderr
    assert problem in r.stderr
    assert comments_posted(fake_gh) == ""


def test_post_a_failed_comment_exits_4_and_says_it_may_have_posted(fake_gh):
    script_codes(fake_gh, "COMMENT", [502])
    r = post(fake_gh, WELL_FORMED_BODY)
    assert r.returncode == 4
    assert "may still have posted" in r.stderr


def test_post_without_a_file_prints_usage(fake_gh):
    r = fake_gh.run("post", "1")
    assert r.returncode == 2
    assert comments_posted(fake_gh) == ""
