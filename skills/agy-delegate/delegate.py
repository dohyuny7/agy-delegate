#!/usr/bin/env python3
"""Hand a whole task to Google's agy CLI, in a copy of the project.

Every subcommand prints exactly one JSON object. Standard library only.
"""
import argparse
import fnmatch
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

QUOTA_FLOOR = 5
SIZE_CAP = int(os.environ.get("AGY_DELEGATE_SIZE_CAP") or 200 * 1024 * 1024)
GRACE = int(os.environ.get("AGY_DELEGATE_GRACE") or 120)  # seconds past agy's own limit
RESPONSE_CUT = 4000
SECRET_PATTERNS = (".env*", "*.pem", "id_rsa*", "*.key")
CHECKIN_PROMPT = ("Do no further work this turn. Two lines: what is done, "
                  "and your ETA in minutes for the rest.")
STANDING_RULES = """Standing rules:
- Do not ask questions. If blocked, say so and stop.
- Work only inside this folder.
- No global installs and no edits to shell or git config. Any setup goes in a virtual environment named .agy-venv inside this folder.
- No pushing.
- No commands expected to run longer than ten minutes and no background jobs.
- Do not change existing tests unless the brief says to.
"""
# A seatbelt only: it is a prefix match, so `git -C . push` gets past it.
AGY_SETTINGS = '{"permissions":{"deny":["command(git push)"]}}'


class Fail(Exception):
    def __init__(self, reason, **extra):
        super().__init__(reason)
        self.result = fail(reason, **extra)


def fail(reason, **extra):
    return {"state": "failed", "reason": reason, **extra}


def home():
    return Path(os.environ.get("AGY_DELEGATE_HOME") or Path.home() / ".agy-delegate")


def agy_cmd():
    cmd = shlex.split(os.environ.get("AGY_BIN") or "agy", posix=os.name != "nt")
    if not cmd or not shutil.which(cmd[0]):
        raise Fail("no-agy")
    return cmd


def work_dir(ident):
    return home() / "work" / ident


def load_state(ident):
    path = work_dir(ident) / "state.json"
    if not path.is_file():
        raise Fail("unknown-id", id=ident)
    return json.loads(path.read_text())


def save_state(ident, state):
    (work_dir(ident) / "state.json").write_text(json.dumps(state))


def clean_env(extra=None):
    """The environment without GIT_* variables. An inherited GIT_DIR or GIT_INDEX_FILE (set when
    launched from a git hook, say) would point the copy's git commands at the real repo."""
    return {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, **(extra or {})}


# Settings in the user's git config that would break the commit or make the patch unusable.
GIT = ["git", "-c", "user.name=agy", "-c", "user.email=agy@localhost", "-c", "commit.gpgsign=false",
       "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "-c", "core.quotepath=off",
       "-c", "apply.whitespace=nowarn"]


def git(*args, cwd, env=None, check=True, stdout=None):
    p = subprocess.run([*GIT, *args], cwd=cwd, env=clean_env(env), text=True,
                       stdout=stdout or subprocess.PIPE, stderr=subprocess.PIPE)
    if check and p.returncode:
        raise Fail("git-error", detail=p.stderr.strip()[:300])
    return (p.stdout or "").strip()


def project_root(cwd):
    """(git top level, True), or (cwd, False) outside a repo."""
    top = git("rev-parse", "--show-toplevel", cwd=cwd, check=False)
    return (Path(top), True) if top else (cwd, False)


def is_secret(name):
    return any(fnmatch.fnmatch(name, pat) for pat in SECRET_PATTERNS)


def tree_size(path):
    return sum(f.lstat().st_size for f in path.rglob("*") if f.is_file() and not f.is_symlink())


def snapshot(project, ident):
    """Commit the folder as it stands, uncommitted and untracked files included, through a
    temporary index, so the user's branch, index and working files are never touched."""
    env = {"GIT_INDEX_FILE": str(work_dir(ident) / "index")}
    head = git("rev-parse", "--verify", "-q", "HEAD", cwd=project, check=False)
    if head:
        git("read-tree", head, cwd=project, env=env)
    git("add", "-A", cwd=project, env=env)
    secrets = [f for f in git("ls-files", "-z", cwd=project, env=env).split("\0")
               if f and is_secret(Path(f).name)]
    for i in range(0, len(secrets), 200):  # in chunks, to stay under the argument-length limit
        git("rm", "--cached", "-q", "--", *secrets[i:i + 200], cwd=project, env=env)
    tree = git("write-tree", cwd=project, env=env)
    snap = git("commit-tree", tree, *(["-p", head] if head else []),
               "-m", f"agy snapshot {ident}", cwd=project)
    git("update-ref", f"refs/agy/{ident}", snap, cwd=project)
    return snap


def check_includes(project, includes):
    root, total, found = project.resolve(), 0, []
    for inc in includes:
        src = (root / inc).resolve()
        if not src.exists() or not src.is_relative_to(root):
            raise Fail("bad-include", path=inc)
        entries = [src] if src.is_file() else list(src.rglob("*"))
        if any(not e.resolve().is_relative_to(root) for e in entries):
            raise Fail("bad-include", path=inc)  # a symlink leading out of the project
        files = [e for e in entries if e.is_file()]
        if any(is_secret(f.name) or is_secret(f.resolve().name) for f in files):
            raise Fail("secret-include", path=inc)
        total += sum(f.stat().st_size for f in files)
        found.append(src)
    if total > SIZE_CAP:
        raise Fail("too-large")
    return found


def make_copy(project, is_git, ident, mode, includes):
    """Build work/<id>/repo and return (its path, the snapshot commit or None)."""
    found = check_includes(project, includes)
    if mode == "write" and not is_git:
        raise Fail("not-git")
    work = work_dir(ident)
    work.mkdir(parents=True)
    repo, snap = work / "repo", None
    if mode == "research":
        repo.mkdir()
    elif is_git:
        snap = snapshot(project, ident)
        repo.mkdir()
        git("init", "-q", cwd=repo)
        git("fetch", "-q", "--depth", "1", project.resolve().as_uri(), f"refs/agy/{ident}", cwd=repo)
        git("checkout", "-q", "-b", "work", "FETCH_HEAD", cwd=repo)
        (repo / ".git" / "FETCH_HEAD").unlink(missing_ok=True)  # it records the real folder's path
        with (repo / ".git" / "info" / "exclude").open("a") as f:
            f.write("\n.agy-venv/\n")
    else:
        if tree_size(project) > SIZE_CAP:
            raise Fail("too-large")
        shutil.copytree(project, repo, symlinks=True,
                        ignore=lambda _, names: [n for n in names if is_secret(n)])
    for src in found:
        dst = repo / src.relative_to(project.resolve())
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True, symlinks=True)
        else:
            shutil.copy2(src, dst)
    return repo, snap


def write_patch(ident, state):
    """Commit agy's work in the copy and save it as a patch against the snapshot."""
    repo, snap = work_dir(ident) / "repo", state["snapshot"]
    git("add", "-A", cwd=repo)
    git("commit", "-q", "--allow-empty", "--no-verify", "-m", "agy work", cwd=repo)
    with (work_dir(ident) / "patch.diff").open("w") as f:
        git("diff", "--binary", "--no-ext-diff", snap, "HEAD", cwd=repo, stdout=f)
    # --no-renames: a file moved out of an unallowed folder must show up as changed there
    changed = git("diff", "--name-only", "--no-renames", "--no-ext-diff", snap, "HEAD",
                  cwd=repo).splitlines()
    allow = state["allow"]
    return {"diff_stat": git("diff", "--stat", "--no-ext-diff", snap, "HEAD", cwd=repo),
            "out_of_scope": [c for c in changed
                             if allow and not any(fnmatch.fnmatch(c, g) for g in allow)]}


def discard(ident, project, is_git):
    if is_git and Path(project).is_dir():
        git("update-ref", "-d", f"refs/agy/{ident}", cwd=project, check=False)
    shutil.rmtree(work_dir(ident), ignore_errors=True)


def quota():
    """Percent left in the Gemini pool, read from `agy usage`."""
    home().mkdir(parents=True, exist_ok=True)  # agy never runs in the user's project folder
    p = subprocess.run([*agy_cmd(), "usage"], cwd=home(), env=clean_env(), stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=60)
    out = {}
    for line in p.stdout.splitlines():
        f = line.split("\t")
        if len(f) >= 3 and f[0] == "Gemini Models" and f[2].rstrip("%").isdigit():
            key = "gemini_5h" if "Five Hour" in f[1] else "gemini_week" if "Weekly" in f[1] else None
            if key:
                out[key] = int(f[2].rstrip("%"))
    if len(out) != 2:
        raise Fail("unexpected-output", detail=(p.stdout or p.stderr)[:300])
    return out


LOG_COLUMNS = ("time", "id", "project", "mode", "model", "event", "result", "minutes",
               "gemini_5h_before", "gemini_5h_after", "gemini_week_after")


def log(ident, event, **fields):
    path = home() / "log.tsv"
    path.parent.mkdir(parents=True, exist_ok=True)
    fields.update(time=time.strftime("%Y-%m-%dT%H:%M:%S"), id=ident, event=event)
    new = not path.exists()
    with path.open("a") as f:
        if new:
            f.write("\t".join(LOG_COLUMNS) + "\n")
        f.write("\t".join(str(fields.get(c, "")) for c in LOG_COLUMNS) + "\n")


def leftovers(current):
    """Ids of delegations started more than a day ago and never closed."""
    old = []
    for state in sorted(home().glob("work/*/state.json")):
        s = json.loads(state.read_text())
        if s["id"] != current and time.time() - s["started"] > 24 * 3600:
            old.append(s["id"])
    return old


def finish(ident, state, event, res, before, started, response_name="response.md"):
    """The tail shared by run and resume: log line, quota, leftovers, response file."""
    try:
        after = quota()
    except (Fail, subprocess.TimeoutExpired):
        after = {}  # the work is done; do not lose it over a failed quota read
    log(ident, event, project=state["project"], mode=state["mode"], model=state["model"],
        result=res["state"], minutes=f"{(time.time() - started) / 60:.1f}",
        gemini_5h_before=before["gemini_5h"], gemini_5h_after=after.get("gemini_5h", ""),
        gemini_week_after=after.get("gemini_week", ""))
    return {**report(ident, res, response_name), "copy": str(work_dir(ident) / "repo"),
            "gemini_quota_left": min(after.values()) if after else None,
            "leftovers": leftovers(ident)}


def _agy_once(prompt, model, minutes, cwd, conversation=None):
    cmd = [*agy_cmd(), "-p", prompt, "--model", model, "--output-format", "json",
           "--print-timeout", f"{minutes}m"]
    if conversation:
        cmd += ["--conversation", conversation]
    if AGY_SETTINGS:
        cmd += ["--settings", AGY_SETTINGS]
    # Its own process group, so a hung agy is killed together with whatever it started.
    p = subprocess.Popen(cmd, cwd=cwd, env=clean_env(), stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         start_new_session=os.name != "nt")
    try:
        out, err = p.communicate(timeout=minutes * 60 + GRACE)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            p.kill()
        else:
            os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        raise Fail("hung")
    try:
        d = json.loads(out)
    except ValueError:
        d = None
    if not isinstance(d, dict) or not all(k in d for k in ("conversation_id", "status", "response")):
        raise Fail("unexpected-output", detail=(out or err)[:300])
    return d


def _clean(d):
    return d["status"] == "SUCCESS" and bool(d["response"].strip()) and not d.get("denied_actions")


def call_agy(prompt, model, minutes, cwd, conversation=None):
    d = _agy_once(prompt, model, minutes, cwd, conversation)
    out = {"conversation_id": d["conversation_id"], "response": d["response"],
           "tokens": (d.get("usage") or {}).get("total_tokens")}
    if d.get("finished_reason") == "print_timeout":
        try:
            c = _agy_once(CHECKIN_PROMPT, model, 2, cwd, d["conversation_id"])
        except Fail:
            c = None
        if not c or not _clean(c):
            return {**out, **fail("checkin-failed")}  # returned, not raised: the partial work stays
        return {**out, "state": "checkin", "response": c["response"]}
    if _clean(d):
        return {**out, "state": "done"}
    # A denied tool call still reports SUCCESS, with an empty response.
    reason = ("denied" if d.get("denied_actions")
              else "empty-response" if d["status"] == "SUCCESS" else "agy-error")
    return {**out, **fail(reason, detail=d.get("error"))}


def read_brief(path):
    p = Path(path)
    text = p.read_text() if p.is_file() else ""
    if not text.strip():
        raise Fail("bad-brief")
    return text


def build_prompt(brief, project):
    rules = project / ".agy-rules.md"
    parts = [brief, rules.read_text() if rules.is_file() else "", STANDING_RULES]
    return "\n\n".join(p.strip() for p in parts if p.strip()) + "\n"


def report(ident, res, response_name="response.md"):
    """Save the full response, and cut the copy that goes back to the caller."""
    path = work_dir(ident) / response_name
    path.write_text(res.get("response") or "")
    return {**res, "id": ident, "response": (res.get("response") or "")[:RESPONSE_CUT],
            "response_file": str(path)}


def cmd_run(a):
    brief = read_brief(a.brief)
    project, is_git = project_root(Path.cwd())
    if (project / ".agy-deny").exists():
        raise Fail("denied-project")
    before = quota()
    if min(before.values()) < QUOTA_FLOOR:
        raise Fail("quota", **before)
    started = time.time()
    if a.reuse:  # a second opinion on an existing delegation's copy; its patch is left alone
        if a.mode != "read":
            raise Fail("bad-reuse")
        state = load_state(a.reuse)
        res = call_agy(build_prompt(brief, Path(state["project"])), a.model, a.timeout,
                       work_dir(a.reuse) / "repo")
        return finish(a.reuse, {**state, "mode": "read", "model": a.model}, "run", res,
                      before, started, "review.md")
    ident = uuid.uuid4().hex[:8]
    try:
        copy, snap = make_copy(project, is_git, ident, a.mode, a.include)
        (work_dir(ident) / "brief.md").write_text(brief)
        res = call_agy(build_prompt(brief, project), a.model, a.timeout, copy)
        state = {"id": ident, "project": str(project), "mode": a.mode, "model": a.model,
                 "conversation_id": res["conversation_id"], "snapshot": snap,
                 "allow": a.allow, "started": started, "is_git": is_git}
        if a.mode == "write":
            res.update(write_patch(ident, state))
    except Fail:
        discard(ident, project, is_git)
        raise
    save_state(ident, state)
    return finish(ident, state, "run", res, before, started)


def cmd_resume(a):
    state = load_state(a.id)
    before = quota()
    if min(before.values()) < QUOTA_FLOOR:
        raise Fail("quota", **before)
    started = time.time()
    try:
        res = call_agy(a.message, state["model"], a.timeout, work_dir(a.id) / "repo",
                       state["conversation_id"])
    except Fail as e:
        res = {**e.result, "response": ""}
    if state["mode"] == "write":
        res.update(write_patch(a.id, state))
    return finish(a.id, state, "resume", res, before, started)


def cmd_land(a):
    state = load_state(a.id)
    if state["mode"] != "write":
        raise Fail("not-write")
    patch, project = work_dir(a.id) / "patch.diff", state["project"]
    if not patch.is_file() or not patch.stat().st_size:
        return {"state": "landed", "files": 0}
    # Plain apply, not --3way: it must never touch the user's index.
    try:
        git("apply", "--check", str(patch), cwd=project)
    except Fail as e:
        raise Fail("conflict", detail=e.result.get("detail"))
    files = len(git("apply", "--numstat", str(patch), cwd=project).splitlines())
    git("apply", str(patch), cwd=project)
    return {"state": "landed", "files": files}


def cmd_close(a):
    state = load_state(a.id)
    log(a.id, "close", project=state["project"], mode=state["mode"], model=state["model"],
        result=a.outcome)
    discard(a.id, state["project"], state["is_git"])
    return {"state": "closed", "id": a.id, "outcome": a.outcome}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--mode", required=True, choices=["read", "write", "research"])
    run.add_argument("--model", required=True)
    run.add_argument("--brief", required=True)
    run.add_argument("--timeout", type=int, default=15, help="minutes")
    run.add_argument("--include", action="append", default=[],
                     help="git-ignored path to copy in, relative to the project")
    run.add_argument("--allow", action="append", default=[],
                     help="glob of files the task may change; others are reported out_of_scope")
    run.add_argument("--reuse", metavar="ID",
                     help="run a read task in an existing delegation's copy, e.g. a review")
    run.set_defaults(fn=cmd_run)
    resume = sub.add_parser("resume")
    resume.add_argument("--id", required=True)
    resume.add_argument("--timeout", type=int, required=True, help="minutes")
    resume.add_argument("--message", default="Continue the task.",
                        help="what to tell agy, e.g. a fix request")
    resume.set_defaults(fn=cmd_resume)
    land = sub.add_parser("land")
    land.add_argument("--id", required=True)
    land.set_defaults(fn=cmd_land)
    close = sub.add_parser("close")
    close.add_argument("--id", required=True)
    close.add_argument("--outcome", required=True, choices=["accepted", "fixed", "taken-over"])
    close.set_defaults(fn=cmd_close)
    a = ap.parse_args(argv)
    try:
        res = a.fn(a)
    except Fail as e:
        res = e.result
    except Exception as e:  # no traceback may reach stdout
        res = fail("internal", detail=f"{type(e).__name__}: {e}")
    print(json.dumps(res))
    return 1 if res.get("state") == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
