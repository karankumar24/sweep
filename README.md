<div align="center">

<img src="docs/banner.png" alt="sweep" width="720">

# Clean up after your agents

**Finds what Claude Code and Codex left running or piling up on your Mac, proves nobody needs it, asks once, and cleans what you pick.**

<a href="https://github.com/karankumar24/sweep/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/karankumar24/sweep/ci.yml?branch=main&style=flat-square&label=ci" alt="ci"></a>
<a href="#install"><img src="https://img.shields.io/badge/macOS-only-555555?style=flat-square" alt="macOS only"></a>
<a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue?style=flat-square" alt="MIT license"></a>

</div>

---

Agents start things and forget them. A dev server from Tuesday still holds port 5173, test browsers idle in the background, worktrees and branches pile up long after they merged, and finished sessions leave gigabytes of temporary files. sweep finds them.

```text
You:     /sweep

Claude:  Here's what nobody needs any more. Which should go?

         [ ] Stop vite on port 5173 in ~/code/shop. Its session ended 3 days
             ago and nothing is connected to it.
         [ ] Temporary files of 2 finished sessions (2.4 GB). To the Trash.
         [ ] The fix-cart worktree (310 MB). Clean, pushed and merged.

         Left alone: the dev server on port 3000. A running session uses it.

         Worth knowing: ~/code/notes has 12 uncommitted files and no remote,
         so that work exists only on this Mac.
```

## How it stays safe

- **Nothing happens before your pick.** One question, then it does exactly that.
- **The rules are code, not good intentions.** Claude can't stop or delete anything itself. A tested script does, and it proves each item again right before it acts.
- **In use means off limits.** Anything a running session started, works in or talks about is refused, whatever you or Claude pick.
- **No proof, no "safe".** If a check can't run, sweep says so instead of guessing.
- **You can take it back.** Files go to the Trash, worktrees keep their branch, and old chats go into an archive you can restore from. For a deleted branch you get the command that makes it again, which works while git still has its commits.

[The guide](docs/guide.md) has the rest: what counts as proof, keep lists, and using the script on its own.

## Install

Needs macOS and Python 3.9 or newer, which comes with Apple's command line tools. Moving files to the Trash needs macOS 15; on older versions sweep still stops processes and cleans up worktrees and branches. Paste this in your terminal:

```bash
DIR=$(mktemp -d)
git clone --depth 1 https://github.com/karankumar24/sweep.git "$DIR"
mkdir -p ~/.claude/skills/sweep
cp -R "$DIR/skills/sweep/." ~/.claude/skills/sweep/
rm -rf "$DIR"
```

Then type `/sweep` in Claude Code, or just say "clean up my machine". Run the same lines again to update.

<details>
<summary>Or install it as a plugin</summary>

A plugin updates with one command (`claude plugin update sweep@sweep`), but its command becomes `/sweep:sweep`. Pick one way, not both.

```
/plugin marketplace add karankumar24/sweep
```

```
/plugin install sweep@sweep
```

</details>

## Your data

Everything runs on your Mac: no network calls, no telemetry. sweep reads your recent Claude chats to see which files a session still talks about, and nothing from them leaves the machine. It never touches the Claude app's own data, your settings or Claude's memory. [SECURITY.md](SECURITY.md) has the details.

## Contributing

Issues and pull requests are welcome. [CONTRIBUTING.md](CONTRIBUTING.md) covers the tests. MIT licensed.
