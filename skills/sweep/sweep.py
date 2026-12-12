#!/usr/bin/env python3
"""sweep: find what coding agents left running or piled up on this Mac, and clean exactly what the owner picked.

  sweep.py scan  [--mine DIR] [--days N] [--all] [--json]   look, change nothing, save a plan
  sweep.py clean ID...        [--no-archive]                re-prove each picked item, then clean it
  sweep.py stop  ID                                         stop one program a running session started (it may need it)
  sweep.py restore ID_OR_WORDS                              put archived chats back
  sweep.py keep  path|nomove|port VALUE                     never touch this again
  sweep.py hide  ID...                                      stop showing a "Worth knowing" line
  sweep.py remind                                           one line for a SessionStart hook

Every item gets a verdict: "safe" (proved unused), "ask" (a reason to hesitate), or "keep" (in use or protected; clean refuses).
"""
import argparse
import glob
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))  # python3 -I leaves the script's own folder out
import guard  # noqa: E402
from guard import DAY, Guard, ago, claude_dir, git, home, inside, run, short, size, trash, tree, write_private  # noqa: E402

PLAN_HOURS = 2        # a picked id is only good while the owner can still remember what they saw
OLD_PROCESS = 24      # hours; a younger orphan may be about to be picked up again
QUIET_SCRATCH = 3     # days without a change before scratch counts as finished
MIN_CHAT_DAYS = 7     # chats younger than this are never offered
BIG_CACHE = 1e9       # bytes; smaller caches are not worth a line
GROUPS = dict(processes="Running", worktrees="Worktrees", scratch="Session scratch", chats="Old chats")

DEV = re.compile(
    r"(?:\b(?:npm|pnpm|yarn|bun|npx)(?:\s+exec)?\s+(?:run\s+)?(?:dev|start|preview|vite)\b"
    r"|\b(?:vite|next|astro|nuxt)\s+(?:dev|start|preview)\b|node_modules/\.bin/(?:vite|next|astro|nuxt)\b|\bnext-server\b"
    r"|\besbuild\b.*--service\b|\btsc\s+--watch\b|\bvitest\b|\bturbo\b"
    r"|\bpython(?:3(?:\.\d+)?)?\s+-m\s+http\.server\b|\bplaywright\b|chrome-headless-shell\b|Google Chrome for Testing\b)", re.I)
CODEX = re.compile(r"app-server-broker\.mjs\s+serve\b|\bcodex\s+app-server\b|codex-code-mode-host\b|codex-companion\.mjs\s+task-worker\b")
BLENDER = re.compile(r"/blender(?:\.app/Contents/MacOS/blender)?\s(?:.*\s)?(?:-b|--background)(?:\s|$)", re.I)  # not the open app
AWAKE = re.compile(r"^(?:/usr/bin/)?caffeinate\b")
SYSTEM = ("/System/", "/usr/libexec/", "/usr/sbin/", "/Applications/", "/Library/")
SHELL_CALL = "/shell-snapshots/"  # the shell that wraps one Bash call of a Claude session
CLAUDE_APP = re.compile(r"Claude\.app/Contents/(?:MacOS|Helpers|Frameworks)/")


def item(group, identity, verdict, title, why, **more):
    """One thing that could be cleaned. The id comes from what it is, so a later scan cannot give it to something else."""
    key = hashlib.sha256(f"{group}|{identity}".encode()).hexdigest()[:7]
    return dict(id=group[0] + key, group=group, verdict=verdict, title=title, why=list(why), bytes=more.pop("bytes", 0), **more)


def judge(hard, soft, proof):
    """(verdict, reasons): hard reasons win, then soft ones, and only proof with neither is safe."""
    return ("keep", hard) if hard else ("ask", soft) if soft else ("safe", proof)


# ---------------------------------------------------------------- processes

def processes_now(pid=None):
    """{pid: dict(ppid, age, cpu, rss, start, command)} from ps. start plus pid identifies a process; pids get reused."""
    which = ("-p", pid) if pid else ("-ax",)
    out, _ = run("ps", "-wwo", "pid=,ppid=,uid=,etime=,%cpu=,rss=,lstart=,command=", *which)
    table = {}
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s+([\d.,]+)\s+(\d+)\s+(\S+\s+\S+\s+\d+\s+[\d:]+\s+\d+)\s+(.*)", line)
        if m:
            table[int(m[1])] = dict(ppid=int(m[2]), uid=int(m[3]), age=seconds(m[4]), cpu=float(m[5].replace(",", ".")),
                                    rss=int(m[6]) * 1024, start=" ".join(m[7].split()), command=m[8])
    return table


def seconds(etime):
    """ps etime, [[dd-]hh:]mm:ss, in seconds."""
    days, dash, rest = etime.rpartition("-")
    total = 0
    for part in rest.split(":"):
        total = total * 60 + int(part)
    return total + (int(days) * DAY if dash else 0)


def known_kind(command):
    """A kind of process agents start and leave behind. Programs of macOS and installed apps never match."""
    if BLENDER.search(command) or AWAKE.search(command):
        return True
    if command.startswith(SYSTEM) and not re.search(r"/Python3?\.framework/", command):  # the Mac's own python3 lives in /Library
        return False
    return not CLAUDE_APP.search(command) and bool(DEV.search(command) or CODEX.search(command))


def family(root, table):
    """root and everything it started, children first."""
    kids = {}
    for pid, p in table.items():
        kids.setdefault(p["ppid"], []).append(pid)
    out = []

    def visit(pid):
        for kid in kids.get(pid, []):
            visit(kid)
        out.append(pid)
    visit(root)
    return out


def ancestors(pid, table):
    out, pid = [], table.get(pid, {}).get("ppid", 0)
    while pid > 1 and pid in table and pid not in out:
        out.append(pid)
        pid = table[pid]["ppid"]
    return out


def starters():
    """{pid: pid of the Claude session that started it}, from CLAUDE_PID, which Claude Code gives everything it runs."""
    out, _ = run("ps", "-axwwE", "-o", "pid=,command=", "-U", os.getuid())
    found = {}
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)\s.*\bCLAUDE_PID=(\d+)", line)
        if m:
            found[int(m[1])] = int(m[2])
    return found


def sockets(state):
    """lsof's TCP sockets in state as (pid, address), and whether it could look."""
    try:
        r = subprocess.run(("lsof", "-nP", "-iTCP", f"-sTCP:{state}", "-Fpn"), text=True, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return [], False
    out, pid = [], None
    for line in r.stdout.splitlines():
        if line[:1] == "p" and line[1:].isdigit():
            pid = int(line[1:])
        elif line[:1] == "n" and pid is not None:
            out.append((pid, line[1:]))
    return out, r.returncode == 0 or not r.stderr.strip()  # exit 1 with a quiet stderr only means nothing matched


def is_claude(command):
    return bool(guard.CLAUDE_EXE.match(command) or CLAUDE_APP.search(command))


def process_name(command, ports):
    names = (("app-server-broker", "Codex broker"), ("codex-companion", "Codex worker"), ("codex", "Codex"), ("next", "next"),
             ("vite", "vite"), ("astro", "astro"), ("nuxt", "nuxt"), ("esbuild", "esbuild"), ("vitest", "vitest"), ("tsc", "tsc"),
             ("turbo", "turbo"), ("http.server", "python http.server"), ("headless", "headless Chrome"),
             ("chrome for testing", "test Chrome"), ("playwright", "playwright"), ("caffeinate", "caffeinate (keeps the Mac awake)"))
    low = command.lower()
    name = "background Blender" if BLENDER.search(command) else next((label for key, label in names if key in low), "")
    if not name or not known_kind(command):
        name = os.path.basename(command.split(None, 1)[0]) if command.strip() else "?"
    return name + "".join(f" :{p}" for p in ports)


def find_processes(g, table=None, listening=None, clients=None, owners=None):
    """Trees that lost their parent, and dev servers still running under one. Arguments are for tests."""
    table = processes_now() if table is None else table
    listen, listen_ok = sockets("LISTEN") if listening is None else listening
    talk, talk_ok = sockets("ESTABLISHED") if clients is None else clients
    owners = starters() if owners is None else owners
    if not (listen_ok and talk_ok):
        g.unchecked.append("which ports are open or in use (lsof failed)")
    if not table:
        g.unchecked.append("which programs are running (ps failed)")
    ports = {}
    for pid, address in listen:
        ports.setdefault(pid, set()).add(address.rsplit(":", 1)[-1])
    mine, me = {os.getpid(), *ancestors(os.getpid(), table)}, os.getuid()
    out, seen = [], set()
    for root in sorted(table):
        p = table[root]
        if root in seen or root in mine or p["uid"] != me or is_claude(p["command"]):
            continue
        members = family(root, table)
        kind = known_kind(p["command"]) or (SHELL_CALL in p["command"] and any(known_kind(table[m]["command"]) for m in members))
        orphan = p["ppid"] == 1
        open_ports = sorted({x for m in members for x in ports.get(m, ())}, key=int)
        starter = owners.get(root)
        starter_runs = starter in table and is_claude(table[starter]["command"])
        if orphan:
            # Unknown kinds are worth a line only when an ended session started them, or they hold a port.
            if not kind and not (starter and not starter_runs) and not (open_ports and not p["command"].startswith(SYSTEM)):
                continue
        else:
            parent = table.get(p["ppid"], {}).get("command", "")
            if not kind or SHELL_CALL in p["command"] or (known_kind(parent) and SHELL_CALL not in parent):
                continue  # show the top of a dev server's tree once
        seen.update(members)
        if set(members) & mine:
            continue
        outside = sorted({pid for pid, a in talk if "->" in a and a.rsplit(":", 1)[-1] in open_ports and pid not in members})
        out.append(process_item(g, table, root, members, kind, orphan, open_ports, starter, starter_runs, outside,
                                listen_ok and talk_ok))
    return out


def process_item(g, table, root, members, kind, orphan, open_ports, starter, starter_runs, outside, sockets_ok):
    p, hard, soft = table[root], [], []
    folders = [c for m in members if (c := g.cwds.get(m))]
    if set(members) & set(g.kept("pid")) or set(map(int, open_ports)) & set(g.kept("port")):
        hard.append("on the keep list")
    kept = next((k for k in g.kept("path") for c in folders if inside(c, k)), None)
    if kept:
        hard.append(f"works in {short(kept)}, which is on the keep list")
    holder = next((a for a in ancestors(root, table) if is_claude(table[a]["command"])), None)
    in_use = bool(holder or starter_runs)
    if in_use:
        hard.append("a running session started it")
    elif not orphan:
        soft.append(f"still running under {os.path.basename(table[p['ppid']]['command'].split()[0])} (pid {p['ppid']})")
    if outside:
        soft.append("something is connected to it: " + ", ".join(
            os.path.basename(table[c]["command"].split(None, 1)[0]) if c in table else f"pid {c}" for c in outside[:3]))
    broad = ("/", str(home()))  # a program started from here says nothing about which project it belongs to
    session = next((s for s in (*g.live.values(), *g.unrecorded) for c in folders
                    if s and (inside(c, s) or (c not in broad and inside(s, c)))), None)
    if session and not holder:
        soft.append(f"works in {short(session)}, where a session is running")
    if orphan and not starter:
        soft.append("no record of which session started it")
    if orphan and not kind:
        soft.append("not a kind of program sweep knows")
    if orphan and p["age"] < OLD_PROCESS * 3600:
        soft.append(f"only {p['age'] / 3600:.1f} hours old")
    if not sockets_ok:
        soft.append("could not check whether anything is connected to it")
    if not g.cwds_ok:
        soft.append("could not check which folder it works in")
    verdict, why = judge(hard, soft, ["the session that started it has ended", "nothing is connected to it"])
    where = f" in {short(g.cwds[root])}" if g.cwds.get(root) and g.cwds[root] != "/" else ""
    return item("processes", f"{root} {p['start']} {p['command']}", verdict,
                f"{process_name(p['command'], open_ports)}{where}", why, pid=root, command=p["command"][:200], in_use=in_use and len(hard) == 1,
                detail=f"pid {root}, {len(members)} process{'es' * (len(members) > 1)}, "
                       f"{size(sum(table[m]['rss'] for m in members))} of memory, up {ago(p['age'])}",
                members=[[m, table[m]["start"], table[m]["command"]] for m in members])


def same(member):
    pid, start, command = member
    now = processes_now(pid).get(pid)
    return bool(now and start and (now["start"], now["command"]) == (start, command))


def stop(members, grace=3.0):
    """SIGTERM, then SIGKILL for what ignored it. Before each signal the process must still be the one that was scanned."""
    if not all(same(m) for m in members):
        return "changed since the scan, left alone"
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for m in members:
            if same(m):
                try:
                    os.kill(m[0], sig)
                except (ProcessLookupError, PermissionError):
                    pass
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if not any(same(m) for m in members):
                return "stopped"
            time.sleep(0.1)
    return "would not stop"


# ---------------------------------------------------------------- git worktrees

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


def repos(g):
    """Main checkouts: where Claude worked, where sessions run, and the usual code folders to depth 3.
    SWEEP_SCAN_DIRS=dir:dir replaces the usual folders."""
    given = os.environ.get("SWEEP_SCAN_DIRS")
    bases = [Path(d).expanduser() for d in given.split(":") if d] if given else [home() / d for d in ("dev", "code", "projects", "src")]
    spots = [*worked_in(), *g.live.values(), *g.unrecorded]
    for base in bases:
        for root, dirs, _ in os.walk(base):
            if ".git" in dirs:
                spots.append(root)
            deep = len(Path(root).relative_to(base).parts) >= 3
            dirs[:] = [] if deep else [d for d in dirs if d not in ("node_modules", ".git")]
    found = {}
    for spot in spots:
        if spot and os.path.isdir(spot):
            common, ok = git(spot, "rev-parse", "--path-format=absolute", "--git-common-dir")
            if ok and os.path.basename(common) == ".git":
                found[os.path.realpath(os.path.dirname(common))] = None
    return list(found)


def already_in(repo, base, commit):
    """Whether base has everything commit has: as an ancestor, or because merging it would change nothing (squash merges).
    The trial merge writes its objects to a throwaway folder, so the repo is not changed."""
    if git(repo, "merge-base", "--is-ancestor", commit, base)[1]:
        return True
    common, _ = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with tempfile.TemporaryDirectory(prefix="sweep-") as scratch:
        merged, ok = git(repo, "merge-tree", "--write-tree", base, commit,
                         env=dict(GIT_OBJECT_DIRECTORY=scratch, GIT_ALTERNATE_OBJECT_DIRECTORIES=common + "/objects"))
    target, known = git(repo, "rev-parse", "--verify", "-q", base + "^{tree}")
    return ok and known and merged.splitlines()[:1] == [target]


def find_worktrees(g, found=None):
    out = []
    for repo in repos(g) if found is None else found:
        listing, ok = git(repo, "worktree", "list", "--porcelain")
        if not ok:
            g.unchecked.append(f"worktrees of {short(repo)} (git failed)")
            continue
        base, has_base = git(repo, "rev-parse", "--abbrev-ref", "origin/HEAD")
        base = base if has_base and base != "origin/HEAD" else ""
        for block in listing.split("\n\n")[1:]:  # the first is the main checkout
            fields = dict(line.partition(" ")[::2] for line in block.splitlines())
            path = fields.get("worktree", "")
            if path and "bare" not in fields and "prunable" not in fields:
                out.append(worktree_item(g, repo, path, fields, base))
    return out


def worktree_item(g, repo, path, fields, base):
    hard, soft = g.holds(path), []
    if "locked" in fields:
        hard.append("locked in git" + (f": {fields['locked']}" if fields["locked"] else ""))
    status, ok = git(path, "status", "--porcelain", "--untracked-files=all", "--ignored")
    if not ok:
        hard.append("git could not read its state")
    lines = status.splitlines()
    changed = [x for x in lines if not x.startswith("!! ")]
    if changed:
        hard.append(f"{len(changed)} uncommitted file{'s' * (len(changed) > 1)}")
    unpushed, ok = git(path, "rev-list", "--count", "HEAD", "--not", "--remotes")
    if not ok or unpushed != "0":
        hard.append(f"{unpushed or '?'} commits that exist only on this Mac")
    rebuilt = {"node_modules", ".next", "dist", "build", ".turbo", ".vite", ".cache", "coverage", ".DS_Store", "out", "__pycache__", ".venv"}
    private = sorted({x[3:].strip('"').rstrip("/") for x in lines if x.startswith("!! ")
                      and not rebuilt & set(x[3:].strip('"').rstrip("/").split("/"))})
    if private:
        soft.append("holds files git ignores, which would go with it: " + ", ".join(private[:4]) + (" …" if len(private) > 4 else ""))
    total, newest, _ = tree(path)
    if g.now - newest < 2 * DAY:
        soft.append(f"changed {ago(g.now - newest)} ago")
    branch = fields.get("branch", "").replace("refs/heads/", "") or "no branch"
    if not base:
        soft.append("cannot tell whether it is merged: the repo has no origin/HEAD")
    elif not hard and not already_in(path, base, "HEAD"):
        soft.append(f"pushed, but not merged into {base}")
    verdict, why = judge(hard, soft, [f"clean and pushed, and {base} already has all of it"])
    return item("worktrees", f"{os.path.realpath(path)} {fields.get('HEAD')}", verdict, f"{short(path)} [{branch}]", why,
                path=path, repo=repo, bytes=total)


def remove_worktree(it):
    """git refuses by itself when files are changed or untracked. The branch stays."""
    _, ok = git(it["repo"], "worktree", "remove", it["path"])
    return "removed, its branch stays" if ok and not os.path.lexists(it["path"]) else "git would not remove it"


# ---------------------------------------------------------------- session scratch

def scratch_root():
    return Path(os.environ.get("CLAUDE_CODE_TMPDIR") or "/private/tmp") / f"claude-{os.getuid()}"


def find_scratch(g, mine=None, root=None):
    """Temporary folders of sessions: <project>/<session id>/, and the desktop app's s/<number>/, where the number is not the
    session id, so its owner is found through the chats that name it."""
    root, out, numbered = root or scratch_root(), [], []
    if not root.is_dir():
        return out
    for top in sorted(root.iterdir()):
        if top.is_symlink() or not top.is_dir():
            continue
        for d in sorted(top.iterdir()) if os.access(top, os.R_OK) else ():
            if d.is_symlink() or not d.is_dir():
                continue
            if guard.SESSION_ID.fullmatch(d.name):
                out.append(scratch_item(g, d, d.name, mine))
            elif top.name == "s" and d.name.isdigit():
                numbered.append(d)
    named = g.named_in_chats({d: f"/s/{d.name}" for d in numbered}, QUIET_SCRATCH)
    born = [os.stat(f).st_birthtime for f in (claude_dir() / "sessions").glob("*.json")]
    for d in numbered:
        out.append(scratch_item(g, d, None, mine, *named[d], any(abs(os.stat(d).st_birthtime - b) < 300 for b in born)))
    return [x for x in out if x]


def scratch_item(g, d, sid, mine, live=False, recent=False, newborn=False):
    total, newest, blocked = tree(d)
    if not total:
        return None  # empty folders cost nothing
    own = bool(mine) and inside(mine, d)
    hard, soft = [w for w in g.holds(d) if not (own and "session" in w)], []
    if not own and (live or sid in g.live):
        hard.append("a running session uses it")
    elif not own and newborn:
        hard.append("made when a running session started")
    if not own and g.unrecorded and not sid:
        hard.append("a Claude is running that left no record of which folder is its own")
    if blocked:
        hard.append("parts of it cannot be read")
    for repo in (os.path.dirname(x) for x in guard.find(d, {".git"})):
        changed, ok = git(repo, "status", "--porcelain", "--untracked-files=all")
        unpushed, counted = git(repo, "rev-list", "--count", "--all", "--not", "--remotes")
        if not ok or changed or not counted or unpushed != "0":
            (soft if own else hard).append(f"a git repo inside has work that is nowhere else: {os.path.relpath(repo, d)}")
    chats = [f for f in glob.glob(str(claude_dir() / f"projects/*/{sid}.jsonl"))] if sid else []
    last = max([newest, *(os.path.getmtime(f) for f in chats)])
    if own:
        soft.append("this session's own files")
    elif recent or g.now - last < QUIET_SCRATCH * DAY:
        soft.append(f"its session was active {ago(g.now - last)} ago" if not recent else "a chat from the last 3 days names it")
    note = g.named_in_memory(d.name)
    if note:
        soft.append(f"Claude's memory names it ({note.name})")
    verdict, why = judge(hard, soft, [f"its session has ended and nothing changed for {ago(g.now - last)}"])
    biggest = sorted(((tree(e.path)[0], e.name) for e in os.scandir(d / "scratchpad")), reverse=True)[:3] if (d / "scratchpad").is_dir() else []
    where = "this session" if own else d.parent.name.replace("-", "/")[-40:] if sid else "desktop app session"
    return item("scratch", os.path.realpath(d), verdict, f"{where}: {d.name[:12]}", why, path=str(d), bytes=total, own=own,
                detail="mostly " + ", ".join(n for _, n in biggest) if biggest else "")


def clear_scratch(it):
    """A finished session's folder goes whole. This session keeps its folder and loses only what is in its scratchpad."""
    targets = [it["path"]]
    if it["own"]:
        pad = Path(it["path"]) / "scratchpad"
        targets = [str(p) for p in pad.iterdir()] if pad.is_dir() else []
    left = trash(targets)
    return "in the Trash" if not left else f"{len(left)} parts could not be moved"


# ---------------------------------------------------------------- old chats

def app_sessions():
    """{text of a desktop app session record: (title, archived)}. Opening a listed session needs its chat file."""
    out = {}
    for f in (home() / "Library/Application Support/Claude/claude-code-sessions").glob("*/*/*.json"):
        try:
            text = f.read_text(errors="replace")
            d = json.loads(text)
            if isinstance(d, dict) and d.get("sessionId"):
                out[text] = (d.get("title") or "untitled", bool(d.get("isArchived")))
        except (OSError, ValueError):
            continue
    return out


def find_chats(g, days=MIN_CHAT_DAYS):
    """Claude Code chats (<id>.jsonl with its <id>/ folder) and Codex rollouts, untouched for days. Memory is never included."""
    cutoff, records, out = g.now - max(days, MIN_CHAT_DAYS) * DAY, app_sessions(), []
    for f in sorted((claude_dir() / "projects").glob("*/*.jsonl")):
        if not guard.SESSION_ID.fullmatch(f.stem) or f.is_symlink():
            continue
        paths = [str(p) for p in (f, f.with_suffix("")) if p.exists()]
        sizes = [tree(p) for p in paths]
        newest = max(s[1] for s in sizes)
        if newest >= cutoff:
            continue
        hard, soft = ["its session is running"] if f.stem in g.live else [], []
        if any(inside(f, k) or inside(k, f) for k in g.kept("path")):
            hard.append("on the keep list")
        title, archived = next((v for text, v in records.items() if f.stem in text), (None, False))
        if title and not archived:
            hard.append("the app's sidebar still lists it")
        elif title:
            soft.append("in the app's Archived list, where it would open without its history")
        verdict, why = judge(hard, soft, [f"untouched for {ago(g.now - newest)}"])
        where = "no project" if "-scratch-workspaces-" in f.parent.name else f.parent.name.strip("-").split("-", 2)[-1]
        name = f"\"{title}\" in {where}" if title else where
        out.append(item("chats", f.stem, verdict, f"{name}, last used {time.strftime('%b %-d', time.localtime(newest))}", why, paths=paths,
                        sid=f.stem, project=f.parent.name, newest=newest, bytes=sum(s[0] for s in sizes)))
    codex = Path(os.environ.get("CODEX_HOME") or home() / ".codex") / "sessions"
    for f in sorted(codex.glob("**/rollout-*.jsonl")):
        st = f.lstat()
        if f.is_file() and not f.is_symlink() and st.st_mtime < cutoff:
            kept = any(inside(f, k) or inside(k, f) for k in g.kept("path"))
            out.append(item("chats", str(f), "keep" if kept else "safe", f"Codex {f.stem[8:27]}",
                            ["on the keep list" if kept else f"untouched for {ago(g.now - st.st_mtime)}"], paths=[str(f)], sid=f.stem,
                            project="codex", newest=st.st_mtime, bytes=st.st_blocks * 512))
    return out


def archive_dir():
    return home() / "Archives/claude-chats"


def files_under(paths):
    for p in paths:
        if os.path.isdir(p) and not os.path.islink(p):
            for d, _, names in os.walk(p):
                yield from (os.path.join(d, n) for n in names)
        else:
            yield p


def digest(stream):
    h = hashlib.sha256()
    with stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def stamp(path):
    try:
        st = os.lstat(path)
        return st.st_size, st.st_mtime_ns
    except OSError:
        return None


def pack(items):
    """Put the chats in one archive and compare every file in it with its original. Returns (archive, {changed file}) or raises."""
    folder = archive_dir()
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    names = [os.path.relpath(f, home()) for it in items for f in files_under(it["paths"])]
    if any(n.startswith("..") for n in names):
        raise RuntimeError("chats outside the home folder cannot be archived")
    if shutil.disk_usage(folder).free < sum(it["bytes"] for it in items) + 2e9:
        raise RuntimeError("not enough free disk for the archive")
    before = {n: stamp(home() / n) for n in names}
    base = folder / f"chats-{time.strftime('%Y-%m-%d-%H%M%S')}"
    n = 0
    while any(Path(f"{base}{f'-{n}' if n else ''}{ext}").exists() for ext in (".tgz", ".index.txt")):
        n += 1
    target = Path(f"{base}{f'-{n}' if n else ''}.tgz")
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for name in names:
            try:
                tar.add(home() / name, arcname=name, recursive=False)
            except FileNotFoundError:
                continue
    good = set()
    with tarfile.open(target, "r|gz") as tar:
        for m in tar:
            if m.isfile():
                try:
                    if digest(tar.extractfile(m)) == digest(open(home() / m.name, "rb")):
                        good.add(m.name)
                except OSError:
                    continue
    moved = {n for n in names if stamp(home() / n) != before[n]}
    bad = [n for n in names if n not in good and n not in moved and not os.path.islink(home() / n)]
    if bad:
        raise RuntimeError(f"{len(bad)} files in {short(target)} do not match their originals; nothing was removed")
    write_private(target.with_name(target.name.replace(".tgz", ".index.txt")), "session\tproject\tlast used\tsize\ttitle\n" + "".join(
        f"{it['sid']}\t{it['project']}\t{time.strftime('%Y-%m-%d', time.localtime(it['newest']))}\t{size(it['bytes'])}\t{it['title']}\n"
        for it in items))
    return target, moved


def retire_chats(items, archive):
    """{id: outcome}. Archive and verify first, unless the owner said no; then the originals go to the Trash."""
    target, moved = None, set()
    if archive:
        try:
            target, moved = pack(items)
        except (OSError, RuntimeError, tarfile.TarError, EOFError) as e:
            return {it["id"]: f"left alone: {e}" for it in items}
    live, out = Guard().live, {}
    for it in items:
        touched = any(os.path.relpath(f, home()) in moved for f in files_under(it["paths"]))
        if it["sid"] in live or touched or max(tree(p)[1] for p in it["paths"]) > it["newest"]:
            out[it["id"]] = "used since the scan, left alone"
        else:
            out[it["id"]] = "could not be moved" if trash(it["paths"]) else f"archived in {short(target)}" if target else "in the Trash"
    return out


def restore(words):
    """Put archived chats back where they were. Files that exist are never overwritten."""
    wanted, done = words.lower(), []
    for archive in sorted(archive_dir().glob("*.tgz"), reverse=True):
        index = archive.with_name(archive.name[:-4] + ".index.txt")
        try:
            rows = [r for r in index.read_text(errors="replace").splitlines()[1:] if wanted in r.lower()]
        except OSError:
            continue
        ids = {m.group() for r in rows if (m := guard.SESSION_ID.search(r))}
        if not ids:
            continue
        with tarfile.open(archive) as tar:
            for m in tar:
                target = home() / m.name
                ok = (m.isfile() and any(i in m.name for i in ids) and not os.path.lexists(target)
                      and inside(target.parent, claude_dir() / "projects"))
                if ok:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with tar.extractfile(m) as src, open(target, "xb") as dst:
                        shutil.copyfileobj(src, dst)
                    os.utime(target, (time.time(), m.mtime))
                    done.append(m.name)
    sessions = sorted({m.group() for n in done if (m := guard.SESSION_ID.search(n))})
    print(f"restored {len(sessions)} chats ({len(done)} files): {', '.join(sessions)}" if done else
          "nothing restored: no archived chat matches, or it is already back")
    return 0 if done else 1


# ---------------------------------------------------------------- worth knowing (read only)

def notes(g, found_repos, table=None):
    """Things agents leave that nobody thinks to look for. Nothing here is ever cleaned by sweep; each says what to do."""
    out = []

    def note(key, text):
        out.append(dict(id="n" + hashlib.sha256(key.encode()).hexdigest()[:7], text=text))

    for repo in found_repos:
        if any(c and inside(c, repo) for c in (*g.live.values(), *g.unrecorded)):
            continue  # someone is on it
        changed, _ = git(repo, "status", "--porcelain")
        unpushed, _ = git(repo, "rev-list", "--count", "--branches", "--not", "--remotes")
        stashes, _ = git(repo, "stash", "list")
        remote, _ = git(repo, "remote")
        parts = [f"{n} {what}" for n, what in ((len(changed.splitlines()), "uncommitted files"),
                 (int(unpushed or 0) if remote else 0, "unpushed commits"), (len(stashes.splitlines()), "stashes")) if n]
        if not remote and git(repo, "rev-parse", "-q", "--verify", "HEAD")[1]:
            parts.append("no remote at all")
        if parts:
            note(f"work {repo} {parts}", f"Work that exists only on this Mac: {short(repo)} has {', '.join(parts)}.")

    table = processes_now() if table is None else table
    for pid, address in sorted(set(sockets("LISTEN")[0])):
        if address.startswith("*:") and pid in table and known_kind(table[pid]["command"]):
            note(f"open {address} {g.cwds.get(pid)}", f"Other devices on your network can open {process_name(table[pid]['command'], [address[2:]])} "
                 f"({short(g.cwds.get(pid, '?'))}). Start it with a localhost host option if that is not intended.")

    commands = "\n".join(p["command"] for p in table.values())
    for name, path, tool, how in (
            ("uv", "~/.cache/uv", "uv", "uv cache prune"), ("npm", "~/.npm/_cacache", "npm", "npm cache clean --force"),
            ("pnpm", "~/Library/pnpm", "pnpm", "pnpm store prune"), ("pip", "~/Library/Caches/pip", "pip3", "pip3 cache purge"),
            ("Playwright browsers", "~/Library/Caches/ms-playwright", "npx", "npx playwright uninstall --all"),
            ("Homebrew", "~/Library/Caches/Homebrew", "brew", "brew cleanup"),
            ("Hugging Face", "~/.cache/huggingface", "hf", "hf cache prune")):
        folder = os.path.expanduser(path)
        total = tree(folder)[0] if os.path.isdir(folder) else 0
        if total >= BIG_CACHE:
            advice = (f"Running programs use it, so wait until they are closed, then `{how}`" if folder + "/" in commands else
                      f"`{how}` trims it; it refills when needed" if shutil.which(tool) else
                      f"The tool itself ({tool}) is not installed any more, so nothing maintains it")
            note(f"cache {name} {total // 5e8}", f"{name} cache: {size(total)} in {path}. {advice}.")

    for folder in dict.fromkeys(worked_in()):
        if not os.path.isdir(folder) and "/scratch-workspaces/" not in folder:
            note(f"gone {folder}", f"{short(folder)} is gone, but Claude chats and memory still point to it. If you moved it, "
                 "sessions there will not open until it is back.")

    for f in (home() / "Library/LaunchAgents").glob("*.plist"):
        try:
            with open(f, "rb") as fh:
                job = plistlib.load(fh)
            program = job.get("Program") or (job.get("ProgramArguments") or [""])[0]
        except (OSError, ValueError, plistlib.InvalidFileException, AttributeError):
            continue
        if program.startswith("/") and (not os.path.exists(program) or program.startswith(("/tmp/", "/private/tmp/"))):
            note(f"login {f.name}", f"Starts at login but its program is {'temporary' if os.path.exists(program) else 'gone'}: "
                 f"{short(f)} runs {program}.")

    for f in (claude_dir() / "plugins/data/codex-openai-codex/state").glob("*/jobs/*.json"):
        try:
            job, quiet = json.loads(f.read_text()), g.now - f.stat().st_mtime
            if job.get("status") in ("queued", "running") and quiet > 3600 and job.get("sessionId") not in g.live:
                note(f"codex {job.get('id')}", f"A Codex job still says \"{job['status']}\" after {ago(quiet)} of silence: "
                     f"{(job.get('summary') or 'no summary')[:60]}. `/codex:cancel {job.get('id')}` clears it.")
        except (OSError, ValueError, AttributeError):
            continue

    for kind, value, name in g.stale_keeps():
        note(f"keep {value}", f"{short(value)} is on your keep list ({name}) but does not exist" +
             (". A project may have moved." if kind == "nomove" else ", so that line can go."))
    hidden = set(read_json(state("hidden.json"), []))
    return [n for n in out if n["id"] not in hidden]


# ---------------------------------------------------------------- plan, report, clean

def state(name):
    return claude_dir() / "sweep" / name


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def look(groups=tuple(GROUPS), mine=None, days=MIN_CHAT_DAYS, extra=False):
    """Run the collectors. One that breaks is reported as unchecked; it never looks like "nothing found"."""
    g, items, extras, found = Guard(), [], [], None
    jobs = dict(processes=lambda: find_processes(g), worktrees=lambda: find_worktrees(g, found), scratch=lambda: find_scratch(g, mine),
                chats=lambda: find_chats(g, days))
    if "worktrees" in groups or extra:
        found = repos(g)
    for name in groups:
        try:
            items += jobs[name]()
        except Exception as e:  # noqa: BLE001 - whatever went wrong, the owner must hear that this part was not checked
            g.unchecked.append(f"{GROUPS[name].lower()} ({type(e).__name__}: {e})")
    if extra:
        try:
            extras = notes(g, found)
        except Exception as e:  # noqa: BLE001
            g.unchecked.append(f"the \"worth knowing\" checks ({type(e).__name__}: {e})")
    return items, extras, list(dict.fromkeys(g.unchecked))


def scan(args):
    items, extras, unchecked = look(mine=args.mine, days=args.days, extra=True)
    items.sort(key=lambda i: (list(GROUPS).index(i["group"]), ("safe", "ask", "keep").index(i["verdict"]), -i["bytes"]))
    plan = dict(made=time.time(), mine=args.mine, days=args.days, items=items, notes=extras, unchecked=unchecked)
    write_private(state("plan.json"), json.dumps(plan))
    print(json.dumps(plan, indent=1) if args.json else report(plan, args.all))
    return 0


def report(plan, everything=False):
    lines, items = [], plan["items"]
    offered = [i for i in items if i["verdict"] != "keep"]
    safe = [i for i in offered if i["verdict"] == "safe"]
    lines.append(f"{len(safe)} safe to clean ({size(sum(i['bytes'] for i in safe))}), {len(offered) - len(safe)} to ask about "
                 f"({size(sum(i['bytes'] for i in offered if i['verdict'] == 'ask'))}). Free disk: {size(shutil.disk_usage(home()).free)}.")
    for group, title in GROUPS.items():
        rows = [i for i in offered if i["group"] == group]
        if not rows:
            continue
        lines += ["", f"{title}  (all safe ones: {group}:safe)" if sum(r["verdict"] == "safe" for r in rows) > 1 else title]
        shown, last = rows if everything else rows[:15], None
        for i in shown:
            lines.append(f"  {i['verdict']:<4}  {i['id']}  {size(i['bytes']) + '  ' if i['bytes'] else ''}{i['title']}")
            why = "; ".join(i["why"]) + (f" ({i['detail']})" if i.get("detail") else "")
            if why != last:  # a reason shared by a run of rows is printed once, under the first
                lines.append("        " + why)
            last = why
        if len(rows) > len(shown):
            rest = rows[len(shown):]
            lines.append(f"        and {len(rest)} smaller ones, {size(sum(i['bytes'] for i in rest))} (--all shows them)")
    busy = [i for i in items if i.get("in_use")]
    if busy:
        lines += ["", "In use by a running session (leave these, unless the owner names one: stop ID)"]
        lines += [f"  {i['id']}  {i['title']} ({i['detail']})" for i in busy]
    kept = [i for i in items if i["verdict"] == "keep" and not i.get("in_use")]
    if kept:
        lines += ["", f"Kept, not offered: {len(kept)} ({size(sum(i['bytes'] for i in kept))})"]
        if everything:
            lines += [f"  {GROUPS[i['group']].lower()}: {i['title']}: {'; '.join(i['why'])}" for i in kept]
        else:
            reasons = {}
            for i in kept:
                reasons[i["why"][0].split(":")[0]] = reasons.get(i["why"][0].split(":")[0], 0) + 1
            lines.append("  " + "; ".join(f"{n}× {why}" for why, n in sorted(reasons.items(), key=lambda x: -x[1])[:5]))
    if plan["notes"]:
        lines += ["", "Worth knowing (sweep never acts on these)"] + [f"  {n['id']}  {n['text']}" for n in plan["notes"]]
    if plan["unchecked"]:
        lines += ["", "COULD NOT CHECK (so nothing here may be called clean)"] + [f"  {u}" for u in plan["unchecked"]]
    if not offered and not plan["unchecked"]:
        lines += ["", "Nothing to clean."]
    return "\n".join(lines)


def clean(args):
    plan = read_json(state("plan.json"), None)
    if not plan or not 0 <= time.time() - plan["made"] < PLAN_HOURS * 3600:
        print(f"No scan from the last {PLAN_HOURS} hours. Run scan, show the owner what it found, then clean what they pick.", file=sys.stderr)
        return 2
    known, picked = {i["id"]: i for i in plan["items"]}, {}
    for token in args.ids:
        group, _, verdict = token.partition(":")
        if verdict == "safe" and group in GROUPS:  # exactly the safe ones the owner was shown, not whatever is safe by now
            picked.update({i: x for i, x in known.items() if x["group"] == group and x["verdict"] == "safe"})
        elif token in known:
            picked[token] = known[token]
        else:
            print(f"{token} is not in the last scan. Nothing was cleaned.", file=sys.stderr)
            return 2
    fresh, _, _ = look({i["group"]: None for i in picked.values()}, plan["mine"], plan["days"])
    fresh, done = {i["id"]: i for i in fresh}, {}
    chats = []
    for key, was in picked.items():
        now = fresh.get(key)
        news = sorted(set(reason_kinds(now)) - set(reason_kinds(was))) if now else []
        if not now:
            done[key] = "already gone, or changed since the scan"
        elif now["verdict"] == "keep" and not (args.do == "stop" and now.get("in_use")):
            done[key] = "refused: " + "; ".join(now["why"])
        elif now["verdict"] == "ask" and news:
            done[key] = "left alone, something new since the scan: " + "; ".join(now["why"])
        elif now["group"] == "chats":
            chats.append(now)
        elif now["group"] == "processes":
            done[key] = stop(now["members"])
        elif (holds := [] if now.get("own") else Guard().holds(now["path"])):
            done[key] = "refused: " + "; ".join(holds)
        elif now["group"] == "worktrees":
            done[key] = remove_worktree(now)
        else:
            done[key] = clear_scratch(now) if guard.can_trash() else "left alone: the Trash tool needs macOS 15 or later"
    if chats:
        done.update(retire_chats(chats, not args.no_archive) if guard.can_trash() else
                    {c["id"]: "left alone: the Trash tool needs macOS 15 or later" for c in chats})
    good = ("stopped", "removed", "in the Trash", "archived")
    freed = 0
    for key, outcome in done.items():
        worked = outcome.startswith(good)
        freed += picked[key]["bytes"] if worked else 0
        print(f"{'done' if worked else 'NOT DONE'}  {key}  {picked[key]['title']}: {outcome}")
        record(dict(when=time.strftime("%Y-%m-%d %H:%M:%S"), what=picked[key]["title"], group=picked[key]["group"],
                    path=picked[key].get("path") or picked[key].get("paths") or picked[key].get("command"), why=picked[key]["why"],
                    outcome=outcome))
    print(f"\n{sum(o.startswith(good) for o in done.values())} of {len(done)} done, {size(freed)}. "
          "Space comes back when the Trash is emptied.")
    return 0


def reason_kinds(it):
    """Reasons without their numbers, so "changed 3 hours ago" turning into 4 does not look like news."""
    return [re.sub(r"[\d.]+", "#", w) for w in it["why"]] if it["verdict"] == "ask" else []


def record(entry):
    """A log of what was cleaned and why, for the day someone asks where a thing went. Keeps the last 500."""
    path = state("log.jsonl")
    try:
        lines = path.read_text().splitlines()[-499:]
    except OSError:
        lines = []
    write_private(path, "\n".join([*lines, json.dumps(entry)]) + "\n")


def add_keep(kind, value):
    if kind == "port" and not value.isdigit():
        print("port needs a number", file=sys.stderr)
        return 2
    if kind != "port":
        value = os.path.realpath(os.path.expanduser(value))
        if not os.path.lexists(value):
            print(f"{value} does not exist, so it was not added", file=sys.stderr)
            return 2
    path = state("keep/never-touch.txt")
    text = path.read_text() if path.exists() else ""
    if f"{kind} {value}" not in text.splitlines():
        write_private(path, text.rstrip("\n") + ("\n" if text else "") + f"{kind} {value}\n")
    print(f"kept: {kind} {value} (in {short(path)})")
    return 0


def remind(opt_in):
    """For a SessionStart hook: one line from the last scan, and a fresh scan in the background. Never slows a session down."""
    if opt_in and os.environ.get("CLAUDE_PLUGIN_OPTION_REMIND", "").lower() not in ("1", "true", "yes", "on"):
        return 0
    plan = read_json(state("reminder.json"), dict(items=[], made=0))
    subprocess.Popen((sys.executable, "-I", os.path.realpath(__file__), "--write-cache"), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    safe = [i for i in plan["items"] if i["verdict"] == "safe"]
    if safe:
        command = "/sweep:sweep" if os.environ.get("CLAUDE_PLUGIN_ROOT") else "/sweep"
        line = f"sweep: {len(safe)} leftovers nobody needs, {size(sum(i['bytes'] for i in safe))} (last check). {command} cleans them up."
        print(json.dumps(dict(systemMessage=line, hookSpecificOutput=dict(hookEventName="SessionStart", additionalContext=(
            f"{line} Mention this to the user once; do not run {command} yourself.")))))
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    os.umask(0o077)  # plans and archives hold paths and whole chats
    if "--remind" in argv or "--write-cache" in argv:  # hooks installed with sweep 1
        argv = ["remind", *(a for a in argv if a in ("--opt-in", "--write-cache"))]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="do", required=True)
    p = sub.add_parser("scan")
    p.add_argument("--mine", help="this session's scratchpad folder, so its files can be offered too")
    p.add_argument("--days", type=float, default=MIN_CHAT_DAYS, help=f"offer chats untouched for this long (never under {MIN_CHAT_DAYS})")
    p.add_argument("--all", action="store_true", help="show every row, and everything that was kept")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("clean")
    p.add_argument("ids", nargs="+", metavar="ID", help="ids from the last scan, or GROUP:safe")
    p.add_argument("--no-archive", action="store_true", help="old chats go to the Trash without an archive")
    sub.add_parser("stop").add_argument("ids", nargs=1, metavar="ID")
    sub.add_parser("restore").add_argument("words", nargs="+")
    p = sub.add_parser("keep")
    p.add_argument("kind", choices=("path", "nomove", "port"))
    p.add_argument("value")
    sub.add_parser("hide").add_argument("ids", nargs="+")
    p = sub.add_parser("remind")
    p.add_argument("--opt-in", action="store_true")
    p.add_argument("--write-cache", action="store_true")
    args = ap.parse_args(argv)
    if sys.platform != "darwin":
        print("sweep works on macOS only", file=sys.stderr)
        return 2
    if args.do in ("scan", "clean", "stop") or getattr(args, "write_cache", False):
        os.nice(10)  # never compete with the owner's work
    if args.do == "scan":
        return scan(args)
    if args.do in ("clean", "stop"):
        args.no_archive = getattr(args, "no_archive", False)
        return clean(args)
    if args.do == "restore":
        return restore(" ".join(args.words))
    if args.do == "keep":
        return add_keep(args.kind, args.value)
    if args.do == "hide":
        write_private(state("hidden.json"), json.dumps(sorted({*read_json(state("hidden.json"), []), *args.ids})))
        return 0
    if args.write_cache:
        items, _, _ = look()
        write_private(state("reminder.json"), json.dumps(dict(made=time.time(), items=items)))
        return 0
    return remind(args.opt_in)


if __name__ == "__main__":
    sys.exit(main())
