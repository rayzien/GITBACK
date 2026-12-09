from unittest.mock import patch
import pytest

import gitback.network as network_mod
from gitback.network import (
    is_network_error,
    wait_for_network,
    run_with_network_pause,
    read_runtime_state,
    write_runtime_state,
    clear_runtime_state,
)


def test_is_network_error_detects_transient_network_failures():
    assert is_network_error("fatal: unable to access 'https://github.com/a/b.git/': Could not resolve host: github.com") is True
    assert is_network_error("ssh: connect to host gitlab.com port 22: Network is unreachable") is True
    assert is_network_error("error connecting to api.github.com: dial tcp: lookup api.github.com: no such host") is True
    assert is_network_error("Recv failure: Connection reset by peer") is True
    assert is_network_error("Get \"https://api.github.com\": net/http: TLS handshake timeout") is True
    assert is_network_error("HTTP 503 Service Unavailable") is True
    assert is_network_error("Recv failure: Connection was reset") is True
    assert is_network_error("Send failure: Connection was aborted") is True


def test_is_network_error_ignores_non_network_errors():
    assert is_network_error("remote: GitLab: You are not allowed to force push code to a protected branch") is False
    assert is_network_error('{"message": "404 Project Not Found"}') is False
    assert is_network_error("fatal: repository not found") is False
    assert is_network_error("") is False


def test_wait_for_network_returns_immediately_when_online():
    paused = []
    resumed = []
    sleeps = []

    waited = wait_for_network(
        check_fn=lambda: True,
        sleep_fn=lambda s: sleeps.append(s),
        on_pause=lambda: paused.append(True),
        on_resume=lambda elapsed: resumed.append(elapsed),
        check_interval=5.0,
    )

    assert waited == 0.0
    assert paused == []
    assert resumed == []
    assert sleeps == []


def test_wait_for_network_pauses_and_resumes_when_back_online():
    states = iter([False, False, False, True])
    paused = []
    resumed = []
    sleeps = []

    waited = wait_for_network(
        check_fn=lambda: next(states),
        sleep_fn=lambda s: sleeps.append(s),
        on_pause=lambda: paused.append(True),
        on_resume=lambda elapsed: resumed.append(elapsed),
        check_interval=5.0,
    )

    assert len(paused) == 1
    assert len(resumed) == 1
    assert sleeps == [5.0, 5.0, 5.0]
    assert waited >= 0.0


def test_run_with_network_pause_retries_after_network_restored_without_burning_attempts():
    # First two calls fail with network drop, third call succeeds.
    # Even with retries=1 for normal errors, network errors pause and recover!
    calls = []
    network_states = iter([False, True, False, True, True, False, True])
    sleeps = []

    def exec_fn():
        calls.append(len(calls) + 1)
        if len(calls) <= 2:
            return 1, "", "fatal: unable to access 'https://github.com/a/b.git': Could not resolve host: github.com"
        return 0, "ok", ""

    code, out, err = run_with_network_pause(
        exec_fn,
        retries=1,
        check_fn=lambda: next(network_states, True),
        sleep_fn=lambda s: sleeps.append(s),
        check_interval=2.0,
    )

    assert code == 0
    assert out == "ok"
    assert len(calls) == 3
    assert len(sleeps) >= 2


def test_run_with_network_pause_stops_after_non_network_retries_exhausted():
    calls = []

    def exec_fn():
        calls.append(1)
        return 1, "", "remote: GitLab: You are not allowed to force push code to a protected branch"

    code, out, err = run_with_network_pause(
        exec_fn,
        retries=2,
        check_fn=lambda: True,
        sleep_fn=lambda s: None,
    )

    assert code == 1
    assert "protected branch" in err
    assert len(calls) == 2


def test_run_with_network_pause_bounds_transient_error_when_probe_stays_online():
    calls = []
    sleeps = []

    def exec_fn():
        calls.append(1)
        if len(calls) > 5:
            raise AssertionError("infinite zero-delay loop detected")
        return 1, "", "HTTP 502 Bad Gateway"

    code, out, err = run_with_network_pause(
        exec_fn,
        retries=2,
        check_fn=lambda: True,
        sleep_fn=lambda s: sleeps.append(s),
        retry_delay=1.5,
    )

    assert code == 1
    assert "502" in err
    assert len(calls) == 2
    assert sleeps == [1.5]


def test_runtime_state_respects_patched_default_path(tmp_path):
    custom = tmp_path / "custom_state.json"
    with patch.object(network_mod, "DEFAULT_STATE_PATH", str(custom)):
        write_runtime_state({"state": "RUNNING", "repo": "alpha"})
        assert custom.exists()
        assert read_runtime_state()["repo"] == "alpha"
        clear_runtime_state()
        assert not custom.exists()
        assert read_runtime_state() is None


def test_runtime_state_roundtrip(tmp_path):
    state_file = tmp_path / "state.json"
    write_runtime_state({"state": "PAUSED_NETWORK", "repo": "demo"}, path=state_file)
    loaded = read_runtime_state(path=state_file)
    assert loaded["state"] == "PAUSED_NETWORK"
    assert loaded["repo"] == "demo"
    clear_runtime_state(path=state_file)
    assert read_runtime_state(path=state_file) is None
