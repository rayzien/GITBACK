from contextlib import contextmanager
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time

_ORIG_SUBPROCESS_RUN = subprocess.run
_ORIG_SUBPROCESS_POPEN = subprocess.Popen

DEFAULT_HOSTS = (("github.com", 443), ("gitlab.com", 443))
DEFAULT_STATE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    ".gitback_state.json",
)
DEFAULT_SKIP_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    ".gitback_skip",
)
GLAB_CONFIG_PATHS = tuple(
    os.path.join(base, "glab-cli", "config.yml")
    for base in (
        os.environ.get("LOCALAPPDATA"),
        os.environ.get("APPDATA"),
        os.path.join(os.path.expanduser("~"), ".config"),
    )
    if base
)


class SkipRequested(Exception):
    """Raised when the user requests skipping the current repository or operation."""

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

_OAUTH_EXPIRED_PATTERNS = (
    "invalid_token",
    "token is expired",
    "expired_oauth_token",
)

_RATE_LIMIT_PATTERNS = (
    "http 429",
    "429 too many requests",
    "rate limit exceeded",
    "too many times",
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


def is_glab_auth_expired_error(output):
    """Return True when output indicates an expired GitLab OAuth2 access token."""
    if not output:
        return False
    lowered = output.lower()
    return any(pattern in lowered for pattern in _OAUTH_EXPIRED_PATTERNS)


def is_rate_limit_error(output):
    """Return True when output indicates a remote API rate limit (HTTP 429)."""
    if not output:
        return False
    lowered = output.lower()
    return any(pattern in lowered for pattern in _RATE_LIMIT_PATTERNS)


def refresh_glab_oauth_if_expired(config_paths=None):
    """Reset stale local glab OAuth2 expiry timestamp so glab refreshes using its keyring refresh token."""
    candidates = config_paths if config_paths is not None else GLAB_CONFIG_PATHS
    updated = False
    for path in candidates:
        if not path or not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                content = fh.read()
        except OSError:
            continue
        if not re.search(r'^\s*is_oauth2:\s*"?true"?\s*$', content, re.MULTILINE | re.IGNORECASE):
            continue
        new_content, count = re.subn(
            r'^(\s*oauth2_expiry_date:\s*)"?(?!2020-01-01T00:00:00Z\b)[^"\r\n]+"?(\s*)$',
            r'\1"2020-01-01T00:00:00Z"\2',
            content,
            flags=re.MULTILINE,
        )
        if count > 0 and new_content != content:
            try:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(new_content)
                updated = True
            except OSError:
                pass
    return updated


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


def _resolve_skip_path(path):
    return str(DEFAULT_SKIP_PATH if path is None else path)


def request_skip(repo=None, path=None):
    """Persist a skip signal targeting the active repo (or current repo if None)."""
    path_str = _resolve_skip_path(path)
    target_dir = os.path.dirname(os.path.abspath(path_str)) or "."
    payload = {"repo": repo, "ts": time.time()}
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_dir,
            prefix=".gitback_skip.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(payload, fh)
        for attempt in range(5):
            try:
                os.replace(tmp_path, path_str)
                tmp_path = None
                return True
            except PermissionError:
                if attempt == 4:
                    return False
                time.sleep(0.02)
    except OSError:
        return False
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return False


def consume_skip(current_repo=None, path=None):
    """Return True and clear skip signal if a skip applies to current_repo."""
    path_str = _resolve_skip_path(path)
    if not os.path.exists(path_str):
        return False
    data = None
    for attempt in range(3):
        try:
            with open(path_str, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            break
        except FileNotFoundError:
            return False
        except PermissionError:
            if attempt == 2:
                return False
            time.sleep(0.02)
        except json.JSONDecodeError:
            clear_skip(path_str)
            return True
        except OSError:
            return False

    target = data.get("repo") if isinstance(data, dict) else None
    if target is None or current_repo is None or target == current_repo:
        clear_skip(path_str)
        return True
    return False


def clear_skip(path=None):
    """Remove pending skip signal file if it exists."""
    path_str = _resolve_skip_path(path)
    try:
        if os.path.exists(path_str):
            os.remove(path_str)
    except OSError:
        pass


@contextmanager
def cbreak_stdin():
    """Temporarily put POSIX TTY stdin into cbreak mode so single keypresses flush without Enter."""
    if sys.platform == "win32":
        yield
        return
    try:
        if not sys.stdin or not sys.stdin.isatty():
            yield
            return
        fd = sys.stdin.fileno()
        import termios
        import tty
        old_attrs = termios.tcgetattr(fd)
    except Exception:
        yield
        return

    try:
        tty.setcbreak(fd)
        yield
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
        except Exception:
            pass


def terminate_process_tree(process):
    """Terminate a child process (and its process tree on Windows) reliably."""
    pid = getattr(process, "pid", None)
    if sys.platform == "win32" and isinstance(pid, int) and not isinstance(pid, bool):
        try:
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True,
                timeout=3,
            )
        except Exception:
            pass
    try:
        process.terminate()
        process.wait(timeout=2)
        return
    except Exception:
        pass
    try:
        process.kill()
        process.wait(timeout=1)
    except Exception:
        pass


def sleep_abortable(duration, sleep_fn=None, abort_check=None, step=0.2):
    """Sleep for duration seconds, polling abort_check in short slices when possible."""
    if duration <= 0:
        if abort_check and abort_check():
            raise SkipRequested()
        return
    using_default_sleep = sleep_fn is None
    sleep = time.sleep if using_default_sleep else sleep_fn
    if abort_check and using_default_sleep and duration > step:
        remaining = float(duration)
        while remaining > 0:
            chunk = min(step, remaining)
            sleep(chunk)
            remaining -= chunk
            if abort_check():
                raise SkipRequested()
        return
    sleep(duration)
    if abort_check and abort_check():
        raise SkipRequested()


def run_subprocess_abortable(
    cmd,
    *,
    cwd=None,
    check=False,
    capture_output=True,
    abort_check=None,
    poll_interval=0.1,
    run_fn=None,
    popen_cls=None,
):
    """
    Execute a subprocess returning (returncode, stdout, stderr).
    Uses Popen + periodic abort_check polling so hanging children abort immediately on skip,
    while delegating to run_fn when abort_check is None or run_fn is a test mock.
    """
    if abort_check and abort_check():
        raise SkipRequested()

    effective_run = run_fn or _ORIG_SUBPROCESS_RUN
    effective_popen = popen_cls or _ORIG_SUBPROCESS_POPEN
    run_is_mocked = effective_run is not _ORIG_SUBPROCESS_RUN
    popen_is_mocked = effective_popen is not _ORIG_SUBPROCESS_POPEN

    if abort_check is None or (run_is_mocked and not popen_is_mocked):
        try:
            run_kwargs = dict(
                check=check,
                capture_output=capture_output,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if cwd is not None:
                run_kwargs["cwd"] = cwd
            res = effective_run(cmd, **run_kwargs)
            return res.returncode, res.stdout or "", res.stderr or ""
        except subprocess.CalledProcessError as exc:
            return exc.returncode or 1, exc.stdout or "", exc.stderr or ""
        except OSError as exc:
            return 1, "", str(exc)

    pipe_target = subprocess.PIPE if capture_output else None
    try:
        process = effective_popen(
            cmd,
            cwd=cwd,
            stdout=pipe_target,
            stderr=pipe_target,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        return 1, "", str(exc)

    try:
        while True:
            try:
                stdout, stderr = process.communicate(timeout=poll_interval)
                return process.returncode, stdout or "", stderr or ""
            except subprocess.TimeoutExpired:
                if abort_check():
                    terminate_process_tree(process)
                    try:
                        process.communicate(timeout=1)
                    except Exception:
                        pass
                    raise SkipRequested()
    finally:
        for stream_name in ("stdout", "stderr"):
            stream = getattr(process, stream_name, None)
            close_fn = getattr(stream, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass


def poll_skip_key():
    """Non-blocking check for 's'/'S' keypress in an interactive terminal."""
    try:
        if not sys.stdin or not sys.stdin.isatty():
            return False
        if sys.platform == "win32":
            import msvcrt
            skipped = False
            while msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    continue
                if ch in ("s", "S"):
                    skipped = True
            return skipped
        import select
        skipped = False
        try:
            fd = sys.stdin.fileno()
        except Exception:
            fd = None
        use_raw_fd = isinstance(fd, int) and not isinstance(fd, bool)
        while True:
            target = fd if use_raw_fd else sys.stdin
            ready, _, _ = select.select([target], [], [], 0)
            if not ready:
                break
            if use_raw_fd:
                raw = os.read(fd, 1)
                if not raw:
                    break
                ch = raw.decode("utf-8", errors="ignore")
            else:
                ch = sys.stdin.read(1)
                if not ch:
                    break
            if ch in ("s", "S"):
                skipped = True
        return skipped
    except Exception:
        pass
    return False


def wait_for_network(
    on_pause=None,
    on_resume=None,
    check_interval=5.0,
    hosts=DEFAULT_HOSTS,
    timeout=3.0,
    sleep_fn=None,
    check_fn=None,
    initial_offline=False,
    abort_check=None,
):
    """
    Block until network connectivity is available.
    Returns total seconds spent paused (0.0 if already online).
    Raises SkipRequested if abort_check() returns True while waiting.
    """
    if abort_check and abort_check():
        raise SkipRequested()
    probe = check_fn or (lambda: is_network_available(hosts=hosts, timeout=timeout))
    if not initial_offline and probe():
        return 0.0

    start = time.monotonic()
    if on_pause:
        on_pause()

    while True:
        if abort_check and abort_check():
            raise SkipRequested()
        sleep_abortable(check_interval, sleep_fn=sleep_fn, abort_check=abort_check, step=0.2)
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
    sleep_fn=None,
    check_interval=5.0,
    on_pause=None,
    on_resume=None,
    retry_delay=3.0,
    stop_on_non_network=False,
    abort_check=None,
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
    auth_refreshed = False

    while True:
        wait_for_network(
            on_pause=on_pause,
            on_resume=on_resume,
            check_interval=check_interval,
            sleep_fn=sleep_fn,
            check_fn=probe,
            abort_check=abort_check,
        )
        code, stdout, stderr = exec_fn()
        if code == 0:
            return code, stdout, stderr

        if abort_check and abort_check():
            raise SkipRequested()

        combined = f"{stdout or ''}\n{stderr or ''}"
        if not auth_refreshed and is_glab_auth_expired_error(combined):
            auth_refreshed = True
            if refresh_glab_oauth_if_expired():
                continue

        if not probe():
            wait_for_network(
                on_pause=on_pause,
                on_resume=on_resume,
                check_interval=check_interval,
                sleep_fn=sleep_fn,
                check_fn=probe,
                initial_offline=True,
                abort_check=abort_check,
            )
            failures = 0
            continue

        is_rl = is_rate_limit_error(combined)
        if stop_on_non_network and not is_network_error(combined) and not is_rl:
            return code, stdout, stderr

        failures += 1
        if failures >= max_attempts:
            return code, stdout, stderr
        delay = max(retry_delay, 10.0) if (is_rl and sleep_fn is None and retry_delay > 0) else retry_delay
        if delay > 0:
            sleep_abortable(delay, sleep_fn=sleep_fn, abort_check=abort_check, step=0.2)
