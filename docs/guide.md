# sweep guide

The [README](../README.md) covers what sweep is for and how to install it. This page has the rest.

## What it cleans

| What | Called safe when | What happens to it |
|---|---|---|
| **Programs:** dev servers, test browsers, `python -m http.server`, background Blender renders, `caffeinate`, Codex helpers | its parent is gone, the Claude session that started it has ended, nothing is connected to it and it is connected to nothing outside this Mac, no session works in a folder it uses, it is over a day old, and it is not busy. Background renders are always asked about | stopped |
| **Worktrees** | everything is committed and pushed, the main branch already has it all (squash merges count), nothing works in it, git has not locked it, no running session and no session in the app's sidebar uses it, no other repo or worktree is inside it, and it holds no ignored files such as `.env` | `git worktree remove`, never with `--force`; the branch stays. Ignored files in it are deleted for good, so they always make it an "ask" |
| **Session scratch** in `/private/tmp/claude-<you>` | its session has ended and is gone from the app's sidebar, no running or recent chat names it, it holds no unpushed git work, and nothing changed for 3 days | Trash |
| **Old chats** from Claude Code and Codex | untouched for a week, and the desktop app does not list them | packed into one archive in `~/Archives/claude-chats`, every file compared with its original, then the originals go to the Trash. `restore` checks the archive for damage before it uses it |
| **Merged branches**, local ones only | the remote's default branch has every commit of it, no remote has a branch of that name any more, a commit was made on it here, git's log of it remembers nothing else, nothing that starts by itself uses the repo, and nobody used it for 7 days | deleted, only if it still points to the commit you were shown. See [below](#deleted-branches) |
| **Dead worktree records:** git still lists a worktree whose folder is gone | never: nothing shows whether the folder was deleted or moved, so it is always an "ask", or a "keep" when the record holds staged changes or commits found nowhere else, or when the folder is still there | git forgets that one record. Its branch stays, and no folder is touched |

Anything that misses one of these is either **ask**, with the reason next to it, or **keep**, which sweep refuses to clean. In use, on your keep list, uncommitted or unpushed always means keep.

Claude Code deletes its own terminal chats after 30 days by default (`cleanupPeriodDays`), but keeps the desktop app's chats until you change a setting. Archiving first is how you keep the old ones.

## Deleted branches

sweep never goes online, so "merged" means as of your last `git fetch`. It never offers a main branch, one that is checked out in any worktree, one a session in the app's sidebar worked on, one a running session was on or named in a git or gh command, one another branch tracks, or any branch of a repo without an `origin/HEAD` (`git remote set-head origin --auto` sets it), with a paused rebase, merge or bisect, or with settings that run a program on every change. Remote branches are never touched.

When merging a branch would change nothing although its commits are not on the main branch, it was squash-merged, or its changes were undone again. That is always an "ask", because git forgets those commits some time after the branch is deleted. The scan says how many. So is a branch a remote still has: a deployment may use it. If it is gone there, `git fetch --prune` tells your Mac.

git also keeps older versions of a branch in its log: commits you amended or reset. They are lost with the branch, and the command below does not bring them back.

`clean` prints the command that makes a branch again, and the log keeps its full commit id and upstream:

```bash
git -C ~/code/shop branch fix-cart 1f0c9a7e5b2d4c6f8a0b1c2d3e4f5a6b7c8d9e0f
```

That works only while git still has the commit. Commits that are on no remote can be gone after git's next clean-up.

git drops its log of a branch after a while, often 30 days. Then nothing shows when the branch was last used, so old merged branches are often an "ask" too.

## Dead worktree records

If you moved a worktree's folder by hand, don't clean its record. Run this in the repo instead, and git finds the folder again:

```bash
git worktree repair ~/new/place
```

If the folder is still where it was and only its `.git` file is gone, `git worktree repair` without a path brings that back. sweep keeps such a record.

## Worth knowing

sweep also points out things it will never act on:

- work that exists only on this Mac: uncommitted files, unpushed commits, stashes, repos with no remote
- dev servers other devices on your network can open
- tool caches over 1 GB, with the tool's own command to trim them, and whether something is using them right now
- project folders that are gone while Claude's chats and memory still point to them
- login items whose program no longer exists
- Codex jobs stuck on "running"

## Off limits

Tell Claude, or run:

```bash
python3 -I ~/.claude/skills/sweep/sweep.py keep path ~/code/demo
```

That adds a line to `~/.claude/sweep/keep/never-touch.txt`. Any `.txt` file in that folder works, one item per line:

```text
path ~/code/demo      # nothing in it is touched
nomove ~/code/shop    # the folder stays where it is, but leftovers inside it can go
port 5266
pid 1234
```

An empty file named `.sweep-keep` protects the folder it is in and everything below. The list in `~/.claude` counts even if you run Claude with another config folder.

## Using the script yourself

```bash
python3 -I ~/.claude/skills/sweep/sweep.py scan
```

| Command | What it does |
|---|---|
| `scan` | looks, changes nothing, gives every item an id. `--all` also shows what was kept and why, `--days 30` offers only chats older than that |
| `clean ID ...` | checks those items again and cleans them. `scratch:safe` means every safe one the last scan showed in that group. Works for 2 hours after a scan |
| `stop ID` | stops a program a running session started, which `clean` refuses to do |
| `restore WORDS` | puts an archived chat back, by title, project or id. If several match it lists them, and you pass the ids you want. Never overwrites |
| `hide ID` | stops showing a "worth knowing" line |

`~/.claude/sweep/log.jsonl` keeps the last 500 things it cleaned, with the reason.

With the plugin, the script is under `~/.claude/plugins/cache/sweep/`.

## Where it looks for repos

Wherever Claude has worked, wherever a session is running, and `~/dev`, `~/code`, `~/projects` and `~/src`. If Claude worked in a plain folder that holds repos, sweep looks for them up to 3 levels down. It doesn't do that for your home folder, macOS's own folders in it (such as Documents or Downloads) or the top of a disk, and it doesn't follow links. The scan says how many repos it looked at.

To replace those four:

```bash
export SWEEP_SCAN_DIRS=~/work:~/oss
```

## Startup reminder

sweep can show one line when a session starts, like `sweep: 3 leftovers nobody needs, 2.4 GB (last check)`. Each start also runs a quick look in the background. It's off until you turn it on.

**Copy-in install:** add this to `~/.claude/settings.json`, inside your existing `"hooks"` if you have one:

```json
"hooks": {
  "SessionStart": [
    {
      "matcher": "startup",
      "hooks": [
        {
          "type": "command",
          "command": "python3 -I ~/.claude/skills/sweep/sweep.py remind",
          "timeout": 5
        }
      ]
    }
  ]
}
```

**Plugin:** turn on the `remind` option when you install it, or later in `/plugin`.

## Coming from sweep 1

`--apply`, `--kill`, `--remove-worktrees` and `--transcripts` are gone: `scan` and `clean` replace them. Hooks that call `--remind` still work, and so do your keep files and old archives. Orphaned processes are no longer stopped before you answer. Big ignored folders inside projects moved to [declutter](https://github.com/karankumar24/declutter) (`/declutter claude`).
