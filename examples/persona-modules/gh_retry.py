"""Bounded retries for read-only GitHub CLI requests in the example modules."""
import re
import subprocess
import time


DELAYS = (2, 4, 6)
BUDGET_S = 48
_deadline = None
HTTP_STATUS = re.compile(r"\(HTTP (\d{3})\)")
NETWORK_ERRORS = ("connection reset", "connection refused", "connection timed out",
                  "could not resolve", "no such host", "network is unreachable",
                  "unexpected eof", "tls handshake", "timeout", "connection closed")


def get(path):
    """Return (completed process, timed out); leave HTTP 4xx to each caller."""
    global _deadline
    if _deadline is None:
        _deadline = time.monotonic() + BUDGET_S
    deadline = _deadline
    for attempt in range(len(DELAYS) + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, True
        try:
            result = subprocess.run(["gh", "api", "--method", "GET", path],
                                    capture_output=True, text=True,
                                    timeout=min(10, remaining), stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            result = None
        if result is not None and result.returncode == 0:
            return result, False
        if result is not None:
            error = result.stderr.lower()
            status = HTTP_STATUS.search(result.stderr)
            if status and 400 <= int(status.group(1)) < 500:
                return result, False
            if not ((status and int(status.group(1)) >= 500) or
                    any(phrase in error for phrase in NETWORK_ERRORS)):
                return result, False
        if attempt == len(DELAYS):
            return result, result is None
        delay = DELAYS[attempt]
        if deadline - time.monotonic() <= delay:
            return result, result is None
        time.sleep(delay)
    return None, True
