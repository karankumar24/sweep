"""What must not be touched, and why. Every sweep and declutter script asks this module before it offers or removes anything.

The same file ships in both skills (github.com/karankumar24/sweep and /declutter); CI fails when the copies differ.

Two kinds of reason:
  hard  the thing is in use, protected, or holds work. Nothing overrides it.
  soft  nothing proves it is needed, but proof that it is not is incomplete. The owner decides.
A check that could not run is a hard reason: an unmeasured thing is not a free thing.
"""
import bisect
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata

DAY = 86400
PLAN_HOURS = 2  # a picked id is only good while the owner can still remember what they saw
TRASH = "/usr/bin/trash"  # ships with macOS 15 and later
# A running Claude Code, matched on the program, never on arguments: ".../MacOS/claude ...", "claude ...", ".../claude/versions/2.1.0 ...",
# "node .../claude-code/cli.js ...".
CLAUDE_EXE = re.compile(r"^(?:/(?:[^ ]| (?!-))*?/MacOS/claude(?=\s|$)|(?:\S*/)?claude(?:\.exe)?(?=\s|$)|/(?:[^ ]| (?!-))*?/claude/versions/[^ /]+(?=\s|$)"
                        r"|(?:\S*/)?(?:node|bun)(?:\s+-\S+)*\s+\S*/claude-code/\S*cli\.\w+)")
SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def home():
    return Path.home()


def claude_dir():
    """Claude Code's config folder."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or home() / ".claude").expanduser()


def run(*args, env=None, timeout=60):
    """(stdout, ok). ok is False when the command could not run or failed, so callers can tell "nothing" from "unknown"."""
    # Numbers and dates in one fixed form, names in UTF-8: without it lsof prints "é" as "\\xc3\\xa9" and no path matches.
    fixed = dict(LC_TIME="C", LC_NUMERIC="C", LC_CTYPE="UTF-8" if sys.platform == "darwin" else "C.UTF-8")
    try:
        r = subprocess.run([str(a) for a in args], text=True, encoding="utf-8", errors="replace", capture_output=True, timeout=timeout,
                           env={**{k: v for k, v in os.environ.items() if k != "LC_ALL"}, **fixed, **(env or {})})
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "", False
    return r.stdout, r.returncode == 0


# Takes no optional locks, so it never gets in the way of a session committing in the same repo, and runs no hook or file watcher.
GIT = ("git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")


def git(repo, *args, env=None):
    """(output, ok). Check runs_filters before asking for "status": that is the one thing here that would run a repo's own programs."""
    out, ok = run(*GIT, "-C", repo, *args, env=env)
    return out.strip("\n"), ok


def runs_filters(repo):
    """Whether the repo's own config names a program git runs on file contents. The owner's own git config is trusted."""
    out, _ = git(repo, "config", "--show-scope", "--get-regexp", r"^filter\..*\.(clean|process)$")
    return any(line.startswith(("local", "worktree")) for line in out.splitlines())


def inside(path, folder):
    """Whether path is folder or under it. Like the Mac's disk, this ignores upper and lower case."""
    path, folder = same_name(os.path.realpath(path)), same_name(os.path.realpath(folder))
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def same_name(path):
    return unicodedata.normalize("NFC", str(path)).casefold()


def tree(path):
    """(bytes on disk, newest change, unreadable folders) under path. Never follows a symlink."""
    total = newest = blocked = 0
    stack = [str(path)]
    while stack:
        top = stack.pop()
        try:
            st = os.lstat(top)
            total += st.st_blocks * 512
            newest = max(newest, st.st_mtime)
            if os.path.isdir(top) and not os.path.islink(top):
                with os.scandir(top) as entries:
                    stack.extend(e.path for e in entries)
        except FileNotFoundError:
            continue  # it vanished while we looked
        except OSError:
            blocked += 1
    return total, newest, blocked


def fingerprint(paths):
    """Changes when any file under paths is added, removed or written. What the owner saw is what may go, nothing else."""
    h = hashlib.sha256()
    for p in sorted(map(str, paths)):
        entries = [p]
        for d, dirs, files in os.walk(p):
            dirs.sort()
            entries += [os.path.join(d, n) for n in sorted((*dirs, *files))]
        for e in entries:
            try:
                st = os.lstat(e)
                h.update(f"{e}|{st.st_size}|{st.st_mtime_ns}\n".encode("utf-8", "replace"))
            except OSError:
                h.update(f"{e}|gone\n".encode("utf-8", "replace"))
    return h.hexdigest()[:16]


def plain(text):
    """Text that can always be printed and saved, whatever a chat title holds."""
    return str(text).encode("utf-8", "replace").decode("utf-8")


def find(path, names):
    """Paths under path whose last part is in names. Does not descend into a match."""
    out = []
    for root, dirs, files in os.walk(path):
        out += [os.path.join(root, n) for n in (*dirs, *files) if n in names]
        dirs[:] = [d for d in dirs if d not in names]
    return out


def size(n):
    for unit, scale in (("GB", 1e9), ("MB", 1e6), ("KB", 1e3)):
        if n >= scale:
            return f"{n / scale:.1f} {unit}"
    return f"{n:.0f} B"


def short(path):
    """~ for the home folder."""
    s = str(path)
    return "~" + s[len(str(home())):] if inside_text(s, str(home())) else s


def inside_text(s, folder):
    return s == folder or s.startswith(folder + os.sep)


def ago(span):
    for unit, scale in (("days", DAY), ("hours", 3600)):
        if span >= 2 * scale:
            return f"{span / scale:.0f} {unit}"
    return f"{max(span, 0) / 60:.0f} minutes"


def seconds(etime):
    """ps etime, [[dd-]hh:]mm:ss, in seconds."""
    days, dash, rest = etime.rpartition("-")
    total = 0
    for part in rest.split(":"):
        total = total * 60 + int(part or 0)
    return total + (int(days) * DAY if dash else 0)


class Guard:
    """One look at the machine: what is running, what is declared off limits, what live sessions talk about."""

    def __init__(self, self_id=None):
        self.self_id = self_id if self_id is not None else os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        self.now = time.time()
        self.unchecked = []  # what could not be looked at, in words, for the report
        self.mine, self._index, self._sessions = {os.getpid()}, None, None
        self.cwds, self.opened, self.cwds_ok = self._open()
        if not self.cwds_ok:
            self.unchecked.append("which folders and files running programs are using (lsof failed)")
        self.live, self.unrecorded, self.commands = self._live()
        self.keeps, self.keeps_ok = self._keeps()

    # What is running

    def _open(self):
        """({pid: working folder}, [(pid, open file)]) of this user's programs, and whether we could look."""
        cwds, opened = {}, []
        if sys.platform.startswith("linux"):
            for p in Path("/proc").glob("[0-9]*"):
                try:
                    cwds[int(p.name)] = os.readlink(p / "cwd")
                    opened += [(int(p.name), os.readlink(f)) for f in (p / "fd").iterdir()]
                except OSError:
                    continue  # someone else's program
        else:
            out, _ = run("lsof", "-n", "-P", "-w", "-Fpfn", "-u", str(os.getuid()))
            pid = kind = None
            for line in out.splitlines():
                if line[:1] == "p" and line[1:].isdigit():
                    pid = int(line[1:])
                elif line[:1] == "f":
                    kind = line[1:]
                elif line[:2] == "n/" and pid is not None:
                    if kind == "cwd":
                        cwds[pid] = line[1:]
                    else:
                        opened.append((pid, line[1:]))
        return cwds, [x for x in opened if x[0] != os.getpid()], os.getpid() in cwds  # seeing ourselves is the real test

    def _live(self):
        """Live sessions as {session id: folder}, folders of running Claudes that left no session record, and [(pid, command)] of
        every program except this one and what started it (those pids are kept in self.mine)."""
        out, ok = run("ps", "-axwwo", "pid=,ppid=,etime=,command=")
        claudes, started, parents, commands = set(), {}, {}, {}
        for line in out.splitlines():
            pid, ppid, etime, command = (line.split(None, 3) + ["", "", ""])[:4]
            if pid.isdigit() and ppid.isdigit():
                started[int(pid)], parents[int(pid)], commands[int(pid)] = self.now - seconds(etime), int(ppid), command
                if CLAUDE_EXE.match(command):
                    claudes.add(int(pid))
        if not ok:
            self.unchecked.append("which Claude sessions are running (ps failed)")
        live, recorded = {}, set()
        for f in (claude_dir() / "sessions").glob("*.json"):
            try:
                d = json.loads(f.read_text())
                pid, sid = int(d["pid"]), d["sessionId"]
                # The program's name alone cannot say a session is dead: Claude Code runs under several. A program that started after
                # the record was made can: the pid was reused.
                made = d["startedAt"] / 1000 if isinstance(d.get("startedAt"), (int, float)) else f.stat().st_mtime
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if not ok or pid in claudes or (pid in started and started[pid] <= made + 60):
                live[sid] = d.get("cwd") or ""
                recorded.add(pid)
        if self.self_id:
            live.setdefault(self.self_id, os.getcwd())
        mine, pid = {os.getpid()}, os.getppid()
        while pid > 1 and pid not in mine:
            mine.add(pid)
            pid = parents.get(pid, 1)
        self.mine = mine
        return live, [self.cwds.get(p, "") for p in claudes if p not in recorded], [(p, c) for p, c in commands.items() if p not in mine]

    # What is off limits

    def _keeps(self):
        """(lines of ~/.claude/sweep/keep/*.txt, whether all of them were understood): "path /abs", "nomove /abs", "port 5266",
        "pid 1234". A # at the start or after a space begins a comment."""
        out, fine = [], True
        for f in sorted((claude_dir() / "sweep/keep").glob("*.txt")):
            try:
                lines = f.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                self.unchecked.append(f"the keep list {short(f)} (unreadable), so nothing can be cleaned until it is fixed")
                fine = False
                continue
            for line in lines:
                kind, _, value = re.split(r"(?:^|\s)#", line, maxsplit=1)[0].strip().partition(" ")
                value = value.strip()
                if kind in ("path", "nomove") and value.startswith(("/", "~")):
                    out.append((kind, os.path.realpath(os.path.expanduser(value)), f.name))
                elif kind in ("port", "pid") and value.isdigit():
                    out.append((kind, int(value), f.name))
                elif kind:
                    self.unchecked.append(f"a line in {f.name} that makes no sense, so nothing can be cleaned until it is fixed: {line.strip()[:60]}")
                    fine = False
        return out, fine

    def kept(self, kind):
        return [value for k, value, _ in self.keeps if k == kind]

    def stale_keeps(self):
        """Keep lines about paths that are gone. A missing "nomove" folder means a project has moved."""
        return [(kind, value, name) for kind, value, name in self.keeps if kind in ("path", "nomove") and not os.path.lexists(value)]

    def off_limits(self, path):
        """Hard reasons the owner gave."""
        why = []
        if not self.keeps_ok:
            why.append("the keep list could not be read")
        if any(inside(path, k) or inside(k, path) for k in self.kept("path")):
            why.append("on the keep list")
        if marked(path):
            why.append("marked with .sweep-keep")
        return why

    def programs(self, path, skip=()):
        """Hard reasons from programs: one works in path, has a file in it open, or was started with its path. skip: pids to ignore."""
        if not self.cwds_ok:
            return ["could not check whether a program is using it"]
        if self._index is None:
            self._index = sorted([(same_name(os.path.realpath(c)), p) for p, c in self.cwds.items()] + [(same_name(f), p) for p, f in self.opened])
        real = os.path.realpath(path)
        low = same_name(real)
        for prefix in (low, low.rstrip(os.sep) + os.sep):
            for name, pid in self._index[bisect.bisect_left(self._index, (prefix,)):]:
                if not (name == prefix or (prefix.endswith(os.sep) and name.startswith(prefix))):
                    break
                if pid not in skip:
                    return [f"a running program (pid {pid}) is using it"]
        # The path must end there: ".../s/101" does not hold ".../s/10".
        ends = r"(?![\w.-])"
        spellings = {str(path), real, real.replace("/private/tmp/", "/tmp/", 1)}
        pid = next((p for p, c in self.commands if p not in skip and any(x in c and re.search(re.escape(x) + ends, c) for x in spellings)), None)
        return [f"a running program (pid {pid}) is using it"] if pid else []

    def in_use(self, path):
        """Hard reasons from what is running: programs, and sessions that work in it."""
        why = self.programs(path)
        if self._sessions is None:
            self._sessions = [same_name(os.path.realpath(c)) for c in (*self.live.values(), *self.unrecorded) if c]
        low = same_name(os.path.realpath(path))
        if self.cwds_ok and any(c == low or c.startswith(low.rstrip(os.sep) + os.sep) for c in self._sessions):
            why.append("a running session is working in it")
        return why

    def holds(self, path):
        """Every hard reason to leave path alone."""
        real = os.path.realpath(path)
        if inside(home(), real) or inside(os.getcwd(), real) or real == os.sep:
            return ["holds your home folder or this session's folder"]  # before the checks below walk the whole disk
        why = [*self.off_limits(path), *self.in_use(path)]
        if any(inside(k, path) for k in self.kept("nomove")):
            why.append("a project folder that must stay where it is")
        return why

    # What sessions talk about

    def chats(self, days=3):
        """(session id, whether it is live, file) for live sessions and chats written in the last days. This session is left
        out: it contains the scan's own output, which names everything."""
        root = claude_dir() / "projects"
        for pattern in ("*/*.jsonl", "*/*/subagents/**/*.jsonl"):
            for f in root.glob(pattern):
                sid = next((m for part in reversed(f.parts) if (m := SESSION_ID.match(part.split(".")[0]))), None)
                sid = sid.group() if sid else ""
                try:
                    if sid != self.self_id and (sid in self.live or self.now - f.stat().st_mtime < days * DAY):
                        yield sid, sid in self.live, f
                except OSError:
                    continue

    def named_in_chats(self, needles, days=3, calls=None):
        """{key: (named in a live session, named in a recent one)} for needles {key: text}. calls {key: text} are looked for only in
        what a session ran, because another session's scan prints those spellings in its output."""
        found = {k: [False, False] for k in needles}
        coded = {k: v.encode() for k, v in needles.items()}
        ran = {k: v.encode() for k, v in (calls or {}).items()}
        for _, live, f in self.chats(days) if needles else ():
            try:
                data = f.read_bytes()
            except OSError:
                data = None  # unreadable proves nothing, so it counts as naming everything
            for k, v in coded.items():
                if data is None or v in data or (k in ran and ran[k] in data and in_a_call(data.splitlines(), ran[k])):
                    found[k][0 if live else 1] = True
        return found

    def used_here(self, text):
        """Whether this session or one of its subagents ran something that names text. Only calls count: results include the
        scan's output."""
        root = claude_dir() / "projects"
        for pattern in (f"*/{self.self_id}.jsonl", f"*/{self.self_id}/subagents/**/*.jsonl") if self.self_id else ():
            for f in root.glob(pattern):
                try:
                    with open(f, "rb") as lines:
                        if in_a_call(lines, text.encode()):
                            return True
                except OSError:
                    return True
        return False

    def named_in_memory(self, text):
        """The first Claude memory file that names text, or that cannot be read."""
        for f in claude_dir().glob("projects/*/memory/*.md"):
            try:
                if text.casefold() in f.read_text(errors="replace").casefold():
                    return f
            except OSError:
                return f
        return None


def in_a_call(lines, text):
    """Whether a tool call in these chat lines holds text."""
    return any(text in line and b'"tool_use"' in line for line in lines)


def marked_above(path):
    """A .sweep-keep file in path or in a folder above it."""
    p = Path(os.path.realpath(path))
    return any((q / ".sweep-keep").exists() for q in (p, *p.parents))


def marked(path):
    """A .sweep-keep file in path, in anything under it, or in a folder above it."""
    return marked_above(path) or (os.path.isdir(path) and bool(find(os.path.realpath(path), {".sweep-keep"})))


def trash_tool():
    """The command that moves files to the Trash, or [] when this machine has none. Nothing is ever deleted instead."""
    if os.access(TRASH, os.X_OK):
        return [TRASH]
    if sys.platform.startswith("linux"):
        for name, *rest in (("gio", "trash"), ("trash-put",)):
            if shutil.which(name):
                return [name, *rest]
    return []


def trash(paths):
    """Move paths to the Trash. Returns the ones still there."""
    paths, tool = [str(p) for p in paths], trash_tool()
    for i in range(0, len(paths) if tool else 0, 200):
        run(*tool, *paths[i:i + 200], timeout=600)
    return [p for p in paths if os.path.lexists(p)]


def write_private(path, text):
    """Write a file only this user can read, all at once."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")  # two sessions may write at once; mkstemp makes it private
    with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as f:
        f.write(text)
    os.replace(tmp, path)


# The scan, pick, prove again, act contract both scripts share

def item(group, identity, verdict, title, why, **more):
    """One thing that could be cleaned. The id comes from what it is, so a later scan cannot give it to something else."""
    key = hashlib.sha256(f"{group}|{identity}".encode("utf-8", "replace")).hexdigest()[:7]
    return dict(id=group[0] + key, group=group, verdict=verdict, title=plain(title), why=[plain(w) for w in why], bytes=more.pop("bytes", 0), **more)


def judge(hard, soft, proof):
    """(verdict, reasons): hard reasons win, then soft ones, and only proof with neither is safe."""
    return ("keep", hard) if hard else ("ask", soft) if soft else ("safe", proof)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def plan_file(folder):
    """Each session has its own plan, so one session's scan can never change what another session's "all the safe ones" means."""
    who = re.sub(r"[^\w-]", "", os.environ.get("CLAUDE_CODE_SESSION_ID", "")) or "terminal"
    return Path(folder) / "plans" / f"{who}.json"


def save_plan(path, plan):
    for old in path.parent.glob("*.json"):
        if time.time() - old.stat().st_mtime > DAY:
            old.unlink()  # our own file, useless after PLAN_HOURS
    write_private(path, json.dumps({**plan, "made": time.time()}))


def load_plan(path):
    """The last scan, if the owner can still remember what it showed."""
    plan = read_json(path, None)
    return plan if plan and 0 <= time.time() - plan["made"] < PLAN_HOURS * 3600 else None


def pick(plan, ids):
    """({id: item} for what the owner picked, the first id nobody showed them). GROUP:safe means the safe ones that were printed,
    not whatever is safe by now or was cut from the list."""
    known, picked = {i["id"]: i for i in plan["items"]}, {}
    for token in ids:
        group, _, verdict = token.partition(":")
        if verdict == "safe" and any(i["group"] == group for i in known.values()):
            picked.update({k: i for k, i in known.items() if i["group"] == group and i["verdict"] == "safe" and k in plan["shown"]})
        elif token in known:
            picked[token] = known[token]
        else:
            return {}, token
    return picked, None


def objection(was, now, unchecked=()):
    """Why a picked item must be left alone after all, or ''. was is what the owner saw, now is a fresh look."""
    if was["verdict"] == "keep":
        return "refused: " + "; ".join(was["why"])
    if not now:
        return "could not be checked again: " + "; ".join(unchecked) if unchecked else "already gone, or no longer the same thing"
    if now["verdict"] == "keep":
        return "refused: " + "; ".join(now["why"])
    if now.get("mark") != was.get("mark"):
        return "left alone, something in it changed since the scan"
    if now["verdict"] == "ask" and set(reason_kinds(now)) - set(reason_kinds(was)):
        return "left alone, something new since the scan: " + "; ".join(now["why"])
    return ""


def reason_kinds(it):
    """Reasons without their numbers, so "47 hours ago" turning into "2 days ago" does not look like news."""
    return [re.sub(r"[\d.]+(?: (?:minutes|hours|days))?", "#", w) for w in it["why"]] if it["verdict"] == "ask" else []


def record(path, entry):
    """A log of what was cleaned and why, for the day someone asks where a thing went. Keeps the last 500."""
    try:
        lines = path.read_text().splitlines()[-499:]
    except OSError:
        lines = []
    write_private(path, "\n".join([*lines, json.dumps(entry)]) + "\n")


# Where Claude has worked

def worked_in():
    """Folders Claude has worked in, read from the chats themselves (project folder names cannot be turned back into paths)."""
    out = []
    for project in (claude_dir() / "projects").glob("*"):
        newest = sorted(project.glob("*.jsonl"), key=lambda f: f.stat().st_mtime if f.exists() else 0)[-3:]
        for f in reversed(newest):
            try:
                with open(f, errors="replace") as lines:
                    folder = next((m[1] for _, line in zip(range(400), lines) if (m := re.search(r'"cwd":"((?:[^"\\]|\\.)*)"', line))), None)
            except OSError:
                continue
            if folder:
                out.append(json.loads(f'"{folder}"'))
                break
    return out
