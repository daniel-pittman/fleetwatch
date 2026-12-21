"""A stand-in for `gh api` on an unreliable network, for the example persona modules.

FLAKY_GH_ROUTES names a JSON file mapping an endpoint (path without query; "PATH page=N" for page
N past the first) to a list of answers given in turn, one per call; the last answer repeats once
the list runs out. FLAKY_GH_LOG gets one line per call. Answers:

- {"body": ...}             print the body as JSON, exit 0
- {"neterr": KIND}          fail the way gh does when the connection drops; KIND is one of
                            reset, io-timeout, tls, eof, 502
- {"status": N}             fail the way gh does on an HTTP error (stderr names "(HTTP N)")
- {"hang": SECONDS}         stall, then answer nothing and exit 1

An endpoint with no route answers HTTP 404.
"""
import json
import os
import sys
import time

NETWORK = {
    "reset": 'Get "https://api.example.com/%s": read tcp 10.0.0.2:51629->192.0.2.5:443: '
             'read: connection reset by peer',
    "io-timeout": 'Get "https://api.example.com/%s": dial tcp 192.0.2.5:443: i/o timeout',
    "tls": 'Get "https://api.example.com/%s": net/http: TLS handshake timeout',
    "eof": 'Get "https://api.example.com/%s": EOF',
    "502": "gh: Bad Gateway (HTTP 502) %s",
}


def main(argv):
    endpoint = next((a for a in argv if a.startswith(("repos/", "/repos/"))), None)
    with open(os.environ["FLAKY_GH_LOG"], "a", encoding="utf-8") as fh:
        fh.write(" ".join(argv) + "\n")
    if not argv or argv[0] != "api" or endpoint is None or "GET" not in argv:
        print("flaky gh: only `gh api --method GET repos/...` is supported", file=sys.stderr)
        return 64
    path, _, query = endpoint.lstrip("/").partition("?")
    params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
    page = int(params.get("page", "1"))
    key = path if page == 1 else "%s page=%d" % (path, page)
    with open(os.environ["FLAKY_GH_ROUTES"], encoding="utf-8") as fh:
        routes = json.load(fh)
    answers = routes.get(key)
    if not answers:
        if page > 1:
            print("[]")
            return 0
        print("gh: Not Found (HTTP 404)", file=sys.stderr)
        return 1
    counter = os.environ["FLAKY_GH_LOG"] + ".n." + key.replace("/", "_").replace(" ", "_")
    try:
        with open(counter, encoding="utf-8") as fh:
            n = int(fh.read() or 0)
    except FileNotFoundError:
        n = 0
    with open(counter, "w", encoding="utf-8") as fh:
        fh.write(str(n + 1))
    answer = answers[min(n, len(answers) - 1)]
    if "hang" in answer:
        time.sleep(answer["hang"])
        return 1
    if "neterr" in answer:
        print(NETWORK[answer["neterr"]] % path, file=sys.stderr)
        return 1
    if "status" in answer:
        print("gh: request refused (HTTP %d)" % answer["status"], file=sys.stderr)
        return 1
    print(json.dumps(answer["body"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
