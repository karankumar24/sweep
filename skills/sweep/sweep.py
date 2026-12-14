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
import gzip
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
import zlib

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))  # python3 -I leaves the script's own folder out
import guard  # noqa: E402
from guard import (  # noqa: E402
    DAY, PLAN_HOURS, SESSION_ID, Guard, ago, claude_dir, fingerprint, git, home, inside, item, judge, objection, plain, read_json, run,
    seconds, short, size, spellings, trash, tree, worked_in, write_private)

OLD_PROCESS = 24      # hours; a younger orphan may be about to be picked up again
QUIET_SCRATCH = 3     # days without a change before scratch counts as finished
MIN_CHAT_DAYS = 7     # chats younger than this are never offered
BUSY = 20             # percent of one CPU core; a program doing that much is doing something
BIG_CACHE = 1e9       # bytes; smaller caches are not worth a line
STALE_REMINDER = 3    # days; after that the startup reminder keeps quiet until it has looked again
GROUPS = dict(processes="Running", worktrees="Worktrees", scratch="Session scratch", chats="Old chats")

# Matched on the program or the script it runs, never on later arguments: "train.py --model sdxl-turbo" is not turbo.
ALONE = (r"vite|next|astro|nuxt|vitest|turbo|esbuild|playwright|webpack|parcel|storybook|http-server|live-server|nodemon"
         r"|@playwright/mcp|playwright-mcp|mcp-server-playwright")
TOOLS = ALONE + "|serve"  # "serve" alone could be anything, so it counts only from node_modules or a package runner
# A folder path as ps prints it, unquoted. A space belongs to it ("Application Support") unless a script ended or a new argument begins.
FOLDER = r"/(?:[^ ]|(?<!\.js)(?<!\.ts)(?<!\.py)(?<!\.sh)(?<!\.mjs)(?<!\.cjs) (?![-/~.]))*?"
# Repeats are limited, because an option may or may not take a value and trying every combination of 30 would never end.
NODE = (r"(?:\S*/)?(?:node|bun|deno)(?:\s+(?:(?:-r|-C|--require|--import|--loader|--experimental-loader|--conditions|--env-file|--title)\s+\S+"
        r"|-\S+)){0,6}\s+")
DEV = re.compile(
    r"^(?:" + NODE + r")?(?:" + FOLDER + r"/|\S*/)?(?:npm|pnpm|yarn|bun|bunx|npx)(?:(?:-cli)?\.[cm]?js)?"
    r"(?:\s+(?:(?:--prefix|--filter|--dir|--cwd|--workspace|workspace|-F|-C|-w)\s+\S+|exec|run|x|dlx|-\S+)){0,6}"
    r"\s+(?:dev|start|preview|" + TOOLS + r")(?=[\s:@]|$)"
    r"|^(?:" + NODE + r"|(?!/(?:usr/)?s?bin/))(?:" + FOLDER + r"/|\S*/)?node_modules/(?:\.bin/|@[\w.-]+/)?@?(?:" + TOOLS + r")(?=[\s/.]|$)"
    r"|^(?:\S*/)?(?:" + ALONE + r"|next-server)(?=\s|$)|^(?:\S*/)?(?:node\s+\S*/)?tsc(?:\.js)?\s(?:.*\s)?(?:--watch|-w)(?=\s|$)"
    r"|^(?:" + FOLDER + r"/|\S*/)?python[\d.]*\s+(?:-[^m\s]\S*\s+)*-m\s+http\.server(?=\s|$)"
    r"|^" + FOLDER + r"/ms-playwright/|^(?:\S*/)?chrome-headless-shell(?=\s|$)|^" + FOLDER + r"/Google Chrome for Testing(?=\s|$)", re.I)
CODEX = re.compile(r"^(?:\S*/)?(?:node\s+)?\S*(?:app-server-broker\.mjs\s+serve|codex-companion\.mjs\s+task-worker)\b|^(?:node\s+)?(?:\S*/)?codex\s+app-server\b"
                   r"|^(?:\S*/)?codex-code-mode-host\b")
BLENDER = re.compile(r"^(?:" + FOLDER + r"/)?blender(?:\.app/Contents/MacOS/blender)?\s(?:.*\s)?(?:-b|--background)(?:\s|$)", re.I)  # not the open app
AWAKE = re.compile(r"^(?:/usr/bin/)?caffeinate\b")
SYSTEM = ("/System/", "/usr/libexec/", "/usr/sbin/", "/Applications/", "/Library/")
SHELL_CALL = "/shell-snapshots/"  # the shell that wraps one Bash call of a Claude session
CLAUDE_APP = re.compile(r"Claude\.app/Contents/(?:MacOS|Helpers|Frameworks)/")


LOCAL = re.compile(r"^(?:127\.|\[::1\]|localhost\b|\[fe80:|\[::ffff:127\.)")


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


def known_kind(command):
    """A kind of process agents start and leave behind. Programs of macOS and installed apps never match."""
    command = command[:4000]
    if BLENDER.search(command) or AWAKE.search(command):
        return True
    if command.startswith(SYSTEM) and not re.search(r"/Python3?\.framework/", command):  # the Mac's own python3 lives in /Library
        return False
    return not CLAUDE_APP.search(command) and bool(DEV.search(command) or CODEX.search(command))


def paths_in(command):
    """Files and folders a command names that exist. ps prints them unquoted, so names with spaces are put back together."""
    out, words = [], command.split(" ")
    for i, word in enumerate(words[:60]):
        start = word[word.find("=") + 1:] if re.match(r"--?[\w-]+=/", word) else word
        if start.startswith("/"):
            tries = (" ".join([start, *words[i + 1:j]]) for j in range(min(len(words), i + 8), i, -1))
            out += [p for p in (next(filter(os.path.exists, tries), None),) if p]
    return out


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
    """{pid: (pid of the Claude that started it, its session id)}, from what Claude Code puts in the environment of everything it runs."""
    out, _ = run("ps", "-axwwE", "-o", "pid=,command=", "-U", os.getuid())
    found = {}
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)\s", line)
        who, sid = re.search(r"\sCLAUDE_PID=(\d+)", line), re.search(r"\sCLAUDE_CODE_SESSION_ID=(\S+)", line)
        if m and who:
            found[int(m[1])] = (int(who[1]), sid[1] if sid else "")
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
    return bool(guard.CLAUDE_EXE.match(command) or CLAUDE_APP.search(command.split(" -", 1)[0]))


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
        starter, session = owners.get(root, (None, ""))
        starter_runs = session in g.live or (starter in table and is_claude(table[starter]["command"]))  # resumed, or never left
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
        ends = [(pid, *(x.rsplit(":", 1)[-1] for x in a.split("->"))) for pid, a in talk if "->" in a]
        own_ends = {here for pid, here, _ in ends if pid in members}
        away = sorted({there for pid, here, there in ((pid, *a.split("->")) for pid, a in talk if "->" in a) if pid in members
                       and here.rsplit(":", 1)[-1] not in open_ports and not LOCAL.match(there)})
        outside = {pid for pid, _, there in ends if there in open_ports and pid not in members}  # programs of this user
        if any(pid in members and here in open_ports and there not in own_ends for pid, here, there in ends) and not outside:
            outside = {0}  # another device, or another user's program
        out.append(process_item(g, table, root, members, kind, orphan, open_ports, starter, starter_runs, sorted(outside),
                                listen_ok and talk_ok, away))
    return out


def process_item(g, table, root, members, kind, orphan, open_ports, starter, starter_runs, outside, sockets_ok, away=()):
    p, hard, soft = table[root], [], []
    folders = list(dict.fromkeys(c for m in members if (c := g.cwds.get(m))))
    folders += [f for f in dict.fromkeys(x for m in members for x in paths_in(table[m]["command"])) if f not in folders]  # it may serve one
    if not g.keeps_ok:
        hard.append("the keep list could not be read")
    if (g.kept("port") and not sockets_ok) or (g.kept("path") and not g.cwds_ok):
        hard.append("could not check it against the keep list")
    if set(members) & set(g.kept("pid")) or set(map(int, open_ports)) & set(g.kept("port")):
        hard.append("on the keep list")
    kept = next((k for k in g.kept("path") for c in (*folders, *(f for pid, f in g.opened if pid in members)) if inside(c, k)), None)
    if kept:
        hard.append(f"works in {short(kept)}, which is on the keep list")
    elif any(guard.marked_above(c) for c in folders):
        hard.append("works in a folder marked with .sweep-keep")
    if any(is_claude(table[m]["command"]) for m in members):
        hard.append("a Claude is running inside it")
    holder = next((a for a in ancestors(root, table) if is_claude(table[a]["command"])), None)
    in_use = bool(holder or starter_runs)
    if in_use:
        hard.append("a running session started it")
    elif not orphan:
        soft.append(f"still running under {os.path.basename(table[p['ppid']]['command'].split()[0])} (pid {p['ppid']})")
    if outside:
        soft.append("something is connected to it: " + ", ".join(
            os.path.basename(table[c]["command"].split(None, 1)[0]) if c in table else "another device or user" for c in outside[:3]))
    if away:
        soft.append(f"it is connected to {away[0]}, so it may be doing a job")
    if any(BLENDER.search(table[m]["command"]) for m in members):
        soft.append("a background render, which may not be finished")
    waits = [int(m[1]) for x in members if AWAKE.match(table[x]["command"]) and (m := re.search(r"\s-\w*w\s*(\d+)", table[x]["command"]))]
    if any(pid in table for pid in waits):
        soft.append("it keeps the Mac awake for a program that is still running")
    pointing = next((o["command"] for pid, o in table.items() if pid not in members for x in open_ports if re.search(rf":{x}(?!\d)", o["command"])), None)
    if pointing:
        soft.append(f"{os.path.basename(pointing.split()[0])} was started with its port")
    cpu = sum(table[m]["cpu"] for m in members)
    if cpu >= BUSY:
        soft.append(f"it is working hard ({cpu:.0f}% CPU), so it may be a job you want finished")
    broad = ("/", str(home()))  # a program started from here says nothing about which project it belongs to
    session = next((s for s in (*g.live.values(), *g.unrecorded) for c in folders
                    if s and s not in broad and (inside(c, s) or (c not in broad and inside(s, c)))), None)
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
    others = [] if kind else list(dict.fromkeys(os.path.basename(table[m]["command"].split()[0]) for m in members if m != root and table[m]["command"]))
    return item("processes", f"{root} {p['start']} {p['command']}", verdict,
                f"{process_name(p['command'], open_ports)}{where}", why, pid=root, command=p["command"][:200], in_use=in_use and len(hard) == 1,
                detail=f"pid {root}, {len(members)} process{'es' * (len(members) > 1)}, "
                       f"{size(sum(table[m]['rss'] for m in members))} of memory, up {ago(p['age'])}"
                       + (f", and stopping it also stops {', '.join(others[:5])}" if others else ""),
                mark=f"{p['start']}",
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
        for m in reversed(members):  # the parent first, so it cannot replace a child we just stopped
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
            elif ok and git(common, "rev-parse", "--is-bare-repository")[0] == "true":
                found[os.path.realpath(common)] = None  # a bare repo with worktrees next to it
            elif not ok and os.path.lexists(os.path.join(spot, ".git")):
                g.unchecked.append(f"the repo {short(spot)} (git could not read it)")
    return list(found)


def already_in(repo, base, commit):
    """Whether base has everything commit has: as an ancestor, or because merging it would change nothing (squash merges).
    The trial merge writes its objects to a throwaway folder, so the repo is not changed. With a merge program set up there is no
    trial: it would run, and one that always keeps "ours" makes every merge look empty."""
    if git(repo, "merge-base", "--is-ancestor", commit, base)[1]:
        return True
    if git(repo, "config", "--get-regexp", r"^merge\..*\.driver$")[0]:
        return False
    common, _ = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    with tempfile.TemporaryDirectory(prefix="sweep-") as scratch:
        merged, ok = git(repo, "merge-tree", "--write-tree", base, commit,
                         env=dict(GIT_OBJECT_DIRECTORY=scratch, GIT_ALTERNATE_OBJECT_DIRECTORIES=common + "/objects"))
    target, known = git(repo, "rev-parse", "--verify", "-q", base + "^{tree}")
    return ok and known and merged.splitlines()[:1] == [target]


def find_worktrees(g, found=None, only=None):
    """Every worktree of the repos found, or just the one that was picked."""
    trees = {}  # path: what worktree_item needs to know
    for repo in [only["repo"]] if only else repos(g) if found is None else found:
        listing, ok = git(repo, "worktree", "list", "--porcelain")
        if not ok:
            g.unchecked.append(f"worktrees of {short(repo)} (git failed)")
            continue
        base, has_base = git(repo, "rev-parse", "--abbrev-ref", "origin/HEAD")
        base = base if has_base and base != "origin/HEAD" else ""
        first, *blocks = [dict(line.partition(" ")[::2] for line in b.splitlines()) for b in listing.split("\n\n")]  # the first is the main checkout
        # A bare repo has none, so the worktree on its main branch is what its owner works in.
        main = {base.split("/", 1)[1]} if base else {"main", "master", git(repo, "symbolic-ref", "--short", "HEAD")[0]}
        main = main if "bare" in first else set()
        trees.update({p: (repo, f, base, main) for f in blocks if (p := f.get("worktree")) and "bare" not in f and "prunable" not in f
                      and (not only or p == only["path"])})
    # Once for all of them: a few days of chats can be hundreds of megabytes.
    named = g.named_in_chats({p: p for p in trees}, calls={p: other_names(p) for p in trees}, hints={p: os.path.basename(p) for p in trees})
    listed = app_sessions(g) if trees else []
    return [worktree_item(g, repo, path, fields, base, named[path], listed, main) for path, (repo, fields, base, main) in trees.items()]


def other_names(path):
    """Shorter ways a command may write a path."""
    tail = short(path)[1:] if short(path).startswith("~/") else None
    return [*(spellings(path) - {path}), *(f"{h}{tail}" for h in ("~", "$HOME", "${HOME}") if tail)]


PAUSED = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG")
REBUILT = {"node_modules", ".next", ".turbo", ".vite", "__pycache__", ".DS_Store", ".pytest_cache", ".ruff_cache", ".mypy_cache"}


def abandoned(path, base):
    """Commits made while on no branch that only this worktree still remembers. git forgets them when the worktree goes."""
    moves, ok = git(path, "reflog", "show", "--format=%gs", "HEAD")
    left = {m[1] for m in re.finditer(r"^checkout: moving from ([0-9a-f]{40}) to ", moves, re.M)} if ok else set()
    left = {c for c in left if git(path, "rev-list", "--count", c, "--not", "--branches", "--remotes", "--tags")[0] != "0" and not (base and already_in(path, base, c))}
    count, ok = git(path, "rev-list", "--count", *left, "--not", "--branches", "--remotes", "--tags") if left else ("0", True)
    return int(count) if ok and count.isdigit() else len(left)


def worktree_item(g, repo, path, fields, base, named=(False, False, False), listed=(), main=()):
    hard, soft, status = g.holds(path), [], ""
    if fields.get("branch", "").replace("refs/heads/", "") in main:
        hard.append("the main checkout of its repo")
    if g.handed_over(path):
        soft.append("a handoff note names it")
    if named[0]:
        hard.append("a running session talks about it")
    elif named[2]:
        soft.append(f"a running session ran something that names \"{os.path.basename(path)}\"")
    elif named[1]:
        soft.append("a chat from the last 3 days names it")
    if g.used_here(path, *other_names(path)):
        soft.append("this session used it earlier")
    title = next((t for _, t, archived, folders in listed or () if not archived and any(inside(f, path) for f in folders)), None)
    if title:
        hard.append(f"\"{title}\" in the app's sidebar works in it")
    elif listed is None:
        soft.append("could not check whether a session in the app's sidebar works in it")
    if inside(path, Path(os.environ.get("CODEX_HOME") or home() / ".codex") / "worktrees"):
        soft.append("the Codex app made it, and may still list it")
    within = [x for x in guard.find(path, {".git", "HEAD"}) if x != os.path.join(path, ".git")
              and (x.endswith(".git") or os.path.isdir(os.path.join(os.path.dirname(x), "objects")))]
    if within:
        hard.append(f"another git repo or worktree is inside it: {os.path.relpath(os.path.dirname(within[0]), path)}")
    gitdir, _ = git(path, "rev-parse", "--path-format=absolute", "--git-dir")
    if any(os.path.exists(os.path.join(gitdir, x)) for x in PAUSED):
        hard.append("a rebase, merge or bisect is paused in it")
    if "locked" in fields:
        hard.append("locked in git" + (f": {fields['locked']}" if fields["locked"] else ""))
    if os.path.isdir(os.path.join(gitdir, "modules")):
        hard.append("it has git submodules, which sweep cannot check")
    if guard.runs_filters(path):
        hard.append("its git settings run a program on every file, so it was not checked")
    else:
        status, ok = git(path, "status", "--porcelain", "--untracked-files=all", "--ignored", "--ignore-submodules=all")
        if not ok:
            hard.append("git could not read its state")
    lines = status.splitlines()
    changed = [x for x in lines if not x.startswith("!! ")]
    if changed:
        hard.append(f"{len(changed)} uncommitted file{'s' * (len(changed) > 1)}")
    unpushed, ok = git(path, "rev-list", "--count", "HEAD", "--not", "--remotes")
    # After a squash merge the branch is often deleted on the remote, so its commits look unpushed although all they did is in base.
    if not ok or (unpushed != "0" and not (base and already_in(path, base, "HEAD"))):
        hard.append(f"{unpushed or '?'} commits that are on no remote branch")
    if (lost := abandoned(path, base)):
        hard.append(f"{lost} commits made on no branch, which only this worktree remembers")
    private = sorted({name for x in lines if x.startswith("!! ") and not REBUILT & set((name := x[3:].strip('"').rstrip("/")).split("/"))})
    if private:
        soft.append(f"git ignores {len(private)} of its files or folders, and they would be deleted for good, not moved to the Trash: "
                    + ", ".join(private[:8]) + (" …" if len(private) > 8 else ""))
    flags, ok = git(path, "ls-files", "-v", "-z")
    if not ok:
        hard.append("git could not list its files")
    if any(x[:1].islower() or (x[:1] == "S" and os.path.lexists(os.path.join(path, x[2:]))) for x in flags.split("\0")):
        hard.append("holds files git was told not to watch, so changes in them do not show")
    total, newest, blocked = tree(path)
    if blocked:
        hard.append("parts of it cannot be read")
    if g.now - newest < 2 * DAY:
        soft.append(f"changed {ago(g.now - newest)} ago")
    branch = fields.get("branch", "").replace("refs/heads/", "") or "no branch"
    if not base:
        soft.append("cannot tell whether it is merged: the repo has no origin/HEAD")
    elif not hard and not already_in(path, base, "HEAD"):
        soft.append(f"pushed, but not merged into {base}")
    verdict, why = judge(hard, soft, [f"clean and pushed, and {base} already has all of it"])
    return item("worktrees", f"{os.path.realpath(path)} {fields.get('HEAD')}", verdict, f"{short(path)} [{branch}]", why,
                path=path, repo=repo, bytes=total, mark=fingerprint([path]))


def remove_worktree(it):
    """git refuses by itself when files are changed or untracked. The branch stays."""
    # In a session of its own, so a time limit that ends sweep does not end git halfway and leave a worktree full of "deleted" files.
    r = subprocess.run((*guard.GIT, "-C", it["repo"], "worktree", "remove", it["path"]), capture_output=True, text=True, errors="replace",
                       env=guard.environment(), start_new_session=True)
    if r.returncode == 0 and not os.path.lexists(it["path"]):
        return "removed" + ("" if it["title"].endswith("[no branch]") else ", its branch stays")
    return f"git stopped: {(r.stderr.strip().splitlines() or ['no reason given'])[-1][:200]}"


# ---------------------------------------------------------------- session scratch

def scratch_root():
    return Path(os.environ.get("CLAUDE_CODE_TMPDIR") or "/private/tmp") / f"claude-{os.getuid()}"


def find_scratch(g, mine=None, root=None, only=None):
    """Temporary folders of sessions: <project>/<session id>/, and the desktop app's s/<number>/, where the number is not the
    session id, so its owner is found through the chats that name it."""
    root, out, numbered, owned = root or scratch_root(), [], [], []
    if not root.is_dir():
        return out
    for top in sorted(root.iterdir()):
        if top.is_symlink() or not top.is_dir():
            continue
        try:
            folders = [d for d in sorted(top.iterdir()) if d.is_dir() and not d.is_symlink()]
        except OSError:
            g.unchecked.append(f"the scratch folder {top} (unreadable)")
            continue
        folders = [d for d in folders if not only or str(d) == only["path"]]
        owned += [d for d in folders if SESSION_ID.fullmatch(d.name)]
        numbered += [d for d in folders if top.name == "s" and d.name.isdigit()]
    named = g.named_in_chats({**{d: f"/s/{d.name}" for d in numbered}, **{d: f"{d.parent.name}/{d.name}" for d in owned}}, QUIET_SCRATCH)
    born = [os.stat(f).st_birthtime for f in (claude_dir() / "sessions").glob("*.json")]
    listed = app_sessions(g) if numbered or owned else []
    shown = lambda name: next((t for text, t, archived, _ in listed or () if not archived and name in text), None)  # noqa: E731
    for d in numbered:
        out.append(scratch_item(g, d, None, mine, *named[d][:2], any(abs(os.stat(d).st_birthtime - b) < 300 for b in born), shown(f"/s/{d.name}/")))
    out += [scratch_item(g, d, d.name, mine, *named[d][:2], title=shown(d.name)) for d in owned]
    return [x for x in out if x]


def scratch_item(g, d, sid, mine, live=False, recent=False, newborn=False, title=None):
    total, newest, blocked = tree(d)
    if not total and not blocked:
        return None  # empty folders cost nothing
    own = bool(mine) and inside(mine, d)
    # Only what is in the scratchpad can go, so a command of this session that logs next to it is no reason to keep it.
    hard, soft = [*g.off_limits(d), *g.programs(d / "scratchpad", g.mine)] if own else g.holds(d), []
    if not own and (live or sid in g.live):
        hard.append("a running session uses it")
    elif not own and newborn:
        hard.append("made when a running session started")
    if not own and g.unrecorded:
        hard.append("a Claude is running that left no record of which folder is its own")
    if blocked:
        hard.append("parts of it cannot be read")
    stores = [os.path.dirname(x) for x in guard.find(d, {"HEAD"}) if os.path.isdir(os.path.join(os.path.dirname(x), "objects"))]
    if any("/.git/" not in x + "/" for x in stores):
        (soft if own else hard).append("a bare git repo is inside")
    # A submodule's commits live in the .git folder of the repo around it, also when the submodule itself is gone.
    for repo in (*(os.path.dirname(x) for x in guard.find(d, {".git"})), *(x for x in stores if "/.git/modules/" in x)):
        marker, bad = os.path.join(repo, ".git"), soft if own else hard
        if os.path.isdir(marker) and not os.listdir(marker):
            continue  # an empty folder that only has the name
        if not git(repo, "rev-parse", "--git-dir")[1]:
            if os.path.isfile(marker):
                soft.append(f"its repo no longer knows the checkout {os.path.relpath(repo, d)}, so nothing shows whether it was changed")
            else:
                bad.append(f"a git repo inside could not be read: {os.path.relpath(repo, d)}")
            continue
        remotes, _ = git(repo, "config", "--get-regexp", r"^remote\..*\.url$")
        folders = [u[7:] if u.startswith("file://") else u for u in (line.split(" ", 1)[-1] for line in remotes.splitlines()) if u.startswith(("/", ".", "~", "file://"))]
        folders = [os.path.join(repo, os.path.expanduser(u)) for u in folders]
        if any(inside(u, d) for u in folders if os.path.exists(u)):
            bad.append(f"a git repo inside is only pushed to another folder in here: {os.path.relpath(repo, d)}")
        elif folders and not all(map(os.path.exists, folders)):
            bad.append(f"a git repo inside was pushed to a folder that is gone: {os.path.relpath(repo, d)}")
        if guard.runs_filters(repo):
            (soft if own else hard).append(f"a git repo inside runs a program on every file, so it was not checked: {os.path.relpath(repo, d)}")
            continue
        changed, ok = ("", True) if "/.git/modules/" in repo else git(repo, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=all")
        # A linked worktree shares its branches with a repo elsewhere, which keeps them. Only commits on no branch count there.
        linked = os.path.isfile(marker) and "/.git/modules/" not in git(repo, "rev-parse", "--path-format=absolute", "--git-dir")[0]
        unpushed, counted = git(repo, "rev-list", "--count", *(("HEAD", "--not", "--branches") if linked else ("--all", "--not")), "--remotes")
        if not ok or changed or not counted or unpushed != "0":
            (soft if own else hard).append(f"a git repo inside has work that is nowhere else: {os.path.relpath(repo, d)}")
    chats = glob.glob(str(claude_dir() / f"projects/*/{sid}.jsonl")) if sid else []
    last = max([newest, *(os.path.getmtime(f) for f in chats)])
    if own:
        soft.append("this session's own files")
    elif recent or g.now - last < QUIET_SCRATCH * DAY:
        soft.append(f"its session was active {ago(g.now - last)} ago" if not recent else "a chat from the last 3 days names it")
    if not own and g.used_here(f"{d.parent.name}/{d.name}"):
        soft.append("this session used it earlier")
    if not own and g.handed_over(d):
        soft.append("a handoff note names it")
    if not own and title:
        soft.append(f"its session \"{title}\" is still in the app's sidebar")
    note = g.named_in_memory(d.name)
    if note:
        soft.append(f"Claude's memory names it ({note.name})")
    verdict, why = judge(hard, soft, [f"its session has ended and nothing changed for {ago(g.now - last)}"])
    try:
        parts = {e.path: fingerprint([e.path]) if own else "" for e in os.scandir(d / "scratchpad")}
    except OSError:
        parts = {}
    biggest = sorted(((tree(x)[0], os.path.basename(x)) for x in parts), reverse=True)[:3]
    where = "this session" if own else d.parent.name.replace("-", "/")[-40:] if sid else "desktop app session"
    return item("scratch", os.path.realpath(d), verdict, f"{where}: {d.name[:12]}", why, path=str(d), bytes=total, own=own, parts=parts, mark="" if own else fingerprint([d]),
                detail="mostly " + ", ".join(n for _, n in biggest) if biggest else "")


def clear_scratch(it):
    """A finished session's folder goes whole. This session keeps its folder and loses only what the owner was shown, as it was
    then: it may have written more since."""
    if not it["own"]:
        return "could not be moved" if trash([it["path"]]) else "in the Trash"
    there = [x for x in it["parts"] if os.path.lexists(x)]
    same_as_shown = [x for x in there if fingerprint([x]) == it["parts"][x]]
    left = trash(same_as_shown)
    if left or (there and not same_as_shown):
        return f"{len(left)} parts could not be moved" if left else "left alone, all of it changed since the scan"
    changed = [os.path.basename(x) for x in there if x not in same_as_shown]
    return "in the Trash" + (f", except what changed since the scan: {', '.join(changed[:5])}" if changed else "")


# ---------------------------------------------------------------- old chats

def app_sessions(g):
    """[(record text, title, archived, its folders)] of the desktop app. Opening a listed session needs its chat file and its folder.
    None: could not read them."""
    out, blocked, what = [], len(g.unchecked), "which chats the Claude app still lists"
    folders = [home() / "Library/Application Support/Claude/claude-code-sessions"]
    for _ in range(2):  # <account>/<organisation>/<session>.json
        folders = [d for folder in folders for d in g.listed(folder, what) if d.is_dir()]
    files = [f for folder in folders for f in g.listed(folder, what) if f.suffix == ".json"]
    if len(g.unchecked) > blocked:
        return None
    for f in files:
        try:
            text = f.read_text(encoding="utf-8")
            d = json.loads(text)
        except (OSError, ValueError):
            g.unchecked.append(f"{what} (a session record could not be read)")
            return None
        if isinstance(d, dict) and d.get("sessionId"):
            title = " ".join(plain(d.get("title") or "untitled").split())  # one line, or its archive index breaks
            out.append((text, title, bool(d.get("isArchived")), [d["cwd"]] if isinstance(d.get("cwd"), str) and d["cwd"] else []))
    return out


def find_chats(g, days=MIN_CHAT_DAYS):
    """Claude Code chats (<id>.jsonl with its <id>/ folder) and Codex rollouts, untouched for days. Memory is never included."""
    cutoff, records, out = g.now - days * DAY, app_sessions(g), []
    for f in sorted((claude_dir() / "projects").glob("*/*.jsonl")):
        if not SESSION_ID.fullmatch(f.stem) or f.is_symlink():
            continue
        paths = [str(p) for p in (f, f.with_suffix("")) if p.exists()]
        sizes = [tree(p) for p in paths]
        newest = max(s[1] for s in sizes)
        if newest >= cutoff:
            continue
        hard, soft = ["its session is running"] if f.stem in g.live else [], []
        hard += list(dict.fromkeys(w for x in paths for w in [*g.off_limits(x), *g.in_use(x)]))
        if any(s[2] for s in sizes) or any(os.path.islink(x) or not os.access(x, os.R_OK) for x in files_under(paths)):
            hard.append("parts of it cannot be archived")
        if records is None:
            hard.append("could not check whether the app still lists it")
        if g.unrecorded:
            soft.append("a Claude is running that left no record of its session")
        listed = sorted((archived, title) for text, title, archived, _ in records or () if f.stem in text)  # one still listed comes first
        archived, title = listed[0] if listed else (False, None)
        if title and not archived:
            hard.append("the app's sidebar still lists it")
        elif title:
            soft.append("in the app's Archived list, where it would open without its history")
        verdict, why = judge(hard, soft, [f"untouched for {ago(g.now - newest)}"])
        where = "no project" if "-scratch-workspaces-" in f.parent.name else f.parent.name.strip("-").split("-", 2)[-1]
        name = f"\"{title}\" in {where}" if title else where
        out.append(item("chats", str(f), verdict, f"{name}, last used {time.strftime('%b %-d', time.localtime(newest))}", why, paths=paths,
                        sid=f.stem, mark=fingerprint(paths), project=f.parent.name, newest=newest, bytes=sum(s[0] for s in sizes)))
    codex = Path(os.environ.get("CODEX_HOME") or home() / ".codex") / "sessions"
    g.listed(codex, "old Codex chats")
    g.listed(claude_dir() / "projects", "old Claude chats")
    for f in sorted(codex.glob("**/rollout-*.jsonl")):
        st = f.lstat()
        if f.is_file() and not f.is_symlink() and st.st_mtime < cutoff:
            hard = [*g.off_limits(f), *g.in_use(f)]
            out.append(item("chats", str(f), "keep" if hard else "safe", f"Codex {f.stem[8:27]}",
                            hard or [f"untouched for {ago(g.now - st.st_mtime)}"], paths=[str(f)], sid=f.stem, mark=fingerprint([f]),
                            project="codex", newest=st.st_mtime, bytes=st.st_blocks * 512))
    return out


def archive_dir():
    return home() / "Archives/claude-chats"


def files_under(paths):
    for p in paths:
        if os.path.isdir(p) and not os.path.islink(p):
            for d, dirs, names in os.walk(p):
                yield from (os.path.join(d, n) for n in (*names, *(x for x in dirs if os.path.islink(os.path.join(d, x)))))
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
    """Put the chats in one archive and compare every file in it with its original. Returns (archive, {changed file}) or raises, and
    then leaves nothing behind: a cut-off archive looks like a whole one."""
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
    index = target.with_name(target.name.replace(".tgz", ".index.txt"))
    made = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # fails, outside the cleanup below, if another sweep has just made it
    try:
        return target, fill(made, target, index, items, names, before)
    except BaseException:
        target.unlink(missing_ok=True)  # our own unfinished archive; the originals are untouched
        index.unlink(missing_ok=True)
        raise


def fill(made, target, index, items, names, before):
    """Write and check the archive, then its index. Returns the files that changed meanwhile."""
    with os.fdopen(made, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for name in names:
            try:
                tar.inodes.clear()  # store every file whole, also ones that share their content through a hard link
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
        raise RuntimeError(f"{len(bad)} files did not match their originals in the archive, so nothing was removed")
    write_private(index, "session\tproject\tlast used\tsize\ttitle\n" + "".join(
        f"{it['sid']}\t{it['project']}\t{time.strftime('%Y-%m-%d', time.localtime(it['newest']))}\t{size(it['bytes'])}\t{it['title']}\n"
        for it in items))
    return moved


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
            left = trash(it["paths"])
            out[it["id"]] = (f"archived in {short(target)}" if target else "in the Trash") if not left else (
                f"{len(left)} of {len(it['paths'])} parts could not be moved" + (f"; all of it is also in {short(target)}" if target else ""))
    return out


def chat_folders():
    return claude_dir() / "projects", Path(os.environ.get("CODEX_HOME") or home() / ".codex") / "sessions"


def restore(words):
    """Put archived chats back where they were. Files that exist are never overwritten. They count as used today, or Claude
    Code's own 30-day cleanup would delete them again."""
    wanted, done, rows, where = words.lower().split(), [], {}, {}
    by_id = all(SESSION_ID.fullmatch(w) for w in wanted)
    for index in sorted(archive_dir().glob("*.index.txt"), reverse=True):
        for row in index.read_text(encoding="utf-8", errors="replace").splitlines()[1:]:
            if (any if by_id else all)(w in row.lower() for w in wanted) and (m := SESSION_ID.search(row)):
                rows.setdefault(m.group(), row)
                where.setdefault(index.with_name(index.name.replace(".index.txt", ".tgz")), set()).add(m.group())
    if len(rows) > 1 and not by_id:
        print(f"{len(rows)} archived chats match. Show the owner these and restore by id:")
        for key, row in rows.items():
            print(f"  {key}  " + "  ".join(x for x in row.split("\t") if key not in x))
        return 1
    damaged = {a for a in where if not whole(a)}
    for a in sorted(damaged):
        print(f"{short(a)} is damaged. It is used only for what no other archive has.")
    elsewhere = set()
    for archive in sorted(where, key=lambda a: a in damaged):  # newest first, damaged ones last
        before, part = len(done), None
        try:
            with tarfile.open(archive) as tar:
                for m in tar:
                    target = home() / m.name
                    if not m.isfile() or target.name.startswith("._") or not any(i in m.name for i in where[archive]) or os.path.lexists(target):
                        continue
                    if not any(inside(target.parent, folder) for folder in chat_folders()):
                        elsewhere.add(short(target.parent))
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    part = target.with_name(f".{target.name}.part")  # a half-written chat must never look like a whole one
                    with tar.extractfile(m) as src, open(part, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    os.rename(part, target)
                    done.append(m.name)
        except (OSError, EOFError, tarfile.TarError, zlib.error) as e:
            if part:
                part.unlink(missing_ok=True)
            if archive not in damaged:
                print(f"stopped: {e}")
        if archive in damaged and len(done) > before:
            print(f"{len(done) - before} files come from the damaged archive, so their content may be wrong or incomplete")
    sessions = sorted({m.group() for n in done if (m := SESSION_ID.search(n))})
    print(f"restored {len(sessions)} chats ({len(done)} files): {', '.join(sessions)}" if done else
          f"nothing restored: these chats belong in {', '.join(sorted(elsewhere))}, which is not this Claude's folder. "
          "Run it with CLAUDE_CONFIG_DIR set to that one." if elsewhere else
          "nothing restored" if damaged else "nothing restored: no archived chat matches, or it is already back")
    return 0 if done else 1


def whole(archive):
    """Whether an archive reads to its end with the checksum it was written with. tar alone does not notice a damaged middle."""
    try:
        with gzip.open(archive, "rb") as f:
            seen = f.read(1)  # an empty file has no checksum to fail
            while f.read(1 << 20):
                pass
        return bool(seen)
    except (OSError, EOFError, zlib.error):
        return False


# ---------------------------------------------------------------- worth knowing (read only)

def notes(g, found_repos, table=None):
    """Things agents leave that nobody thinks to look for. Nothing here is ever cleaned by sweep; each says what to do."""
    out = []

    def note(key, text):
        out.append(dict(id="n" + hashlib.sha256(key.encode()).hexdigest()[:7], text=text))

    for repo in found_repos:
        if any(c and inside(c, repo) for c in (*g.live.values(), *g.unrecorded)):
            continue  # someone is on it
        changed = ""
        if guard.runs_filters(repo):
            note(f"filter {repo}", f"{short(repo)} was not checked for uncommitted work, because its git settings run a program on every file.")
        else:
            changed, _ = git(repo, "status", "--porcelain", "--ignore-submodules=all")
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

    try:
        log = [json.loads(x) for x in state("log.jsonl").read_text(encoding="utf-8").splitlines()]
    except (OSError, ValueError):
        log = []
    ours = [x["path"] for x in log if isinstance(x, dict) and str(x.get("outcome")).startswith("removed") and isinstance(x.get("path"), str)]
    for folder in dict.fromkeys(worked_in()):
        if not os.path.isdir(folder) and "/scratch-workspaces/" not in folder and not any(inside(folder, x) for x in ours):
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
            job, quiet = json.loads(f.read_text(encoding="utf-8")), g.now - f.stat().st_mtime
            if job.get("status") in ("queued", "running") and quiet > 3600 and job.get("sessionId") not in g.live:
                note(f"codex {job.get('id')}", f"A Codex job still says \"{job['status']}\" after {ago(quiet)} of silence: "
                     f"{(job.get('summary') or 'no summary')[:60]}. `/codex:cancel {job.get('id')}` clears it.")
        except (OSError, ValueError, AttributeError):
            continue

    for kind, value, name in g.stale_keeps():
        note(f"keep {value}", f"{short(value)} is on your keep list ({name}) but does not exist, so that line protects nothing. "
             + ("A project may have moved." if kind == "nomove" else "Check the spelling, or remove it."))
    hidden = set(read_json(state("hidden.json"), []))
    return [n for n in out if n["id"] not in hidden]


# ---------------------------------------------------------------- plan, report, clean

def state(name):
    return claude_dir() / "sweep" / name


def look(groups=tuple(GROUPS), mine=None, days=MIN_CHAT_DAYS, extra=False, only=None):
    """Run the collectors. One that breaks is reported as unchecked; it never looks like "nothing found". only is one picked worktree or
    scratch folder: looking at all of them again for each would take minutes."""
    g, items, extras, found = Guard(), [], [], None
    jobs = dict(processes=lambda: find_processes(g), worktrees=lambda: find_worktrees(g, found, only), scratch=lambda: find_scratch(g, mine, only=only),
                chats=lambda: find_chats(g, days))
    if not run("git", "--version")[1]:
        g.unchecked.append("anything in a git repo (git itself does not run; try `git --version`)")
    if ("worktrees" in groups and not only) or extra:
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
    plan = dict(mine=args.mine, days=args.days, items=items, notes=extras, unchecked=unchecked)
    text, plan["shown"] = report(plan, args.all)
    print(json.dumps(plan, indent=1) if args.json else text, flush=True)  # first: the disk may be too full to save anything
    try:
        guard.save_plan(guard.plan_file(state("")), plan)
    except OSError as e:
        print(f"\nThis scan could not be saved ({e}), so `clean` will not work until there is room.", file=sys.stderr)
        return 1
    return 0


def report(plan, everything=False):
    lines, items, printed = [], plan["items"], []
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
            printed.append(i["id"])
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
        lines += ["", "Worth knowing (sweep never acts on these)"] + [f"  {n['id']}  {plain(n['text'])}" for n in plan["notes"]]
    if plan["unchecked"]:
        lines += ["", "COULD NOT CHECK (so nothing here may be called clean)"] + [f"  {plain(u)}" for u in plan["unchecked"]]
    if not offered and not plan["unchecked"]:
        lines += ["", "Nothing to clean."]
    return "\n".join(lines), printed


def clean(args):
    plan = guard.load_plan(guard.plan_file(state("")))
    if not plan:
        print(f"No scan by this session in the last {PLAN_HOURS} hours. Run scan, show the owner what it found, then clean what they pick.", file=sys.stderr)
        return 2
    picked, stranger = guard.pick(plan, args.ids)
    if stranger:
        print(f"{stranger} is not in the last scan. Nothing was cleaned.", file=sys.stderr)
        return 2
    tally, chats, cleaned, removing, stopped = [0, 0], {}, set(), [], []

    def on_signal(*_):
        """A time limit ends it the way Ctrl-C does, so a half-written archive is removed. A worktree that is going is finished first."""
        stopped.append(True)
        if not removing:
            sys.exit(143)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, on_signal)

    def tell(key, outcome):
        """Say it and log it right away: if this is cut short, what was already done is on record."""
        was, worked = picked[key], outcome.startswith(("stopped", "removed", "in the Trash", "archived"))
        tally[0], tally[1] = tally[0] + worked, tally[1] + (was["bytes"] if worked else 0)
        print(f"{'done' if worked else 'NOT DONE'}  {key}  {was['title']}: {plain(outcome)}", flush=True)
        cleaned.update({key} if worked else ())
        try:
            guard.record(state("log.jsonl"), dict(when=time.strftime("%Y-%m-%d %H:%M:%S"), what=was["title"], group=was["group"],
                         path=was.get("path") or was.get("paths") or was.get("command"), why=was["why"], outcome=outcome))
        except OSError as e:
            print(f"  (not written to the log: {e})", file=sys.stderr)

    trashable, at_chats = bool(guard.trash_tool()), None
    for key, was in picked.items():
        # Each one is looked at again right before it goes. Chats share one look, because they all go together at the end, after
        # retire_chats has checked them once more.
        if was["group"] != "chats":
            fresh, _, unchecked = look((was["group"],), plan["mine"], plan["days"], only=was if was.get("path") else None)
        else:
            at_chats = at_chats or look(("chats",), plan["mine"], plan["days"])
            fresh, _, unchecked = at_chats
        now = next((i for i in fresh if i["id"] == key), None)
        stopping = args.do == "stop" and now and now.get("in_use")  # the one thing clean refuses and stop is for
        if args.do == "stop" and was["group"] != "processes":
            tell(key, "left alone: stop is only for programs")
        elif not stopping and (no := objection(was, now, unchecked)):
            tell(key, no)
        elif was["group"] == "processes":
            tell(key, stop(now["members"]))
        elif was["group"] == "worktrees":
            removing.append(key)
            tell(key, remove_worktree(now))
            removing.clear()
            if stopped:
                sys.exit(143)
        elif not trashable:
            tell(key, "left alone: the Trash tool needs macOS 15 or later")
        elif was["group"] == "chats":
            chats[key] = now  # together at the end, in one archive
        else:
            tell(key, clear_scratch(was))
    for key, outcome in retire_chats(list(chats.values()), not args.no_archive).items() if chats else ():
        tell(key, outcome)
    print(f"\n{tally[0]} of {len(picked)} done, {size(tally[1])}. Space comes back when the Trash is emptied.")
    reminder = read_json(state("reminder.json"), NO_REMINDER)
    if cleaned & {i.get("id") for i in reminder["items"]}:
        try:
            write_private(state("reminder.json"), json.dumps({**reminder, "items": [i for i in reminder["items"] if i.get("id") not in cleaned]}))
        except OSError:
            pass  # then the next session start says it once more
    return 0


NO_REMINDER = dict(items=[], made=0)


def add_keep(kind, value):
    if kind == "port" and not value.isdigit():
        print("port needs a number", file=sys.stderr)
        return 2
    if kind != "port":
        value = os.path.realpath(os.path.expanduser(value))
        if "\n" in value or re.search(r"\s#", value) or value != value.strip():
            print(f"{value!r} cannot be written in a keep list. Put an empty .sweep-keep file in the folder instead.", file=sys.stderr)
            return 2
        if not os.path.lexists(value):
            print(f"{value} does not exist, so it was not added", file=sys.stderr)
            return 2
    path = state("keep/never-touch.txt")
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if f"{kind} {value}" not in text.splitlines():
        write_private(path, text.rstrip("\n") + ("\n" if text else "") + f"{kind} {value}\n")
    print(f"kept: {kind} {value} (in {short(path)})")
    return 0


def remind(opt_in):
    """For a SessionStart hook: one line from the last scan, and a fresh scan in the background. Never slows a session down."""
    if opt_in and os.environ.get("CLAUDE_PLUGIN_OPTION_REMIND", "").lower() not in ("1", "true", "yes", "on"):
        return 0
    plan = read_json(state("reminder.json"), NO_REMINDER)
    subprocess.Popen((sys.executable, "-I", os.path.realpath(__file__), "--write-cache"), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    safe = [i for i in plan["items"] if i["verdict"] == "safe"] if time.time() - plan["made"] < STALE_REMINDER * DAY else []
    if safe:
        command = "/sweep:sweep" if os.environ.get("CLAUDE_PLUGIN_ROOT") else "/sweep"
        line = f"sweep: {len(safe)} leftovers nobody needs, {size(sum(i['bytes'] for i in safe))} (last check). {command} cleans them up."
        print(json.dumps(dict(systemMessage=line, hookSpecificOutput=dict(hookEventName="SessionStart", additionalContext=(
            f"{line} Mention this to the user once; do not run {command} yourself.")))))
    return 0


def whole_days(text):
    days = float(text)
    if not MIN_CHAT_DAYS <= days < 1e5:  # also turns away "nan"
        raise argparse.ArgumentTypeError(f"chats younger than {MIN_CHAT_DAYS} days are never offered")
    return days


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    os.umask(0o077)  # plans and archives hold paths and whole chats
    if "--remind" in argv or "--write-cache" in argv:  # hooks installed with sweep 1
        argv = ["remind", *(a for a in argv if a in ("--opt-in", "--write-cache"))]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="do", required=True)
    p = sub.add_parser("scan")
    p.add_argument("--mine", help="this session's scratchpad folder, so its files can be offered too")
    p.add_argument("--days", type=whole_days, default=MIN_CHAT_DAYS, help=f"offer chats untouched for this long (never under {MIN_CHAT_DAYS})")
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
        known = {n["id"] for n in (guard.load_plan(guard.plan_file(state(""))) or {}).get("notes", [])}
        if not known.issuperset(args.ids):
            print(f"{next(i for i in args.ids if i not in known)} is not a \"Worth knowing\" line of the last scan. Nothing was hidden.", file=sys.stderr)
            return 2
        write_private(state("hidden.json"), json.dumps(sorted({*read_json(state("hidden.json"), []), *args.ids})))
        return 0
    if args.write_cache:
        items, _, _ = look()
        write_private(state("reminder.json"), json.dumps(dict(made=time.time(), items=items)))
        return 0
    return remind(args.opt_in)


if __name__ == "__main__":
    sys.exit(main())
