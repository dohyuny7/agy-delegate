"""End-to-end tests for delegate.py, driven through its command line with a fake agy."""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skills" / "agy-delegate" / "delegate.py"
FAKE = Path(__file__).with_name("fake_agy.py")


def cli(*args, cwd, env=None):
    """Run delegate.py and return its stdout, which must be exactly one JSON object."""
    p = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], cwd=cwd,
                       env={**os.environ, **(env or {})}, capture_output=True, text=True)
    obj = json.loads(p.stdout)
    assert isinstance(obj, dict), p.stdout
    return obj


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.proj = self.make_dir("proj")
        self.home = self.tmp / "home"
        self.calls = self.tmp / "calls.jsonl"
        self.env = {"AGY_BIN": shlex.join([sys.executable, str(FAKE)]),
                    "AGY_DELEGATE_HOME": str(self.home),
                    "FAKE_AGY_LOG": str(self.calls)}
        self.n = 0

    def make_dir(self, name):
        d = self.tmp / name
        d.mkdir()
        return d

    def cli(self, *args, cwd=None, env=None):
        return cli(*args, cwd=cwd or self.proj, env={**self.env, **(env or {})})

    def run_mode(self, mode, *extra, cwd=None, env=None, brief="do the thing", timeout=None):
        self.n += 1
        path = self.tmp / f"brief{self.n}.md"
        path.write_text(brief)
        args = ["run", "--mode", mode, "--model", "m", "--brief", path]
        if timeout is not None:
            args += ["--timeout", timeout]
        return self.cli(*args, *extra, cwd=cwd, env=env)

    def run_research(self, **kw):
        return self.run_mode("research", **kw)

    def agy_calls(self):
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def task_calls(self):
        """Calls that ran a prompt, as opposed to `agy usage`."""
        return [c for c in self.agy_calls() if "-p" in c["argv"]]

    def last_prompt(self):
        argv = self.task_calls()[-1]["argv"]
        return argv[argv.index("-p") + 1]

    def agy_edits(self, code):
        """Env that makes the fake agy run `code` in its working folder."""
        self.n += 1
        path = self.tmp / f"edit{self.n}.py"
        path.write_text(code)
        return {"FAKE_AGY_SCRIPT": str(path)}

    def age_state(self, ident, hours):
        path = self.home / "work" / ident / "state.json"
        state = json.loads(path.read_text())
        state["started"] -= hours * 3600
        path.write_text(json.dumps(state))


class CoreTests(Base):
    def test_research_done(self):
        r = self.run_research()
        self.assertEqual(r["state"], "done")
        self.assertEqual(r["response"], "fake done")
        self.assertEqual(Path(r["response_file"]).read_text(), "fake done")
        call = self.task_calls()[-1]
        for c in self.agy_calls():
            self.assertNotEqual(Path(c["cwd"]).resolve(), self.proj.resolve())
        self.assertEqual(list(Path(call["cwd"]).iterdir()), [])
        self.assertNotIn("--dangerously-skip-permissions", call["argv"])
        self.assertNotIn("--sandbox", call["argv"])
        self.assertNotIn("--mode", call["argv"])

    def test_prompt_has_brief_project_rules_and_standing_rules(self):
        (self.proj / ".agy-rules.md").write_text("never run run_hf.py")
        self.run_research(brief="summarise X")
        prompt = self.last_prompt()
        self.assertLess(prompt.index("summarise X"), prompt.index("never run run_hf.py"))
        self.assertLess(prompt.index("never run run_hf.py"), prompt.index("Standing rules:"))
        self.assertIn("No pushing.", prompt)

    def test_failures(self):
        for scenario, reason in [("denied", "denied"), ("empty", "empty-response"),
                                 ("garbage", "unexpected-output")]:
            with self.subTest(scenario):
                r = self.run_research(env={"FAKE_AGY": scenario})
                self.assertEqual((r["state"], r["reason"]), ("failed", reason))

    def test_response_is_cut_but_file_is_full(self):
        r = self.run_research(env={"FAKE_AGY_RESPONSE_LEN": "9000"})
        self.assertEqual(len(r["response"]), 4000)
        self.assertEqual(len(Path(r["response_file"]).read_text()), 9000)

    def test_bad_brief(self):
        r = self.cli("run", "--mode", "research", "--model", "m", "--brief", "missing.md")
        self.assertEqual((r["state"], r["reason"]), ("failed", "bad-brief"))
        empty = self.tmp / "e.md"
        empty.write_text("  \n")
        r = self.cli("run", "--mode", "research", "--model", "m", "--brief", empty)
        self.assertEqual(r["reason"], "bad-brief")

    def test_no_agy(self):
        r = self.run_research(env={"AGY_BIN": "/nonexistent/agy"})
        self.assertEqual((r["state"], r["reason"]), ("failed", "no-agy"))

    def test_hang_is_killed(self):
        r = self.run_research(env={"FAKE_AGY": "hang", "AGY_DELEGATE_GRACE": "1"}, timeout="0")
        self.assertEqual((r["state"], r["reason"]), ("failed", "hung"))


class PolicyTests(Base):
    def test_low_quota_refuses_before_calling_agy(self):
        r = self.run_research(env={"FAKE_QUOTA": "4"})
        self.assertEqual((r["state"], r["reason"]), ("failed", "quota"))
        self.assertEqual(self.task_calls(), [])

    def test_quota_at_floor_is_allowed(self):
        self.assertEqual(self.run_research(env={"FAKE_QUOTA": "5"})["state"], "done")

    def test_agy_deny_file(self):
        (self.proj / ".agy-deny").touch()
        r = self.run_research()
        self.assertEqual((r["state"], r["reason"]), ("failed", "denied-project"))
        self.assertEqual(self.agy_calls(), [])

    def test_log_line(self):
        r = self.run_research()
        header, line = (self.home / "log.tsv").read_text().splitlines()
        f = line.split("\t")
        self.assertEqual(len(f), len(header.split("\t")))
        self.assertEqual((f[1], f[3], f[5], f[6]), (r["id"], "research", "run", "done"))
        self.assertEqual((f[8], f[9]), ("90", "90"))
        self.assertEqual(r["gemini_quota_left"], 90)

    def test_leftovers(self):
        old = self.run_research()["id"]
        self.age_state(old, hours=25)
        r = self.run_research()
        self.assertEqual(r["leftovers"], [old])


class GitBase(Base):
    def setUp(self):
        super().setUp()
        self.init_git(self.proj)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              cwd=cwd or self.proj, capture_output=True, text=True,
                              check=True).stdout.strip()

    def init_git(self, d):
        """a.txt committed; data/ and .env present but git-ignored."""
        self.git("init", "-q", "-b", "main", cwd=d)
        (d / "a.txt").write_text("one")
        (d / ".gitignore").write_text("data/\n.env\n")
        (d / "data").mkdir()
        (d / "data" / "big.csv").write_text("1,2\n")
        (d / ".env").write_text("K=1")
        self.git("add", "-A", cwd=d)
        self.git("commit", "-q", "-m", "init", cwd=d)

    def make_git_project(self, name):
        d = self.make_dir(name)
        self.init_git(d)
        return d


class CopyTests(GitBase):
    def test_snapshot_has_uncommitted_and_untracked_not_ignored(self):
        (self.proj / "a.txt").write_text("edited")
        (self.proj / "new.txt").write_text("untracked")
        r = self.run_mode("read")
        copy = Path(r["copy"])
        self.assertEqual((copy / "a.txt").read_text(), "edited")
        self.assertEqual((copy / "new.txt").read_text(), "untracked")
        self.assertFalse((copy / "data").exists())
        self.assertFalse((copy / ".env").exists())

    def test_user_repo_untouched(self):
        (self.proj / "a.txt").write_text("edited")
        state = lambda: (self.git("status", "--porcelain"), self.git("rev-parse", "HEAD"),
                         self.git("branch", "--list"), self.git("diff", "--cached"))
        before = state()
        self.run_mode("read")
        self.assertEqual(before, state())

    def test_copy_has_no_remotes_and_agy_runs_there(self):
        r = self.run_mode("read")
        self.assertEqual(self.git("remote", cwd=r["copy"]), "")
        self.assertFalse((Path(r["copy"]) / ".git" / "FETCH_HEAD").exists())
        self.assertEqual(Path(self.task_calls()[-1]["cwd"]).resolve(), Path(r["copy"]).resolve())

    def test_include_copies_ignored_data(self):
        r = self.run_mode("read", "--include", "data/big.csv")
        self.assertTrue((Path(r["copy"]) / "data" / "big.csv").exists())

    def test_include_refusals(self):
        self.assertEqual(self.run_mode("read", "--include", ".env")["reason"], "secret-include")
        self.assertEqual(self.run_mode("read", "--include", "nope")["reason"], "bad-include")
        self.assertEqual(self.run_mode("read", "--include", "../x")["reason"], "bad-include")
        self.assertEqual(self.task_calls(), [])
        self.assertEqual(self.git("for-each-ref", "refs/agy"), "")

    def test_repo_with_no_commits(self):
        fresh = self.make_dir("fresh")
        self.git("init", "-q", cwd=fresh)
        (fresh / "f.txt").write_text("x")
        r = self.run_mode("read", cwd=fresh)
        self.assertEqual(r["state"], "done")
        self.assertTrue((Path(r["copy"]) / "f.txt").exists())

    def test_path_with_spaces(self):
        spaced = self.make_git_project("my project")
        self.assertEqual(self.run_mode("read", cwd=spaced)["state"], "done")

    def test_run_from_subfolder_uses_repo_root(self):
        sub = self.proj / "sub"
        sub.mkdir()
        (sub / "s.txt").write_text("s")
        r = self.run_mode("read", cwd=sub)
        self.assertTrue((Path(r["copy"]) / "a.txt").exists())


class PlainFolderTests(Base):
    def test_read_copies_without_secrets(self):
        (self.proj / "n.txt").write_text("n")
        (self.proj / ".env.local").write_text("K")
        (self.proj / "k.pem").write_text("K")
        r = self.run_mode("read")
        names = {p.name for p in Path(r["copy"]).iterdir()}
        self.assertIn("n.txt", names)
        self.assertFalse({".env.local", "k.pem"} & names)

    def test_write_refused(self):
        self.assertEqual(self.run_mode("write")["reason"], "not-git")

    def test_too_large(self):
        (self.proj / "n.txt").write_text("x" * 50)
        r = self.run_mode("read", env={"AGY_DELEGATE_SIZE_CAP": "10"})
        self.assertEqual(r["reason"], "too-large")


class WriteTests(GitBase):
    def test_patch_and_diff_stat(self):
        r = self.run_mode("write", env=self.agy_edits("open('b.txt','w').write('new')"))
        self.assertEqual(r["state"], "done")
        self.assertIn("b.txt", r["diff_stat"])
        self.assertEqual(r["out_of_scope"], [])
        self.assertFalse((self.proj / "b.txt").exists())

    def test_out_of_scope(self):
        env = self.agy_edits("open('b.txt','w').write('n'); open('a.txt','w').write('z')")
        r = self.run_mode("write", "--allow", "b.txt", env=env)
        self.assertEqual(r["out_of_scope"], ["a.txt"])

    def test_venv_is_not_in_patch(self):
        env = self.agy_edits("import os; os.makedirs('.agy-venv'); open('.agy-venv/x','w').write('1')")
        self.assertNotIn(".agy-venv", self.run_mode("write", env=env)["diff_stat"])

    def test_land_onto_dirty_folder_leaves_index_alone(self):
        (self.proj / "other.txt").write_text("mine")
        r = self.run_mode("write", env=self.agy_edits("open('b.txt','w').write('new')"))
        (self.proj / "later.txt").write_text("after snapshot")
        index_before = self.git("diff", "--cached", "--name-only")
        self.assertEqual(self.cli("land", "--id", r["id"])["state"], "landed")
        self.assertEqual((self.proj / "b.txt").read_text(), "new")
        self.assertEqual((self.proj / "other.txt").read_text(), "mine")
        self.assertEqual((self.proj / "later.txt").read_text(), "after snapshot")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), index_before)

    def test_land_conflict_changes_nothing(self):
        env = self.agy_edits("open('a.txt','w').write('agy'); open('b.txt','w').write('new')")
        r = self.run_mode("write", env=env)
        (self.proj / "a.txt").write_text("user changed it meanwhile")
        out = self.cli("land", "--id", r["id"])
        self.assertEqual((out["state"], out["reason"]), ("failed", "conflict"))
        self.assertEqual((self.proj / "a.txt").read_text(), "user changed it meanwhile")
        self.assertFalse((self.proj / "b.txt").exists())

    def test_land_deletion_and_binary(self):
        code = "import os; os.remove('a.txt'); open('img.bin','wb').write(bytes(range(256)))"
        r = self.run_mode("write", env=self.agy_edits(code))
        self.assertEqual(self.cli("land", "--id", r["id"])["state"], "landed")
        self.assertFalse((self.proj / "a.txt").exists())
        self.assertEqual((self.proj / "img.bin").read_bytes(), bytes(range(256)))

    def test_land_with_no_changes(self):
        r = self.run_mode("write")
        self.assertEqual(self.cli("land", "--id", r["id"]), {"state": "landed", "files": 0})

    def test_land_refused_for_read_task(self):
        r = self.run_mode("read")
        self.assertEqual(self.cli("land", "--id", r["id"])["reason"], "not-write")

    def test_close_logs_and_deletes(self):
        r = self.run_mode("write", env=self.agy_edits("open('b.txt','w').write('n')"))
        out = self.cli("close", "--id", r["id"], "--outcome", "accepted")
        self.assertEqual(out["state"], "closed")
        self.assertFalse((self.home / "work" / r["id"]).exists())
        self.assertEqual(self.git("for-each-ref", "refs/agy"), "")
        last = (self.home / "log.tsv").read_text().splitlines()[-1].split("\t")
        self.assertEqual((last[1], last[5], last[6]), (r["id"], "close", "accepted"))

    def test_unknown_id(self):
        for cmd in (["land"], ["close", "--outcome", "accepted"], ["resume", "--timeout", "5"]):
            with self.subTest(cmd[0]):
                r = self.cli(cmd[0], "--id", "nope", *cmd[1:])
                self.assertEqual((r["state"], r["reason"]), ("failed", "unknown-id"))


def arg_after(argv, flag):
    return argv[argv.index(flag) + 1]


class CheckinTests(GitBase):
    def test_timeout_returns_checkin_with_status(self):
        sys.path.insert(0, str(SCRIPT.parent))
        from delegate import CHECKIN_PROMPT
        r = self.run_mode("write", env={"FAKE_AGY": "timeout"})
        self.assertEqual(r["state"], "checkin")
        self.assertIn("ETA 5 minutes", r["response"])
        calls = [c["argv"] for c in self.task_calls()]
        self.assertEqual(len(calls), 2)
        self.assertEqual(arg_after(calls[1], "--conversation"), "c1")
        self.assertEqual(arg_after(calls[1], "-p"), CHECKIN_PROMPT)
        self.assertEqual(arg_after(calls[1], "--print-timeout"), "2m")

    def test_resume_continues_same_conversation_in_same_copy(self):
        r = self.run_mode("write", env={"FAKE_AGY": "timeout"})
        out = self.cli("resume", "--id", r["id"], "--timeout", "5",
                       env=self.agy_edits("open('b.txt','w').write('n')"))
        self.assertEqual(out["state"], "done")
        self.assertEqual(out["id"], r["id"])
        self.assertIn("b.txt", out["diff_stat"])
        call = self.task_calls()[-1]
        self.assertEqual(arg_after(call["argv"], "--conversation"), "c1")
        self.assertEqual(arg_after(call["argv"], "--print-timeout"), "5m")
        self.assertEqual(arg_after(call["argv"], "-p"), "Continue the task.")
        self.assertEqual(Path(call["cwd"]).resolve(), Path(r["copy"]).resolve())
        last = (self.home / "log.tsv").read_text().splitlines()[-1].split("\t")
        self.assertEqual((last[5], last[6]), ("resume", "done"))

    def test_resume_message(self):
        r = self.run_mode("write")
        self.cli("resume", "--id", r["id"], "--timeout", "5", "--message", "fix the off-by-one")
        self.assertEqual(arg_after(self.task_calls()[-1]["argv"], "-p"), "fix the off-by-one")

    def test_reuse_runs_review_in_existing_copy(self):
        r = self.run_mode("write", env=self.agy_edits("open('b.txt','w').write('n')"))
        rev = self.run_mode("read", "--reuse", r["id"])
        self.assertEqual((rev["state"], rev["id"]), ("done", r["id"]))
        self.assertTrue(rev["response_file"].endswith("review.md"))
        call = self.task_calls()[-1]
        self.assertEqual(Path(call["cwd"]).resolve(), Path(r["copy"]).resolve())
        self.assertNotIn("--conversation", call["argv"])
        self.assertEqual(self.cli("land", "--id", r["id"])["state"], "landed")
        self.assertEqual((self.proj / "b.txt").read_text(), "n")

    def test_reuse_requires_read(self):
        r = self.run_mode("write")
        self.assertEqual(self.run_mode("write", "--reuse", r["id"])["reason"], "bad-reuse")

    def test_reuse_unknown_id(self):
        self.assertEqual(self.run_mode("read", "--reuse", "nope")["reason"], "unknown-id")


class ReviewFixTests(GitBase):
    """One test per finding from the final review."""

    def test_inherited_git_env_cannot_reach_the_real_repo(self):
        env = {"GIT_DIR": str(self.proj / ".git"), "GIT_INDEX_FILE": str(self.proj / ".git" / "index"),
               **self.agy_edits("open('b.txt','w').write('n')")}
        state = lambda: (self.git("status", "--porcelain"), self.git("branch", "--list"),
                         self.git("rev-parse", "--abbrev-ref", "HEAD"))
        before = state()
        r = self.run_mode("write", env=env)
        self.assertEqual(r["state"], "done")
        self.assertEqual(before, state())
        self.assertEqual(self.task_calls()[-1]["git_env"], [])
        self.assertEqual(self.cli("land", "--id", r["id"], env=env)["state"], "landed")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")

    def test_include_refuses_symlinks_out_of_the_project(self):
        outside = self.make_dir("outside")
        (outside / "note.txt").write_text("private")
        (self.proj / "data" / "ext").symlink_to(outside)
        self.assertEqual(self.run_mode("read", "--include", "data")["reason"], "bad-include")
        (self.proj / "data" / "ext").unlink()
        (self.proj / "data" / "link.txt").symlink_to(outside / "note.txt")
        self.assertEqual(self.run_mode("read", "--include", "data")["reason"], "bad-include")
        self.assertEqual(self.task_calls(), [])

    def test_secret_looking_files_stay_out_of_a_git_copy_and_survive_land(self):
        (self.proj / "prod.key").write_text("K")          # untracked, not ignored
        (self.proj / ".env.local").write_text("K")
        r = self.run_mode("write", env=self.agy_edits("open('b.txt','w').write('n')"))
        names = {p.name for p in Path(r["copy"]).iterdir()}
        self.assertFalse({"prod.key", ".env.local"} & names)
        self.assertEqual(self.cli("land", "--id", r["id"])["state"], "landed")
        self.assertEqual((self.proj / "prod.key").read_text(), "K")
        self.assertEqual((self.proj / ".env.local").read_text(), "K")

    def test_copy_has_no_history(self):
        r = self.run_mode("read")
        self.assertEqual(self.git("rev-list", "--count", "HEAD", cwd=r["copy"]), "1")

    def test_user_git_config_cannot_break_the_patch(self):
        fake_home = self.make_dir("userhome")
        (fake_home / ".gitconfig").write_text(
            "[commit]\n\tgpgsign = true\n[diff]\n\tnoprefix = true\n[apply]\n\twhitespace = error\n")
        env = {"HOME": str(fake_home), **self.agy_edits("open('b.txt','w').write('trailing space \\n')")}
        r = self.run_mode("write", env=env)
        self.assertEqual(r["state"], "done")
        self.assertEqual(self.cli("land", "--id", r["id"], env=env)["state"], "landed")
        self.assertTrue((self.proj / "b.txt").exists())

    def test_hung_agy_is_killed_with_its_children(self):
        mark = self.tmp / "child-alive"
        r = self.run_research(timeout="0", env={"FAKE_AGY": "hang-child", "AGY_DELEGATE_GRACE": "1",
                                                "FAKE_CHILD_MARK": str(mark)})
        self.assertEqual(r["reason"], "hung")
        time.sleep(2.5)
        self.assertFalse(mark.exists())

    def test_rename_out_of_an_unallowed_folder_is_out_of_scope(self):
        (self.proj / "tests").mkdir()
        (self.proj / "tests" / "test_a.py").write_text("assert True\n" * 20)
        code = "import os; os.makedirs('src'); os.rename('tests/test_a.py', 'src/test_a.py')"
        r = self.run_mode("write", "--allow", "src/*", env=self.agy_edits(code))
        self.assertEqual(r["out_of_scope"], ["tests/test_a.py"])

    def test_finished_run_survives_a_broken_quota_check(self):
        flag = self.tmp / "break-usage"
        env = {"FAKE_USAGE_BREAK": str(flag),
               **self.agy_edits(f"open({str(flag)!r},'w').write('x'); open('b.txt','w').write('n')")}
        r = self.run_mode("write", env=env)
        self.assertEqual(r["state"], "done")
        self.assertIsNone(r["gemini_quota_left"])
        self.assertIn("b.txt", r["diff_stat"])

    def test_failed_checkin_keeps_the_partial_work(self):
        r = self.run_mode("write", env={"FAKE_AGY": "timeout-then-garbage"})
        self.assertEqual((r["state"], r["reason"]), ("failed", "checkin-failed"))
        self.assertTrue((self.home / "work" / r["id"] / "patch.diff").exists())
        self.assertEqual(self.cli("close", "--id", r["id"], "--outcome", "taken-over")["state"], "closed")

    def test_failed_resume_reports_its_id(self):
        r = self.run_mode("write")
        out = self.cli("resume", "--id", r["id"], "--timeout", "0",
                       env={"FAKE_AGY": "hang", "AGY_DELEGATE_GRACE": "1"})
        self.assertEqual((out["state"], out["reason"], out["id"]), ("failed", "hung", r["id"]))


class PackagingTests(unittest.TestCase):
    def test_manifests_and_skill(self):
        plugin = json.loads((ROOT / ".claude-plugin/plugin.json").read_text())
        market = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text())
        self.assertEqual(plugin["name"], "agy-delegate")
        self.assertEqual(market["plugins"][0]["name"], plugin["name"])
        skill = (ROOT / "skills/agy-delegate/SKILL.md").read_text()
        self.assertTrue(skill.startswith("---\nname: agy-delegate\n"))
        for needle in ("gemini-4-neon-medium", "gemini-4-hydrogen-medium", "--allow",
                       "taken-over", "Main session only", "30"):
            self.assertIn(needle, skill)


if __name__ == "__main__":
    unittest.main()
