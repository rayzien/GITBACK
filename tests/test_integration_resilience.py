from io import StringIO
from unittest.mock import MagicMock, patch
import subprocess
import sys

import gitback.backup_script as backup_script
import gitback.logger as logger_mod
import gitback.main as main_mod
import gitback.network as network_mod
import gitback.verify_backups as verify_mod


def test_backup_logger_run_command_pauses_and_resumes_on_network_drop(tmp_path):
    state_file = tmp_path / "state.json"
    attempt_calls = []

    class FakeProcess:
        def __init__(self, lines, returncode):
            self._data = iter(b"".join(lines))
            self.returncode = returncode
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

    def fake_popen(cmd, cwd=None, stdout=None, stderr=None, bufsize=0):
        attempt_calls.append(cmd)
        if len(attempt_calls) == 1:
            return FakeProcess(
                [b"fatal: unable to access 'https://github.com/u/r.git/': Could not resolve host: github.com\n"],
                returncode=128,
            )
        return FakeProcess([b"Receiving objects: 100% (5/5), done.\n"], returncode=0)

    net_checks = iter([True, False, True])

    with patch.object(logger_mod.subprocess, "Popen", side_effect=fake_popen), \
         patch("gitback.network.is_network_available", side_effect=lambda: next(net_checks, True)), \
         patch("gitback.network.time.sleep", return_value=None), \
         patch.object(network_mod, "DEFAULT_STATE_PATH", str(state_file)):
        with logger_mod.BackupLogger(total_repos=1) as bl:
            bl.set_current_repo("demo")
            code, out = bl.run_command(["git", "clone", "--mirror", "x"], description="Cloning demo")

    assert code == 0
    assert len(attempt_calls) == 2
    assert "Receiving objects" in out
    assert not state_file.exists()


def test_backup_logger_handles_popen_oserror(tmp_path):
    state_file = tmp_path / "state.json"
    skip_file = tmp_path / "skip.json"
    with patch.object(logger_mod.subprocess, "Popen", side_effect=FileNotFoundError("git missing")), \
         patch("gitback.network.is_network_available", return_value=True), \
         patch("gitback.network.time.sleep", return_value=None), \
         patch.object(network_mod, "DEFAULT_STATE_PATH", str(state_file)), \
         patch.object(network_mod, "DEFAULT_SKIP_PATH", str(skip_file)):
        with logger_mod.BackupLogger(total_repos=1) as bl:
            code, out = bl.run_command(["git", "status"], description="Missing binary", network_pause=True)

    assert code == 1


def test_backup_script_run_cmd_check_false_preserves_404_stdout():
    fake_res = subprocess.CompletedProcess(
        ["glab", "api", "/projects/u%2Fr"],
        returncode=1,
        stdout='{"message": "404 Project Not Found"}',
        stderr="",
    )
    with patch.object(backup_script.subprocess, "run", return_value=fake_res) as mock_run, \
         patch("gitback.network.is_network_available", return_value=True), \
         patch("gitback.network.time.sleep", return_value=None):
        out = backup_script.run_cmd(["glab", "api", "/projects/u%2Fr"], check=False)

    assert "404" in out
    assert mock_run.call_count == 1


def test_verify_backups_run_cmd_preserves_404_stdout():
    fake_res = subprocess.CompletedProcess(
        ["glab", "api", "/projects/u%2Fr"],
        returncode=1,
        stdout='{"message": "404 Project Not Found"}',
        stderr="",
    )
    with patch.object(verify_mod.subprocess, "run", return_value=fake_res) as mock_run, \
         patch("gitback.network.is_network_available", return_value=True), \
         patch("gitback.network.time.sleep", return_value=None):
        out = verify_mod.run_cmd(["glab", "api", "/projects/u%2Fr"])

    assert "404" in out
    assert mock_run.call_count == 1


def test_ensure_gitlab_repo_creates_missing_repo_even_on_404_nonzero_exit():
    calls = []

    def fake_run(cmd, cwd=None, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace"):
        calls.append(cmd)
        if "api" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout='{"message": "404 Project Not Found"}', stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="created", stderr="")

    with patch.object(backup_script.subprocess, "run", side_effect=fake_run), \
         patch("gitback.network.is_network_available", return_value=True):
        ok = backup_script.ensure_gitlab_repo("thefeonix14", "new-repo")

    assert ok is True
    assert any("create" in c for c in calls[1])


def test_migrate_releases_downloads_with_clobber(tmp_path):
    logger = MagicMock()
    logger.run_command.return_value = (0, "ok")

    def fake_run_cmd(cmd, cwd=None, check=True, capture_output=True, retries=3):
        if "release" in cmd and "list" in cmd:
            return '[{"tagName": "v1.0.0", "name": "v1.0.0"}]'
        if "api" in cmd:
            return "[]"
        return ""

    with patch.object(backup_script, "ensure_auth"), \
         patch.object(backup_script, "check_network_allowed", return_value=True), \
         patch.object(backup_script, "run_cmd", side_effect=fake_run_cmd):
        backup_script.migrate_releases("demo", "rayzien", "thefeonix14", logger, ignore_network=True)

    download_cmd = logger.run_command.call_args_list[0].args[0]
    assert "--clobber" in download_cmd


def test_backup_script_run_cmd_recovers_after_network_drop_even_with_check_true():
    calls = []
    net_checks = iter([True, False, True])

    def fake_run(cmd, cwd=None, check=True, capture_output=True, text=True, encoding="utf-8", errors="replace"):
        calls.append(cmd)
        if len(calls) == 1:
            return subprocess.CompletedProcess(
                cmd, returncode=1, stdout="", stderr="error connecting to api.github.com: dial tcp: no such host"
            )
        return subprocess.CompletedProcess(cmd, returncode=0, stdout='{"login": "rayzien"}\n', stderr="")

    with patch.object(backup_script.subprocess, "run", side_effect=fake_run), \
         patch("gitback.network.is_network_available", side_effect=lambda: next(net_checks, True)), \
         patch("gitback.network.time.sleep", return_value=None):
        out = backup_script.run_cmd(["gh", "api", "user"], check=True)

    assert out == '{"login": "rayzien"}'
    assert len(calls) == 2


def test_verify_backups_run_cmd_pauses_on_network_drop_and_retries():
    calls = []
    net_checks = iter([True, False, True])

    def fake_run(cmd, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace"):
        calls.append(cmd)
        if len(calls) == 1:
            return subprocess.CompletedProcess(
                cmd, returncode=1, stdout="", stderr="Get \"https://api.github.com\": TLS handshake timeout"
            )
        return subprocess.CompletedProcess(cmd, returncode=0, stdout='[{"tagName": "v1.0.0"}]', stderr="")

    with patch.object(verify_mod.subprocess, "run", side_effect=fake_run), \
         patch("gitback.network.is_network_available", side_effect=lambda: next(net_checks, True)), \
         patch("gitback.network.time.sleep", return_value=None):
        out = verify_mod.run_cmd(["gh", "release", "list"])

    assert out == '[{"tagName": "v1.0.0"}]'
    assert len(calls) == 2


def test_verify_backups_reverify_uses_module_invocation_not_script_path():
    # Ensure verify_backups.py invokes `-m gitback.verify_backups` rather than `__file__`
    # so relative imports inside verify_backups.py work on re-verification.
    with open(verify_mod.__file__, "r", encoding="utf-8") as fh:
        source = fh.read()

    assert '"-m", "gitback.verify_backups"' in source or "'-m', 'gitback.verify_backups'" in source
    assert "[sys.executable, __file__" not in source


def test_verify_backups_module_can_execute_help():
    res = subprocess.run([sys.executable, "-m", "gitback.verify_backups", "--help"], capture_output=True, text=True)
    assert res.returncode == 0
    assert "GitBack Verification Script" in res.stdout


def test_status_table_displays_paused_network_and_active_repo(tmp_path):
    with patch("gitback.main._get_running_gitback_processes", return_value=["PID 99999 (gitback.exe): gitback -v -y"]), \
         patch("gitback.main.read_runtime_state", return_value={
             "state": "PAUSED_NETWORK",
             "repo": "my-big-repo",
             "done": 4,
             "total": 10,
             "pid": 99999,
         }), \
         patch("gitback.main.is_network_available", return_value=False):
        table = main_mod._build_status_table("rayzien", "thefeonix14", str(tmp_path), 10)

    buf = StringIO()
    console = main_mod.Console(file=buf, force_terminal=False, width=120)
    console.print(table)
    rendered = buf.getvalue()

    assert "PAUSED" in rendered
    assert "my-big-repo" in rendered
    assert "4/10" in rendered


def test_status_table_ignores_stale_runtime_state_when_idle(tmp_path):
    with patch("gitback.main._get_running_gitback_processes", return_value=[]), \
         patch("gitback.main.read_runtime_state", return_value={
             "state": "PAUSED_NETWORK",
             "repo": "stale-dead-repo",
             "done": 4,
             "total": 10,
             "pid": 88888,
         }), \
         patch("gitback.main.is_network_available", return_value=True):
        table = main_mod._build_status_table("rayzien", "thefeonix14", str(tmp_path), 10)

    buf = StringIO()
    console = main_mod.Console(file=buf, force_terminal=False, width=120)
    console.print(table)
    rendered = buf.getvalue()

    assert "stale-dead-repo" not in rendered
    assert "PAUSED" not in rendered
    assert "IDLE" in rendered


def test_allow_gitlab_force_push_patches_protected_branches():
    calls = []

    def fake_run_cmd_status(cmd, cwd=None, retries=3):
        calls.append(cmd)
        if "-X" not in cmd:
            return 0, '[{"name": "main"}]', ""
        return 0, '{"name": "main", "allow_force_push": true}', ""

    with patch.object(backup_script, "run_cmd_status", side_effect=fake_run_cmd_status):
        ok = backup_script.allow_gitlab_force_push("thefeonix14", "rayzhub")

    assert ok is True
    assert len(calls) == 2
    assert "PATCH" in calls[1]
    assert "allow_force_push=true" in calls[1]


def test_allow_gitlab_force_push_falls_back_to_delete_when_patch_fails():
    calls = []

    def fake_run_cmd_status(cmd, cwd=None, retries=3):
        calls.append(cmd)
        if "-X" not in cmd:
            return 0, '[{"name": "release/v1"}]', ""
        if "PATCH" in cmd:
            return 1, "", "403 Forbidden"
        return 0, "", ""

    logger = MagicMock()
    with patch.object(backup_script, "run_cmd_status", side_effect=fake_run_cmd_status):
        ok = backup_script.allow_gitlab_force_push("thefeonix14", "rayzhub", logger=logger)

    assert ok is True
    assert "DELETE" in calls[2]
    assert "release%2F" in calls[2][4]
    assert "Removed branch protection" in logger.log_info.call_args.args[0]


def test_push_with_protected_branch_retries_even_on_final_attempt(tmp_path):
    repo_dir = tmp_path / "demo.git"
    repo_dir.mkdir()
    (repo_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    push_calls = []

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
            if cmd[0] == "git" and cmd[1] == "fetch":
                return 0, "ok"
            if cmd[0] == "git" and cmd[1] == "push":
                push_calls.append(cmd)
                if len(push_calls) < 3:
                    return 1, "transient hook error"
                if len(push_calls) == 3:
                    return 1, "remote: GitLab: You are not allowed to force push code to a protected branch"
                return 0, "ok"
            return 0, "ok"

    def fake_run_cmd(cmd, cwd=None, check=True, capture_output=True, retries=3):
        if "api" in cmd and "user" in cmd:
            return '{"username": "thefeonix14"}'
        if cmd[:2] == ["gh", "repo"]:
            return '[{"name": "demo", "visibility": "PUBLIC", "url": "https://github.com/u/demo", "diskUsage": 10}]'
        if cmd[:2] == ["git", "remote"]:
            return "origin\ngitlab"
        if cmd[:2] == ["git", "rev-list"]:
            return "abc123"
        return ""

    def fake_run_cmd_status(cmd, cwd=None, retries=3):
        if "api" in cmd and "user" in cmd:
            return 0, '{"username": "thefeonix14"}', ""
        if "protected_branches" in " ".join(cmd) and "-X" not in cmd:
            return 0, '[{"name": "main"}]', ""
        if "PATCH" in cmd:
            return 0, '{"name": "main"}', ""
        return 0, "", ""

    with patch.object(backup_script, "ensure_auth"), \
         patch.object(backup_script, "check_network_allowed", return_value=True), \
         patch.object(backup_script, "get_github_user", return_value="rayzien"), \
         patch.object(backup_script, "ensure_gitlab_repo", return_value=True), \
         patch.object(backup_script, "check_gitlab_up_to_date", return_value=False), \
         patch.object(backup_script, "migrate_releases"), \
         patch.object(backup_script, "run_cmd", side_effect=fake_run_cmd), \
         patch.object(backup_script, "run_cmd_status", side_effect=fake_run_cmd_status), \
         patch.object(backup_script, "BackupLogger", FakeLogger), \
         patch.object(backup_script.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")), \
         patch.object(backup_script.os.path, "dirname", return_value=str(tmp_path)):
        # Create repos/demo.git under tmp_path
        repos_parent = tmp_path / "repos"
        repos_parent.mkdir(exist_ok=True)
        (repos_parent / "demo.git").mkdir(exist_ok=True)
        (repos_parent / "demo.git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        backup_script.run_backup(target_repos=["demo"], ignore_network=True)

    assert len(push_calls) == 4


def test_refresh_glab_oauth_if_expired_resets_expiry_date(tmp_path):
    cfg = tmp_path / "config.yml"
    cfg.write_text(
        "hosts:\n    gitlab.com:\n        user: thefeonix14\n        is_oauth2: \"true\"\n"
        "        oauth2_expiry_date: \"2026-12-09T17:54:32+05:30\"\n",
        encoding="utf-8",
    )
    updated = network_mod.refresh_glab_oauth_if_expired(config_paths=[str(cfg)])
    assert updated is True
    text = cfg.read_text(encoding="utf-8")
    assert 'oauth2_expiry_date: "2020-01-01T00:00:00Z"' in text
    assert network_mod.refresh_glab_oauth_if_expired(config_paths=[str(cfg)]) is False


def test_backup_script_and_verify_auto_refresh_expired_glab_oauth_and_retry(tmp_path):
    cfg = tmp_path / "config.yml"
    cfg.write_text(
        "hosts:\n    gitlab.com:\n        is_oauth2: \"true\"\n"
        "        oauth2_expiry_date: \"2026-12-09T17:54:32+05:30\"\n",
        encoding="utf-8",
    )
    calls = []

    def fake_run(cmd, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace"):
        calls.append(cmd)
        if len(calls) == 1:
            return subprocess.CompletedProcess(
                cmd,
                1,
                stdout='{"error":"invalid_token","error_description":"Token is expired."}',
                stderr="glab: HTTP 401",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout='{"username":"thefeonix14"}', stderr="")

    with patch.object(verify_mod.subprocess, "run", side_effect=fake_run), \
         patch("gitback.network.is_network_available", return_value=True), \
         patch("gitback.network.GLAB_CONFIG_PATHS", [str(cfg)]):
        out = verify_mod.run_cmd([verify_mod.GLAB_CMD, "api", "user"])

    assert '"thefeonix14"' in out
    assert len(calls) == 2
    assert 'oauth2_expiry_date: "2020-01-01T00:00:00Z"' in cfg.read_text(encoding="utf-8")


def test_verify_backups_does_not_mark_rate_limited_or_error_repo_as_synced(tmp_path):
    skip_file = tmp_path / ".gitback_skip"
    state_file = tmp_path / ".gitback_state.json"

    def fake_run(cmd, check=False, capture_output=True, text=True, encoding="utf-8", errors="replace"):
        if cmd[:3] == ["gh", "api", "user"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="pheonix14\n", stderr="")
        if "api" in cmd and cmd[-1] == "user":
            return subprocess.CompletedProcess(cmd, 0, stdout='{"username": "thefeonix14"}', stderr="")
        if cmd[:3] == ["gh", "repo", "list"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='[{"name": "throttled-repo"}]', stderr="")
        return subprocess.CompletedProcess(cmd, 1, stdout="Rate limit exceeded", stderr="glab: HTTP 429")

    out_buf = StringIO()
    test_console = verify_mod.Console(file=out_buf, force_terminal=False, width=120)

    with patch.object(verify_mod, "ensure_auth"), \
         patch.object(verify_mod, "console", test_console), \
         patch.object(verify_mod.subprocess, "run", side_effect=fake_run), \
         patch("gitback.network.is_network_available", return_value=True), \
         patch("gitback.network.time.sleep", return_value=None), \
         patch.object(network_mod, "DEFAULT_SKIP_PATH", str(skip_file)), \
         patch.object(network_mod, "DEFAULT_STATE_PATH", str(state_file)), \
         patch.object(sys, "argv", ["gitback.verify_backups"]):
        verify_mod.main()

    rendered = out_buf.getvalue()
    assert "[SYNCED]" not in rendered
    assert "[ERROR]" in rendered


def test_status_context_recovers_expired_glab_token_and_reports_rate_limit():
    responses = [
        subprocess.CompletedProcess([], 1, stdout='{"error":"invalid_token"}', stderr="glab: HTTP 401"),
        subprocess.CompletedProcess([], 0, stdout='{"username":"thefeonix14"}', stderr=""),
        subprocess.CompletedProcess([], 0, stdout="[]", stderr=""),
    ]

    with patch("gitback.main.ensure_auth"), \
         patch("gitback.main.get_github_user", return_value="pheonix14"), \
         patch("gitback.main.refresh_glab_oauth_if_expired", return_value=True) as mock_refresh, \
         patch("gitback.main.subprocess.run", side_effect=responses):
        _, glab_user, _, _ = main_mod._get_status_context()

    assert glab_user == "thefeonix14"
    mock_refresh.assert_called_once()

    rl_responses = [
        subprocess.CompletedProcess([], 1, stdout="Rate limit exceeded", stderr="glab: HTTP 429"),
        subprocess.CompletedProcess([], 0, stdout="[]", stderr=""),
    ]
    with patch("gitback.main.ensure_auth"), \
         patch("gitback.main.get_github_user", return_value="pheonix14"), \
         patch("gitback.main.subprocess.run", side_effect=rl_responses):
        _, glab_user_rl, _, _ = main_mod._get_status_context()

    assert "Rate Limited" in glab_user_rl


def test_pat_config_untouched_and_ensure_gitlab_repo_returns_false_on_429(tmp_path):
    pat_cfg = tmp_path / "pat_config.yml"
    original = "hosts:\n    gitlab.com:\n        user: thefeonix14\n        oauth2_expiry_date: \"2026-12-09T17:54:32+05:30\"\n"
    pat_cfg.write_text(original, encoding="utf-8")

    assert network_mod.refresh_glab_oauth_if_expired(config_paths=[str(pat_cfg)]) is False
    assert pat_cfg.read_text(encoding="utf-8") == original

    with patch.object(backup_script.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stdout="Rate limit exceeded", stderr="glab: HTTP 429")), \
         patch("gitback.network.is_network_available", return_value=True), \
         patch("gitback.network.time.sleep", return_value=None):
        assert backup_script.ensure_gitlab_repo("thefeonix14", "demo-repo") is False

    # Persistent 401 stops cleanly after 1 refresh attempt (2 total exec_fn calls when stop_on_non_network=True).
    oauth_cfg = tmp_path / "oauth.yml"
    oauth_cfg.write_text('is_oauth2: "true"\noauth2_expiry_date: "2026-12-09T17:54:32+05:30"\n', encoding="utf-8")
    attempts = []

    def persistent_401():
        attempts.append(1)
        return 1, '{"error":"invalid_token"}', "glab: HTTP 401"

    with patch("gitback.network.GLAB_CONFIG_PATHS", [str(oauth_cfg)]), \
         patch("gitback.network.is_network_available", return_value=True):
        code, _, _ = network_mod.run_with_network_pause(persistent_401, retries=3, stop_on_non_network=True)

    assert code == 1
    assert len(attempts) == 2

