# In the Claude desktop app

Load these tools through ToolSearch. Skip whatever is missing.

**Old sessions.** `mcp__ccd_session_mgmt__list_sessions` (limit 200). Offer to archive a session only if all of this holds: idle for more than 2 days, `isRunning` false, not pinned, no open PR, no `branch` (it owns a worktree), and it did not start a session that is still active. A missing field means leave it. Ask first, with titles, projects and dates: people keep old sessions on purpose. Then `mcp__ccd_session_mgmt__archive_session` for each yes. Archiving only hides a session and can be undone.

**Storage.** `mcp__ccd_host__get_storage_usage` has the app's own numbers. Its web cache is cleared in Settings, under Storage, and that restarts the app.

**The app's worktrees.** `mcp__ccd_host__clean_up_worktrees` with `older_than_days` 30 shows its own approval card. Never set `include_uncommitted` or `delete_sessions` unless the user asked. `mcp__ccd_host__discard_kept_worktree` throws away uncommitted work: ask about each one by name.

Never touch the app's data folder or its virtual machine.
