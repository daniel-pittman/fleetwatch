# Known issues

## Stop can remind a session after it has written status

Claude Code may send the Stop event before the transcript includes the turn's
status tool call. The hook can see the closing question in
`last_assistant_message` and ask the session to record it even though the write
already succeeded. A regression check for a future fix should send a Stop event
with an up-to-date reply and a transcript that is still missing the successful
write, then verify that the hook stays silent.
