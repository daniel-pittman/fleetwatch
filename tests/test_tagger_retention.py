"""The tagger's claude -p call carries its own cleanupPeriodDays and --name when supported.

It loads no setting sources, so without an explicit value Claude Code's startup cleanup
falls back to its 30-day default and deletes transcripts in every project. When the
installed `claude` supports `--name`, tagger runs name themselves after the index so peer
lists identify them; older `claude` versions without `--name` still tag.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fleetwatch.memory import session_tagger
from tests import shared_executables


def _write_fake_claude(bin_dir, log_path, help_text):
    """Create a fake `claude` executable in `bin_dir` that logs every argv to `log_path`."""
    body = (
        "#!%s\n"
        "import json, sys\n"
        "with open(%r, 'a') as fh:\n"
        "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if '--help' in sys.argv[1:]:\n"
        "    print(%r)\n"
        "    sys.exit(0)\n"
        "items = json.loads(sys.stdin.read())\n"
        "out = [{'id': x['id'], 'area': 'a', 'kinds': ['k'], 'topics': ['widget'], "
        "'summary': 'Tagged widget exchange.'} for x in items]\n"
        "print(json.dumps({'result': json.dumps(out), 'modelUsage': {'haiku': {'inputTokens': 1}}}))\n"
        % (sys.executable, str(log_path), help_text)
    )
    return shared_executables.link(bin_dir, "claude", "tagger-claude-" +
                                   str(abs(hash(body))), body)


class TaggerRetention(unittest.TestCase):
    def test_the_tagger_passes_a_long_cleanup_period_with_no_setting_sources(self):
        seen = {}

        def run(cmd, **k):
            seen["cmd"] = cmd
            raise RuntimeError("stop after capturing the command")
        tc = mock.Mock(model="haiku", system="sys")
        batch = [dict(id="x", sender_kind="human", sender_name="user", user_text="hi", assistant=["hello"], tools=set())]
        with mock.patch.object(session_tagger.subprocess, "run", run):
            with self.assertRaises(RuntimeError):
                session_tagger.tag_batch(batch, tc, mock.Mock(), "/")
        cmd = seen["cmd"]
        self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "")
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertGreaterEqual(settings["cleanupPeriodDays"], 3650)

    def _run_with_fake_claude(self, help_text, index_name="widget-docs"):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            log_path = root / "calls.jsonl"
            _write_fake_claude(bin_dir, log_path, help_text)
            tc = session_tagger.TagConfig(dict(
                description="Widget session.",
                batch_size=1,
                workers=1,
                areas={"a": "area a"},
                kinds={"k": "kind k"},
            ))
            records = [
                dict(id="S1-EX-0001", hash="h1", ts="2026-03-01T10:00:00Z",
                     user_text="first", assistant=["one"], tools={},
                     sender_kind="owner", sender_name="Alex", open=False),
                dict(id="S1-EX-0002", hash="h2", ts="2026-03-01T10:01:00Z",
                     user_text="second", assistant=["two"], tools={},
                     sender_kind="owner", sender_name="Alex", open=False),
            ]
            cache = {}
            env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
            with mock.patch.dict(os.environ, env, clear=True):
                stats = session_tagger.tag_records(
                    records, cache, tc, root / "tags.jsonl", root / "usage.jsonl",
                    10, str(root), index_name=index_name)
            calls = [json.loads(line) for line in log_path.read_text().splitlines()]
            return stats, cache, calls

    def test_tagger_passes_name_once_detected_across_multiple_batches(self):
        stats, cache, calls = self._run_with_fake_claude(
            "Usage: claude [options]\n  -n, --name <name>  Set session name\n",
            index_name="widget-docs",
        )
        self.assertEqual((stats["tagged"], stats["failed"]), (2, 0))
        self.assertEqual(set(cache), {"S1-EX-0001", "S1-EX-0002"})
        help_calls = [c for c in calls if c == ["--help"]]
        tag_calls = [c for c in calls if "-p" in c]
        self.assertEqual(len(help_calls), 1)
        self.assertEqual(len(tag_calls), 2)
        for cmd in tag_calls:
            self.assertIn("--name", cmd)
            self.assertEqual(cmd[cmd.index("--name") + 1], "fleetwatch-index-tagger-widget-docs")

    def test_tagger_omits_name_when_claude_lacks_the_flag(self):
        for help_text in (
            "Usage: claude [options]\n  -p, --print  Print response\n",
            "Usage: claude [options]\n  --namespace <ns>  Namespace option\n",
        ):
            with self.subTest(help_text=help_text):
                stats, cache, calls = self._run_with_fake_claude(help_text, index_name="widget-docs")
                self.assertEqual((stats["tagged"], stats["failed"]), (2, 0))
                self.assertEqual(set(cache), {"S1-EX-0001", "S1-EX-0002"})
                help_calls = [c for c in calls if c == ["--help"]]
                tag_calls = [c for c in calls if "-p" in c]
                self.assertEqual(len(help_calls), 1)
                self.assertEqual(len(tag_calls), 2)
                for cmd in tag_calls:
                    self.assertNotIn("--name", cmd)


if __name__ == "__main__":
    unittest.main()
