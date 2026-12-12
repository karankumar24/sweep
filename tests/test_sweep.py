"""Run: python3 -I tests/test_sweep.py. Everything happens in a throwaway home folder with a stand-in Trash; nothing real is touched.
Each test is named after what it protects."""
import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills/sweep"))
import guard  # noqa: E402
import sweep  # noqa: E402

DAY = 86400


def sid(n):
    return f"{n:08x}-0000-4000-8000-000000000000"


def touch(path, age=0, data=b"x"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (time.time() - age,) * 2)
    return path


def age(path, days):
    t = time.time() - days * DAY
    for root, dirs, files in os.walk(path, topdown=False):
        for n in (*files, *dirs):
            os.utime(os.path.join(root, n), (t, t), follow_symlinks=False)
    os.utime(path, (t, t))


def sh(*args, cwd=None):
    r = subprocess.run([str(a) for a in args], cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise AssertionError(f"{args}: {r.stderr}")
    return r.stdout.strip()


class Sandbox(unittest.TestCase):
    """A fake home, config folder, temp folder and Trash."""

    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="sweep-test-")))
        self.home = self.tmp / "home"
        self.claude = self.home / ".claude"
        self.bin = self.tmp / "fake-trash-tool"
        self.trashed = self.tmp / "Trash"
        (self.claude / "projects").mkdir(parents=True)
        (self.claude / "sessions").mkdir()
        self.trashed.mkdir()
        self.bin.write_text(f'#!/bin/sh\nfor f in "$@"; do mv "$f" "{self.trashed}/$(basename "$f").$RANDOM"; done\n')
        self.bin.chmod(0o755)
        env = dict(HOME=str(self.home), CLAUDE_CONFIG_DIR=str(self.claude), CLAUDE_CODE_TMPDIR=str(self.tmp / "t"), CLAUDE_CODE_SESSION_ID=sid(99),
                   GIT_CONFIG_GLOBAL="/dev/null", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", SWEEP_SCAN_DIRS=str(self.home / "code"))
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(guard, "TRASH", str(self.bin))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(subprocess.run, ["/bin/rm", "-rf", str(self.tmp)])
        self.scratch = self.tmp / f"t/claude-{os.getuid()}"
        # The real machine is out of reach: scans see only processes a test started, and no other pid can be signalled.
        self.own, look, kill = set(), sweep.processes_now, os.kill
        self.addCleanup(lambda: [self.end(pid) for pid in self.own])

        def only_own(pid=None):
            return {p: row for p, row in look(pid).items() if p in self.own or p == os.getpid()}

        def guarded_kill(pid, sig):
            if pid not in self.own:
                raise AssertionError(f"a test tried to signal pid {pid}, which it did not start")
            kill(pid, sig)
        self.real_kill = kill
        for p in (mock.patch.object(sweep, "processes_now", only_own), mock.patch.object(sweep.os, "kill", guarded_kill)):
            p.start()
            self.addCleanup(p.stop)

    def end(self, pid):
        with contextlib.suppress(ProcessLookupError):
            self.real_kill(pid, signal.SIGKILL)

    def test_sandbox_cannot_see_or_signal_the_real_machine(self):
        self.assertEqual([i for i in sweep.find_processes(guard.Guard())], [])
        with self.assertRaises(AssertionError):
            sweep.os.kill(os.getppid(), 0)


    def guard(self, live=None, cwds=None, ok=True, unrecorded=()):
        """A Guard that sees exactly these sessions and working folders."""
        g = guard.Guard()
        g.live = {sid(99): str(self.home), **(live or {})}
        g.cwds, g.cwds_ok, g.unrecorded = cwds or {}, ok, list(unrecorded)
        return g

    def call(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(os, "nice"):
            code = sweep.main([str(a) for a in argv])
        return code, out.getvalue() + err.getvalue()

    def plan(self):
        return {i["id"]: i for i in json.loads((self.claude / "sweep/plan.json").read_text())["items"]}

    def keep(self, *lines):
        touch(self.claude / "sweep/keep/me.txt", data="\n".join(map(str, lines)).encode())


def ps(*rows):
    """A process table: (pid, ppid, hours up, command)."""
    return {pid: dict(ppid=ppid, uid=os.getuid(), age=hours * 3600, cpu=0.0, rss=1 << 20, start=f"start-{pid}", command=command)
            for pid, ppid, hours, command in rows}


VITE = "node /x/node_modules/.bin/vite --port 5173"
CLAUDE = "/Users/me/Library/Application Support/Claude/claude-code/2.1/claude.app/Contents/MacOS/claude --output-format stream-json"


class Processes(Sandbox):
    def find(self, table, owners=None, listen=((), True), talk=((), True), g=None):
        return {i["pid"]: i for i in sweep.find_processes(g or self.guard(), table, (list(listen[0]), listen[1]), (list(talk[0]), talk[1]), owners or {})}

    def verdict(self, *a, **kw):
        found = self.find(*a, **kw)
        return found[900]["verdict"], "; ".join(found[900]["why"])

    def test_only_full_proof_is_safe(self):
        t = ps((900, 1, 72, VITE))
        self.assertEqual(self.verdict(t, {900: 555})[0], "safe")
        cases = dict(
            no_record_of_owner=dict(owners={}),
            something_connected=dict(owners={900: 555}, listen=([(900, "127.0.0.1:5173")], True), talk=([(777, "127.0.0.1:60000->127.0.0.1:5173")], True)),
            sockets_unknown=dict(owners={900: 555}, listen=([], False)),
            folders_unknown=dict(owners={900: 555}, g=self.guard(ok=False)),
            in_a_live_session_folder=dict(owners={900: 555}, g=self.guard(live={sid(1): "/work/app"}, cwds={900: "/work/app/src"})),
            in_the_folder_of_a_claude_without_a_record=dict(owners={900: 555}, g=self.guard(cwds={900: "/work/app"}, unrecorded=["/work/app"])),
        )
        for name, kw in cases.items():
            with self.subTest(name):
                self.assertEqual(self.verdict(t, **kw)[0], "ask")
        self.assertEqual(self.verdict(ps((900, 1, 3, VITE)), {900: 555})[0], "ask")  # young

    def test_the_session_that_started_it_is_still_running(self):
        t = ps((555, 1, 90, CLAUDE), (900, 1, 72, VITE))
        self.assertEqual(self.verdict(t, {900: 555}), ("keep", "a running session started it"))

    def test_a_reused_session_pid_is_not_a_session(self):
        t = ps((555, 1, 90, "/usr/bin/python3 claude-notes.py"), (900, 1, 72, VITE))
        self.assertEqual(self.verdict(t, {900: 555})[0], "safe")

    def test_a_child_in_a_live_folder_protects_the_tree(self):
        t = ps((900, 1, 72, "npm run dev"), (901, 900, 72, VITE))
        self.assertEqual(self.verdict(t, {900: 555}, g=self.guard(live={sid(1): "/work/app"}, cwds={900: "/", 901: "/work/app"}))[0], "ask")

    def test_keep_list_covers_pids_ports_and_folders(self):
        t = ps((900, 1, 72, "npm run dev"), (901, 900, 72, VITE))
        for line in ("pid 901", "port 5173", f"path {self.tmp}/app"):
            with self.subTest(line):
                self.keep(line)
                got = self.verdict(t, {900: 555}, listen=([(901, "*:5173")], True), g=self.guard(cwds={901: f"{self.tmp}/app/web"}))
                self.assertEqual(got[0], "keep")

    def test_unknown_kinds_are_asked_about_and_system_ones_not_shown(self):
        t = ps((900, 1, 72, "/opt/x/new-tool --serve"), (901, 1, 72, "/opt/homebrew/bin/redis-server *:6379"),
               (902, 1, 72, "/usr/sbin/someservice"), (903, 1, 72, "/opt/x/quiet-tool"))
        got = self.find(t, {900: 555}, listen=([(901, "*:6379"), (902, "*:7000")], True))
        self.assertEqual({p: i["verdict"] for p, i in got.items()}, {900: "ask", 901: "ask"})

    def test_servers_under_a_live_parent_are_listed_once_and_never_safe(self):
        t = ps((555, 1, 5, CLAUDE), (600, 555, 4, "/bin/zsh -c source /Users/me/.claude/shell-snapshots/s.sh && npm run dev"),
               (601, 600, 4, "npm run dev"), (602, 601, 4, VITE), (700, 1, 4, "/bin/zsh -l"), (701, 700, 4, "npm run dev"))
        got = self.find(t)
        self.assertEqual(sorted(got), [601, 701])
        self.assertEqual((got[601]["verdict"], got[601]["in_use"]), ("keep", True))
        self.assertEqual((got[701]["verdict"], got[701]["in_use"]), ("ask", False))

    def test_claude_is_recognised_by_program_not_by_argument(self):
        for yes in (CLAUDE, "claude --resume abc", "/usr/local/bin/claude", "/Applications/Claude.app/Contents/MacOS/Claude"):
            self.assertTrue(sweep.is_claude(yes), yes)
        for no in ("/bin/zsh -c source /Users/me/.claude/shell-snapshots/s.sh && claude --version", "node /x/vite.js --config /y/claude --x", "claude-notes"):
            self.assertFalse(sweep.is_claude(no), no)

    def test_kinds(self):
        for yes in (VITE, "next-server (v16.3.0)", "npm exec vite --host", "python -m http.server 8000",
                    "/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/Resources/Python.app/Contents/MacOS/Python -m http.server",
                    "node /x/app-server-broker.mjs serve",
                    "/Applications/Blender.app/Contents/MacOS/Blender -b a.blend", "caffeinate -dims",
                    "/Users/me/Library/Caches/ms-playwright/c/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing --headless"):
            self.assertTrue(sweep.known_kind(yes), yes)
        for no in ("/Applications/Blender.app/Contents/MacOS/Blender a.blend", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                   "/usr/libexec/containermanagerd", "uv run blender-mcp", "vim vite.config.js", "node /x/nextcloud.js"):
            self.assertFalse(sweep.known_kind(no), no)

    def test_etime(self):
        self.assertEqual([sweep.seconds(x) for x in ("02:03", "01:02:03", "2-03:04:05")], [123, 3723, 183845])

    def test_lsof_that_finds_nothing_is_not_a_failure(self):
        self.assertTrue(sweep.sockets("CLOSING")[1])
        self.assertFalse(sweep.sockets("NO_SUCH_STATE")[1])


class RealProcesses(Sandbox):
    def orphan(self, *, starter=999999, ignore_term=False, cwd="/"):
        """A real process with no parent, started as if by a Claude session."""
        code = ("import os,signal,sys,time\nif os.fork(): os._exit(0)\nos.setsid()\n" +
                ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignore_term else "") +
                "print(os.getpid(), flush=True)\nos.close(1)\ntime.sleep(60)")
        p = subprocess.Popen([sys.executable, "-I", "-c", code, "-m", "playwright"], stdout=subprocess.PIPE, text=True, cwd=cwd,
                             env={**os.environ, "CLAUDE_PID": str(starter)})
        pid = int(p.stdout.readline())
        p.stdout.close()
        p.wait()
        self.own.add(pid)
        for _ in range(50):
            if sweep.processes_now(pid).get(pid, {}).get("ppid") == 1:
                break
            time.sleep(0.05)
        return pid

    def alive(self, pid):
        return pid in sweep.processes_now(pid)

    def test_scan_then_clean_stops_exactly_the_picked_orphan(self):
        with mock.patch.object(sweep, "OLD_PROCESS", 0):
            one, two = self.orphan(), self.orphan()
            self.call("scan")
            ids = {i["pid"]: i for i in self.plan().values() if i["group"] == "processes"}
            self.assertEqual((ids[one]["verdict"], ids[two]["verdict"]), ("safe", "safe"))
            code, out = self.call("clean", ids[one]["id"])
        self.assertEqual(code, 0)
        self.assertIn("done", out)
        self.assertFalse(self.alive(one))
        self.assertTrue(self.alive(two))

    def test_one_that_ignores_the_polite_signal_is_still_stopped(self):
        pid = self.orphan(ignore_term=True)
        now = sweep.processes_now(pid)[pid]
        self.assertEqual(sweep.stop([[pid, now["start"], now["command"]]], grace=0.4), "stopped")

    def test_a_reused_pid_is_never_signalled(self):
        pid = self.orphan()
        now = sweep.processes_now(pid)[pid]
        self.assertIn("changed", sweep.stop([[pid, "Mon Jan 1 00:00:00 2001", now["command"]]]))
        self.assertIn("changed", sweep.stop([[pid, None, now["command"]]]))
        self.assertTrue(self.alive(pid))

    def test_a_pid_reused_between_the_two_signals_survives(self):
        pid = self.orphan(ignore_term=True)
        now, calls = sweep.processes_now(pid)[pid], []

        def same(member):
            calls.append(member)
            return len(calls) <= 2
        with mock.patch.object(sweep, "same", same):
            sweep.stop([[pid, now["start"], now["command"]]], grace=0.2)
        self.assertTrue(self.alive(pid))

    def test_a_program_working_in_a_folder_protects_it(self):
        spot = self.tmp / "Café work"
        spot.mkdir()
        self.orphan(cwd=spot)
        self.assertTrue(any("working in it" in w for w in guard.Guard().holds(spot)))
        self.assertTrue(any("working in it" in w for w in guard.Guard().holds(str(spot).upper())) or not Path(str(spot).upper()).exists())


class Worktrees(Sandbox):
    def setUp(self):
        super().setUp()
        origin = self.tmp / "origin"
        sh("git", "init", "-q", "-b", "main", origin)
        touch(origin / "a.txt", data=b"a\n")
        touch(origin / ".gitignore", data=b".env\nnode_modules/\n")
        sh("git", "add", ".", cwd=origin)
        sh("git", "commit", "-qm", "one", cwd=origin)
        self.repo, self.origin = self.home / "code/app", origin
        sh("git", "clone", "-q", origin, self.repo)

    def tree(self, name="wt", days=9):
        path = self.home / name
        sh("git", "worktree", "add", "-q", "-b", name, path, cwd=self.repo)
        age(path, days)
        return path

    def one(self, **kw):
        items = sweep.find_worktrees(self.guard(**kw), [str(self.repo)])
        self.assertEqual(len(items), 1)
        return items[0]

    def test_merged_clean_and_quiet_is_safe_and_goes_but_its_branch_stays(self):
        path = self.tree()
        self.assertEqual(self.one()["verdict"], "safe")
        self.call("scan")
        code, out = self.call("clean", "worktrees:safe")
        self.assertIn("removed", out)
        self.assertFalse(path.exists())
        self.assertIn("wt", sh("git", "branch", cwd=self.repo))

    def test_squash_merged_counts_as_merged_and_the_check_leaves_no_trace(self):
        path = self.tree()
        touch(path / "b.txt", data=b"b\n")
        sh("git", "add", ".", cwd=path)
        sh("git", "commit", "-qm", "two", cwd=path)
        sh("git", "push", "-q", "origin", "wt", cwd=path)
        age(path, 9)
        self.assertIn("not merged", self.one()["why"][0])
        touch(self.origin / "b.txt", data=b"b\n")
        sh("git", "add", ".", cwd=self.origin)
        sh("git", "commit", "-qm", "squashed", cwd=self.origin)
        sh("git", "fetch", "-q", cwd=self.repo)
        before = sh("git", "count-objects", "-v", cwd=self.repo)
        self.assertEqual(self.one()["verdict"], "safe")
        self.assertEqual(sh("git", "count-objects", "-v", cwd=self.repo), before)

    def test_work_that_is_nowhere_else_is_kept(self):
        path = self.tree()
        touch(path / "new.txt")
        self.assertEqual(self.one()["verdict"], "keep")
        sh("git", "add", ".", cwd=path)
        sh("git", "commit", "-qm", "local", cwd=path)
        self.assertIn("only on this Mac", "; ".join(self.one()["why"]))

    def test_hard_reasons(self):
        path = self.tree()
        self.assertEqual(self.one(cwds={5: str(path / "src")})["verdict"], "keep")
        self.assertEqual(self.one(live={sid(1): str(path)})["verdict"], "keep")
        self.assertEqual(self.one(ok=False)["verdict"], "keep")  # an unmeasured folder is not a free one
        sh("git", "worktree", "lock", "--reason", "claude session", path, cwd=self.repo)
        self.assertIn("locked in git: claude session", self.one()["why"])
        sh("git", "worktree", "unlock", path, cwd=self.repo)
        self.keep(f"path {path}/nested")
        self.assertEqual(self.one()["verdict"], "keep")
        self.keep()
        touch(path / ".sweep-keep")
        self.assertIn("marked with .sweep-keep", self.one()["why"])

    def test_soft_reasons(self):
        path = self.tree(days=0)
        self.assertEqual(self.one()["verdict"], "ask")  # changed today
        touch(path / ".env", data=b"KEY=1")
        touch(path / "node_modules/x.js")
        age(path, 9)
        self.assertEqual(self.one()["why"], ["holds files git ignores, which would go with it: .env"])
        (path / ".env").unlink()
        age(path, 9)
        sh("git", "remote", "set-head", "origin", "-d", cwd=self.repo)
        self.assertIn("no origin/HEAD", self.one()["why"][0])

    def test_a_change_after_the_scan_stops_the_removal(self):
        path = self.tree()
        self.call("scan")
        touch(path / "late.txt")
        _, out = self.call("clean", "worktrees:safe")
        self.assertIn("NOT DONE", out)
        self.assertTrue((path / "late.txt").exists())

    def test_repos_come_from_chats_and_usual_folders(self):
        other = self.home / "Anywhere/proj"
        sh("git", "clone", "-q", self.origin, other)
        touch(self.claude / "projects/-x" / f"{sid(1)}.jsonl", data=json.dumps(dict(cwd=str(other))).replace(": ", ":").encode())
        self.assertEqual(set(sweep.repos(self.guard())), {str(self.repo), str(other)})


class Scratch(Sandbox):
    def make(self, name, days=9, where="-Users-me-app"):
        d = self.scratch / where / name
        touch(d / "scratchpad/out.png", data=b"x" * 5000)
        age(d, days)
        return d

    def find(self, g=None, mine=None):
        return {Path(i["path"]).name: i for i in sweep.find_scratch(g or self.guard(), mine)}

    def test_verdicts(self):
        self.make(sid(1))
        self.make(sid(2))
        self.make(sid(3), days=1)
        self.make(sid(4))
        self.make(sid(5))
        touch(self.make(sid(6)) / ".sweep-keep", 9 * DAY)
        touch(self.claude / f"projects/p/{sid(4)}.jsonl", 1 * DAY)
        got = self.find(self.guard(live={sid(2): "/x"}, cwds={7: str(self.scratch / "-Users-me-app" / sid(5) / "scratchpad")}))
        self.assertEqual([got[sid(n)]["verdict"] for n in range(1, 7)], ["safe", "keep", "ask", "ask", "keep", "keep"])

    def test_numbered_folders_are_traced_to_their_session(self):
        for n in ("101", "102", "103", "104"):
            self.make(n, where="s")
        self.make("105", where="s", days=0)
        for who, n, days in ((sid(1), "102", 9), (sid(2), "103", 1), (sid(99), "104", 0)):
            touch(self.claude / f"projects/p/{who}.jsonl", days * DAY, f"ls /private/tmp/claude-501/s/{n}/scratchpad".encode())
        got = self.find(self.guard(live={sid(1): "/x"}))
        self.assertEqual({n: got[n]["verdict"] for n in got}, {"101": "safe", "102": "keep", "103": "ask", "104": "safe", "105": "ask"})
        touch(self.claude / "sessions/5.json", 9 * DAY, b"{}")  # a session record made at the same moment as the folder
        self.assertEqual(self.find()["101"]["verdict"], "keep")

    def test_a_claude_without_a_record_protects_numbered_folders(self):
        self.make("101", where="s")
        self.assertEqual(self.find(self.guard(unrecorded=[""]))["101"]["verdict"], "keep")

    def test_unpushed_work_inside_is_kept(self):
        d = self.make(sid(1))
        sh("git", "init", "-q", d / "scratchpad/clone")
        touch(d / "scratchpad/clone/a.txt")
        age(d, 9)
        self.assertIn("work that is nowhere else: scratchpad/clone", self.find()[sid(1)]["why"][0])

    def test_failed_folder_check_keeps_everything(self):
        self.make(sid(1))
        self.assertEqual(self.find(self.guard(ok=False))[sid(1)]["verdict"], "keep")

    def test_this_sessions_files_can_go_but_its_folder_stays(self):
        d = self.make("101", where="s", days=0)
        self.assertEqual(self.find(mine=str(d / "scratchpad"))["101"]["why"], ["this session's own files"])
        self.call("scan", "--mine", d / "scratchpad")
        _, out = self.call("clean", next(i for i, x in self.plan().items() if x["group"] == "scratch"))
        self.assertIn("in the Trash", out)
        self.assertTrue((d / "scratchpad").is_dir())
        self.assertEqual(os.listdir(d / "scratchpad"), [])

    def test_memory_that_names_it(self):
        self.make("101", where="s")
        touch(self.claude / "projects/p/memory/notes.md", data=b"renders in /private/tmp/claude-501/s/101/scratchpad")
        self.assertIn("memory names it", self.find()["101"]["why"][0])


class Chats(Sandbox):
    def chat(self, n, days=10, data=b"x" * 3000, extra=True):
        f = touch(self.claude / f"projects/-Users-me-app/{sid(n)}.jsonl", days * DAY, data)
        if extra:
            touch(self.claude / f"projects/-Users-me-app/{sid(n)}/subagents/a.jsonl", days * DAY)
            age(f.with_suffix(""), days)
        return f

    def record(self, n, title, archived):
        touch(self.home / f"Library/Application Support/Claude/claude-code-sessions/a/b/local_{n}.json",
              data=json.dumps(dict(sessionId=f"local_{n}", cliSessionId=sid(n), title=title, isArchived=archived)).encode())

    def find(self, g=None, days=7):
        return {i["sid"]: i for i in sweep.find_chats(g or self.guard(), days)}

    def test_only_old_quiet_chats_and_never_memory_or_strays(self):
        self.chat(1)
        self.chat(2, days=5)  # under the floor even when asked for 3 days
        touch(self.chat(3).with_suffix("") / "tool-results/r.txt", 0)  # one fresh part keeps the whole chat
        self.chat(4)
        touch(self.claude / "projects/-Users-me-app/memory/MEMORY.md", 90 * DAY)
        touch(self.claude / "projects/-Users-me-app/notes.jsonl", 90 * DAY)
        got = self.find(self.guard(live={sid(4): "/x"}), days=3)
        self.assertEqual({k: v["verdict"] for k, v in got.items()}, {sid(1): "safe", sid(4): "keep"})

    def test_chats_the_app_still_lists(self):
        self.chat(1)
        self.chat(2)
        self.record(1, "Open one", False)
        self.record(2, "Old one", True)
        got = self.find()
        self.assertEqual(got[sid(1)]["verdict"], "keep")
        self.assertEqual(got[sid(2)]["verdict"], "ask")
        self.assertIn("without its history", got[sid(2)]["why"][0])

    def test_archive_then_restore_brings_back_identical_files(self):
        a = self.chat(1, data=b"hello")
        self.chat(2, data=b"other")
        self.call("scan")
        _, out = self.call("clean", next(i for i, x in self.plan().items() if x.get("sid") == sid(1)))
        self.assertIn("archived in", out)
        self.assertFalse(a.exists())
        archive = next((self.home / "Archives/claude-chats").glob("*.tgz"))
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        code, out = self.call("restore", sid(1))
        self.assertEqual((code, a.read_bytes()), (0, b"hello"))
        self.assertTrue((a.with_suffix("") / "subagents/a.jsonl").exists())
        self.assertGreater(a.stat().st_mtime, 0)
        a.write_bytes(b"newer")
        self.call("restore", sid(1))
        self.assertEqual(a.read_bytes(), b"newer")  # never overwritten

    def test_a_mismatch_in_the_archive_removes_nothing(self):
        f = self.chat(1)
        self.call("scan")
        with mock.patch.object(sweep, "digest", side_effect=lambda s, n=[0]: n.__setitem__(0, n[0] + 1) or str(n[0])):
            _, out = self.call("clean", "chats:safe")
        self.assertIn("do not match", out)
        self.assertTrue(f.exists())

    def test_a_chat_used_after_the_scan_stays(self):
        f, g = self.chat(1), self.chat(2)
        self.call("scan")
        f.write_bytes(b"resumed")
        _, out = self.call("clean", "chats:safe")
        self.assertTrue(f.exists())
        self.assertFalse(g.exists())

    def test_a_session_that_opens_during_the_archive_stays(self):
        f = self.chat(1)
        items = list(self.find().values())
        with mock.patch.object(sweep, "Guard", lambda: mock.Mock(live={sid(1): "/x"})):
            got = sweep.retire_chats(items, archive=False)
        self.assertIn("left alone", next(iter(got.values())))
        self.assertTrue(f.exists())

    def test_archive_names_never_collide(self):
        self.chat(1)
        with mock.patch.object(sweep.time, "strftime", lambda *a: "X"):
            folder = self.home / "Archives/claude-chats"
            touch(folder / "chats-X.index.txt", data=b"keep me")
            target, _ = sweep.pack(list(self.find().values()))
        self.assertEqual(target.name, "chats-X-1.tgz")
        self.assertEqual((folder / "chats-X.index.txt").read_bytes(), b"keep me")

    def test_restore_ignores_paths_that_leave_the_chats_folder(self):
        folder = self.home / "Archives/claude-chats"
        folder.mkdir(parents=True)
        evil = touch(self.tmp / "evil", data=b"bad")
        with tarfile.open(folder / "chats-1.tgz", "w:gz") as t:
            t.add(evil, arcname=f".claude/projects/../../{sid(1)}.sh")
        touch(folder / "chats-1.index.txt", data=f"h\n{sid(1)}\tp".encode())
        self.call("restore", sid(1))
        self.assertFalse((self.home / f"{sid(1)}.sh").exists())

    def test_codex_rollouts(self):
        for n in ("rollout-2026-10-01T10-00-00-a.jsonl", "notes.jsonl", "rollout-b.txt"):
            touch(self.home / ".codex/sessions/2026/10/01" / n, 10 * DAY)
        self.assertEqual([i["sid"] for i in self.find().values()], ["rollout-2026-10-01T10-00-00-a"])


class Contract(Sandbox):
    """What the owner is promised: nothing happens without a pick, and a pick only ever does what was shown."""

    def seed(self):
        d = self.scratch / "-p" / sid(1)
        touch(d / "scratchpad/a.png", data=b"x" * 5000)
        age(d, 9)
        return d

    def test_scan_changes_nothing(self):
        self.seed()
        before = sorted(map(str, self.tmp.rglob("*")))
        self.call("scan")
        after = [p for p in sorted(map(str, self.tmp.rglob("*"))) if "/.claude/sweep" not in p]
        self.assertEqual(before, after)

    def test_clean_needs_a_recent_scan(self):
        d = self.seed()
        self.assertEqual(self.call("clean", "scratch:safe")[0], 2)
        self.call("scan")
        plan = self.claude / "sweep/plan.json"
        plan.write_text(json.dumps({**json.loads(plan.read_text()), "made": time.time() - 3 * 3600}))
        self.assertEqual(self.call("clean", "scratch:safe")[0], 2)
        self.assertTrue(d.exists())

    def test_one_unknown_id_stops_everything(self):
        d = self.seed()
        self.call("scan")
        self.assertEqual(self.call("clean", "scratch:safe", "s1234567")[0], 2)
        self.assertTrue(d.exists())

    def test_kept_items_cannot_be_cleaned(self):
        d = self.seed()
        self.keep(f"path {d}")
        self.call("scan")
        key = next(iter(self.plan()))
        self.assertIn("refused: on the keep list", self.call("clean", key)[1])
        self.assertTrue(d.exists())

    def test_group_pick_means_what_was_shown_not_what_is_safe_now(self):
        self.seed()
        self.call("scan")
        late = self.scratch / "-p" / sid(2)
        touch(late / "scratchpad/a.png", data=b"x" * 5000)
        age(late, 9)
        self.call("clean", "scratch:safe")
        self.assertTrue(late.exists())

    def test_a_new_reason_after_the_scan_needs_a_new_yes(self):
        d = self.seed()
        self.call("scan")
        touch(d / "scratchpad/b.png")
        self.assertIn("something new since the scan", self.call("clean", "scratch:safe")[1])
        self.assertTrue(d.exists())

    def test_an_asked_item_goes_when_picked_and_nothing_changed(self):
        d = self.seed()
        age(d, 1)
        self.call("scan")
        key, was = next(iter(self.plan().items()))
        self.assertEqual(was["verdict"], "ask")
        self.assertIn("done", self.call("clean", key)[1])
        self.assertFalse(d.exists())
        self.assertIn("in the Trash", (self.claude / "sweep/log.jsonl").read_text())

    def test_a_broken_collector_is_reported_not_silent(self):
        with mock.patch.object(sweep, "find_scratch", side_effect=PermissionError("nope")):
            _, out = self.call("scan")
        self.assertIn("COULD NOT CHECK", out)
        self.assertIn("session scratch (PermissionError: nope)", out)
        self.assertNotIn("Nothing to clean.", out)

    def test_an_unreadable_keep_line_is_reported(self):
        self.keep("pth /oops")
        self.assertIn("does not understand: pth /oops", self.call("scan")[1])

    def test_no_trash_tool_means_nothing_moves(self):
        d = self.seed()
        self.call("scan")
        with mock.patch.object(guard, "TRASH", "/nonexistent"):
            self.assertIn("macOS 15", self.call("clean", "scratch:safe")[1])
        self.assertTrue(d.exists())

    def test_home_is_never_offered(self):
        g = self.guard()
        for path in (self.home, self.home.parent, "/", os.getcwd()):
            self.assertTrue(any("home folder" in w for w in g.holds(path)), path)

    def test_nomove_protects_the_folder_and_reports_a_moved_one(self):
        (self.home / "app/shots").mkdir(parents=True)
        self.keep(f"nomove {self.home}/app", f"nomove {self.home}/gone")
        g = self.guard()
        self.assertTrue(g.holds(self.home / "app"))
        self.assertEqual(g.holds(self.home / "app/shots"), [])
        self.assertEqual([v for _, v, _ in g.stale_keeps()], [f"{self.home}/gone"])

    def test_keep_command(self):
        (self.home / "x").mkdir()
        self.assertEqual(self.call("keep", "path", self.home / "x")[0], 0)
        self.assertEqual(self.call("keep", "path", self.home / "nope")[0], 2)
        self.call("keep", "path", self.home / "x")
        self.assertEqual((self.claude / "sweep/keep/never-touch.txt").read_text().count("path"), 1)

    def test_old_hook_commands_still_work(self):
        with mock.patch.object(sweep.subprocess, "Popen") as spawn:
            with mock.patch.dict(os.environ, CLAUDE_PLUGIN_OPTION_REMIND="off"):
                self.assertEqual(self.call("--remind", "--opt-in"), (0, ""))
            spawn.assert_not_called()
            touch(self.claude / "sweep/reminder.json", data=json.dumps(dict(made=0, items=[dict(verdict="safe", bytes=5e9)])).encode())
            with mock.patch.dict(os.environ, CLAUDE_PLUGIN_OPTION_REMIND="YeS"):
                code, out = self.call("--remind", "--opt-in")
            spawn.assert_called_once()
        self.assertIn("1 leftovers nobody needs, 5.0 GB", json.loads(out)["systemMessage"])


class WorthKnowing(Sandbox):
    def texts(self, repos=(), table=None, listen=()):
        with mock.patch.object(sweep, "sockets", lambda state: (list(listen), True)):
            return " ".join(n["text"] for n in sweep.notes(self.guard(), list(repos), table or {}))

    def test_work_that_exists_only_here(self):
        repo = self.home / "code/app"
        sh("git", "init", "-q", repo)
        touch(repo / "a")
        sh("git", "add", ".", cwd=repo)
        sh("git", "commit", "-qm", "x", cwd=repo)
        touch(repo / "b")
        self.assertIn("1 uncommitted files, no remote at all", self.texts([str(repo)]))

    def test_a_dev_server_open_to_the_network(self):
        t = ps((900, 1, 1, VITE))
        self.assertIn("Other devices on your network can open vite :5173", self.texts(table=t, listen=[(900, "*:5173")]))
        self.assertEqual(self.texts(table=t, listen=[(900, "127.0.0.1:5173")]), "")

    def test_a_project_folder_that_is_gone(self):
        touch(self.claude / f"projects/p/{sid(1)}.jsonl", data=b'{"cwd":"/Users/me/Movies/Gone"}')
        self.assertIn("/Users/me/Movies/Gone is gone", self.texts())

    def test_a_login_item_whose_program_is_gone(self):
        import plistlib
        touch(self.home / "Library/LaunchAgents/a.plist", data=plistlib.dumps(dict(ProgramArguments=["/nope/agent"])))
        touch(self.home / "Library/LaunchAgents/b.plist", data=plistlib.dumps(dict(ProgramArguments=["/bin/ls"])))
        self.assertIn("a.plist runs /nope/agent", self.texts())
        self.assertNotIn("b.plist", self.texts())

    def test_hide(self):
        touch(self.claude / f"projects/p/{sid(1)}.jsonl", data=b'{"cwd":"/Users/me/Movies/Gone"}')
        with mock.patch.object(sweep, "sockets", lambda state: ([], True)):
            key = sweep.notes(self.guard(), [], {})[0]["id"]
        self.call("hide", key)
        self.assertEqual(self.texts(), "")


@unittest.skipUnless(os.environ.get("SWEEP_REAL_TRASH") and os.access("/usr/bin/trash", os.X_OK), "set SWEEP_REAL_TRASH=1 to use the real Trash")
class RealTrash(unittest.TestCase):
    def test_the_mac_trash_takes_odd_names(self):
        d = Path(tempfile.mkdtemp(prefix="sweep-real-"))
        files = [touch(d / n) for n in ("plain", "with space", "-dash", "café", "quote'\"", "new\nline")]
        self.assertEqual(guard.trash(files), [])
        os.rmdir(d)


if __name__ == "__main__":
    unittest.main()
