---
description: Manage your quarry knowledge base
argument-hint: "[status|sync|collections|databases|registrations|use <name>|enable|disable|missions sync]"
---
<!-- markdownlint-disable MD041 -->

## Input

Arguments: $ARGUMENTS

Parse the first token as a subcommand. Default to `status` if empty.

## Subcommands

- **status** (default): Call `mcp__quarry-dev__status`
- **sync**: Run `quarry sync` via the Bash tool with `run_in_background: true`. This avoids blocking the conversation during long syncs. You will be notified when it completes. If a non-default database was selected via `use`, pass `--db <name>` to the CLI command.
- **collections**: Call `mcp__quarry-dev__list` with `kind` set to `"collections"`
- **databases**: Call `mcp__quarry-dev__list` with `kind` set to `"databases"`
- **registrations**: Call `mcp__quarry-dev__list` with `kind` set to `"registrations"`
- **use `<name>`**: Call `mcp__quarry-dev__use` with `name` set to the second token. If no name is given after `use`, reply with brief usage: `/quarry-dev use <database-name>`
- **enable [local|project]**: Call `mcp__quarry-dev__enablement` with `action: "enable"` and the requested `scope` (default `"local"`). Pass `refresh: true` for `--refresh`, or `clear_opt_out: true` for `--clear-opt-out` with project scope. Use the CLI if the user supplies a directory or `--collection`.
- **disable [local|project]**: Call `mcp__quarry-dev__enablement` with `action: "disable"` and the requested `scope` (default `"local"`). Pass `opt_out: true` for `--opt-out` with project scope. Indexed data stays in place; use the CLI if the user supplies a directory or explicitly requests `--purge`.
- **missions sync**: Call `mcp__quarry-dev__missions_sync`. Files each frozen ethos mission round of this repo into the worker's memory; run it after `ethos mission close`. Pass `mission` when a mission id follows, `dry_run: true` for `--dry-run`, and `force: true` for `--force`.

## Output

For `sync`: after launching the background command, briefly confirm it's running (e.g., "Syncing in background — you'll be notified when done."). Do not block or poll.

For all other subcommands: emit the tool output exactly as returned — character for character, including the leading ▶ unicode character. Do not reformat, add commentary, wrap in code fences, convert to markdown tables, or add boxes around the output.
