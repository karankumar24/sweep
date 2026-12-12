"""What must not be touched, and why. Every sweep and declutter script asks this module before it offers or removes anything.

The same file ships in both skills (github.com/karankumar24/sweep and /declutter); CI fails when the copies differ.

Two kinds of reason:
  hard  the thing is in use, protected, or holds work. Nothing overrides it.
  soft  nothing proves it is needed, but proof that it is not is incomplete. The owner decides.
A check that could not run is a hard reason: an unmeasured thing is not a free thing.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import unicodedata

DAY = 86400
PLAN_HOURS = 2  # a picked id is only good while the owner can still remember what they saw
TRASH = "/usr/bin/trash"  # ships with macOS 15 and later
# A running Claude Code, matched on the executable, never on arguments: ".../MacOS/claude ..." or "claude ...".
CLAUDE_EXE = re.compile(r"^(?:/(?:[^ ]| (?!-))*?/MacOS/claude(?=\s|$)|(?:\S*/)?claude(?=\s|$))")
SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def home():
    return Path.home()


def claude_dir():
    """Claude Code's config folder."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or home() / ".claude").expanduser()


def run(*args, env=None, timeout=60):
    """(stdout, ok). ok is False when the command could not run or failed, so callers can tell "nothing" from "unknown"."""
    try:
        r = subprocess.run([str(a) for a in args], text=True, errors="replace", capture_output=True, timeout=timeout,
                           env={**{k: v for k, v in os.environ.items() if k != "LC_ALL"}, "LC_TIME": "C", "LC_NUMERIC": "C", **(env or {})})
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "", False
    return r.stdout, r.returncode == 0


def git(repo, *args, env=None):
    """git that takes no optional locks, so it never gets in the way of a session committing in the same repo."""
    out, ok = run("git", "--no-optional-locks", "-C", repo, *args, env=env)
    return out.strip("\n"), ok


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


def ago(seconds):
    for unit, scale in (("days", DAY), ("hours", 3600)):
        if seconds >= 2 * scale:
            return f"{seconds / scale:.0f} {unit}"
    return f"{max(seconds, 0) / 60:.0f} minutes"


class Guard:
    """One look at the machine: what is running, what is declared off limits, what live sessions talk about."""

    def __init__(self, self_id=None):
        self.self_id = self_id if self_id is not None else os.environ.get("CLAUDE_CODE_SESSION_ID", "")
        self.now = time.time()
        self.unchecked = []  # what could not be looked at, in words, for the report
        self.cwds, self.cwds_ok = self._cwds()
        if not self.cwds_ok:
            self.unchecked.append("which folders running programs are working in (lsof failed)")
        self.live, self.unrecorded = self._live()
        self.keeps = self._keeps()

    # What is running

    def _cwds(self):
        """{pid: working folder} of this user's processes."""
        if sys.platform.startswith("linux"):
            found = {}
            for p in Path("/proc").glob("[0-9]*"):
                try:
                    found[int(p.name)] = os.readlink(p / "cwd")
                except OSError:
                    continue  # someone else's process
            return found, os.getpid() in found
        out, _ = run("lsof", "-a", "-d", "cwd", "-Fpn", "-u", str(os.getuid()))
        found, pid = {}, None
        for line in out.splitlines():
            if line[:1] == "p" and line[1:].isdigit():
                pid = int(line[1:])
            elif line[:1] == "n" and pid is not None:
                found[pid] = line[1:]
        return found, os.getpid() in found  # lsof exits 1 for many harmless reasons; seeing ourselves is the real test

    def _live(self):
        """Live sessions as {session id: folder}, and folders of running Claudes that left no session record."""
        out, ok = run("ps", "-axwwo", "pid=,command=")
        claudes = {}
        for line in out.splitlines():
            pid, _, command = line.strip().partition(" ")
            if pid.isdigit() and CLAUDE_EXE.match(command.strip()):
                claudes[int(pid)] = command
        if not ok:
            self.unchecked.append("which Claude sessions are running (ps failed)")
        live, recorded = {}, set()
        for f in (claude_dir() / "sessions").glob("*.json"):
            try:
                d = json.loads(f.read_text())
                pid, sid = int(d["pid"]), d["sessionId"]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if pid in claudes or not ok:  # a record whose pid now belongs to another program is a dead session
                live[sid] = d.get("cwd") or ""
                recorded.add(pid)
        if self.self_id:
            live.setdefault(self.self_id, os.getcwd())
        return live, [self.cwds.get(p, "") for p in claudes if p not in recorded]

    # What is off limits

    def _keeps(self):
        """Lines of ~/.claude/sweep/keep/*.txt: "path /abs", "nomove /abs", "port 5266", "pid 1234". # starts a comment."""
        out = []
        for f in sorted((claude_dir() / "sweep/keep").glob("*.txt")):
            try:
                lines = f.read_text().splitlines()
            except (OSError, UnicodeDecodeError):
                self.unchecked.append(f"the keep list {short(f)} (unreadable)")
                continue
            for line in lines:
                kind, _, value = line.split("#", 1)[0].strip().partition(" ")
                value = value.strip()
                if kind in ("path", "nomove") and value:
                    out.append((kind, os.path.realpath(os.path.expanduser(value)), f.name))
                elif kind in ("port", "pid") and value.isdigit():
                    out.append((kind, int(value), f.name))
                elif kind:
                    self.unchecked.append(f"a line in {f.name} that sweep does not understand: {line.strip()[:60]}")
        return out

    def kept(self, kind):
        return [value for k, value, _ in self.keeps if k == kind]

    def stale_keeps(self):
        """Keep lines about paths that are gone. A missing "nomove" folder means a project has moved."""
        return [(kind, value, name) for kind, value, name in self.keeps if kind in ("path", "nomove") and not os.path.lexists(value)]

    def holds(self, path):
        """Hard reasons to leave path alone."""
        why = []
        if any(inside(path, k) or inside(k, path) for k in self.kept("path")):
            why.append("on the keep list")
        if any(inside(k, path) for k in self.kept("nomove")):
            why.append("a project folder that must stay where it is")
        if marked(path):
            why.append("marked with .sweep-keep")
        if not self.cwds_ok:
            why.append("could not check whether a program is working in it")
        pid = next((p for p, c in self.cwds.items() if inside(c, path)), None)
        if pid:
            why.append(f"a running program (pid {pid}) is working in it")
        if any(c and inside(c, path) for c in (*self.live.values(), *self.unrecorded)):
            why.append("a running session is working in it")
        real = os.path.realpath(path)
        if inside(home(), real) or inside(os.getcwd(), real) or real == os.sep:
            why.append("holds your home folder or this session's folder")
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

    def named_in_chats(self, needles, days=3):
        """{key: (named in a live session, named in a recent one)} for needles {key: text}."""
        found = {k: [False, False] for k in needles}
        coded = {k: v.encode() for k, v in needles.items()}
        for _, live, f in self.chats(days) if needles else ():
            try:
                data = f.read_bytes()
            except OSError:
                data = None  # unreadable proves nothing, so it counts as naming everything
            for k, v in coded.items():
                if data is None or v in data:
                    found[k][0 if live else 1] = True
        return found

    def named_in_memory(self, text):
        """The first Claude memory file that names text."""
        for f in claude_dir().glob("projects/*/memory/*.md"):
            try:
                if text in f.read_text(errors="replace"):
                    return f
            except OSError:
                continue
        return None


def marked(path):
    """A .sweep-keep file in path, in anything under it, or in a folder above it."""
    p = Path(os.path.realpath(path))
    if any((q / ".sweep-keep").exists() for q in (p, *p.parents)):
        return True
    return p.is_dir() and bool(find(p, {".sweep-keep"}))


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
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)


# The scan, pick, prove again, act contract both scripts share

def item(group, identity, verdict, title, why, **more):
    """One thing that could be cleaned. The id comes from what it is, so a later scan cannot give it to something else."""
    key = hashlib.sha256(f"{group}|{identity}".encode()).hexdigest()[:7]
    return dict(id=group[0] + key, group=group, verdict=verdict, title=title, why=list(why), bytes=more.pop("bytes", 0), **more)


def judge(hard, soft, proof):
    """(verdict, reasons): hard reasons win, then soft ones, and only proof with neither is safe."""
    return ("keep", hard) if hard else ("ask", soft) if soft else ("safe", proof)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def load_plan(path):
    """The last scan, if the owner can still remember what it showed."""
    plan = read_json(path, None)
    return plan if plan and 0 <= time.time() - plan["made"] < PLAN_HOURS * 3600 else None


def pick(plan, ids):
    """({id: item} for what the owner picked, the first id nobody showed them). GROUP:safe means the safe ones they were shown,
    not whatever is safe by now."""
    known, picked = {i["id"]: i for i in plan["items"]}, {}
    for token in ids:
        group, _, verdict = token.partition(":")
        if verdict == "safe" and any(i["group"] == group for i in known.values()):
            picked.update({k: i for k, i in known.items() if i["group"] == group and i["verdict"] == "safe"})
        elif token in known:
            picked[token] = known[token]
        else:
            return {}, token
    return picked, None


def objection(was, now):
    """Why a picked item must be left alone after all, or ''. was is what the owner saw, now is a fresh look."""
    if not now:
        return "already gone, or changed since the scan"
    if now["verdict"] == "keep":
        return "refused: " + "; ".join(now["why"])
    if now["verdict"] == "ask" and set(reason_kinds(now)) - set(reason_kinds(was)):
        return "left alone, something new since the scan: " + "; ".join(now["why"])
    return ""


def reason_kinds(it):
    """Reasons without their numbers, so "changed 3 hours ago" turning into 4 does not look like news."""
    return [re.sub(r"[\d.]+", "#", w) for w in it["why"]] if it["verdict"] == "ask" else []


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
