# Security

## What sweep does on your machine

sweep runs locally and makes no network calls: the git it runs is not allowed to contact a remote, and it runs no hook, filter or merge program a repo's settings name. A scan reads:

- the process list (`ps`, including each process's environment for `CLAUDE_PID`), open ports and working folders (`lsof`)
- git state of repos where Claude has worked, plus `~/dev`, `~/code`, `~/projects` and `~/src`
- the text of running and recent Claude Code chats, to see which files and folders a session still talks about
- names, sizes and dates under `~/.claude`, `~/.codex`, Claude Code's temporary folder, a few tool caches, login items and background services (`~/Library/LaunchAgents`, `/Library/LaunchAgents`, `/Library/LaunchDaemons`), your cron table, and the desktop app's session titles and folders

It writes `~/.claude/sweep/` (the last scan, a log of what was cleaned, your keep list) and, when you archive chats, `~/Archives/claude-chats/`. Both are readable only by you.

Only `clean` and `stop` change anything else, and only for ids from a scan less than 2 hours old:

- SIGTERM, then SIGKILL, to processes whose pid, start time and command still match the scan
- `git worktree remove`, never with `--force`: for a worktree, and for git's record of one whose folder is gone
- `git update-ref -d` for a local branch, only while it still points to the commit the scan showed, and `git update-ref` to put it back when something switched to it at that moment
- moving files to the Trash with `/usr/bin/trash`. It never runs `rm`

## What it refuses

Anything a running session started, works in or names (a branch counts as named in a git or gh command, not in conversation); anything on your keep list or marked `.sweep-keep`; uncommitted or unpushed work; your home folder; and anything a check could not cover. `clean` has no flag that overrides this. The Claude app's data folder and virtual machine, installed Claude Code versions, settings and Claude's memory are never offered.

## Limits

The script enforces all of the above. Asking you before `clean` runs is an instruction to Claude in SKILL.md, backed by Claude Code's own permission prompt: the skill pre-approves only `scan`. If you allow every Bash command without prompts, read what Claude shows you before you answer.

## Reporting a vulnerability

If you find a way to make sweep kill, trash or remove something its rules say it must keep, report it privately: open this repository's **Security** tab and choose **Report a vulnerability**. Please don't file a public issue first.

This is a single-maintainer project with no bug bounty. You'll get an honest answer about whether and when it will be fixed.
