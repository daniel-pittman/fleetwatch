"""A stand-in for `gh api --method GET repos/...` that serves canned REST pages.

FAKE_GH_FIXTURE names a JSON file mapping an endpoint path (no query) to the body for page 1 and
"PATH page=N" to the body for page N; a page past the first with no entry is an empty list. A body of
{"__fail__": 1} fails the call the way gh does. FAKE_GH_LOG gets one line per call, the endpoint as asked for.
"""
import json
import os
import re
import sys
import urllib.parse

CREATED_RANGE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)\.\.\*")


def main(argv):
    endpoint = next((a for a in argv if a.startswith("repos/")), None)
    with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as fh:
        fh.write(" ".join(argv) + "\n")
    if argv[:3] != ["api", "--method", "GET"] or endpoint is None:
        print("fake gh: only `gh api --method GET repos/...` is supported", file=sys.stderr)
        return 64
    with open(os.environ["FAKE_GH_FIXTURE"], encoding="utf-8") as fh:
        routes = json.load(fh)
    path, _, query = endpoint.partition("?")
    params = dict(urllib.parse.parse_qsl(query))
    cutoff = None
    if path.endswith("/actions/runs"):
        match = CREATED_RANGE.fullmatch(params.get("created", ""))
        if match is None:
            print("fake gh: expected created=YYYY-MM-DDTHH:MM:SSZ..*", file=sys.stderr)
            return 64
        cutoff = match[1]
    page = int(params.get("page", "1"))
    key = path if page == 1 else "%s page=%d" % (path, page)
    if key not in routes:
        if page > 1:
            print("[]")
            return 0
        print("gh: Not Found (HTTP 404)", file=sys.stderr)
        return 1
    body = routes[key]
    if isinstance(body, dict) and "__fail__" in body:
        print("gh: server error (HTTP 502)", file=sys.stderr)
        return 1
    if cutoff is not None and isinstance(body, dict):
        runs = body.get("workflow_runs", [])
        if runs and all("created_at" in run for run in runs):
            filtered = [run for run in runs if run["created_at"] >= cutoff]
            body = dict(body, workflow_runs=filtered, total_count=len(filtered))
    print(json.dumps(body))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
