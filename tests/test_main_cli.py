import argparse
import json
import subprocess
from unittest.mock import patch

import gitback.main as main_mod


def test_interactive_menu_choice_1_runs_backup_without_name_error():
    args = argparse.Namespace(direct=False, ignore_network=False)

    with patch("gitback.main.Prompt.ask", return_value="1"), \
         patch("gitback.main.Confirm.ask", return_value=False), \
         patch("gitback.main.run_backup") as mock_run_backup:
        main_mod.interactive_menu(args)

    mock_run_backup.assert_called_once_with(direct_import=False, ignore_network=False)


def test_interactive_menu_choice_2_targeted_backup_respects_args():
    args = argparse.Namespace(direct=True, ignore_network=True)

    with patch("gitback.main.Prompt.ask", side_effect=["2", "repoA repoB"]), \
         patch("gitback.main.Confirm.ask", return_value=False), \
         patch("gitback.main.run_backup") as mock_run_backup:
        main_mod.interactive_menu(args)

    mock_run_backup.assert_called_once_with(
        target_repos=["repoA", "repoB"],
        direct_import=True,
        ignore_network=True,
    )


def test_interactive_menu_without_args_parameter_still_works():
    with patch("gitback.main.Prompt.ask", return_value="1"), \
         patch("gitback.main.Confirm.ask", return_value=False), \
         patch("gitback.main.run_backup") as mock_run_backup:
        main_mod.interactive_menu()

    mock_run_backup.assert_called_once_with(direct_import=False, ignore_network=False)


def test_interactive_menu_choice_d_direct_import():
    args = argparse.Namespace(direct=False, ignore_network=False)

    with patch("gitback.main.Prompt.ask", return_value="d"), \
         patch("gitback.main.Confirm.ask", return_value=False), \
         patch("gitback.main.run_backup") as mock_run_backup:
        main_mod.interactive_menu(args)

    mock_run_backup.assert_called_once_with(direct_import=True, ignore_network=True)


def test_interactive_menu_choice_3_verify_forwards_flags():
    args = argparse.Namespace(direct=True, ignore_network=True)
    captured_argv = []

    def fake_verify():
        captured_argv.extend(main_mod.sys.argv)

    with patch("gitback.main.Prompt.ask", return_value="3"), \
         patch("gitback.main.Confirm.ask", side_effect=[True, False]), \
         patch("gitback.main.verify_main", side_effect=fake_verify):
        main_mod.interactive_menu(args)

    assert "-y" in captured_argv
    assert "-d" in captured_argv
    assert "--ignore-network" in captured_argv


def test_get_running_gitback_processes_excludes_monitors_and_idle_menu_keeps_repo_named_status():
    fake_procs = [
        {"ProcessId": 33668, "Name": "gitback.exe", "CommandLine": '"C:\\Scripts\\gitback.exe" progress'},
        {"ProcessId": 11212, "Name": "python.exe", "CommandLine": '"C:\\python.exe" "C:\\Scripts\\gitback.exe" progress'},
        {"ProcessId": 44444, "Name": "gitback.exe", "CommandLine": '"C:\\Scripts\\gitback.exe" status'},
        {"ProcessId": 55555, "Name": "gitback.exe", "CommandLine": '"C:\\Scripts\\gitback.exe" -s'},
        {"ProcessId": 66666, "Name": "gitback.exe", "CommandLine": '"C:\\Scripts\\gitback.exe"'},
        {"ProcessId": 77777, "Name": "gitback.exe", "CommandLine": '"C:\\Scripts\\gitback.exe" -v -y'},
        {"ProcessId": 88888, "Name": "gitback.exe", "CommandLine": '"C:\\Scripts\\gitback.exe" -b -r status'},
    ]
    fake_res = subprocess.CompletedProcess([], 0, stdout=json.dumps(fake_procs), stderr="")

    with patch("gitback.main.sys.platform", "win32"), \
         patch("gitback.main.subprocess.run", return_value=fake_res):
        procs = main_mod._get_running_gitback_processes()

    assert len(procs) == 2
    assert any("77777" in p for p in procs)
    assert any("88888" in p for p in procs)


def test_render_progress_bar_uses_red_blue_green_markup():
    bar = main_mod._render_progress_bar(5, 10, width=10)
    assert "[bold green]" in bar
    assert "[bold red]" in bar
    assert "[bold blue]5/10[/bold blue]" in bar
