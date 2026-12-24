"""The command line for one isolated `claude -p` call, shared by every feature that asks a Claude model something."""
import json

# --setting-sources "" keeps the user's hooks and settings out of the call, but it also hides cleanupPeriodDays:
# Claude Code's startup cleanup then falls back to its 30-day default and deletes transcripts in every project
# (anthropics/claude-code#45903). The explicit --settings value keeps any cleanup this run starts from deleting them.
RETENTION_DAYS = 36500


def command(model, system_prompt, *, tools="", output="text", schema=None, name=None):
    """The argument list. The prompt goes in on stdin. tools is a comma-separated list; "" allows none."""
    options = {"cleanupPeriodDays": RETENTION_DAYS, "disableAllHooks": True}
    argv = ["claude", "-p", "--model", model, "--tools", tools, "--strict-mcp-config", "--setting-sources", "",
            "--settings", json.dumps(options), "--disable-slash-commands", "--no-session-persistence",
            "--system-prompt", system_prompt, "--output-format", output]
    if name:
        argv[2:2] = ["--name", name]
    if schema is not None:
        argv += ["--json-schema", json.dumps(schema)]
    return argv
