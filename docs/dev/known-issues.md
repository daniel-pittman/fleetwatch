# Known issues

## Stop transcript lag (mitigated)

Claude Code may send the Stop event before the transcript includes the turn's
status tool call. The hook mitigates this by checking the session's status file
`updated` timestamp against the start of the turn (rounding down to whole
seconds when `updated` has no fractional part) and staying silent if the file
was updated during that turn. If the status file cannot be read or the turn
start time is unavailable, the hook falls back to inspecting the transcript.
