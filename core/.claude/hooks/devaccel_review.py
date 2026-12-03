#!/usr/bin/env python3
"""PostToolUse(Bash) hook: an external review of what ship just pushed (project.json `pr.review`), handed back to
the session so it fixes the findings and ships again.

ship writes `.devaccel/review.json` ({sha, branch, title}) from inside the sandbox, so the request is untrusted:
the sha must be the tip of that work branch, and the branch a work branch. The reviewer command comes from the
trusted project.json only (`pr.review.cmd`); it runs in an empty directory, gets a copy of the reviewed commit as data in DEVACCEL_REVIEW_TREE (not the
checkout; never a source of its settings) and the diff against the base on stdin and the title in DEVACCEL_PR_TITLE (data, never an
argument), and prints findings (one per line) or nothing. Once per branch (`.claude/state/review-<hash>.done`), so a
finding the session disagrees with cannot loop. Any failure or timeout = no findings (never blocks a PR).
Off unless `pr.review.cmd` is set.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from devaccel_common import git, load_config, trusted_root  # noqa: E402
from devaccel_finalize import read_request  # noqa: E402  (same no-follow, bounded, consume-once reading)


def export_commit(root: Path, sha: str, dest: Path) -> bool:
    """The tree of `sha` into dest (git archive, extracted with the safe "data" filter: no links out, no devices)."""
    try:
        r = subprocess.run(["git", "-c", "core.fsmonitor=", "-c", "core.hooksPath=/dev/null", "-C", str(root),
                            "archive", "--format=tar", sha], capture_output=True, timeout=60)
        if r.returncode != 0:
            return False
        with tarfile.open(fileobj=io.BytesIO(r.stdout)) as t:
            t.extractall(dest, filter="data")
        return True
    except (OSError, subprocess.TimeoutExpired, tarfile.TarError, TypeError):  # TypeError: a Python without filter=
        return False


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = {}
    root = trusted_root(data if isinstance(data, dict) else {})
    req = read_request(root, "review.json")
    if req is None or os.environ.get("DEVACCEL_PR_REVIEW") == "0":  # 0: off for this session (benchmarks, a person)
        return 0
    cfg = load_config(root)
    rv = (cfg.get("pr") or {}).get("review") or {}
    cmd = [os.path.expanduser(str(x)) for x in (rv.get("cmd") or [])]
    sha, branch, title = str(req.get("sha", "")), str(req.get("branch", "")), str(req.get("title", ""))[:300]
    base = cfg["scale"]["base_branch"]
    if (not cmd or not os.access(cmd[0], os.X_OK) or not re.fullmatch(r"[0-9a-f]{40}", sha)
            or not re.fullmatch(r"\w[\w./-]*", branch) or ".." in branch or branch in {"main", "master", base}
            or git(root, "rev-parse", "-q", "--verify", f"refs/heads/{branch}").strip() != sha):
        return 0
    state = root / ".claude" / "state"
    if state.is_symlink():
        return 0
    state.mkdir(parents=True, exist_ok=True)
    mb = git(root, "merge-base", sha, f"origin/{base}").strip() or git(root, "merge-base", sha, base).strip()
    # once per piece of work: the branch and where it forked (the same branch name started again from a newer
    # base, or a branch name reused, is new work; the session's fix-and-ship-again keeps both)
    done = state / ("review-" + hashlib.sha256(f"{branch}\0{mb}".encode()).hexdigest()[:16] + ".done")
    if done.exists() or done.is_symlink():
        return 0
    done.write_text(sha + "\n")
    # --text/--no-textconv/--no-ext-diff: the branch's .gitattributes must not hide or rewrite what is reviewed
    diff = git(root, "diff", "--no-renames", "--text", "--no-textconv", "--no-ext-diff", mb, sha) if mb else ""
    if not diff.strip():
        return 0
    with tempfile.TemporaryDirectory(prefix="devaccel-review-") as tmp:
        # the reviewer runs outside the sandbox, so nothing the session wrote may be its cwd or its config: the cwd
        # is an empty directory; a copy of the reviewed commit is handed over as data (DEVACCEL_REVIEW_TREE) for a
        # reviewer that reads files, and that reviewer must treat it as content, never load settings from it
        cwd, tree = Path(tmp) / "cwd", Path(tmp) / "tree"
        cwd.mkdir()
        tree.mkdir()
        if not export_commit(root, sha, tree):
            return 0
        env = {k: v for k, v in os.environ.items() if k not in ("SANDBOX_RUNTIME", "CLAUDE_PROJECT_DIR")}
        env["DEVACCEL_REVIEW_TREE"] = str(tree)
        # the title is untrusted text: passed as data (an environment variable), never as an argument
        env["DEVACCEL_PR_TITLE"] = re.sub(r"[\x00-\x1f]", " ", title)
        try:
            r = subprocess.run(cmd, input=diff, capture_output=True, text=True, cwd=cwd, env=env,
                               timeout=int(rv.get("timeout_sec") or 240))
        except (OSError, subprocess.TimeoutExpired):
            return 0
    findings = "\n".join(ln for ln in r.stdout.splitlines() if ln.strip())[:4000]
    try:  # what the reviewer said, for /devaccel-tune and benchmarks (append-only, no symlink)
        fd = os.open(state / "review.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps({"branch": branch, "sha": sha, "rc": r.returncode, "findings": findings},
                               ensure_ascii=False) + "\n")
    except OSError:
        pass
    if r.returncode != 0 or not findings:
        return 0
    print(json.dumps({"decision": "block", "reason": (
        "PR を作った後の外部レビュー(1 回だけ)で、直すべき点が見つかった。確かめて、正しいものだけ直し、同じ ship の"
        "コマンドで出し直す(誤りだと判断したものは直さず、最終報告にその理由を書く):\n" + findings)},
        ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
