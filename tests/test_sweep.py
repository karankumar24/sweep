"""Run: python3 -I tests/test_sweep.py. Everything happens in a throwaway home folder with a stand-in Trash; nothing real is touched.
Each test is named after what it protects."""
import contextlib
import io
import json
import os
from pathlib import Path
import plistlib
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
        # git may tidy up in the background after a commit, and its lock files come and go while a test looks at the repo
        (self.tmp / "gitconfig").write_text("[maintenance]\n\tauto = false\n[gc]\n\tauto = 0\n")
        self.bin.write_text(f'#!/bin/sh\nfor f in "$@"; do mv "$f" "{self.trashed}/$(basename "$f").$RANDOM"; done\n')
        self.bin.chmod(0o755)
        env = dict(HOME=str(self.home), CLAUDE_CONFIG_DIR=str(self.claude), CLAUDE_CODE_TMPDIR=str(self.tmp / "t"), CLAUDE_CODE_SESSION_ID=sid(99),
                   GIT_CONFIG_GLOBAL=str(self.tmp / "gitconfig"), GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
                   GIT_COMMITTER_EMAIL="t@t", SWEEP_SCAN_DIRS=str(self.home / "code"))
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(guard, "TRASH", str(self.bin)), mock.patch.object(guard, "SHARED_JOBS", ())):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(subprocess.run, ["/bin/rm", "-rf", str(self.tmp)])
        self.scratch = self.tmp / f"t/claude-{os.getuid()}"
        # A scan also looks at the repo it is started from. That must not be the real one these tests are in.
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.home)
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
        look_live = guard.Guard._live

        def own_live(g):  # running Claudes of the real machine have no record in this fake home; leave them out
            live, _, commands = look_live(g)
            return live, [], [(p, c) for p, c in commands if p in self.own]
        for p in (mock.patch.object(sweep, "processes_now", only_own), mock.patch.object(sweep.os, "kill", guarded_kill),
                  mock.patch.object(guard.Guard, "_live", own_live)):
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
        g.cwds, g.opened, g.cwds_ok, g.unrecorded, g.commands = cwds or {}, [], ok, list(unrecorded), []
        return g

    def call(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), mock.patch.object(os, "nice"):
            code = sweep.main([str(a) for a in argv])
        return code, out.getvalue() + err.getvalue()

    def plan(self):
        return {i["id"]: i for i in json.loads((self.claude / f"sweep/plans/{sid(99)}.json").read_text())["items"]}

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
        self.assertEqual(self.verdict(t, {900: (555, "")})[0], "safe")
        cases = dict(
            no_record_of_owner=dict(owners={}),
            something_connected=dict(owners={900: (555, "")}, listen=([(900, "127.0.0.1:5173")], True), talk=([(777, "127.0.0.1:60000->127.0.0.1:5173")], True)),
            sockets_unknown=dict(owners={900: (555, "")}, listen=([], False)),
            folders_unknown=dict(owners={900: (555, "")}, g=self.guard(ok=False)),
            in_a_live_session_folder=dict(owners={900: (555, "")}, g=self.guard(live={sid(1): "/work/app"}, cwds={900: "/work/app/src"})),
            in_the_folder_of_a_claude_without_a_record=dict(owners={900: (555, "")}, g=self.guard(cwds={900: "/work/app"}, unrecorded=["/work/app"])),
        )
        for name, kw in cases.items():
            with self.subTest(name):
                self.assertEqual(self.verdict(t, **kw)[0], "ask")
        self.assertEqual(self.verdict(ps((900, 1, 3, VITE)), {900: (555, "")})[0], "ask")  # young

    def test_the_session_that_started_it_is_still_running(self):
        t = ps((555, 1, 90, CLAUDE), (900, 1, 72, VITE))
        self.assertEqual(self.verdict(t, {900: (555, "")}), ("keep", "a running session started it"))

    def test_a_session_resumed_under_a_new_pid_still_owns_its_server(self):
        self.assertEqual(self.verdict(ps((900, 1, 72, VITE)), {900: (555, sid(1))}, g=self.guard(live={sid(1): "/x"}))[0], "keep")

    def test_a_job_that_only_mentions_a_tool_is_not_a_dev_server(self):
        for job in ("python3 eval.py --model gpt-4-turbo", "python3 train.py --model sdxl-turbo", "python3 scrape.py --engine playwright",
                    "node job.js --reporter vitest", "node /Users/me/next/app.js", "vim next", "python3 serve.py"):
            self.assertFalse(sweep.known_kind(job), job)

    def test_a_program_hard_at_work_is_asked_about(self):
        t = ps((900, 1, 30, "/Applications/Blender.app/Contents/MacOS/Blender -b film.blend -a"))
        t[900]["cpu"] = 780.0
        verdict, why = self.verdict(t, {900: (555, "")})
        self.assertEqual(verdict, "ask")
        self.assertIn("780% CPU", why)

    def test_a_tree_with_a_claude_inside_is_kept(self):
        t = ps((900, 1, 72, "tmux new -d"), (901, 900, 72, "claude --resume abc"))
        self.assertEqual(self.verdict(t, {900: (555, "")}), ("keep", "a Claude is running inside it"))

    def test_another_device_connected_to_it_counts(self):
        t, listen = ps((900, 1, 72, VITE)), ([(900, "*:5173")], True)
        there = self.verdict(t, {900: (555, "")}, listen=listen, talk=([(900, "192.168.1.2:5173->192.168.1.9:52000")], True))
        self.assertEqual(there[0], "ask")
        self.assertIn("another device or user", there[1])
        inner = [(900, "127.0.0.1:5173->127.0.0.1:60001"), (900, "127.0.0.1:60001->127.0.0.1:5173")]
        self.assertEqual(self.verdict(t, {900: (555, "")}, listen=listen, talk=(inner, True))[0], "safe")  # it talks to itself

    def test_a_failed_check_cannot_slip_past_the_keep_list(self):
        self.keep("port 5173")
        self.assertEqual(self.verdict(ps((900, 1, 72, VITE)), {900: (555, "")}, listen=([], False), g=self.guard())[0], "keep")

    def test_a_reused_session_pid_is_not_a_session(self):
        t = ps((555, 1, 90, "/usr/bin/python3 claude-notes.py"), (900, 1, 72, VITE))
        self.assertEqual(self.verdict(t, {900: (555, "")})[0], "safe")

    def test_a_child_in_a_live_folder_protects_the_tree(self):
        t = ps((900, 1, 72, "npm run dev"), (901, 900, 72, VITE))
        self.assertEqual(self.verdict(t, {900: (555, "")}, g=self.guard(live={sid(1): "/work/app"}, cwds={900: "/", 901: "/work/app"}))[0], "ask")

    def test_keep_list_covers_pids_ports_and_folders(self):
        t = ps((900, 1, 72, "npm run dev"), (901, 900, 72, VITE))
        for line in ("pid 901", "port 5173", f"path {self.tmp}/app"):
            with self.subTest(line):
                self.keep(line)
                got = self.verdict(t, {900: (555, "")}, listen=([(901, "*:5173")], True), g=self.guard(cwds={901: f"{self.tmp}/app/web"}))
                self.assertEqual(got[0], "keep")

    def test_unknown_kinds_are_asked_about_and_system_ones_not_shown(self):
        t = ps((900, 1, 72, "/opt/x/new-tool --serve"), (901, 1, 72, "/opt/homebrew/bin/redis-server *:6379"),
               (902, 1, 72, "/usr/sbin/someservice"), (903, 1, 72, "/opt/x/quiet-tool"))
        got = self.find(t, {900: (555, "")}, listen=([(901, "*:6379"), (902, "*:7000")], True))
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
        for yes in (VITE, "next-server (v16.3.0)", "npm exec vite --host", "npm run dev", "node /x/node_modules/vite/bin/vite.js", "npx playwright test",
                    "node /x/node_modules/@playwright/test/cli.js test-server", "python -m http.server 8000",
                    "/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/Resources/Python.app/Contents/MacOS/Python -m http.server",
                    "node /x/app-server-broker.mjs serve",
                    "/Applications/Blender.app/Contents/MacOS/Blender -b a.blend", "caffeinate -dims",
                    "/Users/me/Library/Caches/ms-playwright/c/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing --headless"):
            self.assertTrue(sweep.known_kind(yes), yes)
        for no in ("/Applications/Blender.app/Contents/MacOS/Blender a.blend", "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                   "/usr/libexec/containermanagerd", "uv run blender-mcp", "vim vite.config.js", "node /x/nextcloud.js"):
            self.assertFalse(sweep.known_kind(no), no)

    def test_every_way_a_dev_server_is_started(self):
        app = "/Users/me/Library/Application Support/Claude/scratch-workspaces/a/app"
        for yes in (f"node {app}/node_modules/.bin/vite", f"{app}/node_modules/@esbuild/darwin-arm64/bin/esbuild --service=0.25 --ping",
                    "node /opt/homebrew/bin/pnpm dev", "node /opt/homebrew/bin/yarn run dev", "node /usr/local/lib/node_modules/npm/bin/npm-cli.js run dev",
                    "npm --prefix web run dev", "pnpm --filter web dev", "yarn workspace web dev", "npm exec @playwright/mcp@latest",
                    "node /x/node_modules/.bin/playwright-mcp", "node /x/node_modules/.bin/mcp-server-playwright", "node /x/node_modules/@playwright/mcp/cli.js",
                    "node --require /x/hook.js /x/node_modules/.bin/vite", "node /x/node_modules/serve/build/main.js", "npx serve dist",
                    "node /x/node_modules/typescript/lib/tsc.js --watch"):
            self.assertTrue(sweep.known_kind(yes), yes)
        for no in ("/Users/me/llm/serve --model x", "/usr/bin/python3 /x/job.py /Users/me/ms-playwright/data", "/usr/bin/python3 /Users/me/blender -b",
                   "node /x/job.js /y/node_modules/.bin/vite", "node /x/job.js y/node_modules/.bin/vite", "/bin/bash /x/run.sh y/node_modules/.bin/vite",
                   "/usr/bin/tar czf x.tgz y/node_modules/vite"):
            self.assertFalse(sweep.known_kind(no), no)

    def test_a_strange_command_line_cannot_hang_the_scan(self):
        started = time.monotonic()
        for command in ("npm " + "-C x " * 60 + "q", "node " + "-r " * 60, "/a b" * 3000, "npx " + "--x " * 5000):
            sweep.known_kind(command)
        self.assertLess(time.monotonic() - started, 5)

    def test_a_program_that_may_still_be_working_is_asked_about(self):
        away = ([(901, "192.168.1.2:52000->162.159.135.232:443")], True)
        cases = {
            "a bot with a connection": (ps((900, 1, 72, "npm start"), (901, 900, 72, "node bot.js")), dict(talk=away), "connected to 162.159"),
            "a quiet render": (ps((900, 1, 72, "/Applications/Blender.app/Contents/MacOS/Blender -b f.blend -a")), {}, "background render"),
            "awake for a job": (ps((900, 1, 72, "caffeinate -i -w 901"), (901, 1, 72, "python3 train.py")), {}, "still running"),
            "a tunnel": (ps((900, 1, 72, VITE), (700, 1, 72, "/opt/x/cloudflared tunnel --url http://localhost:5173")), dict(listen=([(900, "127.0.0.1:5173")], True)), "cloudflared"),
        }
        for name, (table, kw, words) in cases.items():
            with self.subTest(name):
                verdict, why = self.verdict(table, {900: (555, "")}, **kw)
                self.assertEqual(verdict, "ask")
                self.assertIn(words, why)
        self.assertEqual(self.verdict(ps((900, 1, 72, "caffeinate -i -w 901")), {900: (555, "")})[0], "safe")  # that job is gone
        home = ([(900, "127.0.0.1:52000->127.0.0.1:5432")], True)
        self.assertEqual(self.verdict(ps((900, 1, 72, VITE)), {900: (555, "")}, talk=home)[0], "safe")

    def test_a_folder_named_only_in_the_command_counts(self):
        app = self.tmp / "my app"
        app.mkdir()
        for command in (f"python3 -m http.server 8000 --directory {app}", f"npm --prefix={app} run dev", f"{VITE} {app}"):
            with self.subTest(command):
                self.keep(f"path {app}")
                self.assertEqual(self.verdict(ps((900, 1, 72, command)), {900: (555, "")}, g=self.guard(cwds={900: "/"}))[0], "keep")
                self.keep()
                self.assertEqual(self.verdict(ps((900, 1, 72, command)), {900: (555, "")}, g=self.guard(cwds={900: "/"}, live={sid(1): str(app)}))[0], "ask")
                if "prefix" not in command:  # an option cut in two by a space is not recognised, so that one is asked about
                    self.assertEqual(self.verdict(ps((900, 1, 72, command)), {900: (555, "")}, g=self.guard(cwds={900: "/"}))[0], "safe")

    def test_a_session_in_the_home_folder_does_not_claim_everything(self):
        g = self.guard(live={sid(1): str(self.home)}, cwds={900: str(self.home / "code/app")})
        self.assertEqual(self.verdict(ps((900, 1, 72, VITE)), {900: (555, "")}, g=g)[0], "safe")

    def test_what_else_would_stop_is_said(self):
        t = ps((900, 1, 72, "tmux new -d -s dev"), (901, 900, 72, "npm run dev"), (902, 900, 1, "vim notes.md"))
        self.assertIn("also stops npm, vim", self.find(t, {900: (555, "")})[900]["detail"])

    def test_a_marker_in_a_folder_above_protects_a_server(self):
        (self.tmp / "app/web").mkdir(parents=True)
        touch(self.tmp / "app/.sweep-keep")
        got = self.verdict(ps((900, 1, 72, VITE)), {900: (555, "")}, g=self.guard(cwds={900: str(self.tmp / "app/web")}))
        self.assertEqual(got, ("keep", "works in a folder marked with .sweep-keep"))

    def test_etime(self):
        self.assertEqual([sweep.seconds(x) for x in ("02:03", "01:02:03", "2-03:04:05")], [123, 3723, 183845])

    def test_lsof_that_finds_nothing_is_not_a_failure(self):
        self.assertTrue(sweep.sockets("CLOSING")[1])
        self.assertFalse(sweep.sockets("NO_SUCH_STATE")[1])


class RealProcesses(Sandbox):
    def orphan(self, *, starter=999999, ignore_term=False, cwd="/"):
        """A real program with no parent, started as if by a Claude session: a web server, or one that ignores SIGTERM."""
        after = ("import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('up', flush=True); os.close(1); time.sleep(60)" if ignore_term else
                 "os.dup2(os.open(os.devnull, os.O_WRONLY), 1); os.dup2(1, 2); os.execv(sys.executable, [sys.executable, '-m', 'http.server', '0', '--bind', '127.0.0.1'])")
        code = "import os,sys\nif os.fork(): os._exit(0)\nos.setsid()\nprint(os.getpid(), flush=True)\n" + after
        p = subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE, text=True, cwd=cwd, env={**os.environ, "CLAUDE_PID": str(starter),
                             "CLAUDE_CODE_SESSION_ID": sid(50)})
        pid = int(p.stdout.readline())
        self.own.add(pid)
        if ignore_term:
            p.stdout.readline()
        p.stdout.close()
        p.wait()
        for _ in range(100):
            row = sweep.processes_now(pid).get(pid, {})
            if row.get("ppid") == 1 and (ignore_term or "http.server" in row["command"] and "-c" not in row["command"]):
                break
            time.sleep(0.05)
        return pid

    def alive(self, pid):
        return pid in sweep.processes_now(pid)

    def test_scan_then_clean_stops_exactly_the_picked_orphan(self):
        with mock.patch.multiple(sweep, OLD_PROCESS=0, BUSY=1000):  # both just started, which is young and briefly busy
            one, two = self.orphan(), self.orphan()
            self.call("scan")
            ids = {i["pid"]: i for i in self.plan().values() if i["group"] == "processes"}
            self.assertEqual((ids[one]["verdict"], ids[two]["verdict"]), ("safe", "safe"), (ids[one]["why"], ids[two]["why"]))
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

    def test_a_program_using_a_folder_protects_it_whatever_the_locale(self):
        spot = self.tmp / "Café work"
        spot.mkdir()
        self.orphan(cwd=spot)
        for lang in ("", "C", "en_US.UTF-8"):
            with mock.patch.dict(os.environ, LANG=lang):
                self.assertTrue(any("using it" in w for w in guard.Guard().holds(spot)), lang)

    def test_names_that_ps_and_lsof_rewrite(self):
        for name in ("\U0001f469\u200d\U0001f4bb app", "new\nline", "tab\tx", "back\\slash", "\u65e5\u672c", "plain"):
            spot = self.tmp / "odd" / name
            spot.mkdir(parents=True)
            self.orphan(cwd=spot)
            p = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)", str(self.tmp / "named" / name / "f.py")], cwd="/")
            self.own.add(p.pid)
            self.addCleanup(lambda p=p: (self.end(p.pid), p.wait()))
        time.sleep(0.4)
        g = guard.Guard()
        for top in ("odd", "named"):
            for spot in (self.tmp / "odd").iterdir():
                self.assertTrue(g.programs(self.tmp / top / spot.name), (top, ascii(spot.name)))
        self.assertEqual(g.programs(self.tmp / "odd/other"), [])

    def test_an_open_file_or_a_command_line_protects_too(self):
        spot = self.tmp / "scratchy"
        touch(spot / "server.py", data=b"import time; f = open(__file__); time.sleep(60)")
        p = subprocess.Popen([sys.executable, "-I", str(spot / "server.py")], cwd="/")
        self.own.add(p.pid)
        self.addCleanup(lambda: (self.end(p.pid), p.wait()))
        time.sleep(0.4)
        self.assertTrue(any("using it" in w for w in guard.Guard().holds(spot)))


class Repo(Sandbox):
    """A clone in ~/code/app of a repo whose main branch is main."""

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


class Worktrees(Repo):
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
        self.assertIn("on no remote branch", "; ".join(self.one()["why"]))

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

    def test_changes_git_was_told_to_ignore(self):
        path = self.tree()
        sh("git", "update-index", "--skip-worktree", "a.txt", cwd=path)
        touch(path / "a.txt", data=b"local secret")
        age(path, 9)
        self.assertEqual(self.one()["verdict"], "keep")
        self.assertIn("told not to watch", self.one()["why"][0])

    def test_the_same_for_a_name_git_would_quote(self):
        touch(self.origin / "caf\u00e9.txt", data=b"a")
        sh("git", "add", ".", cwd=self.origin)
        sh("git", "commit", "-qm", "two", cwd=self.origin)
        sh("git", "pull", "-q", cwd=self.repo)
        path = self.tree()
        sh("git", "update-index", "--skip-worktree", "caf\u00e9.txt", cwd=path)
        touch(path / "caf\u00e9.txt", data=b"my only copy")
        age(path, 9)
        self.assertIn("told not to watch", "; ".join(self.one()["why"]))
        self.assertEqual(self.one()["verdict"], "keep")

    def test_a_worktree_with_submodules_is_kept(self):
        sub = self.tmp / "sub"
        sh("git", "init", "-q", sub)
        touch(sub / "s")
        sh("git", "add", ".", cwd=sub)
        sh("git", "commit", "-qm", "s", cwd=sub)
        local = ("git", "-c", "protocol.file.allow=always", "submodule")
        sh(*local, "add", "-q", sub, "sub", cwd=self.origin)
        sh("git", "commit", "-qm", "sub", cwd=self.origin)
        sh("git", "pull", "-q", cwd=self.repo)
        path = self.tree()
        sh(*local, "update", "-q", "--init", cwd=path)
        sh("git", "commit", "-q", "--allow-empty", "-m", "only here", cwd=path / "sub")
        sh("git", "config", "submodule.sub.ignore", "all", cwd=self.repo)
        age(path, 9)
        self.assertEqual(self.one()["verdict"], "keep")

    def test_ignored_renders_and_secrets_in_build_folders_are_shown(self):
        path = self.tree()
        with open(self.repo / ".git/info/exclude", "a") as f:
            f.write("out/\nbuild/\n")
        touch(path / "out/render-final.mp4")
        touch(path / "build/.env")
        age(path, 9)
        self.assertEqual(self.one()["verdict"], "ask")
        self.assertIn("2 of its files or folders", self.one()["why"][0])

    def test_an_ignored_file_added_after_the_yes_stops_the_removal(self):
        path = self.tree()
        touch(path / ".env")
        age(path, 9)
        self.call("scan")
        touch(path / "node_modules/late.js", 9 * DAY)
        age(path, 9)
        self.assertIn("changed since the scan", self.call("clean", next(iter(self.plan())))[1])
        self.assertTrue(path.exists())

    def test_one_inside_another_keeps_both(self):
        outer = self.tree("a")
        with open(self.repo / ".git/info/exclude", "a") as f:
            f.write(".claude/worktrees/\n")
        for inner, how in ((outer / ".claude/worktrees/b", ("worktree", "add", "-q", "-b", "b")), (outer / "node_modules/x", ("init", "-q"))):
            with self.subTest(str(inner)):
                sh("git", *how, inner, cwd=self.repo)
                touch(inner / "precious.txt", data=b"uncommitted")
                age(outer, 9)
                got = {Path(i["path"]).name: i for i in sweep.find_worktrees(self.guard(), [str(self.repo)])}["a"]
                self.assertEqual(got["verdict"], "keep")
                self.assertIn("another git repo or worktree is inside", "; ".join(got["why"]))
                subprocess.run(["/bin/rm", "-rf", inner])
                sh("git", "worktree", "prune", cwd=self.repo)

    def test_a_session_in_the_apps_sidebar_keeps_its_worktree(self):
        path = self.tree()
        record = self.home / "Library/Application Support/Claude/claude-code-sessions/a/b/local_1.json"
        for archived, verdict in ((False, "keep"), (True, "safe")):
            touch(record, data=json.dumps(dict(sessionId="local_1", cliSessionId=sid(1), title="Cart", isArchived=archived, cwd=str(path / "web"))).encode())
            self.assertEqual(self.one()["verdict"], verdict)
        record.parent.chmod(0)
        try:
            self.assertEqual(self.one()["verdict"], "ask")
        finally:
            record.parent.chmod(0o755)

    def test_commits_made_on_no_branch_are_work(self):
        path = self.tree()
        sh("git", "checkout", "-q", "--detach", "origin/main", cwd=path)
        sh("git", "checkout", "-q", "wt", cwd=path)
        age(path, 9)
        self.assertEqual(self.one()["verdict"], "safe")  # nothing was made there
        sh("git", "checkout", "-q", "--detach", cwd=path)
        touch(path / "idea.txt")
        sh("git", "add", ".", cwd=path)
        sh("git", "commit", "-qm", "only here", cwd=path)
        sh("git", "checkout", "-q", "wt", cwd=path)
        age(path, 9)
        self.assertIn("1 commits made on no branch", "; ".join(self.one()["why"]))

    def test_a_merge_program_is_neither_run_nor_believed(self):
        path, trap = self.tree(), self.tmp / "ran"
        touch(path / "a.txt", data=b"wt\n")
        sh("git", "commit", "-qam", "wt", cwd=path)
        sh("git", "push", "-q", "origin", "wt", cwd=path)
        touch(self.origin / "a.txt", data=b"main\n")
        sh("git", "commit", "-qam", "m", cwd=self.origin)
        sh("git", "fetch", "-q", cwd=self.repo)
        sh("git", "config", "merge.ours.driver", f"touch {trap}", cwd=self.repo)
        (self.repo / ".git/info/attributes").write_text("* merge=ours\n")
        age(path, 9)
        self.assertEqual((self.one()["verdict"], trap.exists()), ("ask", False))

    def test_a_scan_never_goes_online(self):
        for key in ("allowFilter", "allowAnySHA1InWant"):
            sh("git", "config", f"uploadpack.{key}", "true", cwd=self.origin)
        part, trap, up = self.home / "code/part", self.tmp / "contacted", self.tmp / "up.sh"
        sh("git", "clone", "-q", "--filter=blob:none", f"file://{self.origin}", part)
        path = self.home / "pw"
        sh("git", "worktree", "add", "-q", "-b", "pw", path, cwd=part)
        touch(path / "a.txt", data=b"wt\n")
        sh("git", "commit", "-qam", "wt", cwd=path)
        sh("git", "push", "-q", "origin", "pw", cwd=path)
        touch(self.origin / "a.txt", data=b"main\n")
        sh("git", "commit", "-qam", "m", cwd=self.origin)
        sh("git", "fetch", "-q", cwd=part)
        up.write_text(f'#!/bin/sh\ntouch {trap}\nexec git-upload-pack "$@"\n')
        up.chmod(0o755)
        sh("git", "config", "remote.origin.uploadpack", up, cwd=part)
        age(path, 9)
        got = sweep.find_worktrees(self.guard(), [str(part)])
        self.assertEqual(([i["verdict"] for i in got], trap.exists()), (["ask"], False))

    def test_a_bare_repo_with_worktrees_beside_it(self):
        base = self.home / "code/proj"
        sh("git", "clone", "-q", "--bare", self.origin, base / ".bare")
        (base / ".git").write_text("gitdir: ./.bare\n")
        sh("git", "worktree", "add", "-q", "-b", "feat", base / "feat", cwd=base)
        age(base / "feat", 9)
        g = self.guard(live={sid(1): str(base / "feat")})
        self.assertIn(str(base / ".bare"), sweep.repos(g))
        self.assertEqual([i["verdict"] for i in sweep.find_worktrees(g, [str(base / ".bare")])], ["keep"])

    def test_the_main_checkout_of_a_bare_repo_is_never_offered(self):
        base = self.home / "code/proj"
        sh("git", "clone", "-q", "--bare", self.origin, base / ".bare")
        sh("git", "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", cwd=base / ".bare")
        sh("git", "fetch", "-q", cwd=base / ".bare")
        sh("git", "worktree", "add", "-q", base / "main", "main", cwd=base / ".bare")
        sh("git", "worktree", "add", "-q", "-b", "feat", base / "feat", cwd=base / ".bare")
        for head in (False, True):  # with and without a record of which branch is the main one
            sh("git", "remote", "set-head", "origin", *(["main"] if head else ["-d"]), cwd=base / ".bare")
            age(base, 9)
            got = {Path(i["path"]).name: i for i in sweep.find_worktrees(self.guard(), [str(base / ".bare")])}
            self.assertIn("the main checkout of its repo", got["main"]["why"])
            self.assertEqual(got["feat"]["verdict"], "safe" if head else "ask", got["feat"]["why"])

    def test_squash_merged_and_its_remote_branch_deleted(self):
        path = self.tree()
        touch(path / "new.txt", data=b"new\n")
        sh("git", "add", ".", cwd=path)
        sh("git", "commit", "-qm", "feature", cwd=path)
        age(path, 9)
        self.assertEqual(self.one()["verdict"], "keep")
        touch(self.origin / "new.txt", data=b"new\n")
        sh("git", "add", ".", cwd=self.origin)
        sh("git", "commit", "-qm", "feature (#1)", cwd=self.origin)
        sh("git", "fetch", "-q", cwd=self.repo)
        self.assertEqual(self.one()["verdict"], "safe", self.one()["why"])

    def test_one_a_handoff_note_names(self):
        path = self.tree()
        touch(self.claude / f"projects/p/{sid(1)}.jsonl", 9 * DAY, json.dumps(dict(cwd=str(self.repo)), separators=(",", ":")).encode())
        for note in ("HANDOFF.md", ".delulu-handoff/1/handoff.md"):
            f = touch(self.repo / note, data=f"carry on in {path}".encode())
            self.assertEqual(self.one()["why"], ["a handoff note names it"], note)
            f.unlink()

    def test_jobs_write_the_home_folder_in_many_ways(self):
        path, run = self.tree(), guard.run
        for line in ("0 3 * * * ~/wt/job.sh", "0 3 * * * cd $HOME/wt && ./job.sh", "@daily cd ${HOME}/wt; ./job.sh", "0 3 * * * wt/job.sh", f"0 3 * * * {path}/job.sh"):
            with mock.patch.object(guard, "run", lambda *a, **k: (line + "\n", True) if a[0] == "crontab" else run(*a, **k)):
                self.assertEqual(self.one()["verdict"], "keep", line)
        for line in ("# 0 3 * * * ~/wt/job.sh", "0 3 * * * ~/wt2/job.sh", "0 3 * * * /opt/wt/job.sh"):
            with mock.patch.object(guard, "run", lambda *a, **k: (line + "\n", True) if a[0] == "crontab" else run(*a, **k)):
                self.assertEqual(self.one()["verdict"], "safe", line)

    def test_a_time_limit_does_not_leave_a_worktree_half_removed(self):
        path, real = self.tree(), sweep.remove_worktree
        self.tree("wt2")
        self.call("scan")
        before = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)

        def slow(it):
            signal.raise_signal(signal.SIGTERM)
            return real(it)
        try:
            with mock.patch.object(sweep, "remove_worktree", slow), self.assertRaises(SystemExit):
                self.call("clean", *sorted(self.plan(), key=lambda k: self.plan()[k]["path"]))
        finally:
            signal.signal(signal.SIGTERM, before[0])
            signal.signal(signal.SIGHUP, before[1])
        self.assertEqual((path.exists(), (self.home / "wt2").exists()), (False, True))
        self.assertIn("removed", sweep.state("log.jsonl").read_text())

    def test_its_own_removals_are_not_reported_as_missing_folders(self):
        path = self.tree()
        touch(self.claude / f"projects/p/{sid(1)}.jsonl", 9 * DAY, json.dumps(dict(cwd=str(path)), separators=(",", ":")).encode())
        self.call("scan")
        self.assertIn("1 of 1 done", self.call("clean", "worktrees:safe")[1])
        self.assertFalse([n for n in sweep.notes(self.guard(), [], {}) if "is gone" in n["text"]])

    def test_git_that_does_not_run_is_reported(self):
        self.tree()
        fake = touch(self.tmp / "bin/git", data=b"#!/bin/sh\nexit 69\n")
        fake.chmod(0o755)
        with mock.patch.dict(os.environ, PATH=f"{fake.parent}:{os.environ['PATH']}"):
            out = self.call("scan")[1]
        self.assertIn("git itself does not run", out)
        self.assertNotIn("Nothing to clean", out)

    def test_only_the_picked_one_is_looked_at_again(self):
        for n in range(4):
            self.tree(f"w{n}")
        self.call("scan")
        with mock.patch.object(sweep, "worktree_item", side_effect=sweep.worktree_item) as looked:
            self.assertIn("4 of 4 done", self.call("clean", "worktrees:safe")[1])
        self.assertEqual(looked.call_count, 4)

    def test_a_deleted_working_folder_does_not_stop_the_scan(self):
        self.tree()
        gone, back = self.tmp / "gone", os.getcwd()
        gone.mkdir()
        os.chdir(gone)
        gone.rmdir()
        try:
            self.assertIn("1 safe to clean", self.call("scan")[1])
        finally:
            os.chdir(back)

    def test_a_login_item_that_uses_it(self):
        path = self.tree()
        touch(self.home / "Library/LaunchAgents/x.plist", data=f"""<?xml version="1.0"?><plist version="1.0"><dict><key>ProgramArguments</key><array>
            <string>/bin/sh</string><string>{path}/a.txt</string></array></dict></plist>""".encode())
        self.assertIn("starts by itself", "; ".join(self.one()["why"]))

    def test_a_paused_rebase_is_kept(self):
        path = self.tree()
        Path(sh("git", "rev-parse", "--path-format=absolute", "--git-dir", cwd=path), "rebase-merge").mkdir()
        self.assertIn("paused", self.one()["why"][0])

    def test_a_worktree_a_running_session_talks_about_is_kept(self):
        path = self.tree()
        touch(self.claude / f"projects/p/{sid(1)}.jsonl", 9 * DAY, f"cd {path}".encode())
        self.assertEqual(self.one(live={sid(1): "/elsewhere"})["verdict"], "keep")

    def test_the_short_spelling_counts_only_in_what_a_session_ran(self):
        self.tree()
        chat = self.claude / f"projects/p/{sid(1)}.jsonl"
        touch(chat, 0, b'{"type":"tool_result","content":"  safe  w1 ~/wt [wt]"}')  # another session's scan printed it
        self.assertEqual(self.one(live={sid(1): "/elsewhere"})["verdict"], "safe")
        touch(chat, 0, b'{"type":"tool_use","input":{"command":"git -C ~/wt push"}}')
        self.assertEqual(self.one(live={sid(1): "/elsewhere"})["verdict"], "keep")

    def test_more_ways_a_session_can_name_it(self):
        path = self.tree()
        chat = self.claude / f"projects/p/{sid(1)}.jsonl"
        for command, verdict in (("git -C $HOME/wt push", "keep"), ("git -C ${HOME}/wt push", "keep"), ("cd ../wt && npm test", "ask"), ("cd ../wt2", "safe")):
            touch(chat, 0, json.dumps(dict(type="tool_use", input=dict(command=command))).encode())
            self.assertEqual(self.one(live={sid(1): "/elsewhere"})["verdict"], verdict, command)
        chat.unlink()
        touch(self.claude / f"projects/p/{sid(99)}.jsonl", 0, json.dumps(dict(type="tool_use", input=dict(command=f"cd {path} && npm test"))).encode())
        self.assertEqual(self.one()["why"], ["this session used it earlier"])

    def test_a_repo_cannot_make_the_scan_run_its_programs(self):
        path, trap = self.tree(), self.tmp / "ran"
        sh("git", "config", "core.fsmonitor", f"touch {trap}; false", cwd=self.repo)
        self.one()
        self.assertFalse(trap.exists())
        self.assertTrue(path.exists())

    def test_nor_the_cleaning(self):
        path, trap = self.tree(), self.tmp / "ran"
        sh("git", "config", "core.fsmonitor", f"touch {trap}; false", cwd=self.repo)
        self.call("scan")
        self.call("clean", "worktrees:safe")
        self.assertEqual((trap.exists(), path.exists()), (False, False))

    def test_a_file_filter_is_never_run(self):
        path, trap = self.tree(), self.tmp / "ran"
        sh("git", "config", "filter.z.clean", f"touch {trap}; cat", cwd=self.repo)
        (self.repo / ".git/info/attributes").write_text("* filter=z\n")
        touch(path / "a.txt", 50, b"b\n")
        self.call("scan")
        self.assertFalse(trap.exists())
        self.assertIn("run a program on every file", "; ".join(self.one()["why"]))

    def test_soft_reasons(self):
        path = self.tree(days=0)
        self.assertEqual(self.one()["verdict"], "ask")  # changed today
        touch(path / ".env", data=b"KEY=1")
        touch(path / "node_modules/x.js")
        age(path, 9)
        self.assertIn("deleted for good, not moved to the Trash: .env", self.one()["why"][0])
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

    def worked(self, *folders):
        for n, folder in enumerate(folders):
            touch(self.claude / f"projects/w{n}/{sid(n)}.jsonl", data=json.dumps(dict(cwd=str(folder)), separators=(",", ":")).encode())

    def test_tests_never_look_at_the_repo_they_are_in(self):
        self.assertEqual(sweep.repos(guard.Guard()), [str(self.repo)])

    def test_repos_inside_a_plain_folder_claude_worked_in_are_found(self):
        hub, plain = self.home / "Work/hub", self.home / "Elsewhere/plain"
        for path in (hub / "one", hub / "tools/two", plain / "three", hub / "node_modules/dep", hub / "a/b/c/d"):
            sh("git", "clone", "-q", self.origin, path)
        self.worked(hub)
        shut = hub / "shut"
        shut.mkdir(mode=0)
        try:
            found = sweep.repos(self.guard(live={sid(1): str(plain)}))
        finally:
            shut.chmod(0o755)
        self.assertEqual(sorted(found), sorted(map(str, (self.repo, hub / "one", hub / "tools/two", plain / "three"))))
        self.assertIn("Looked at 3 git repos.", self.call("scan")[1])

    def test_the_home_folder_and_other_broad_ones_are_not_walked(self):
        sh("git", "clone", "-q", self.origin, self.home / "Anywhere/proj")
        sh("git", "clone", "-q", self.origin, self.home / "Documents/proj")
        self.worked(self.home, self.home.parent, "/", "/private/tmp", self.home / "Documents")
        with mock.patch.object(sweep, "repos_below", side_effect=sweep.repos_below) as walked:
            self.assertEqual(sweep.repos(self.guard()), [str(self.repo)])
        self.assertEqual([c.args[0] for c in walked.call_args_list], [self.home / "code"])

    def test_a_link_is_not_followed_to_more_repos(self):
        hub = self.home / "Work/hub"
        sh("git", "clone", "-q", self.origin, self.home / "Private/proj")
        hub.mkdir(parents=True)
        (hub / "link").symlink_to(self.home / "Private")
        self.worked(hub)
        self.assertEqual(sweep.repos(self.guard()), [str(self.repo)])


class Branches(Repo):
    """Merged local branches. The dates in git's logs are set through GIT_COMMITTER_DATE."""

    def then(self, days):
        return mock.patch.dict(os.environ, GIT_COMMITTER_DATE=f"@{int(time.time() - days * DAY)} +0000")

    def branch(self, name="fix", days=30, commits=1, push=False, merge="merge"):
        """A branch with commits, made and last used days ago. push: the remote still has the branch.
        merge: how the remote took it, "merge", "squash" or None."""
        with self.then(days):
            sh("git", "switch", "-qc", name, "main", cwd=self.repo)
            for n in range(commits):
                touch(self.repo / f"{name}{n}.txt", data=name.encode())
                sh("git", "add", ".", cwd=self.repo)
                sh("git", "commit", "-qm", f"{name} {n}", cwd=self.repo)
            sh("git", "switch", "-q", "main", cwd=self.repo)
            sh("git", "push", "-q", "origin", f"{name}:refs/heads/{name}", cwd=self.repo)
            if merge == "merge":
                sh("git", "merge", "-q", "--no-edit", name, cwd=self.origin)
            elif merge == "squash":
                sh("git", "merge", "-q", "--squash", name, cwd=self.origin)
                sh("git", "commit", "-qm", f"{name} (#1)", cwd=self.origin)
            if not push:
                sh("git", "branch", "-qD", name, cwd=self.origin)
            sh("git", "fetch", "-q", "--prune", cwd=self.repo)
        return sh("git", "rev-parse", name, cwd=self.repo)

    def found(self, repo=None, **kw):
        return {i["branch"]: i for i in sweep.find_branches(self.guard(**kw), [str(repo or self.repo)])}

    def why(self, name="fix", **kw):
        it = self.found(**kw)[name]
        return it["verdict"], "; ".join(it["why"])

    def late(self):
        """The branch gets a commit nobody was shown."""
        tip = sh("git", "commit-tree", "fix^{tree}", "-p", "fix", "-m", "late", cwd=self.repo)
        sh("git", "update-ref", "refs/heads/fix", tip, cwd=self.repo)
        return tip

    def exists(self, name="fix"):
        return subprocess.run(["git", "show-ref", "-q", "--verify", f"refs/heads/{name}"], cwd=self.repo).returncode == 0

    def test_merged_worked_on_and_quiet_is_safe_and_the_printed_command_brings_it_back(self):
        tip = self.branch(push=False)
        sh("git", "config", "branch.fix.remote", "origin", cwd=self.repo)
        sh("git", "config", "branch.fix.merge", "refs/heads/fix", cwd=self.repo)
        self.branch("other", merge=None)
        self.assertEqual(self.why(), ("safe", "the remote's main branch has every commit of it, as of the last fetch, and nobody used it for 7 days"))
        self.call("scan")
        out = self.call("clean", "branches:safe")[1]
        self.assertIn("1 of 1 done", out)
        self.assertEqual([self.exists(x) for x in ("fix", "other", "main")], [False, True, True])
        entry = json.loads(sweep.state("log.jsonl").read_text())
        self.assertEqual((entry["commit"], entry["upstream"], entry["branch"], entry["path"]), (tip, "refs/remotes/origin/fix", "fix", str(self.repo)))
        sh("sh", "-c", out.split("makes it again: ")[1].splitlines()[0])
        self.assertEqual(sh("git", "for-each-ref", "--format=%(objectname) %(upstream)", "refs/heads/fix", cwd=self.repo), f"{tip} refs/remotes/origin/fix")

    def test_what_is_not_merged_as_it_is_says_what_a_yes_loses(self):
        self.branch(merge="squash", commits=2)
        with self.then(30):  # never merged and never pushed: something was added and taken out again
            sh("git", "switch", "-qc", "idea", "main", cwd=self.repo)
            touch(self.repo / "idea.txt")
            sh("git", "add", ".", cwd=self.repo)
            sh("git", "commit", "-qm", "idea", cwd=self.repo)
            sh("git", "revert", "--no-edit", "HEAD", cwd=self.repo)
            sh("git", "switch", "-q", "main", cwd=self.repo)
        for name in ("fix", "idea"):
            self.assertEqual(self.why(name), ("ask", "merging it would change nothing (squash-merged, or its changes were undone), but its own commits are not on the "
                                                     "main branch; loses 2 commits"))
        self.call("scan")
        self.assertIn("1 of 1 done", self.call("clean", next(k for k, i in self.plan().items() if i.get("branch") == "fix"))[1])

    def test_a_stale_remote_branch_is_no_copy_of_squashed_commits(self):
        self.branch(merge="squash", push=True)
        sh("git", "branch", "-qD", "fix", cwd=self.origin)  # as GitHub does after a merge; nothing here has noticed
        verdict, why = self.why()
        self.assertEqual((verdict, "are lost if its remote branch is gone" in why, "loses 1 commit" in why), ("ask", True, True))

    def test_one_the_remote_still_has_may_be_deployed_from(self):
        for name in ("shop", "release/2.4"):
            self.branch(name, push=True)
            verdict, why = self.why(name)
            self.assertEqual((verdict, why), ("ask", sweep.STILL_THERE))
        self.branch()
        sh("git", "branch", "-q", "--set-upstream-to", "origin/shop", "fix", cwd=self.repo)  # the same under another name
        self.assertEqual(self.why()[0], "ask")
        sh("git", "branch", "-q", "--set-upstream-to", "origin/main", "fix", cwd=self.repo)  # only where it started
        self.assertEqual(self.why()[0], "safe", self.why())

    def test_one_another_remote_has_may_be_deployed_from(self):
        self.branch("shop"), self.branch("feat/shop")
        sh("git", "init", "-q", "--bare", self.home / "dokku.git")
        sh("git", "remote", "add", "dokku", self.home / "dokku.git", cwd=self.repo)
        sh("git", "push", "-q", "dokku", "shop", cwd=self.repo)
        self.assertEqual(self.why("shop"), ("ask", sweep.STILL_THERE))
        self.assertEqual(self.why("feat/shop")[0], "safe")

    def test_the_report_says_each_reason_once(self):
        for n in range(3):
            self.branch(f"a{n}", push=True)
        self.branch("b", merge="squash", commits=2), self.branch("c", merge="squash")
        out = self.call("scan")[1]
        self.assertEqual([out.count(x) for x in (sweep.STILL_THERE, "merging it would change nothing", "git fetch --prune", "~/code/app: ")], [1, 1, 1, 2])
        self.assertIn("3 of these are still on a remote", out)
        self.assertRegex(out, r"ask   2 × merging .*\n +~/code/app: b\w{7} b \(loses 2 commits\), b\w{7} c \(loses 1 commit\)\n")

    def test_only_printed_branches_count_as_shown(self):
        item = lambda n: dict(id=f"b{n}", verdict="safe", why=["xy"[n % 2]], repo=f"/r{n}", row=str(n))  # noqa: E731
        printed = []
        lines = sweep.by_reason([item(n) for n in range(20)], 15, printed)
        self.assertEqual((len(printed), lines[-1]), (15, "        and 5 more (--all shows them)"))

    def test_one_in_a_repo_a_job_uses_is_asked_about(self):
        self.branch()
        touch(self.home / "Library/LaunchAgents/x.plist", data=plistlib.dumps(dict(ProgramArguments=["git", "-C", str(self.repo), "push", "host", "fix"])))
        self.assertEqual(self.why(), ("ask", "a login item or a cron job uses its repo"))

    def test_work_that_is_not_merged_is_kept(self):
        for push in (True, False):
            self.branch(f"x{push}", merge=None, push=push)  # on the remote or not
            self.assertEqual(self.why(f"x{push}"), ("keep", "not merged into origin/main"))

    def test_main_branches_are_never_offered(self):
        sh("git", "branch", "-m", "main", "trunk2", cwd=self.origin)
        sh("git", "fetch", "-q", "--prune", cwd=self.repo)
        sh("git", "remote", "set-head", "origin", "trunk2", cwd=self.repo)
        sh("git", "branch", "--no-track", "trunk2", "origin/trunk2", cwd=self.repo)
        sh("git", "branch", "master", "origin/trunk2", cwd=self.repo)
        sh("git", "switch", "-q", "--detach", cwd=self.repo)
        self.assertEqual({k: i["why"] for k, i in self.found().items()}, {x: ["a main branch"] for x in ("main", "master", "trunk2")})

    def test_one_checked_out_anywhere_is_kept(self):
        for name in ("live", "locked", "dead", "here"):
            self.branch(name)
        for name in ("live", "locked", "dead"):
            sh("git", "worktree", "add", "-q", self.home / name, name, cwd=self.repo)
        sh("git", "worktree", "lock", self.home / "locked", cwd=self.repo)
        for name in ("locked", "dead"):
            subprocess.run(["/bin/rm", "-rf", self.home / name])
        sh("git", "switch", "-q", "here", cwd=self.repo)
        self.assertEqual({k: i["why"] for k, i in self.found().items() if k != "main"}, {x: ["checked out in a worktree"] for x in ("live", "locked", "dead", "here")})

    def test_one_checked_out_under_another_case_is_kept(self):
        self.branch()
        if subprocess.run(["git", "switch", "-q", "FIX"], cwd=self.repo, capture_output=True).returncode:
            self.skipTest("this disk knows upper from lower case")
        self.assertEqual(self.why(), ("keep", "checked out in a worktree"))

    def test_the_branch_of_a_bare_repo_is_kept(self):
        self.branch(push=True)
        bare = self.home / "code/b.git"
        sh("git", "clone", "-q", "--bare", self.origin, bare)
        sh("git", "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", cwd=bare)
        sh("git", "fetch", "-q", cwd=bare)
        sh("git", "remote", "set-head", "origin", "main", cwd=bare)
        sh("git", "symbolic-ref", "HEAD", "refs/heads/fix", cwd=bare)
        self.assertEqual(self.found(bare)["fix"]["why"], ["checked out in a worktree"])

    def test_one_in_the_middle_of_a_rebase_is_kept(self):
        self.branch()
        touch(self.repo / "fix0.txt", data=b"mine")
        sh("git", "add", ".", cwd=self.repo)
        sh("git", "commit", "-qm", "conflict", cwd=self.repo)
        self.assertEqual(self.why()[0], "safe", self.why())
        sh("git", "switch", "-q", "fix", cwd=self.repo)
        self.assertTrue(subprocess.run(["git", "rebase", "main"], cwd=self.repo, capture_output=True).returncode)
        self.assertEqual(sh("git", "branch", "--show-current", cwd=self.repo), "")  # git calls it detached
        self.assertEqual(self.why(), ("keep", "a rebase, merge or bisect is paused in its repo"))

    def test_without_a_usable_remote_default_branch_nothing_is_offered(self):
        self.branch()
        sh("git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/gone", cwd=self.repo)
        self.assertEqual(self.why(), ("keep", "the repo has no usable origin/HEAD, so nothing shows what is merged"))
        sh("git", "remote", "set-head", "origin", "-d", cwd=self.repo)
        self.assertEqual(self.why(), ("keep", "the repo has no usable origin/HEAD, so nothing shows what is merged"))

    def test_branches_nobody_could_judge_are_not_called_clean(self):
        self.branch(merge=None)
        self.assertNotIn("COULD NOT CHECK", self.call("scan")[1])
        sh("git", "remote", "set-head", "origin", "-d", cwd=self.repo)
        for n in range(4):
            other = self.home / f"code/r{n}"
            sh("git", "clone", "-q", self.origin, other)
            sh("git", "branch", "-q", "fix", cwd=other)
            sh("git", "remote", "rename", "origin", "github", cwd=other)
        sh("git", "init", "-q", self.home / "code/alone")  # no remote: there is nothing to ask about
        out = self.call("scan")[1]
        self.assertNotIn("Nothing to clean.", out)
        lines = [x for x in out.splitlines() if "which branches are merged" in x]
        self.assertEqual((len(lines), "and 2 more repos" in lines[0], "set-head origin --auto" in lines[0]), (1, True, True))

    def test_a_local_branch_called_origin_main_proves_nothing(self):
        self.branch(merge=None)
        sh("git", "branch", "origin/main", "fix", cwd=self.repo)
        self.assertEqual(self.why(), ("keep", "not merged into origin/main"))

    def test_replaced_history_is_not_believed(self):
        tip = self.branch(merge=None)
        base = sh("git", "rev-parse", "origin/main", cwd=self.repo)
        sh("git", "replace", base, sh("git", "commit-tree", f"{base}^{{tree}}", "-p", tip, "-m", "x", cwd=self.repo), cwd=self.repo)
        sh("git", "merge-base", "--is-ancestor", "fix", "origin/main", cwd=self.repo)  # what git says by default
        self.assertEqual(self.why(), ("keep", "not merged into origin/main"))

    def test_the_keep_list_covers_the_branches_of_a_repo(self):
        self.branch()
        for line in (self.repo, self.repo / "shots", self.home / "code"):
            self.keep(f"path {line}")
            self.assertEqual(self.why(), ("keep", "its repo is on the keep list"), line)
        self.keep("nonsense")
        self.assertEqual(self.why(), ("keep", "the keep list could not be read"))
        self.keep()
        touch(self.home / "code/.sweep-keep")
        self.assertEqual(self.why(), ("keep", "its repo is marked with .sweep-keep"))

    def chat(self, n, **line):
        return touch(self.claude / f"projects/p/{sid(n)}.jsonl", data=json.dumps(line, separators=(",", ":")).encode())

    def test_one_a_session_works_on(self):
        self.branch()
        self.chat(1, cwd=str(self.repo), gitBranch="fix")
        self.assertEqual(self.why(live={sid(1): "/elsewhere"}), ("keep", "a running session works on it"))
        self.assertEqual(self.why(), ("ask", "this session or a chat from the last 3 days worked on it"))
        self.chat(1, cwd=str(self.repo), gitBranch="fixture")
        self.assertEqual(self.why()[0], "safe")
        self.chat(99, type="tool_use", cwd=str(self.repo), gitBranch="fix")
        self.assertEqual(self.why()[0], "ask")

    def test_a_running_session_that_names_a_branch(self):
        self.branch("feat/cart"), self.branch("cart")
        for command, kept in (("git push dokku cart", "cart"), ("cd x && gh pr view cart", "cart"), ("git log main..cart", "cart"), ("vercel deploy feat/cart", "feat/cart"),
                              ("npm run cart; git status", ""), ('git commit -m "cart total"', ""), ("git push origin cart-2", "")):
            self.chat(1, type="tool_use", cwd="/elsewhere", input=dict(command=command))
            got = self.found(live={sid(1): "/elsewhere"})
            self.assertEqual([x for x in ("cart", "feat/cart") if got[x]["why"] == ["a running session works on it"]], [kept] if kept else [], command)

    def test_one_the_apps_sidebar_lists(self):
        self.branch()
        record = self.home / "Library/Application Support/Claude/claude-code-sessions/a/b/local_1.json"
        for key, value in (("workedBranches", ["fix"]), ("writtenBranches", [f"{self.repo}\0fix"]), ("branch", "fix")):
            touch(record, data=json.dumps({"sessionId": "local_1", "title": "Cart", "isArchived": False, key: value}).encode())
            self.assertEqual(self.why(), ("keep", '"Cart" in the app\'s sidebar works on it'))
        touch(record, data=json.dumps(dict(sessionId="local_1", title="Cart", isArchived=True, workedBranches=["fix"])).encode())
        self.assertEqual(self.why()[0], "safe")
        touch(record, data=b"{")
        self.assertEqual(self.why()[0], "keep")

    def test_one_another_branch_tracks_is_kept(self):
        self.branch()
        sh("git", "branch", "-q", "--track", "next", "fix", cwd=self.repo)
        self.assertEqual(self.why(), ("keep", "another branch tracks it"))

    def test_two_names_for_one_branch_are_kept(self):
        self.branch()
        sh("git", "symbolic-ref", "refs/heads/alias", "refs/heads/fix", cwd=self.repo)
        self.assertEqual([self.why(x) for x in ("fix", "alias")], [("keep", "one name for two branches")] * 2)

    def test_names_that_differ_only_in_case_are_kept(self):
        tip = self.branch()
        sh("git", "pack-refs", "--all", cwd=self.repo)
        packed = self.repo / ".git/packed-refs"
        packed.write_text(packed.read_text().replace(f"{tip} refs/heads/fix\n", f"{tip} refs/heads/fiX\n{tip} refs/heads/fix\n"))
        self.assertIn("differs only in upper and lower case", self.why()[1])

    def test_a_new_branch_without_commits_is_not_called_merged(self):
        with self.then(30):
            sh("git", "branch", "idea", "main", cwd=self.repo)
        self.assertEqual(self.why("idea"), ("ask", "no commit was made on it here, so it may be waiting to be used"))

    def test_a_branch_started_over_from_main_is_not_called_merged(self):
        self.branch()
        self.branch("next")  # so main is somewhere else
        with self.then(20):
            sh("git", "branch", "-qf", "fix", "origin/main", cwd=self.repo)
        self.assertEqual(self.why(), ("ask", "no commit was made on it here, so it may be waiting to be used"))

    def test_a_young_branch_is_asked_about(self):
        self.branch(days=2.1)
        self.assertEqual(self.why(), ("ask", "used 2 days ago"))

    def test_an_old_branch_someone_looked_at_lately_is_asked_about(self):
        self.branch()
        with self.then(3):
            sh("git", "switch", "-q", "fix", cwd=self.repo)
            sh("git", "switch", "-q", "main", cwd=self.repo)
        self.assertEqual(self.why(), ("ask", "used 3 days ago"))

    def test_a_look_in_another_worktree_counts_too(self):
        self.branch()
        sh("git", "worktree", "add", "-q", "--detach", self.home / "wt", cwd=self.repo)
        with self.then(3):
            sh("git", "switch", "-q", "fix", cwd=self.home / "wt")
            sh("git", "switch", "-q", "--detach", cwd=self.home / "wt")
        self.assertEqual(self.why(), ("ask", "used 3 days ago"))

    def test_checkouts_whose_log_cannot_be_read_are_mentioned(self):
        self.branch()
        sh("git", "symbolic-ref", "HEAD", "refs/heads/unborn", cwd=self.repo)
        self.assertEqual(self.why(), ("ask", "could not check when it was last checked out"))

    def test_a_branch_without_a_log_is_asked_about(self):
        self.branch()
        sh("git", "reflog", "expire", "--expire=now", "refs/heads/fix", cwd=self.repo)
        self.assertEqual(self.why(), ("ask", "last use unknown"))

    def test_commits_only_its_log_remembers_are_mentioned(self):
        self.branch(merge=None)
        with self.then(30):
            sh("git", "switch", "-q", "fix", cwd=self.repo)
            sh("git", "commit", "-q", "--amend", "-m", "better", cwd=self.repo)
            sh("git", "push", "-qf", "origin", "fix", cwd=self.repo)
            sh("git", "switch", "-q", "main", cwd=self.repo)
        sh("git", "merge", "-q", "fix", cwd=self.origin)
        sh("git", "branch", "-qD", "fix", cwd=self.origin)
        sh("git", "fetch", "-q", "--prune", cwd=self.repo)
        self.assertEqual(self.why(), ("ask", "loses 1 older commit only its log has"))

    def test_a_branch_people_keep_is_asked_about(self):
        self.branch("develop")
        self.assertEqual(self.why("develop"), ("ask", "people often keep a branch with this name"))

    def test_one_that_moved_after_the_scan_stays(self):
        self.branch()
        self.call("scan")
        tip = self.late()
        sh("git", "push", "-q", "origin", "fix", cwd=self.repo)
        sh("git", "merge", "-q", "fix", cwd=self.origin)  # merged as well, but not what was shown
        sh("git", "fetch", "-q", cwd=self.repo)
        self.assertIn("changed since the scan", self.call("clean", "branches:safe")[1])
        self.assertEqual(sh("git", "rev-parse", "fix", cwd=self.repo), tip)

    def test_one_that_moves_at_the_last_moment_stays(self):
        self.branch()
        it = self.found()["fix"]
        tip = self.late()
        self.assertIn("git stopped", sweep.delete_branch(it))
        self.assertEqual(sh("git", "rev-parse", "fix", cwd=self.repo), tip)

    def test_one_checked_out_right_before_stays(self):
        self.branch()
        it = self.found()["fix"]
        sh("git", "switch", "-q", "fix", cwd=self.repo)
        with mock.patch.object(sweep, "change") as changed:
            self.assertIn("left alone", sweep.delete_branch(it))
        changed.assert_not_called()

    def test_one_checked_out_during_the_deletion_is_put_back(self):
        self.branch()
        it, real = self.found()["fix"], sweep.change

        def slow(repo, *args):  # someone switches to it after the check
            if "-d" in args:
                sh("git", "switch", "-q", "fix", cwd=self.repo)
            return real(repo, *args)
        with mock.patch.object(sweep, "change", slow):
            self.assertIn("left alone", sweep.delete_branch(it))
        self.assertEqual(sh("git", "rev-parse", "refs/heads/fix", cwd=self.repo), it["commit"])

    def test_deleting_runs_no_hook(self):
        self.branch()
        trap = self.tmp / "ran"
        touch(self.repo / ".git/hooks/reference-transaction", data=f"#!/bin/sh\ntouch {trap}\n".encode()).chmod(0o755)
        self.call("scan")
        self.assertIn("1 of 1 done", self.call("clean", "branches:safe")[1])
        self.assertFalse(trap.exists())

    def test_a_repo_whose_settings_run_a_program_is_refused(self):
        self.branch()
        self.call("scan")
        sh("git", "config", "hook.x.command", "touch /nowhere", cwd=self.repo)
        self.assertIn("refused: its git settings run a program when a branch changes", self.call("clean", "branches:safe")[1])
        self.assertTrue(self.exists())

    def test_a_deleted_branch_does_not_hide_that_its_repo_is_gone(self):
        self.branch()
        self.chat(1, cwd=str(self.repo))
        age(self.claude / "projects", 9)
        self.call("scan")
        self.assertIn("1 of 1 done", self.call("clean", "branches:safe")[1])
        self.repo.rename(self.home / "elsewhere")
        self.assertTrue([n for n in sweep.notes(self.guard(), [], {}) if "is gone" in n["text"]])

    def test_many_branches_take_few_git_calls(self):
        for n in range(6):
            self.branch(f"b{n}")
        with mock.patch.object(sweep, "git", side_effect=sweep.git) as calls:
            self.assertEqual([i["verdict"] for i in self.found().values()].count("safe"), 6)
        self.assertLess(calls.call_count, 20)  # about two each for what their logs remember


class Records(Repo):
    """Worktrees git still lists although their folder is gone."""

    def dead(self, name="wt", work=None, gone=True):
        path = self.home / name
        sh("git", "worktree", "add", "-q", "-b", name, path, cwd=self.repo)
        if work:
            work(path)
        if gone:
            subprocess.run(["/bin/rm", "-rf", path])
        age(self.spot(name), 9)
        return path

    def spot(self, name="wt"):
        return self.repo / ".git/worktrees" / name

    def why(self, name="wt", **kw):
        it = {Path(i["path"]).name: i for i in sweep.find_records(self.guard(**kw), [str(self.repo)])}[name]
        return it["verdict"], "; ".join(it["why"])

    def detached(self, path):
        """A commit made on no branch."""
        sh("git", "checkout", "-q", "--detach", cwd=path)
        touch(path / "idea.txt")
        sh("git", "add", ".", cwd=path)
        sh("git", "commit", "-qm", "idea", cwd=path)

    def clean(self, name="wt"):
        self.call("scan")
        return self.call("clean", next(k for k, i in self.plan().items() if i["group"] == "records" and i["path"] == str(self.home / name)))[1]

    def asked(self, name="wt", **kw):
        """Asked about, and for no other reason than the one that always holds."""
        verdict, why = self.why(name, **kw)
        return verdict == "ask" and why.startswith("its folder is gone. If you moved it, or its disk is not connected, a yes cuts it off from its repo.") and "; " not in why

    def test_only_the_picked_record_goes_and_its_branch_stays(self):
        self.dead(), self.dead("wt2")
        self.assertTrue(self.asked(), self.why())
        self.assertIn("cleared, its branch stays", self.clean())
        self.assertEqual((self.spot().exists(), self.spot("wt2").exists()), (False, True))
        self.assertIn("wt", sh("git", "branch", cwd=self.repo))

    def test_a_moved_folder_can_still_be_reconnected(self):
        (self.home / "Archive/old").mkdir(parents=True)
        self.dead(work=lambda p: p.rename(self.home / "Archive/old/wt"))
        self.assertTrue(self.asked(), self.why())  # never safe, and the question says how to reconnect it
        self.call("scan")
        self.assertNotIn("records:safe", self.call("scan")[1])
        sh("git", "worktree", "repair", self.home / "Archive/old/wt", cwd=self.repo)
        self.assertEqual(sweep.find_records(self.guard(), [str(self.repo)]), [])

    def test_a_folder_moved_to_where_sweep_can_see_it_is_kept(self):
        for n, place in enumerate(("moved", ".Trash/wt", "Work/wt")):
            (self.home / place).parent.mkdir(exist_ok=True)
            self.dead(f"w{n}", work=lambda p: p.rename(self.home / place))
            if n == 2:
                touch(self.claude / f"projects/p/{sid(1)}.jsonl", 9 * DAY, json.dumps(dict(cwd=str(self.home / place)), separators=(",", ":")).encode())
            verdict, why = self.why(f"w{n}")
            self.assertEqual((verdict, f"its folder was moved to ~/{place}." in why), ("keep", True), why)

    def test_a_folder_that_lost_its_git_file_is_kept_with_its_record(self):
        self.dead(work=lambda p: (p / ".git").unlink(), gone=False)
        verdict, why = self.why()
        self.assertEqual((verdict, "its folder is still there without its .git file" in why, "worktree repair` reconnects it" in why), ("keep", True, True))
        sh("git", "worktree", "repair", cwd=self.repo)
        self.assertEqual(sweep.find_records(self.guard(), [str(self.repo)]), [])

    def test_the_record_of_a_living_worktree_survives(self):
        self.dead()
        sh("git", "worktree", "add", "-q", "-b", "alive", self.home / "alive", cwd=self.repo)
        (self.spot("alive") / "gitdir").write_text("")  # git mends this by itself, but `git worktree prune` would drop it
        self.assertIn("cleared", self.clean())
        self.assertTrue(self.spot("alive").exists())
        sh("git", "status", cwd=self.home / "alive")

    def test_a_folder_that_comes_back_is_never_deleted(self):
        path = self.dead()
        it, real = sweep.find_records(self.guard(), [str(self.repo)])[0], sweep.change

        def back():
            sh("git", "worktree", "add", "-qf", path, "wt", cwd=self.repo)  # clean, so git itself would delete it
            touch(path / ".env", data=b"SECRET")
        with mock.patch.object(sweep, "change", lambda *a: (back(), real(*a))[1]):  # after the last check
            self.assertEqual(sweep.remove_record(it), "its folder came back, left alone")
        self.assertEqual((path / ".env").read_bytes(), b"SECRET")

    def test_a_disk_that_may_come_back(self):
        self.dead()
        for away in ("/Volumes/Backup Disk/wt", "/workspaces-of-a-container/wt"):
            (self.spot() / "gitdir").write_text(f"{away}/.git\n")
            self.assertEqual(self.why(), ("keep", "its folder was on a disk or in a place this Mac cannot see now"))
        (self.home / "shut").mkdir(mode=0)
        (self.spot() / "gitdir").write_text(f"{self.home}/shut/wt/.git\n")
        try:
            self.assertEqual(self.why(), ("keep", "could not look at its folder or its record"))
        finally:
            (self.home / "shut").chmod(0o755)

    def test_a_locked_record_is_kept(self):
        self.dead(work=lambda p: sh("git", "worktree", "lock", "--reason", "usb", p, cwd=self.repo))
        self.assertEqual(sweep.find_records(self.guard(), [str(self.repo)]), [])  # git does not call it prunable
        got = sweep.find_worktrees(self.guard(), [str(self.repo)])[0]
        self.assertEqual((got["verdict"], "locked in git: usb" in got["why"]), ("keep", True))

    def test_commits_only_the_record_remembers_are_kept(self):
        def left(path):
            self.detached(path)
            sh("git", "checkout", "-q", "b", cwd=path)

        def undone(path):
            self.detached(path)
            sh("git", "reset", "-q", "--hard", "HEAD~", cwd=path)

        def own(path):
            sh("git", "update-ref", "refs/worktree/mine", sh("git", "commit-tree", "HEAD^{tree}", "-m", "x", cwd=path), cwd=path)
        for name, work in (("a", self.detached), ("b", left), ("c", undone), ("d", own)):
            self.dead(name, work=work)
            self.assertEqual(self.why(name), ("keep", "1 commits that only this record remembers"), name)

    def test_what_its_branch_remembers_is_not_lost(self):
        def amended(path):
            touch(path / "idea.txt")
            sh("git", "add", ".", cwd=path)
            sh("git", "commit", "-qm", "idea", cwd=path)
            sh("git", "commit", "-q", "--amend", "-m", "better", cwd=path)
        self.dead(work=amended)
        self.assertTrue(self.asked(), self.why())

    def test_staged_changes_are_kept(self):
        def stage(path):
            touch(path / "new.txt")
            sh("git", "add", ".", cwd=path)
        self.dead(work=stage)
        self.assertEqual(self.why(), ("keep", "holds staged changes that are in no commit"))

    def test_a_branch_that_moved_on_does_not_look_staged(self):
        self.dead()
        touch(self.origin / "b.txt")
        sh("git", "add", ".", cwd=self.origin)
        sh("git", "commit", "-qm", "two", cwd=self.origin)
        sh("git", "fetch", "-q", cwd=self.repo)
        sh("git", "update-ref", "refs/heads/wt", "origin/main", cwd=self.repo)
        self.assertTrue(self.asked(), self.why())

    def test_a_paused_rebase_in_a_dead_record_is_kept(self):
        self.dead()
        (self.spot() / "rebase-merge").mkdir()
        self.assertIn("a rebase, merge or bisect is paused in it", self.why()[1])

    def test_who_still_wants_it(self):
        path = self.dead()
        touch(self.claude / f"projects/p/{sid(1)}.jsonl", data=f"cd {path}".encode())
        self.assertEqual(self.why(live={sid(1): "/elsewhere"}), ("keep", "a running session talks about it"))
        self.assertIn("; a chat from the last 3 days names it", self.why()[1])
        for line in (path, self.repo):
            self.keep(f"path {line}")
            self.assertEqual(self.why()[0], "keep", line)

    def test_a_record_that_changed_after_the_scan_stays(self):
        self.dead()
        self.call("scan")
        touch(self.spot() / "ORIG_HEAD", 9 * DAY)
        self.assertIn("changed since the scan", self.call("clean", next(k for k, i in self.plan().items() if i["group"] == "records"))[1])
        self.assertTrue(self.spot().exists())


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
        touch(d / "scratchpad/written-after-the-yes.txt")
        _, out = self.call("clean", next(i for i, x in self.plan().items() if x["group"] == "scratch"))
        self.assertIn("in the Trash", out)
        self.assertTrue((d / "scratchpad").is_dir())
        self.assertEqual(os.listdir(d / "scratchpad"), ["written-after-the-yes.txt"])

    def test_what_changed_inside_a_shown_folder_stays(self):
        d = self.make("101", where="s", days=0)
        for name in ("out/a.txt", "done/b.txt"):
            touch(d / "scratchpad" / name)
        self.call("scan", "--mine", d / "scratchpad")
        touch(d / "scratchpad/out/late.md")
        touch(d / "scratchpad/out.png", data=b"rewritten after the yes")
        out = self.call("clean", next(i for i, x in self.plan().items() if x["group"] == "scratch"))[1]
        self.assertIn("except what changed since the scan: ", out)
        self.assertEqual(sorted(os.listdir(d / "scratchpad")), ["out", "out.png"])

    def test_this_sessions_files_stay_while_a_program_uses_them(self):
        d = self.make("101", where="s", days=0)
        g = self.guard(cwds={7: str(d / "scratchpad")})
        self.assertEqual(self.find(g, mine=str(d / "scratchpad"))["101"]["verdict"], "keep")
        g = self.guard(cwds={7: str(d / "scratchpad")})
        g.mine = {7}  # the shell this scan itself runs in
        self.assertEqual(self.find(g, mine=str(d / "scratchpad"))["101"]["verdict"], "ask")

    def test_a_folder_only_a_subagent_used_is_asked_about(self):
        self.make("101", where="s")
        touch(self.claude / f"projects/p/{sid(99)}/subagents/agent-a1.jsonl", data=b'{"type":"tool_use","input":"ls /private/tmp/claude-501/s/101/scratchpad"}')
        self.assertEqual(self.find()["101"]["why"], ["this session used it earlier"])

    def test_a_longer_folder_name_is_another_folder(self):
        a = self.make("10", where="s")
        g = self.guard()
        g.commands = [(7, f"node {a}1/scratchpad/server.js")]
        self.assertEqual(g.in_use(a), [])
        for end in ("", "/x.js", '"', " --x"):
            g.commands = [(7, f'node "{a}{end}')]
            self.assertTrue(g.in_use(a), end)

    def test_a_session_resumed_halfway_through_keeps_its_folder(self):
        self.make(sid(1)), self.make(sid(2))
        self.call("scan")
        real, look, gone = sweep.trash, guard.Guard._live, []

        def live(g):
            found, unrecorded, commands = look(g)
            return {**found, **({sid(2): "/x"} if gone else {})}, unrecorded, commands
        with mock.patch.object(sweep, "trash", lambda p: gone.append(p) or real(p)), mock.patch.object(guard.Guard, "_live", live):
            self.call("clean", *sorted(self.plan(), key=lambda k: self.plan()[k]["path"]))
        self.assertEqual([(self.scratch / "-Users-me-app" / sid(n)).exists() for n in (1, 2)], [False, True])

    def test_a_pushed_clone_with_a_submodule_is_not_a_bare_repo(self):
        up, sub = self.tmp / "up", self.tmp / "sub"
        local = ("git", "-c", "protocol.file.allow=always")
        for r in (up, sub):
            sh("git", "init", "-q", "-b", "main", r)
            touch(r / "a")
            sh("git", "add", ".", cwd=r)
            sh("git", "commit", "-qm", "x", cwd=r)
        sh(*local, "submodule", "add", "-q", sub, "sub", cwd=up)
        sh("git", "commit", "-qm", "s", cwd=up)
        d = self.make(sid(1))
        clone = d / "scratchpad/c"
        sh(*local, "clone", "-q", "--recurse-submodules", up, clone)
        age(d, 9)
        self.assertEqual(self.find()[sid(1)]["verdict"], "safe")
        sh("git", "commit", "-q", "--allow-empty", "-m", "only here", cwd=clone / "sub")
        sh("git", "submodule", "deinit", "-q", "-f", "sub", cwd=clone)  # its commits now live only in .git/modules
        age(d, 9)
        self.assertIn("work that is nowhere else", "; ".join(self.find()[sid(1)]["why"]))

    def test_one_this_session_or_the_sidebar_still_needs(self):
        d = self.make(sid(1))
        self.assertEqual(self.find()[sid(1)]["verdict"], "safe")
        mine = touch(self.claude / f"projects/p/{sid(99)}.jsonl", 0, json.dumps(dict(type="tool_use", input=dict(command=f"cp {d}/scratchpad/out.png ."))).encode())
        self.assertEqual(self.find()[sid(1)]["why"], ["this session used it earlier"])
        mine.unlink()
        touch(self.home / "Library/Application Support/Claude/claude-code-sessions/a/b/local_1.json",
              data=json.dumps(dict(sessionId="local_1", cliSessionId=sid(1), title="Cart", isArchived=False)).encode())
        self.assertIn("still in the app's sidebar", self.find()[sid(1)]["why"][0])

    def test_a_numbered_folder_whose_session_waits_in_the_sidebar(self):
        self.make("101", where="s"), self.make("102", where="s"), self.make("1010", where="s")
        record = self.home / "Library/Application Support/Claude/claude-code-sessions/a/b/local_1.json"
        listed = lambda archived: touch(record, data=json.dumps(dict(sessionId="local_1", cliSessionId=sid(1), title="Cart", isArchived=archived)).encode())  # noqa: E731
        call = lambda n: json.dumps(dict(type="tool_use", input=dict(command=f"ls /private/tmp/claude-501/s/{n}/scratchpad"))).encode()  # noqa: E731
        touch(self.claude / f"projects/p/{sid(1)}.jsonl", 40 * DAY, call(101) + b'\n{"type":"tool_result","content":"/private/tmp/claude-501/s/1010/scratchpad"}')
        touch(self.claude / f"projects/p/{sid(1)}/subagents/agent-a1.jsonl", 40 * DAY, call(102))
        listed(False)
        got = self.find()
        self.assertEqual({n: got[n]["verdict"] for n in got}, {"101": "ask", "102": "ask", "1010": "safe"})  # it only saw the last one in a listing
        self.assertEqual(got["101"]["why"], ["\"Cart\" in the app's sidebar used it"])
        listed(True)
        self.assertEqual(self.find()["101"]["verdict"], "safe")

    def test_every_chat_of_a_session_in_the_sidebar_counts(self):
        for n in ("101", "102", "103"):
            self.make(n, where="s")
        touch(self.home / "Library/Application Support/Claude/claude-code-sessions/a/b/local_1.json", data=json.dumps(dict(
            sessionId="local_1", cliSessionId=sid(1), priorCliSessionIds=[sid(2)], cliSessionIdsLeftSinceAnswer=[sid(3)], title="Cart", isArchived=False)).encode())
        for n in (1, 2, 3):
            touch(self.claude / f"projects/p{n}/{sid(n)}.jsonl", 40 * DAY, json.dumps(dict(type="tool_use", input=dict(command=f"cd /private/tmp/claude-501/s/10{n}"))).encode())
        self.assertEqual({i["verdict"] for i in self.find().values()}, {"ask"})

    def test_a_session_in_the_sidebar_whose_chat_cannot_be_read(self):
        self.make("101", where="s")
        touch(self.home / "Library/Application Support/Claude/claude-code-sessions/a/b/local_1.json",
              data=json.dumps(dict(sessionId="local_1", cliSessionId=sid(1), title="Cart", isArchived=False)).encode())
        maybe = ["\"Cart\" in the app's sidebar may have used it: its chat cannot be read"]
        self.assertEqual(self.find()["101"]["why"], [maybe[0].replace("cannot be read", "is missing")])
        chat = touch(self.claude / f"projects/p/{sid(1)}.jsonl", 40 * DAY)
        self.assertEqual(self.find()["101"]["verdict"], "safe")
        for path in (chat, chat.parent):
            path.chmod(0)
            try:
                self.assertEqual(self.find()["101"]["why"], maybe, path)
            finally:
                path.chmod(0o755)

    def test_scratch_is_never_safe_when_the_apps_list_cannot_be_read(self):
        self.make("101", where="s"), self.make(sid(1))
        touch(self.home / "Library/Application Support/Claude/claude-code-sessions/a/b/local_1.json", data=b"{broken")
        self.assertEqual({i["verdict"] for i in self.find().values()}, {"ask"})

    def test_git_leftovers_are_described_truthfully(self):
        d = self.make(sid(1))
        (d / "scratchpad/a/.git").mkdir(parents=True)
        age(d, 9)
        self.assertEqual(self.find()[sid(1)]["verdict"], "safe")  # an empty folder that only has the name
        touch(d / "scratchpad/b/.git", data=b"gitdir: /gone/x")
        age(d, 9)
        self.assertEqual(self.find()[sid(1)]["verdict"], "ask")
        self.assertIn("no longer knows the checkout", self.find()[sid(1)]["why"][0])

    def test_a_worktree_in_here_is_judged_by_itself(self):
        origin, repo, d = self.tmp / "origin", self.home / "code/app", self.make(sid(1))
        sh("git", "init", "-q", "-b", "main", origin)
        sh("git", "commit", "-q", "--allow-empty", "-m", "one", cwd=origin)
        sh("git", "clone", "-q", origin, repo)
        sh("git", "worktree", "add", "-q", "--detach", d / "scratchpad/check", "origin/main", cwd=repo)
        sh("git", "commit", "-q", "--allow-empty", "-m", "unrelated, and safe in the repo itself", cwd=repo)
        age(d, 9)
        self.assertEqual(self.find()[sid(1)]["verdict"], "safe")
        sh("git", "commit", "-q", "--allow-empty", "-m", "only here", cwd=d / "scratchpad/check")
        age(d, 9)
        self.assertEqual(self.find()[sid(1)]["verdict"], "keep")

    def test_a_remote_folder_that_is_gone_is_no_copy(self):
        d, hub = self.make(sid(1)), self.tmp / "hub.git"
        clone = d / "scratchpad/r"
        sh("git", "init", "-q", "--bare", hub)
        sh("git", "clone", "-q", hub, clone)
        sh("git", "commit", "-q", "--allow-empty", "-m", "x", cwd=clone)
        sh("git", "push", "-q", "origin", "HEAD", cwd=clone)
        age(d, 9)
        self.assertEqual(self.find()[sid(1)]["verdict"], "safe")
        subprocess.run(["/bin/rm", "-rf", hub])
        self.assertIn("a folder that is gone", self.find()[sid(1)]["why"][0])

    def test_a_git_setting_in_the_environment_cannot_point_elsewhere(self):
        d, other = self.make(sid(1)), self.tmp / "other"
        sh("git", "init", "-q", other)
        sh("git", "init", "-q", d / "scratchpad/r")
        sh("git", "commit", "-q", "--allow-empty", "-m", "only", cwd=d / "scratchpad/r")
        age(d, 9)
        with mock.patch.dict(os.environ, GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other)):
            self.assertEqual(self.find()[sid(1)]["verdict"], "keep")

    def test_a_folder_a_running_session_names_is_kept(self):
        self.make(sid(1))
        touch(self.claude / f"projects/p/{sid(2)}.jsonl", 9 * DAY, f"open /private/tmp/claude-501/-Users-me-app/{sid(1)}/scratchpad/out.png".encode())
        self.assertEqual(self.find(self.guard(live={sid(2): "/x"}))[sid(1)]["verdict"], "keep")

    def test_commits_that_only_live_in_here_are_kept(self):
        d = self.make(sid(1))
        sh("git", "init", "-q", "--bare", d / "scratchpad/hub.git")
        self.assertIn("a bare git repo is inside", self.find()[sid(1)]["why"])
        clone = d / "scratchpad/clone"
        sh("git", "clone", "-q", d / "scratchpad/hub.git", clone)
        touch(clone / "a")
        sh("git", "add", ".", cwd=clone)
        sh("git", "commit", "-qm", "x", cwd=clone)
        sh("git", "push", "-q", "origin", "HEAD", cwd=clone)
        self.assertTrue(any("only pushed to another folder in here" in w for w in self.find()[sid(1)]["why"]))

    def test_an_unreadable_folder_is_reported_not_silent(self):
        d = self.make(sid(1))
        os.chmod(d / "scratchpad", 0)
        try:
            self.assertEqual(self.find()[sid(1)]["verdict"], "keep")
            os.chmod(d.parent, 0)
            self.assertIn("unreadable", self.call("scan")[1])
        finally:
            os.chmod(d.parent, 0o755)
            os.chmod(d / "scratchpad", 0o755)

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
        self.chat(2, days=5)
        touch(self.chat(3).with_suffix("") / "tool-results/r.txt", 0)  # one fresh part keeps the whole chat
        self.chat(4)
        touch(self.claude / "projects/-Users-me-app/memory/MEMORY.md", 90 * DAY)
        touch(self.claude / "projects/-Users-me-app/notes.jsonl", 90 * DAY)
        got = self.find(self.guard(live={sid(4): "/x"}))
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
        self.assertIn("did not match", out)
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

    def test_one_listed_record_outweighs_an_archived_one(self):
        self.chat(1)
        self.record(1, "Archived", True)
        touch(self.home / "Library/Application Support/Claude/claude-code-sessions/a/b/local_9.json",
              data=json.dumps(dict(sessionId="local_9", cliSessionId=sid(1), title="Open", isArchived=False)).encode())
        self.assertEqual(self.find()[sid(1)]["verdict"], "keep")

    def test_an_unreadable_app_record_holds_every_chat(self):
        self.chat(1)
        touch(self.home / "Library/Application Support/Claude/claude-code-sessions/a/b/local_1.json", data=b'{"sessionId": "loc')
        self.assertEqual(self.find()[sid(1)]["verdict"], "keep")
        self.assertIn("COULD NOT CHECK", self.call("scan")[1])

    def test_a_half_emoji_in_a_title_breaks_nothing(self):
        self.chat(1)
        touch(self.home / "Library/Application Support/Claude/claude-code-sessions/a/b/local_1.json",
              data=(b'{"sessionId":"local_1","cliSessionId":"' + sid(1).encode() + b'","title":"hi \\ud83d","isArchived":true}'))
        self.call("scan")
        self.assertIn("done", self.call("clean", next(iter(self.plan())))[1])

    def test_parts_that_cannot_be_read_or_are_links_keep_the_chat(self):
        f = self.chat(1)
        (f.with_suffix("") / "link").symlink_to("/etc/hosts")
        age(f.with_suffix(""), 10)
        self.assertIn("parts of it cannot be archived", self.find()[sid(1)]["why"])

    def test_hard_linked_files_archive_fine(self):
        f = self.chat(1)
        os.link(f, f.with_suffix("") / "same.jsonl")
        age(f.with_suffix(""), 10)
        self.call("scan")
        self.assertIn("archived in", self.call("clean", "chats:safe")[1])

    def test_codex_chats_come_back_too(self):
        name = f"rollout-2026-10-01T10-00-00-{sid(7)}.jsonl"
        f = touch(self.home / ".codex/sessions/2026/10/01" / name, 10 * DAY, b"codex")
        self.call("scan")
        self.call("clean", "chats:safe")
        self.assertFalse(f.exists())
        self.call("restore", sid(7))
        self.assertEqual(f.read_bytes(), b"codex")

    def test_restore_takes_words_in_any_order(self):
        f = self.chat(1)
        self.record(1, "Fix the login page", True)
        self.call("scan")
        self.call("clean", next(iter(self.plan())))
        self.call("restore", "login", "fix")
        self.assertTrue(f.exists())

    def test_an_interrupted_restore_never_looks_finished(self):
        f = self.chat(1, data=b"x" * 5000)
        self.call("scan")
        self.call("clean", "chats:safe")
        with mock.patch.object(sweep.shutil, "copyfileobj", side_effect=lambda a, b: b.write(a.read(100)) and (_ for _ in ()).throw(OSError("disk full"))):
            with contextlib.suppress(OSError):
                self.call("restore", sid(1))
        self.assertFalse(f.exists())
        self.call("restore", sid(1))
        self.assertEqual(f.stat().st_size, 5000)

    def test_the_age_floor_cannot_be_talked_round(self):
        for days in ("3", "nan", "-1"):
            with self.assertRaises(SystemExit):
                self.call("scan", "--days", days)

    def test_archive_names_never_collide(self):
        self.chat(1)
        with mock.patch.object(sweep.time, "strftime", lambda *a: "X"):
            folder = self.home / "Archives/claude-chats"
            touch(folder / "chats-X.index.txt", data=b"keep me")
            target, _ = sweep.pack(list(self.find().values()))
        self.assertEqual(target.name, "chats-X-1.tgz")
        self.assertEqual((folder / "chats-X.index.txt").read_bytes(), b"keep me")

    def test_restored_chats_survive_claudes_own_cleanup(self):
        f = self.chat(1, days=60)
        self.call("scan")
        self.call("clean", "chats:safe")
        self.call("restore", sid(1))
        self.assertLess(time.time() - f.stat().st_mtime, DAY)

    def test_a_damaged_archive_does_not_stop_an_older_one(self):
        f = self.chat(1, data=os.urandom(9000))
        self.call("scan")
        self.call("clean", "chats:safe")
        folder = self.home / "Archives/claude-chats"
        good = next(folder.glob("*.tgz")).read_bytes()
        index = next(folder.glob("*.index.txt")).read_bytes()
        for n, broken in enumerate((good[:200], good[:-4000], b"", b"not an archive")):
            touch(folder / f"chats-2099-01-0{n + 1}.tgz", data=broken)
            touch(folder / f"chats-2099-01-0{n + 1}.index.txt", data=index)
        touch(folder / "chats-2100-01-01.tgz", data=good[:200])  # and one without an index
        code, out = self.call("restore", sid(1))
        self.assertEqual((code, f.stat().st_size), (0, 9000), out)
        self.assertEqual(out.count("is damaged"), 4)
        self.assertEqual([x.name for x in f.parent.glob(".*.part")], [])

    def test_a_damaged_middle_is_noticed(self):
        good = os.urandom(50000)
        f = self.chat(1, data=good)
        self.call("scan")
        self.call("clean", "chats:safe")
        old = next((self.home / "Archives/claude-chats").glob("*.tgz"))
        raw, index = old.read_bytes(), next(old.parent.glob("*.index.txt")).read_bytes()
        bad = touch(old.parent / "chats-2099-01-01.tgz", data=raw[:9000] + b"\0" * 5000 + raw[14000:])
        touch(old.parent / "chats-2099-01-01.index.txt", data=index)
        self.assertIn("is damaged", self.call("restore", sid(1))[1])
        self.assertEqual(f.read_bytes(), good)  # from the older, whole one
        f.unlink()
        old.unlink()
        self.assertTrue(bad.exists())
        out = self.call("restore", sid(1))[1]
        self.assertTrue("may be wrong" in out or "nothing restored" in out, out)

    def test_stopped_while_packing_leaves_nothing(self):
        self.chat(1)
        self.call("scan")

        def stopped(stream):
            signal.raise_signal(signal.SIGTERM)
            time.sleep(1)
        before = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)
        try:
            with mock.patch.object(sweep, "digest", stopped), self.assertRaises(SystemExit):
                self.call("clean", "chats:safe")
        finally:
            signal.signal(signal.SIGTERM, before[0])
            signal.signal(signal.SIGHUP, before[1])
        self.assertEqual(os.listdir(self.home / "Archives/claude-chats"), [])

    def test_one_unreadable_chat_does_not_hold_up_the_others(self):
        a, b = self.chat(1), self.chat(2)
        b.chmod(0)
        try:
            self.call("scan")
            self.assertIn("1 of 1 done", self.call("clean", "chats:safe")[1])
        finally:
            b.chmod(0o644)
        self.assertEqual((a.exists(), b.exists()), (False, True))

    def test_a_title_with_line_breaks_can_be_searched(self):
        f = self.chat(1)
        self.record(1, "Fix\tlogin\npage now", True)
        self.call("scan")
        self.call("clean", *self.plan())
        self.call("restore", "page", "login")
        self.assertTrue(f.exists())

    def test_a_chat_of_another_config_folder_says_so(self):
        self.chat(1)
        self.call("scan")
        self.call("clean", "chats:safe")
        with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(self.home / ".claude-work")):
            self.assertIn("CLAUDE_CONFIG_DIR", self.call("restore", sid(1))[1])

    def test_an_unreadable_app_folder_holds_every_chat(self):
        self.chat(1)
        self.record(1, "Open one", False)
        top = self.home / "Library/Application Support/Claude/claude-code-sessions"
        for folder in (top, top / "a"):
            folder.chmod(0)
            try:
                self.assertEqual(self.find()[sid(1)]["verdict"], "keep")
            finally:
                folder.chmod(0o755)

    def test_a_full_disk_leaves_no_half_archive(self):
        f = self.chat(1)
        self.call("scan")
        add, calls = tarfile.TarFile.add, []

        def full(tar, *a, **kw):
            calls.append(a)
            if len(calls) == 2:
                raise OSError(28, "No space left on device")
            return add(tar, *a, **kw)
        with mock.patch.object(tarfile.TarFile, "add", full):
            self.assertIn("No space left", self.call("clean", "chats:safe")[1])
        self.assertEqual((f.exists(), os.listdir(self.home / "Archives/claude-chats")), (True, []))

    def test_another_sweeps_archive_is_never_touched(self):
        f = self.chat(1)
        self.call("scan")
        opened = os.open

        def race(path, flags, *rest):
            if str(path).endswith(".tgz") and flags & os.O_EXCL:
                touch(path, data=b"theirs")
            return opened(path, flags, *rest)
        with mock.patch.object(sweep.os, "open", race):
            self.assertIn("NOT DONE", self.call("clean", "chats:safe")[1])
        self.assertEqual((f.exists(), [x.read_bytes() for x in (self.home / "Archives/claude-chats").iterdir()]), (True, [b"theirs"]))

    def test_many_chats_are_looked_at_once(self):
        for n in range(1, 9):
            self.chat(n, extra=False)
        self.call("scan")
        with mock.patch.object(sweep, "find_chats", side_effect=sweep.find_chats) as looked:
            self.assertIn("8 of 8 done", self.call("clean", "chats:safe")[1])
        self.assertEqual(looked.call_count, 1)

    def test_two_matches_are_listed_and_two_ids_are_restored(self):
        files = [self.chat(n) for n in (1, 2)]
        self.call("scan")
        self.call("clean", "chats:safe")
        self.assertIn("2 archived chats match", self.call("restore", "app")[1])
        self.assertFalse(any(f.exists() for f in files))
        self.call("restore", sid(1), sid(2))
        self.assertTrue(all(f.exists() for f in files))

    def test_chats_archived_by_the_first_sweep_come_back(self):
        """Its index has other columns, and its files another name."""
        f = self.chat(1, data=b"hello")
        folder = self.home / "Archives/claude-chats"
        folder.mkdir(parents=True)
        with tarfile.open(folder / "claude-codex-chats-2026-12-09-014356.tgz", "w:gz") as tar:
            tar.add(f, arcname=os.path.relpath(f, self.home))
            tar.add(f, arcname=os.path.relpath(f.with_name("._" + f.name), self.home))  # the Mac's own tar adds these
        touch(folder / "claude-codex-chats-2026-12-09-014356.index.txt", data=f"kind\tproject\tsession\nclaude\t-Users-me-app\t{sid(1)}\n".encode())
        f.unlink()
        self.call("restore", sid(1))
        self.assertEqual(f.read_bytes(), b"hello")
        self.assertEqual([x.name for x in f.parent.glob("._*")], [])

    def test_a_vague_restore_lists_instead_of_restoring(self):
        files = [self.chat(n) for n in range(1, 6)]
        self.call("scan")
        self.call("clean", "chats:safe")
        self.assertIn("5 archived chats match", self.call("restore", "app")[1])
        self.assertFalse(any(f.exists() for f in files))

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


class LiveSessions(Sandbox):
    def record(self, pid, started):
        touch(self.claude / f"sessions/{pid}.json", data=json.dumps(dict(pid=pid, sessionId=sid(pid), cwd="/x", startedAt=started * 1000)).encode())

    def live(self, rows):
        with mock.patch.object(guard, "run", lambda *a, **k: ("\n".join(rows), True) if a[0] == "ps" else ("", True)):
            return set(guard.Guard().live) - {sid(99)}

    def test_every_way_claude_can_run(self):
        now = time.time()
        for pid in (1, 2, 3):
            self.record(pid, now - 3600)
        rows = ["  1  1  1:00:00 " + CLAUDE, "  2  1  1:00:00 node /usr/local/lib/node_modules/@anthropic-ai/claude-code/cli.js", "  3  1  10:00 /bin/zsh"]
        self.assertEqual(self.live(rows), {sid(1), sid(2)})  # 3: the pid went to a program that started later

    def test_a_failed_ps_keeps_every_recorded_session(self):
        self.record(1, time.time())
        with mock.patch.object(guard, "run", lambda *a, **k: ("", False)):
            g = guard.Guard()
        self.assertIn(sid(1), g.live)
        self.assertIn("which Claude sessions are running (ps failed)", g.unchecked)

    def test_when_programs_or_sessions_cannot_be_seen_nothing_is_called_unused(self):
        thing, real = touch(self.home / "code/x/a.txt", age=9 * DAY), guard.run
        self.assertEqual(guard.Guard().holds(thing), [])
        with mock.patch.object(guard, "run", lambda *a, **k: ("", False) if a[0] == "ps" else real(*a, **k)):
            self.assertIn("could not check whether a program is using it", guard.Guard().holds(thing))
        (self.claude / "sessions").chmod(0)
        try:
            self.assertIn("could not check whether a program is using it", guard.Guard().holds(thing))
        finally:
            (self.claude / "sessions").chmod(0o700)

    def test_background_services_for_everyone_count_too(self):
        thing, jobs = touch(self.home / "code/x/run.sh", age=9 * DAY), self.tmp / "LaunchDaemons"
        touch(jobs / "x.plist", data=plistlib.dumps(dict(ProgramArguments=["/bin/sh", str(thing)])))
        with mock.patch.object(guard, "SHARED_JOBS", (str(jobs), str(self.tmp / "none"))):
            self.assertIn("starts by itself", guard.Guard().holds(thing)[0])

    def test_a_name_cannot_pass_for_another_row(self):
        it = guard.item("chats", "x", "ask", "a\n  safe  c0000000  9 GB\x1b[2J\u202e", ["b\rc"], detail="d\u2028e")
        self.assertEqual((it["title"], it["why"], it["detail"]), ("a\ufffd  safe  c0000000  9 GB\ufffd[2J\ufffd", ["b\ufffdc"], "d\ufffde"))
        self.assertEqual(guard.plain("caf\u00e9 \U0001f469\u200d\U0001f4bb \u2764\ufe0f 10\u202fMB"), "caf\u00e9 \U0001f469\u200d\U0001f4bb \u2764\ufe0f 10\u202fMB")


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
        plan = self.claude / f"sweep/plans/{sid(99)}.json"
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
        self.keep()
        self.assertIn("refused", self.call("clean", key)[1])  # it was shown as kept, so nobody picked it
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
        self.assertIn("changed since the scan", self.call("clean", "scratch:safe")[1])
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

    def test_an_asked_item_changed_after_the_scan_stays(self):
        d = self.seed()
        touch(d / "scratchpad/a.png", 600, b"x" * 5000)  # ten minutes ago, so it is asked about
        self.call("scan")
        touch(d / "scratchpad/a.png", 60, b"y" * 5000)
        self.assertIn("changed since the scan", self.call("clean", next(iter(self.plan())))[1])
        self.assertTrue(d.exists())

    def test_a_broken_collector_is_reported_not_silent(self):
        with mock.patch.object(sweep, "find_scratch", side_effect=PermissionError("nope")):
            _, out = self.call("scan")
        self.assertIn("COULD NOT CHECK", out)
        self.assertIn("session scratch (PermissionError: nope)", out)
        self.assertNotIn("Nothing to clean.", out)

    def test_a_broken_search_for_repos_does_not_stop_the_scan(self):
        self.seed()
        with mock.patch.object(sweep, "repos", side_effect=PermissionError("nope")):
            out = self.call("scan")[1]
        self.assertIn("which git repos there are (PermissionError: nope)", out)
        self.assertIn("1 safe to clean", out)

    def test_a_broken_keep_list_stops_all_cleaning(self):
        d = self.seed()
        self.call("scan")
        key = next(iter(self.plan()))
        for broken in (b"pth /oops", b"path /caf\xe9"):
            touch(self.claude / "sweep/keep/me.txt", data=broken)
            self.assertIn("keep list could not be read", self.call("clean", key)[1])
            self.assertIn("nothing can be cleaned until it is fixed", self.call("scan")[1])
        self.assertTrue(d.exists())

    def test_keep_lines_with_comments_and_hashes(self):
        for name in ("C#/app", "demo"):
            (self.home / name).mkdir(parents=True)
        self.call("keep", "path", self.home / "C#/app")
        self.keep(f"path {self.home}/demo      # nothing in it is touched", "# a note", "")
        g = self.guard()
        self.assertTrue(g.off_limits(self.home / "C#/app/x"))
        self.assertTrue(g.off_limits(self.home / "demo/x"))
        self.assertTrue(g.keeps_ok)

    def test_each_session_has_its_own_plan(self):
        d = self.seed()
        self.call("scan")
        with mock.patch.dict(os.environ, CLAUDE_CODE_SESSION_ID=sid(98)):
            self.assertEqual(self.call("clean", "scratch:safe")[0], 2)
        self.assertTrue(d.exists())

    def test_all_the_safe_ones_means_the_ones_that_were_printed(self):
        for n in range(1, 21):
            d = self.scratch / "-p" / sid(n)
            touch(d / "scratchpad/a.png", data=b"x" * 5000)
            age(d, 9)
        self.assertIn("and 5 smaller ones", self.call("scan")[1])
        self.call("clean", "scratch:safe")
        self.assertEqual(len(list((self.scratch / "-p").iterdir())), 5)

    def test_what_was_done_is_logged_even_if_the_rest_fails(self):
        self.seed()
        d = self.scratch / "-p" / sid(2)
        touch(d / "scratchpad/a.png", data=b"x" * 5000)
        age(d, 9)
        self.call("scan")
        real, calls = sweep.clear_scratch, []

        def second_breaks(it):
            calls.append(it)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(it)
        with mock.patch.object(sweep, "clear_scratch", second_breaks), contextlib.suppress(KeyboardInterrupt):
            self.call("clean", "scratch:safe")
        self.assertEqual((self.claude / "sweep/log.jsonl").read_text().count("in the Trash"), 1)

    def test_a_check_that_breaks_during_clean_says_so(self):
        d = self.seed()
        self.call("scan")
        with mock.patch.object(sweep, "find_scratch", side_effect=PermissionError("nope")):
            self.assertIn("could not be checked again", self.call("clean", "scratch:safe")[1])
        self.assertTrue(d.exists())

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

    def test_keep_lines_people_write(self):
        app = self.home / "my app"
        app.mkdir()
        for line in (f"path {str(app).replace(' ', chr(92) + ' ')}", f"path {app} - never touch", f"path {app}/", f"path {app}\u00a0", f"path {app} # mine"):
            self.keep(line)
            self.assertEqual(guard.Guard().off_limits(app), ["on the keep list"], line)
        self.keep("port \u00b2")
        self.assertFalse(guard.Guard().keeps_ok)

    def test_the_keep_list_counts_under_every_config_folder(self):
        self.keep(f"path {self.home}/app")
        with mock.patch.dict(os.environ, CLAUDE_CONFIG_DIR=str(self.home / ".claude-work")):
            self.assertEqual(guard.Guard().off_limits(self.home / "app"), ["on the keep list"])

    def test_an_unreadable_keep_folder_stops_all_cleaning(self):
        self.keep("path /x")
        (self.claude / "sweep/keep").chmod(0)
        try:
            g = guard.Guard()
        finally:
            (self.claude / "sweep/keep").chmod(0o755)
        self.assertFalse(g.keeps_ok)
        self.assertIn("cannot be read", g.unchecked[0])

    def test_adding_a_line_keeps_the_others_whatever_the_locale(self):
        for name in ("caf\u00e9", "b"):
            (self.home / name).mkdir()
        self.call("keep", "path", self.home / "caf\u00e9")
        code = "import sys; sys.path.insert(0, sys.argv[1]); import sweep; sys.exit(sweep.main(['keep', 'path', sys.argv[2]]))"
        subprocess.run([sys.executable, "-I", "-c", code, str(Path(sweep.__file__).parent), str(self.home / "b")], env={**os.environ, "LC_ALL": "en_US.ISO8859-1"}, capture_output=True)
        g = guard.Guard()
        self.assertEqual([g.off_limits(self.home / n) for n in ("caf\u00e9", "b")], [["on the keep list"]] * 2)

    def test_a_full_disk_still_gives_a_report_and_finishes_the_job(self):
        for n in (1, 2):
            Scratch.make(self, sid(n))
        full = mock.patch.object(guard, "write_private", side_effect=OSError(28, "No space left on device"))
        with full:
            code, out = self.call("scan")
        self.assertEqual(code, 1)
        self.assertIn("2 safe to clean", out)
        self.assertIn("could not be saved", out)
        self.call("scan")
        with mock.patch.object(guard, "record", side_effect=OSError(28, "No space left on device")):
            out = self.call("clean", "scratch:safe")[1]
        self.assertIn("2 of 2 done", out)

    def test_a_failed_write_leaves_no_scraps(self):
        with mock.patch.object(os, "replace", side_effect=OSError(28, "full")), self.assertRaises(OSError):
            guard.write_private(self.claude / "sweep/x.json", "1")
        self.assertEqual(os.listdir(self.claude / "sweep"), [])

    def test_two_sessions_can_log_at_once(self):
        log = sweep.state("log.jsonl")
        code = "import sys; sys.path.insert(0, sys.argv[1]); import guard, pathlib\nfor i in range(50): guard.record(pathlib.Path(sys.argv[2]), dict(i=i))"
        both = [subprocess.Popen([sys.executable, "-I", "-c", code, str(Path(guard.__file__).parent), str(log)]) for _ in range(2)]
        self.own.update(p.pid for p in both)
        self.assertEqual([p.wait() for p in both], [0, 0])
        self.assertEqual(len(log.read_text().splitlines()), 100)

    def test_odd_files_of_our_own_are_ignored(self):
        for name, data in ((f"plans/{sid(99)}.json", b"[1]"), (f"plans/{sid(99)}.json", b'{"made": 9e9}'), ("hidden.json", b"5"), ("reminder.json", b"{}")):
            with self.subTest(name):
                f = touch(self.claude / "sweep" / name, data=data)
                self.call("clean", "scratch:safe"), self.call("hide", "n1")
                sweep.notes(self.guard(), [], {})
                with mock.patch.object(sweep.subprocess, "Popen"):
                    self.call("remind")
                f.unlink()

    def test_the_reminder_forgets_what_was_cleaned_and_what_is_old(self):
        Scratch.make(self, sid(1))
        self.call("scan")
        items = list(self.plan().values())
        remember = lambda days: sweep.write_private(sweep.state("reminder.json"), json.dumps(dict(made=time.time() - days * DAY, items=items)))  # noqa: E731
        with mock.patch.object(sweep.subprocess, "Popen"):
            remember(9)
            self.assertEqual(self.call("remind")[1], "")
            remember(0)
            self.assertIn("1 leftovers", self.call("remind")[1])
        self.call("clean", "scratch:safe")
        with mock.patch.object(sweep.subprocess, "Popen"):
            self.assertEqual(self.call("remind")[1], "")

    def test_a_folder_name_the_keep_list_cannot_hold_is_refused(self):
        for name in ("foo ", "a #b"):
            (self.home / name).mkdir()
            code, out = self.call("keep", "path", self.home / name)
            self.assertEqual(code, 2, out)
            self.assertIn(".sweep-keep", out)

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
            touch(self.claude / "sweep/reminder.json", data=json.dumps(dict(made=time.time(), items=[dict(verdict="safe", bytes=5e9)])).encode())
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

    def test_a_repo_that_cannot_be_checked_is_named(self):
        repo = self.home / "code/app"
        sh("git", "init", "-q", repo)
        sh("git", "config", "filter.lfs.clean", "git-lfs clean -- %f", cwd=repo)
        self.assertIn("was not checked for uncommitted work", self.texts([repo]))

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
            self.call("scan")
        self.assertEqual(self.call("hide", "nonsense")[0], 2)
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
