#!/usr/bin/env python3
"""Exercise the persona process contract from a JSON scenario."""
import json
import os
import signal
import subprocess
import sys
import time

with open(sys.argv[1], encoding="utf-8") as source:
    case = json.load(source)
case = case.get("modules", {}).get(os.environ["FLEETWATCH_MODULE"], case)
if case.get("log"):
    with open(case["log"], "a", encoding="utf-8") as log:
        log.write(os.environ["FLEETWATCH_ACTION"] + ":" + os.getenv("FLEETWATCH_MARK", "") + "\n")
if os.environ["FLEETWATCH_ACTION"] == "ack":
    if case.get("capture_read"):
        with open(os.path.join(os.environ["FLEETWATCH_STATE_DIR"], "read.json"), "w", encoding="utf-8") as destination:
            json.dump({"present": "FLEETWATCH_READ" in os.environ,
                       "value": os.environ.get("FLEETWATCH_READ")}, destination)
    if case.get("ack_fail"):
        if case.get("ack_stderr"):
            print(case["ack_stderr"], file=sys.stderr)
        sys.exit(7)
    sys.exit(0)
if case.get("sleep_child"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    with open(case["sleep_child"], "w", encoding="utf-8") as destination:
        destination.write(str(child.pid))
if case.get("sleep"):
    time.sleep(case["sleep"])
if case.get("spin"):
    while True:
        os.write(1, b"x" * 65536)
if case.get("inspect"):
    with open(case["inspect"], "w", encoding="utf-8") as destination:
        json.dump({"argv": sys.argv[2:], "cwd": os.getcwd(), "stdin": sys.stdin.read(),
                   "env": dict(os.environ)}, destination)
    print(json.dumps({"id": "inspect"}))
for line in case.get("lines", []):
    if isinstance(line, str):
        print(line)
    else:
        print(json.dumps(line))
if case.get("raw_hex"):
    os.write(1, bytes.fromhex(case["raw_hex"]))
if case.get("stderr"):
    os.write(2, case["stderr"].encode())
if case.get("signal"):
    os.kill(os.getpid(), signal.SIGTERM)
sys.exit(case.get("exit", 0))
