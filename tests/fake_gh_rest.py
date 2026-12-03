"""A stand-in for `gh api --method GET repos/...` that serves canned REST pages.

FAKE_GH_FIXTURE names a JSON file mapping an endpoint path (no query) to the body for page 1 and
"PATH page=N" to the body for page N; a page past the first with no entry is an empty list. A body of
{"__fail__": 1} fails the call the way gh does. FAKE_GH_LOG gets one line per call, the endpoint as asked for.
"""
import json
import os
import sys
import urllib.parse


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
    if path.endswith("/actions/runs") and isinstance(body, dict) and "created" in params:
        runs = body.get("workflow_runs", [])
        if runs and all("created_at" in run for run in runs):
            cutoff = params["created"].removeprefix(">=")
            filtered = [run for run in runs if run["created_at"] >= cutoff]
            body = dict(body, workflow_runs=filtered, total_count=len(filtered))
    print(json.dumps(body))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
