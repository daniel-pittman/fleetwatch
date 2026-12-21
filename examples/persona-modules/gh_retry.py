"""Bounded retries for read-only GitHub CLI requests in the example modules."""
import re
import subprocess
import time


DELAYS = (2, 4, 6)
REQUEST_TIMEOUT_S = 60
RETRY_TIMEOUT_S = 10
HTTP_STATUS = re.compile(r"\(HTTP (\d{3})\)")
NETWORK_ERRORS = ("connection reset", "connection refused", "connection timed out",
                  "could not resolve", "no such host", "network is unreachable",
                  "unexpected eof", "tls handshake", "timeout", "connection closed")


def get(path):
    """Return (completed process, timed out); leave HTTP 4xx to each caller."""
    # The persona runner enforces timeout_s across all requests, retries and sleeps.
    for attempt in range(len(DELAYS) + 1):
        try:
            result = subprocess.run(["gh", "api", "--method", "GET", path],
                                    capture_output=True, text=True,
                                    timeout=RETRY_TIMEOUT_S if attempt else REQUEST_TIMEOUT_S,
                                    stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            result = None
        if result is not None and result.returncode == 0:
            return result, False
        if result is not None:
            error = result.stderr.strip().lower()
            status = HTTP_STATUS.search(result.stderr)
            if status and 400 <= int(status.group(1)) < 500:
                return result, False
            if not ((status and int(status.group(1)) >= 500) or error == "eof" or error.endswith(": eof") or
                    any(phrase in error for phrase in NETWORK_ERRORS)):
                return result, False
        if attempt == len(DELAYS):
            return result, result is None
        time.sleep(DELAYS[attempt])
    return None, True
