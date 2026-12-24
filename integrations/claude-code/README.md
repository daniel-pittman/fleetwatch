# fleetwatch Claude Code plugin

An optional Claude Code plugin that wires fleetwatch's lifecycle hooks into your sessions.

You do not need this plugin to use fleetwatch. If you prefer to configure hooks yourself in `~/.claude/settings.json` or a project's `.claude/settings.json`, run `fleetwatch hook --list` to print the JSON snippet instead.

## Requirements

- Install fleetwatch 1.13 or later and make it available on `PATH`.
- The hook wrapper prints nothing and exits `0` if fleetwatch is missing or the hook command fails.

## What this plugin installs

The plugin registers three command hooks in `hooks/hooks.json`, invoked through `hooks/fleetwatch-hook`:

| Event | Command | Purpose |
| --- | --- | --- |
| `Stop` | `fleetwatch hook status-question` | Reminds Claude to record a pending question on the fleetwatch board when a reply ends with a question and the turn added or edited no question or to-do. |
| `UserPromptSubmit` | `fleetwatch hook turn-context` | Injects a one-line status summary (status age, open questions, and overdue to-dos) at the start of a turn. |
| `PostToolUse` | `fleetwatch hook design-review` | After `gh pr create`, in repositories you list under `[design_review.repos]`, reads the design of the change in the background and gives Claude at most three notes. Does nothing until you list one. Needs fleetwatch 1.15. |

You can turn the first two hooks off without uninstalling the plugin by setting `[hooks] status_question = false` or `[hooks] turn_context = false` in your fleetwatch `settings.toml`. To also catch requests with no question mark, and to skip the reminder when the ask is already on the board, set `[hooks] ask_judge = "haiku"`; it is off by default because each check is one or two short calls on your Claude account.

## Install

Inside a Claude Code session:

```text
/plugin marketplace add daniel-pittman/fleetwatch
/plugin install fleetwatch@fleetwatch
```

Or from your shell:

```bash
claude plugin marketplace add daniel-pittman/fleetwatch
claude plugin install fleetwatch@fleetwatch
```

To try the plugin for a single session from a local checkout without installing it:

```bash
claude --plugin-dir ./integrations/claude-code
```

## Disable or remove

To disable the plugin temporarily without uninstalling it:

```text
/plugin disable fleetwatch@fleetwatch
```

To uninstall the plugin:

```text
/plugin uninstall fleetwatch@fleetwatch
```

From your shell, use `claude plugin disable fleetwatch@fleetwatch` or `claude plugin uninstall fleetwatch@fleetwatch`.

To remove the repository marketplace as well (this also uninstalls any plugins installed from it):

```text
/plugin marketplace remove fleetwatch
```
