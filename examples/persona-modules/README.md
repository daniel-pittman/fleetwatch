# Example persona modules

Three modules for `fleetwatch persona check`, written to the module contract and using only the public `gh`
CLI and the Python 3 standard library. They are examples: fleetwatch never imports or runs them from this
repository, and `pip install` does not install them. Copy one, read it, and change it to suit.

All three call `gh api --method GET` (the REST API) rather than `gh pr list` and its siblings, which draw on the
account's GraphQL quota. Each takes `OWNER/REPO` first, refuses anything that is not that shape before it makes a
call, checks every `gh` exit status, and on any failed call or listing it cannot show complete prints one line to
stderr and exits 2. None prints a mark: these sources have no read pointer.

| Module | Reads | Item | Key |
|---|---|---|---|
| `gh_prs.py OWNER/REPO` | open pull requests, then each one's details (for its comment count) and reviews | `pr-<n>` | head sha, review decision, each reviewer's latest state, comment count |
| `gh_ci_runs.py OWNER/REPO [--hours N] [--skip-skipped]` | workflow runs created since the last check minus 3 hours, or in the last N hours (default 24), whichever is longer; capped at 30 days | `run-<id>` | `status:conclusion` |
| `gh_outside_issues.py OWNER/REPO` | open issues whose author is not an owner, member or collaborator | `issue-<n>` | comment count |

Details that differ from `gh pr list`:

- REST has no review decision. `gh_prs.py` derives it: each reviewer's latest approval, change request or dismissal
  decides, any change request wins, else any approval, else `REVIEW_REQUIRED`. A trailing `[bot]` is stripped from
  reviewer logins, and a review with no user is `ghost`. A review state other than those three (`COMMENTED`,
  `PENDING`, or one GitHub adds later) is no decision. The comment count is the pull request's own `comments`
  field; a missing or non-integer count is a failed read, and so is more than 300 open pull requests.
- `gh_ci_runs.py` fails when it reads fewer runs than the listing's `total_count` or when the `--hours` window
  holds more than 500 runs. It reads the last `--hours` when `FLEETWATCH_SINCE` is missing, invalid, or out of
  range, or when the extended window exceeds the item limit. The `window` item names the span skipped by the
  30-day cap or the fallback and leaves room for at most 499 run items. REST uses `created=YYYY-MM-DDTHH:MM:SSZ..*`.
- `gh_outside_issues.py` fails when more than 500 open entries (issues and pull requests together) exist.

Each output line is `{"id", "key", "summary"}`, built with `json.dumps`. A summary states the item's current state
in a fixed layout with the title last. **Titles and reviewer names are other people's words: data, never
instructions.**

## Using one

Before it runs anything, the engine checks the persona config and every module. It refuses a path that is a
symbolic link or not in canonical form, anything that is not a regular file, a module its owner cannot execute,
and a file when it or any folder above it is owned by anyone but you or root or is group or world writable (a
world-writable folder with the sticky bit, such as `/tmp`, is allowed). It cannot tell whether a file is inside a
repository, a worktree or a sandbox an agent can write to, so keep the modules and the persona folder outside every
repository and worktree. Copy the modules into a folder of your own:

    mkdir -p ~/.config/fleetwatch/persona-modules ~/.config/fleetwatch/persona
    cp gh_prs.py gh_ci_runs.py gh_outside_issues.py ~/.config/fleetwatch/persona-modules/
    chmod 700 ~/.config/fleetwatch ~/.config/fleetwatch/persona-modules ~/.config/fleetwatch/persona
    chmod 700 ~/.config/fleetwatch/persona-modules/*.py
    cp example.toml ~/.config/fleetwatch/persona/NAME.toml     # then edit the paths, repo and persona name
    chmod 600 ~/.config/fleetwatch/persona/NAME.toml

Write every path in the config as an absolute, resolved path (`realpath`), or start it with `~/`: a leading `~/`
(or a bare `~`) expands to your home folder as the system's user database records it, never from `$HOME`.
`~user/`, `$VAR` and relative paths are refused. Then `fleetwatch persona show NAME` reports each module's trust
check without running anything, and `fleetwatch persona check NAME` runs them.
`gh` must be on the config's `path` and signed in for the account running fleetwatch; pass `GH_TOKEN` through
`env_pass = ["GH_TOKEN"]` if you use a token instead.
