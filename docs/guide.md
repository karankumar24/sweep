# sweep guide

The [README](../README.md) covers what sweep is for and how to install it. This page has the rest.

## What it cleans

| What | Called safe when | What happens to it |
|---|---|---|
| **Programs:** dev servers, test browsers, `python -m http.server`, background Blender renders, `caffeinate`, Codex helpers | its parent is gone, the Claude session that started it has ended, nothing is connected to it and it is connected to nothing outside this Mac, no session works in a folder it uses, it is over a day old, and it is not busy. Background renders are always asked about | stopped |
| **Worktrees** | everything is committed and pushed, the main branch already has it all (squash merges count), nothing works in it, git has not locked it, no running session and no session in the app's sidebar uses it, no other repo or worktree is inside it, and it holds no ignored files such as `.env` | `git worktree remove`, never with `--force`; the branch stays. Ignored files in it are deleted for good, so they always make it an "ask" |
| **Session scratch** in `/private/tmp/claude-<you>` | its session has ended and is gone from the app's sidebar, no running or recent chat names it, it holds no unpushed git work, and nothing changed for 3 days | Trash |
| **Old chats** from Claude Code and Codex | untouched for a week, and the desktop app does not list them | packed into one archive in `~/Archives/claude-chats`, every file compared with its original, then the originals go to the Trash. `restore` checks the archive for damage before it uses it |

Anything that misses one of these is either **ask**, with the reason next to it, or **keep**, which sweep refuses to clean. In use, on your keep list, uncommitted or unpushed always means keep.

Claude Code deletes its own terminal chats after 30 days by default (`cleanupPeriodDays`), but keeps the desktop app's chats until you change a setting. Archiving first is how you keep the old ones.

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

Wherever Claude has worked, wherever a session is running, and `~/dev`, `~/code`, `~/projects` and `~/src`. To replace those four:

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
