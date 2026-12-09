import json
import os
import re
import socket
import time

DEFAULT_HOSTS = (("github.com", 443), ("gitlab.com", 443))
DEFAULT_STATE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    ".gitback_state.json",
)

_NETWORK_ERROR_PATTERNS = (
    "could not resolve host",
    "could not resolve hostname",
    "no such host",
    "temporary failure in name resolution",
    "name or service not known",
    "failed to connect",
    "couldn't connect to server",
    "connection timed out",
    "operation timed out",
    "timed out",
    "connection reset",
    "connection was reset",
    "connection refused",
    "connection aborted",
    "connection was aborted",
    "network is unreachable",
    "network is down",
    "host is unreachable",
    "no route to host",
    "tls handshake timeout",
    "i/o timeout",
    "dial tcp",
    "ssl_error_syscall",
    "unexpected eof",
    "early eof",
    "http/2 stream",
    "error dialing",
    "socket hang up",
    "getaddrinfo failed",
)

_TRANSIENT_HTTP_RE = re.compile(
    r"\b(?:http(?:/[\d.]+)?\s*|status(?:\s*code)?[:\s]*|error[:\s]*)(?:502|503|504)\b"
    r"|\b502\s+bad\s+gateway\b"
    r"|\b503\s+service\s+unavailable\b"
    r"|\b504\s+gateway\s+time-?out\b",
    re.IGNORECASE,
)


def is_network_available(hosts=DEFAULT_HOSTS, timeout=3.0):
    """Return True if TCP connections succeed to all required remote hosts."""
    for host, port in hosts:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                pass
        except OSError:
            return False
    return True


def is_network_error(output):
    """Return True when command output indicates a transient network/DNS outage."""
    if not output:
        return False
    lowered = output.lower()
    if any(pattern in lowered for pattern in _NETWORK_ERROR_PATTERNS):
        return True
    return bool(_TRANSIENT_HTTP_RE.search(output))


def _resolve_state_path(path):
    return str(DEFAULT_STATE_PATH if path is None else path)


def write_runtime_state(state, path=None):
    """Atomically persist runtime status JSON for live status/progress inspection."""
    path_str = _resolve_state_path(path)
    tmp_path = f"{path_str}.tmp"
    payload = dict(state)
    payload.setdefault("pid", os.getpid())
    payload.setdefault("updated_at", time.time())
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(tmp_path, path_str)
    except OSError:
        pass


def read_runtime_state(path=None):
    """Read runtime status JSON, returning None if missing or invalid."""
    path_str = _resolve_state_path(path)
    if not os.path.exists(path_str):
        return None
    try:
        with open(path_str, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def clear_runtime_state(path=None):
    """Remove runtime status file if it exists."""
    path_str = _resolve_state_path(path)
    try:
        if os.path.exists(path_str):
            os.remove(path_str)
    except OSError:
        pass


def wait_for_network(
    on_pause=None,
    on_resume=None,
    check_interval=5.0,
    hosts=DEFAULT_HOSTS,
    timeout=3.0,
    sleep_fn=time.sleep,
    check_fn=None,
    initial_offline=False,
):
    """
    Block until network connectivity is available.
    Returns total seconds spent paused (0.0 if already online).
    """
    probe = check_fn or (lambda: is_network_available(hosts=hosts, timeout=timeout))
    if not initial_offline and probe():
        return 0.0

    start = time.monotonic()
    if on_pause:
        on_pause()

    while True:
        sleep_fn(check_interval)
        if probe():
            break

    elapsed = time.monotonic() - start
    if on_resume:
        on_resume(elapsed)
    return elapsed


def run_with_network_pause(
    exec_fn,
    retries=3,
    check_fn=None,
    sleep_fn=time.sleep,
    check_interval=5.0,
    on_pause=None,
    on_resume=None,
    retry_delay=3.0,
    stop_on_non_network=False,
):
    """
    Execute exec_fn() -> (returncode, stdout, stderr).
    If network is unavailable, pause via wait_for_network until connectivity
    returns and retry without burning failure retries. If endpoints remain
    reachable, bound retries with retry_delay (or return immediately when
    stop_on_non_network=True and output is not a transient network error).
    """
    probe = check_fn or is_network_available
    failures = 0
    max_attempts = max(1, retries)

    while True:
        wait_for_network(
            on_pause=on_pause,
            on_resume=on_resume,
            check_interval=check_interval,
            sleep_fn=sleep_fn,
            check_fn=probe,
        )
        code, stdout, stderr = exec_fn()
        if code == 0:
            return code, stdout, stderr

        if not probe():
            wait_for_network(
                on_pause=on_pause,
                on_resume=on_resume,
                check_interval=check_interval,
                sleep_fn=sleep_fn,
                check_fn=probe,
                initial_offline=True,
            )
            failures = 0
            continue

        combined = f"{stdout or ''}\n{stderr or ''}"
        if stop_on_non_network and not is_network_error(combined):
            return code, stdout, stderr

        failures += 1
        if failures >= max_attempts:
            return code, stdout, stderr
        if retry_delay > 0:
            sleep_fn(retry_delay)
