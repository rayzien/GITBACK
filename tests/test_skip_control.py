import argparse
from io import StringIO
from unittest.mock import MagicMock, patch
import subprocess
import time

import pytest

import gitback.backup_script as backup_script
import gitback.logger as logger_mod
import gitback.main as main_mod
import gitback.network as network_mod


def test_skip_signal_roundtrip_and_repo_matching(tmp_path):
    skip_file = tmp_path / ".gitback_skip"
    with patch.object(network_mod, "DEFAULT_SKIP_PATH", str(skip_file)):
        network_mod.request_skip("big-repo")
        assert skip_file.exists()
        # Different repo does not consume skip targeted at big-repo
        assert network_mod.consume_skip("other-repo") is False
        assert skip_file.exists()
        # Matching repo consumes and deletes the signal
        assert network_mod.consume_skip("big-repo") is True
        assert not skip_file.exists()


def test_wait_for_network_raises_skip_requested_while_paused():
    with pytest.raises(network_mod.SkipRequested):
        network_mod.wait_for_network(
            check_fn=lambda: False,
            sleep_fn=lambda s: None,
            abort_check=lambda: True,
        )


def test_backup_logger_run_command_aborts_stalled_process_on_skip(tmp_path):
    skip_file = tmp_path / ".gitback_skip"
    state_file = tmp_path / ".gitback_state.json"
    terminated = []
    skip_sent = []

    class HangingProcess:
        def __init__(self):
            self.returncode = None
            self.stdout = self

        def read(self, n):
            if not skip_sent:
                skip_sent.append(True)
                network_mod.request_skip("slow-repo")
            time.sleep(0.1)
            return b""

        def poll(self):
            return self.returncode

        def terminate(self):
            terminated.append(True)
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            return self.returncode

    with patch.object(logger_mod.subprocess, "Popen", return_value=HangingProcess()), \
         patch("gitback.network.is_network_available", return_value=True), \
         patch.object(network_mod, "DEFAULT_SKIP_PATH", str(skip_file)), \
         patch.object(network_mod, "DEFAULT_STATE_PATH", str(state_file)), \
         patch("gitback.logger.poll_skip_key", return_value=False):
        with logger_mod.BackupLogger(total_repos=1) as bl:
            bl.set_current_repo("slow-repo")
            with pytest.raises(network_mod.SkipRequested):
                bl.run_command(["git", "clone", "x"], description="Cloning slow-repo")

    assert terminated == [True]


def test_run_backup_skip_during_migrate_releases_keeps_mirror_and_counts_skipped_once(tmp_path):
    recorded_stats = []
    repos_json = (
        '[{"name": "repo1", "visibility": "PUBLIC", "url": "https://github.com/u/repo1", "diskUsage": 10}]'
    )
    repos_dir = tmp_path / "repos"
    repos_dir.mkdir(exist_ok=True)

    class FakeLogger:
        def __init__(self, total_repos):
            self.stats = {"success": 0, "skipped": 0, "failed": 0, "retries": 0, "total": total_repos}
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def set_current_repo(self, name): pass
        def log_info(self, msg): pass
        def log_warning(self, msg): pass
        def log_error(self, msg): pass
        def update_stats(self, status="success", retries_used=0):
            self.stats[status] += 1
            recorded_stats.append(dict(self.stats))
        def update_overall(self, advance=1): pass
        def run_command(self, cmd, cwd=None, description="", retries=1):
            if cmd[:2] == ["git", "clone"]:
                mirror = repos_dir / "repo1.git"
                mirror.mkdir(parents=True, exist_ok=True)
                (mirror / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            return 0, "ok"

    def fake_run_cmd(cmd, cwd=None, check=True, capture_output=True, retries=3):
        if "api" in cmd and "user" in cmd:
            return '{"username": "thefeonix14"}'
        if cmd[:2] == ["gh", "repo"]:
            return repos_json
        if cmd[:2] == ["git", "remote"]:
            return "origin\ngitlab"
        if cmd[:2] == ["git", "rev-list"]:
            return "abc123"
        return ""

    with patch.object(backup_script, "ensure_auth"), \
         patch.object(backup_script, "check_network_allowed", return_value=True), \
         patch.object(backup_script, "get_github_user", return_value="rayzien"), \
         patch.object(backup_script, "ensure_gitlab_repo", return_value=True), \
         patch.object(backup_script, "check_gitlab_up_to_date", return_value=False), \
         patch.object(backup_script, "migrate_releases", side_effect=network_mod.SkipRequested("repo1")), \
         patch.object(backup_script, "run_cmd", side_effect=fake_run_cmd), \
         patch.object(backup_script, "BackupLogger", FakeLogger), \
         patch.object(backup_script.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
         patch.object(backup_script.os.path, "dirname", return_value=str(tmp_path)):
        backup_script.run_backup(target_repos=["repo1"], ignore_network=True)

    # Stats must count repo1 once (skipped), not both success and skipped, and completed clone must be preserved.
    assert recorded_stats[-1]["success"] == 0
    assert recorded_stats[-1]["skipped"] == 1
    assert (repos_dir / "repo1.git" / "HEAD").exists()


def test_verify_backups_skips_active_repo_on_skip_during_network_pause_and_tracks_state(tmp_path):
    import sys
    import gitback.verify_backups as verify_mod

    skip_file = tmp_path / ".gitback_skip"
    state_file = tmp_path / ".gitback_state.json"

    def fake_run(cmd, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace"):
        if cmd[:3] == ["gh", "api", "user"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="rayzien\n", stderr="")
        if "api" in cmd and cmd[-1] == "user":
            return subprocess.CompletedProcess(cmd, 0, stdout='{"username": "thefeonix14"}', stderr="")
        if cmd[:3] == ["gh", "repo", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='[{"name": "slow-repo"}, {"name": "fast-repo"}]', stderr="")
        if cmd[:3] == ["gh", "release", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        if "slow-repo" in " ".join(cmd):
            # Simulate skip requested while slow-repo is verifying during a network outage
            network_mod.request_skip("slow-repo")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Could not resolve host: gitlab.com")
        if "fast-repo" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout='{"id": 1}', stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_net_available(*args, **kwargs):
        # Return False only after slow-repo triggers skip so wait_for_network would hang without abort_check!
        return not skip_file.exists()

    out_buf = StringIO()
    test_console = verify_mod.Console(file=out_buf, force_terminal=False, width=120)

    sleep_calls = 0

    def fake_sleep(secs):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls > 5:
            raise RuntimeError("wait_for_network did not abort on skip")

    with patch.object(verify_mod, "ensure_auth"), \
         patch.object(verify_mod, "console", test_console), \
         patch.object(verify_mod.subprocess, "run", side_effect=fake_run), \
         patch("gitback.network.is_network_available", side_effect=fake_net_available), \
         patch("gitback.network.time.sleep", side_effect=fake_sleep), \
         patch.object(network_mod, "DEFAULT_SKIP_PATH", str(skip_file)), \
         patch.object(network_mod, "DEFAULT_STATE_PATH", str(state_file)), \
         patch.object(sys, "argv", ["gitback.verify_backups", "--yes"]):
        verify_mod.main()

    rendered = out_buf.getvalue()
    assert "slow-repo" in rendered
    assert "[SKIPPED]" in rendered
    assert "fast-repo" in rendered
    assert "[SYNCED]" in rendered
    assert not state_file.exists()


def test_poll_skip_key_ignores_windows_extended_scan_code_s():
    import types
    fake_keys = ["\xe0", "S"]  # Windows Delete key scan code sequence is \xe0 + 'S'

    class FakeMsvcrt:
        @staticmethod
        def kbhit():
            return bool(fake_keys)

        @staticmethod
        def getwch():
            return fake_keys.pop(0)

    fake_stdin = MagicMock()
    fake_stdin.isatty.return_value = True

    with patch("sys.platform", "win32"), \
         patch("sys.stdin", fake_stdin), \
         patch.dict("sys.modules", {"msvcrt": FakeMsvcrt}):
        assert network_mod.poll_skip_key() is False
        assert fake_keys == []

        # Holding/double-tapping 's' returns True once and drains the second buffered 's'
        fake_keys.extend(["s", "s"])
        assert network_mod.poll_skip_key() is True
        assert fake_keys == []


def test_run_backup_handles_skip_requested_and_excludes_skip_repos(tmp_path):
    processed = []

    class FakeLogger:
        def __init__(self, total_repos):
            self.stats = {"success": 0, "skipped": 0, "failed": 0, "retries": 0, "total": total_repos}
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def set_current_repo(self, name): processed.append(name)
        def log_info(self, msg): pass
        def log_warning(self, msg): pass
        def log_error(self, msg): pass
        def update_stats(self, status="success", retries_used=0):
            self.stats[status] += 1
        def update_overall(self, advance=1): pass
        def run_command(self, cmd, cwd=None, description="", retries=1):
            if "repo1" in description:
                raise network_mod.SkipRequested("repo1")
            return 0, "ok"

    repos_json = (
        '[{"name": "skip-me", "visibility": "PUBLIC", "url": "https://github.com/u/skip-me", "diskUsage": 10},'
        ' {"name": "repo1", "visibility": "PUBLIC", "url": "https://github.com/u/repo1", "diskUsage": 10},'
        ' {"name": "repo2", "visibility": "PUBLIC", "url": "https://github.com/u/repo2", "diskUsage": 10}]'
    )

    def fake_run_cmd(cmd, cwd=None, check=True, capture_output=True, retries=3):
        if "api" in cmd and "user" in cmd:
            return '{"username": "thefeonix14"}'
        if cmd[:2] == ["gh", "repo"]:
            return repos_json
        if cmd[:2] == ["git", "remote"]:
            return "origin\ngitlab"
        if cmd[:2] == ["git", "rev-list"]:
            return ""
        return ""

    with patch.object(backup_script, "ensure_auth"), \
         patch.object(backup_script, "check_network_allowed", return_value=True), \
         patch.object(backup_script, "get_github_user", return_value="rayzien"), \
         patch.object(backup_script, "ensure_gitlab_repo", return_value=True), \
         patch.object(backup_script, "migrate_releases"), \
         patch.object(backup_script, "run_cmd", side_effect=fake_run_cmd), \
         patch.object(backup_script, "BackupLogger", FakeLogger), \
         patch.object(backup_script.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
         patch.object(backup_script.os.path, "dirname", return_value=str(tmp_path)):
        backup_script.run_backup(skip_repos=["skip-me"], ignore_network=True)

    assert "skip-me" not in processed
    assert processed == ["repo1", "repo2"]


def test_gitback_skip_command_signals_active_repo(tmp_path):
    skip_file = tmp_path / ".gitback_skip"
    with patch("gitback.main._get_running_gitback_processes", return_value=["PID 77777 (gitback.exe): gitback -v -y"]), \
         patch("gitback.main.read_runtime_state", return_value={"pid": 77777, "repo": "huge-repo", "state": "RUNNING"}), \
         patch.object(network_mod, "DEFAULT_SKIP_PATH", str(skip_file)):
        ok = main_mod.trigger_skip()

    assert ok is True
    assert skip_file.exists()


def test_gitback_skip_command_when_idle_returns_false(tmp_path):
    skip_file = tmp_path / ".gitback_skip"
    with patch("gitback.main._get_running_gitback_processes", return_value=[]), \
         patch("gitback.main.read_runtime_state", return_value=None), \
         patch.object(network_mod, "DEFAULT_SKIP_PATH", str(skip_file)):
        ok = main_mod.trigger_skip()

    assert ok is False
    assert not skip_file.exists()


def test_wait_for_network_slices_default_sleep_when_abort_check_provided():
    sleep_slices = []
    checks = [False, False, False, True]

    with patch("gitback.network.time.sleep", side_effect=lambda s: sleep_slices.append(s)):
        with pytest.raises(network_mod.SkipRequested):
            network_mod.wait_for_network(
                check_fn=lambda: False,
                check_interval=5.0,
                abort_check=lambda: checks.pop(0) if checks else True,
            )

    assert len(sleep_slices) == 2
    assert all(s <= 0.25 for s in sleep_slices)


def test_run_live_progress_skip_key_signals_active_repo_and_exits_on_interrupt(tmp_path):
    skip_file = tmp_path / ".gitback_skip"
    poll_results = iter([True, False])
    sleeps = {"count": 0}

    def fake_sleep(_secs):
        sleeps["count"] += 1
        if sleeps["count"] >= 2:
            raise KeyboardInterrupt()

    out_buf = StringIO()
    test_console = main_mod.Console(file=out_buf, force_terminal=False, width=120)

    with patch("gitback.main.console", test_console), \
         patch("gitback.main._get_status_context", return_value=("rayzien", "thefeonix14", str(tmp_path), 10)), \
         patch("gitback.main._get_running_gitback_processes", return_value=["PID 77777 (gitback.exe): gitback -v -y"]), \
         patch("gitback.main.read_runtime_state", return_value={"pid": 77777, "repo": "target-repo", "done": 1, "total": 10, "state": "RUNNING"}), \
         patch("gitback.main.is_network_available", return_value=True), \
         patch("gitback.main.poll_skip_key", side_effect=lambda: next(poll_results, False)), \
         patch("time.sleep", side_effect=fake_sleep), \
         patch.object(network_mod, "DEFAULT_SKIP_PATH", str(skip_file)):
        main_mod.run_live_progress()

    assert skip_file.exists()
    assert "Exited live progress monitor" in out_buf.getvalue()


def test_verify_backups_run_cmd_aborts_hanging_process_on_skip(tmp_path):
    import sys
    import gitback.verify_backups as verify_mod

    skip_file = tmp_path / ".gitback_skip"
    tok = verify_mod._verify_ctx.set({"repo": "slow-repo", "done": 0, "total": 1})
    calls = {"n": 0}

    def fake_consume(repo=None):
        calls["n"] += 1
        return calls["n"] >= 2

    start = time.monotonic()
    try:
        with patch("gitback.network.is_network_available", return_value=True), \
             patch("gitback.verify_backups.poll_skip_key", return_value=False), \
             patch("gitback.verify_backups.consume_skip", side_effect=fake_consume):
            with pytest.raises(network_mod.SkipRequested):
                verify_mod.run_cmd([sys.executable, "-c", "import time; time.sleep(5)"])
    finally:
        verify_mod._verify_ctx.reset(tok)

    assert time.monotonic() - start < 2.0


def test_backup_script_run_cmd_status_aborts_hanging_process_on_skip():
    import sys
    calls = {"n": 0}

    def fake_abort():
        calls["n"] += 1
        return calls["n"] >= 2

    tok = backup_script._active_abort_check.set(fake_abort)
    start = time.monotonic()
    try:
        with patch("gitback.network.is_network_available", return_value=True):
            with pytest.raises(network_mod.SkipRequested):
                backup_script.run_cmd_status([sys.executable, "-c", "import time; time.sleep(5)"])
    finally:
        backup_script._active_abort_check.reset(tok)

    assert time.monotonic() - start < 2.0


def test_consume_skip_returns_false_on_missing_file_race_and_request_skip_reports_error(tmp_path):
    skip_file = tmp_path / ".gitback_skip"
    with patch.object(network_mod, "DEFAULT_SKIP_PATH", str(skip_file)):
        with patch("gitback.network.os.path.exists", return_value=True), \
             patch("builtins.open", side_effect=FileNotFoundError("deleted")):
            assert network_mod.consume_skip("repo1") is False

        with patch("gitback.network.os.replace", side_effect=PermissionError("locked")), \
             patch("gitback.network.time.sleep", return_value=None):
            assert network_mod.request_skip("repo1") is False

        out_buf = StringIO()
        test_console = main_mod.Console(file=out_buf, force_terminal=False, width=120)
        with patch("gitback.main.console", test_console), \
             patch("gitback.main._get_running_gitback_processes", return_value=["PID 1 (gitback.exe): gitback -b"]), \
             patch("gitback.main.read_runtime_state", return_value={"pid": 1, "repo": "repo1"}), \
             patch("gitback.main.request_skip", return_value=False):
            ok = main_mod.trigger_skip()
        assert ok is False
        assert "Skip signal sent" not in out_buf.getvalue()


def test_interactive_menu_forwards_skip_repos():
    args = argparse.Namespace(direct=False, ignore_network=False, skip=["skip-a"])

    with patch("gitback.main.Prompt.ask", return_value="1"), \
         patch("gitback.main.Confirm.ask", return_value=False), \
         patch("gitback.main.run_backup") as mock_run:
        main_mod.interactive_menu(args)
    mock_run.assert_called_once_with(direct_import=False, ignore_network=False, skip_repos=["skip-a"])

    with patch("gitback.main.Prompt.ask", side_effect=["2", "repoX"]), \
         patch("gitback.main.Confirm.ask", return_value=False), \
         patch("gitback.main.run_backup") as mock_run2:
        main_mod.interactive_menu(args)
    mock_run2.assert_called_once_with(target_repos=["repoX"], direct_import=False, ignore_network=False, skip_repos=["skip-a"])

    captured_argv = []
    with patch("gitback.main.Prompt.ask", return_value="3"), \
         patch("gitback.main.Confirm.ask", side_effect=[True, False]), \
         patch("gitback.main.verify_main", side_effect=lambda: captured_argv.extend(main_mod.sys.argv)):
        main_mod.interactive_menu(args)
    assert "--skip" in captured_argv
    assert "skip-a" in captured_argv


def test_main_cli_skip_and_skip_flag_dispatch():
    import sys

    with patch("gitback.main.trigger_skip") as mock_skip, \
         patch.object(sys, "argv", ["gitback", "skip"]):
        main_mod.main()
    mock_skip.assert_called_once_with()

    with patch("gitback.main.run_backup") as mock_backup, \
         patch.object(sys, "argv", ["gitback", "backup", "--skip", "a", "b"]):
        main_mod.main()
    mock_backup.assert_called_once_with(target_repos=None, direct_import=False, ignore_network=False, skip_repos=["a", "b"])

    captured_verify = []
    with patch("gitback.main.verify_main", side_effect=lambda: captured_verify.extend(sys.argv)), \
         patch.object(sys, "argv", ["gitback", "verify", "-y", "--skip", "a"]):
        main_mod.main()
    assert captured_verify == ["gitback", "-y", "--skip", "a"]


def test_verify_backups_respects_cli_skip_and_qualifies_summary_on_poll_skip(tmp_path):
    import sys
    import gitback.verify_backups as verify_mod

    skip_file = tmp_path / ".gitback_skip"
    state_file = tmp_path / ".gitback_state.json"

    def fake_run(cmd, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace"):
        if cmd[:3] == ["gh", "api", "user"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="rayzien\n", stderr="")
        if "api" in cmd and cmd[-1] == "user":
            return subprocess.CompletedProcess(cmd, 0, stdout='{"username": "thefeonix14"}', stderr="")
        if cmd[:3] == ["gh", "repo", "list"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout='[{"name": "excluded-repo"}, {"name": "key-skipped"}, {"name": "synced-repo"}]',
                stderr="",
            )
        if cmd[:3] == ["gh", "release", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"id": 1}', stderr="")

    out_buf = StringIO()
    test_console = verify_mod.Console(file=out_buf, force_terminal=False, width=120)
    poll_seq = iter([True, False, False])

    with patch.object(verify_mod, "ensure_auth"), \
         patch.object(verify_mod, "console", test_console), \
         patch.object(verify_mod.subprocess, "run", side_effect=fake_run), \
         patch("gitback.network.is_network_available", return_value=True), \
         patch("gitback.verify_backups.poll_skip_key", side_effect=lambda: next(poll_seq, False)), \
         patch.object(network_mod, "DEFAULT_SKIP_PATH", str(skip_file)), \
         patch.object(network_mod, "DEFAULT_STATE_PATH", str(state_file)), \
         patch.object(sys, "argv", ["gitback.verify_backups", "--skip", "excluded-repo"]):
        verify_mod.main()

    rendered = out_buf.getvalue()
    assert "excluded-repo" not in rendered
    assert "key-skipped" in rendered
    assert "[SKIPPED]" in rendered
    assert "synced-repo" in rendered
    assert "skipped repo" in rendered
    assert "100% of your code and releases" not in rendered


def test_run_backup_partial_clone_deleted_on_skip_before_clone_completes(tmp_path):
    repos_dir = tmp_path / "repos"
    repos_dir.mkdir(exist_ok=True)
    partial_mirror = repos_dir / "partial-repo.git"

    class FakeLogger:
        def __init__(self, total_repos): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def set_current_repo(self, name): pass
        def log_info(self, msg): pass
        def log_warning(self, msg): pass
        def log_error(self, msg): pass
        def update_stats(self, **kw): pass
        def update_overall(self, advance=1): pass
        def run_command(self, cmd, cwd=None, description="", retries=1):
            partial_mirror.mkdir(parents=True, exist_ok=True)
            (partial_mirror / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            raise network_mod.SkipRequested("partial-repo")

    def fake_run_cmd(cmd, cwd=None, check=True, capture_output=True, retries=3):
        if "api" in cmd and "user" in cmd:
            return '{"username": "thefeonix14"}'
        if cmd[:2] == ["gh", "repo"]:
            return '[{"name": "partial-repo", "visibility": "PUBLIC", "url": "https://github.com/u/partial-repo", "diskUsage": 10}]'
        return ""

    with patch.object(backup_script, "ensure_auth"), \
         patch.object(backup_script, "check_network_allowed", return_value=True), \
         patch.object(backup_script, "get_github_user", return_value="rayzien"), \
         patch.object(backup_script, "ensure_gitlab_repo", return_value=True), \
         patch.object(backup_script, "run_cmd", side_effect=fake_run_cmd), \
         patch.object(backup_script, "BackupLogger", FakeLogger), \
         patch.object(backup_script.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
         patch.object(backup_script.os.path, "dirname", return_value=str(tmp_path)):
        backup_script.run_backup(target_repos=["partial-repo"], ignore_network=True)

    assert not partial_mirror.exists()


def test_migrate_releases_cleans_temp_dir_and_resets_context_on_skip(tmp_path):
    created_dirs = []
    orig_mkdtemp = backup_script.tempfile.mkdtemp if hasattr(backup_script, "tempfile") else __import__("tempfile").mkdtemp

    def track_mkdtemp():
        d = orig_mkdtemp(dir=str(tmp_path))
        created_dirs.append(d)
        return d

    logger = MagicMock()
    logger.run_command.side_effect = network_mod.SkipRequested("demo")

    def fake_run_cmd(cmd, cwd=None, check=True, capture_output=True, retries=3):
        if "release" in cmd and "list" in cmd:
            return '[{"tagName": "v1.0.0", "name": "v1.0.0"}]'
        if "api" in cmd:
            return "[]"
        return ""

    with patch.object(backup_script, "ensure_auth"), \
         patch.object(backup_script, "check_network_allowed", return_value=True), \
         patch.object(backup_script, "run_cmd", side_effect=fake_run_cmd), \
         patch("tempfile.mkdtemp", side_effect=track_mkdtemp):
        with pytest.raises(network_mod.SkipRequested):
            backup_script.migrate_releases("demo", "rayzien", "thefeonix14", logger, ignore_network=True)

    assert len(created_dirs) == 1
    assert not __import__("pathlib").Path(created_dirs[0]).exists()
    assert backup_script._active_abort_check.get() is None


def test_posix_poll_skip_key_drains_buffered_bytes():
    buffered = ["a", "S", "\n"]

    class FakeStdin:
        def isatty(self): return True
        def read(self, n): return buffered.pop(0) if buffered else ""

    class FakeSelect:
        @staticmethod
        def select(r, w, x, timeout=0):
            return ([r[0]], [], []) if buffered else ([], [], [])

    with patch("sys.platform", "linux"), \
         patch("sys.stdin", FakeStdin()), \
         patch.dict("sys.modules", {"select": FakeSelect}):
        assert network_mod.poll_skip_key() is True
    assert buffered == []


def test_terminate_process_tree_invokes_taskkill_on_windows_even_when_parent_exits_fast():
    fake_proc = MagicMock()
    fake_proc.pid = 43210
    fake_proc.terminate.return_value = None
    fake_proc.wait.return_value = 0

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch("sys.platform", "win32"), \
         patch.object(network_mod.subprocess, "run", side_effect=fake_run):
        network_mod.terminate_process_tree(fake_proc)

    assert any("taskkill" in c[0] and "/T" in c and "43210" in c for c in calls)


def test_posix_poll_skip_key_reads_raw_fd_when_fileno_available():
    raw_bytes = [b"x", b"s"]

    class FakeRawStdin:
        def isatty(self): return True
        def fileno(self): return 9

    class FakeSelect:
        @staticmethod
        def select(r, w, x, timeout=0):
            return ([9], [], []) if raw_bytes else ([], [], [])

    def fake_os_read(fd, n):
        assert fd == 9
        return raw_bytes.pop(0) if raw_bytes else b""

    with patch("sys.platform", "linux"), \
         patch("sys.stdin", FakeRawStdin()), \
         patch("gitback.network.os.read", side_effect=fake_os_read), \
         patch.dict("sys.modules", {"select": FakeSelect}):
        assert network_mod.poll_skip_key() is True
    assert raw_bytes == []


def test_backup_logger_streams_step_progress_and_logs_to_runtime_state(tmp_path):
    state_file = tmp_path / "state.json"
    skip_file = tmp_path / "skip.json"
    snapshots = []

    class FakeProcess:
        def __init__(self):
            self._data = iter(b"Receiving objects:  55% (11/20)\rReceiving objects: 100% (20/20)\n")
            self.returncode = 0
            self.stdout = self

        def read(self, n):
            try:
                return bytes([next(self._data)])
            except StopIteration:
                return b""

        def poll(self):
            return self.returncode

        def wait(self):
            return self.returncode

    orig_write = network_mod.write_runtime_state

    def capture_write(state, path=None):
        snapshots.append(dict(state))
        return orig_write(state, path=path)

    with patch.object(logger_mod.subprocess, "Popen", return_value=FakeProcess()), \
         patch("gitback.network.is_network_available", return_value=True), \
         patch.object(network_mod, "DEFAULT_STATE_PATH", str(state_file)), \
         patch.object(network_mod, "DEFAULT_SKIP_PATH", str(skip_file)), \
         patch("gitback.logger.write_runtime_state", side_effect=capture_write):
        with logger_mod.BackupLogger(total_repos=2) as bl:
            bl.set_current_repo("ytdlnis")
            bl.log_info("Processing [bold]ytdlnis[/]")
            code, _ = bl.run_command(["git", "fetch"], description="Fetching ytdlnis")

    assert code == 0
    assert any(s.get("detail") == "Fetching ytdlnis" and s.get("step_pct") == 55 for s in snapshots)
    assert any("Processing ytdlnis" in "\n".join(s.get("logs", [])) for s in snapshots)


def test_status_and_live_progress_render_operation_detail_and_live_logs(tmp_path):
    runtime = {
        "state": "RUNNING",
        "repo": "ytdlnis",
        "done": 3,
        "total": 170,
        "pid": 10176,
        "detail": "Cloning ytdlnis (Attempt 1)",
        "step_pct": 42,
        "step_line": "Receiving objects: 42% (84/200)",
        "logs": ["[12:25:01] [i] Processing ytdlnis", "[12:25:02] [i] Cloning ytdlnis (Attempt 1)"],
    }

    with patch("gitback.main._get_running_gitback_processes", return_value=["PID 10176 (python.exe): gitback"]), \
         patch("gitback.main.read_runtime_state", return_value=runtime), \
         patch("gitback.main.is_network_available", return_value=True):
        table = main_mod._build_status_table("pheonix14", "thefeonix14", str(tmp_path), 170)

    buf = StringIO()
    con = main_mod.Console(file=buf, force_terminal=False, width=120)
    con.print(table)
    rendered_table = buf.getvalue()
    assert "Cloning ytdlnis (Attempt 1)" in rendered_table
    assert "42%" in rendered_table
    assert "Receiving objects: 42%" in rendered_table

    live_buf = StringIO()
    live_con = main_mod.Console(file=live_buf, force_terminal=False, width=120)
    sleeps = {"n": 0}

    def stop_immediately(_s):
        sleeps["n"] += 1
        if sleeps["n"] >= 1:
            raise KeyboardInterrupt()

    with patch("gitback.main.console", live_con), \
         patch("gitback.main._get_status_context", return_value=("pheonix14", "thefeonix14", str(tmp_path), 170)), \
         patch("gitback.main._get_running_gitback_processes", return_value=["PID 10176 (python.exe): gitback"]), \
         patch("gitback.main.read_runtime_state", return_value=runtime), \
         patch("gitback.main.is_network_available", return_value=True), \
         patch("time.sleep", side_effect=stop_immediately):
        main_mod.run_live_progress()

    rendered_live = live_buf.getvalue()
    assert "Live Activity Log" in rendered_live
    assert "Cloning ytdlnis (Attempt 1)" in rendered_live


def test_verify_backups_streams_verification_logs_to_runtime_state(tmp_path):
    import sys
    import gitback.verify_backups as verify_mod

    skip_file = tmp_path / ".gitback_skip"
    state_file = tmp_path / ".gitback_state.json"
    snapshots = []

    def fake_run(cmd, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace"):
        if cmd[:3] == ["gh", "api", "user"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="pheonix14\n", stderr="")
        if "api" in cmd and cmd[-1] == "user":
            return subprocess.CompletedProcess(cmd, 0, stdout='{"username": "thefeonix14"}', stderr="")
        if cmd[:3] == ["gh", "repo", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='[{"name": "alpha-repo"}]', stderr="")
        if cmd[:3] == ["gh", "release", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"id": 1}', stderr="")

    orig_write = network_mod.write_runtime_state

    def capture_write(state, path=None):
        snapshots.append(dict(state))
        return orig_write(state, path=path)

    out_buf = StringIO()
    test_console = verify_mod.Console(file=out_buf, force_terminal=False, width=120)

    with patch.object(verify_mod, "ensure_auth"), \
         patch.object(verify_mod, "console", test_console), \
         patch.object(verify_mod.subprocess, "run", side_effect=fake_run), \
         patch("gitback.network.is_network_available", return_value=True), \
         patch("gitback.verify_backups.write_runtime_state", side_effect=capture_write), \
         patch.object(network_mod, "DEFAULT_SKIP_PATH", str(skip_file)), \
         patch.object(network_mod, "DEFAULT_STATE_PATH", str(state_file)), \
         patch.object(sys, "argv", ["gitback.verify_backups"]):
        verify_mod.main()

    assert any("alpha-repo" in "\n".join(s.get("logs", [])) and "SYNCED" in "\n".join(s.get("logs", [])) for s in snapshots)
