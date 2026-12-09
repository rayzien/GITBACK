import os
import re
import shlex
import sys
import json
import argparse
import subprocess

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

from rich.console import Console, Group
from rich.live import Live
from rich.markup import escape as escape_markup
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.prompt import Prompt, Confirm

console = Console()

from .backup_script import run_backup, ensure_auth, GLAB_CMD, get_github_user
from .network import (
    cbreak_stdin,
    is_glab_auth_expired_error,
    is_network_available,
    is_rate_limit_error,
    poll_skip_key,
    read_runtime_state,
    refresh_glab_oauth_if_expired,
    request_skip,
)
from .verify_backups import main as verify_main

def _is_active_backup_cmdline(cmdline, pid=None, runtime_pid=None):
    """Return True if cmdline represents an active backup/verify process (not monitor/status/idle menu)."""
    if not cmdline:
        return False
    try:
        tokens = shlex.split(cmdline, posix=False)
    except ValueError:
        tokens = cmdline.split()

    args = []
    found_entry = False
    for tok in tokens:
        cleaned = tok.strip('"').strip("'").lower()
        base = os.path.basename(cleaned)
        if not found_entry:
            if base in ("gitback", "gitback.exe", "gitback.main", "gitback.verify_backups", "gitback.backup_script"):
                found_entry = True
            elif base in ("git", "git.exe"):
                return True
            continue
        args.append(tok.strip('"').strip("'"))

    if not found_entry:
        return False
    if not args:
        return pid is not None and runtime_pid is not None and int(pid) == int(runtime_pid)

    backup_flags = {"-b", "--backup", "-v", "--verify", "-r", "--repos", "-d", "--direct", "backup", "verify"}
    monitor_flags = {"status", "progress", "skip", "-s", "--status", "-h", "--help"}
    skip_repo_values = False
    has_backup_intent = False
    for a in args:
        low = a.lower()
        if skip_repo_values:
            if low.startswith("-"):
                skip_repo_values = False
            else:
                continue
        if low in ("-r", "--repos", "--skip"):
            skip_repo_values = True
            if low in ("-r", "--repos"):
                has_backup_intent = True
            continue
        if low in monitor_flags:
            return False
        if low in backup_flags:
            has_backup_intent = True
    return has_backup_intent


def _is_runtime_process_alive(pid):
    """Fast O(1) liveness check for a known gitback/python runtime PID without spawning WMI."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            k32.GetExitCodeProcess.restype = wintypes.BOOL
            k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)) or exit_code.value != STILL_ACTIVE:
                    return False
                buf = ctypes.create_unicode_buffer(512)
                size = wintypes.DWORD(len(buf))
                if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    exe_name = os.path.basename(buf.value).lower()
                    return exe_name in ("gitback.exe", "python.exe", "git.exe")
                return True
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _runtime_pid_entries(runtime):
    """Return synthetic process list entry when runtime state holds a verified live PID."""
    if not isinstance(runtime, dict):
        return []
    rt_pid = runtime.get("pid")
    if _is_runtime_process_alive(rt_pid):
        repo = runtime.get("repo") or "active repo"
        return [f"PID {rt_pid} (active): {repo}"]
    return []


def _get_running_gitback_processes():
    """Return a list of currently running gitback/git-mirror processes."""
    procs = []
    runtime = read_runtime_state()
    runtime_pid = runtime.get("pid") if isinstance(runtime, dict) else None
    try:
        if sys.platform == "win32":
            cmd = [
                "powershell", "-NoProfile", "-Command",
                "Get-CimInstance Win32_Process | Where-Object { "
                "($_.Name -in @('gitback.exe','git.exe','python.exe')) -and "
                "($_.CommandLine -match 'gitback|GITBACK') -and "
                "($_.ProcessId -ne $PID) "
                "} | Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress"
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
            if res.returncode == 0 and res.stdout.strip():
                data = json.loads(res.stdout.strip())
                if isinstance(data, dict):
                    data = [data]
                for p in data:
                    cmdline = (p.get("CommandLine") or "").strip()
                    pid_val = p.get("ProcessId")
                    if not _is_active_backup_cmdline(cmdline, pid=pid_val, runtime_pid=runtime_pid):
                        continue
                    procs.append(f"PID {pid_val} ({p.get('Name')}): {cmdline[:70]}")
        else:
            res = subprocess.run(["ps", "-eo", "pid=,comm=,args="], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.strip().split(None, 2)
                    if len(parts) < 3:
                        continue
                    pid_str, comm, cmdline = parts
                    if pid_str == str(os.getpid()):
                        continue
                    pid_val = int(pid_str) if pid_str.isdigit() else None
                    if ("gitback" in cmdline or "GITBACK" in cmdline) and _is_active_backup_cmdline(cmdline, pid=pid_val, runtime_pid=runtime_pid):
                        procs.append(f"PID {pid_str} ({comm}): {cmdline[:70]}")
    except Exception:
        pass
    if not procs:
        return _runtime_pid_entries(runtime)
    return procs


def _render_progress_bar(done, total, width=30):
    """Render a red/blue/green progress bar string."""
    if total <= 0:
        return "[red]No repositories found[/red]"
    ratio = min(1.0, max(0.0, done / total))
    filled = int(width * ratio)
    empty = width - filled
    pct = int(ratio * 100)
    bar = f"[bold green]{'█' * filled}[/bold green][bold red]{'░' * empty}[/bold red]"
    return f"{bar} [bold blue]{done}/{total}[/bold blue] ([bold green]{pct}%[/bold green])"


def _validate_runtime_state(runtime, running_procs):
    """Return runtime state only if a matching backup process is currently alive."""
    if not runtime or not running_procs:
        return None
    rt_pid = runtime.get("pid")
    if rt_pid is None:
        return runtime
    live_pids = set()
    for p in running_procs:
        m = re.match(r"PID\s+(\d+)\b", p)
        if m:
            live_pids.add(int(m.group(1)))
    if int(rt_pid) in live_pids:
        return runtime
    # Also accept if a child git process belongs to an active python/gitback run
    if sys.platform != "win32":
        try:
            os.kill(int(rt_pid), 0)
            return runtime
        except OSError:
            return None
    return None


def _build_status_table(gh_user, glab_user, backup_dir, total_gh_repos, running_procs=None, net_online=None):
    mirror_dirs = [os.path.join(backup_dir, f) for f in os.listdir(backup_dir) if f.endswith(".git")] if os.path.exists(backup_dir) else []
    local_mirrors_count = len(mirror_dirs)

    if net_online is None:
        net_online = is_network_available(timeout=1.5)
    if running_procs is None:
        running_procs = _get_running_gitback_processes()
    runtime = _validate_runtime_state(read_runtime_state(), running_procs)

    active_repo = None
    if runtime and runtime.get("repo"):
        active_repo = runtime["repo"]
    elif mirror_dirs:
        newest = max(mirror_dirs, key=os.path.getmtime)
        active_repo = os.path.basename(newest).removesuffix(".git")

    latest_repo = f"[bold green]{active_repo}[/bold green]" if active_repo else "[bold red]None[/bold red]"

    table = Table(title="[bold blue]GITBACK Environment & Live Backup Status[/bold blue]", border_style="blue")
    table.add_column("Component", style="bold blue")
    table.add_column("Status / Info", style="white")

    table.add_row("GitHub User", f"[bold green]{gh_user}[/bold green]")
    glab_is_styled = str(glab_user).startswith("[bold ")
    table.add_row("GitLab User", glab_user if glab_is_styled else f"[bold green]{glab_user}[/bold green]")
    table.add_row("GitLab CLI Path", f"[blue]{GLAB_CMD}[/blue]")
    table.add_row("Local Mirrors Folder", f"[blue]{backup_dir}[/blue]")
    table.add_row("Network Status", "[bold green]ONLINE[/bold green]" if net_online else "[bold red]OFFLINE / PAUSED (Waiting for network)[/bold red]")
    table.add_row("Mirrors Cached Locally", f"[bold green]{local_mirrors_count}[/bold green] / [bold blue]{total_gh_repos or '?'}[/bold blue] repositories")
    table.add_row("Latest / Active Repo", latest_repo)

    is_paused = bool(running_procs) and (bool(runtime and runtime.get("state") == "PAUSED_NETWORK") or not net_online)
    if running_procs:
        status_label = "[bold red]PAUSED (Waiting for network)[/bold red]" if is_paused else "[bold green]ACTIVE[/bold green]"
        proc_lines = "\n".join(f"[blue]• {p}[/blue]" for p in running_procs)
        table.add_row("Running Backups", f"{status_label}\n{proc_lines}")
    else:
        table.add_row("Running Backups", "[bold red]IDLE (No active backup process)[/bold red]")

    if runtime and runtime.get("detail"):
        detail_txt = Text(str(runtime["detail"]), style="bold cyan")
        if runtime.get("step_line"):
            detail_txt.append("\n" + str(runtime["step_line"]), style="dim")
        table.add_row("Current Operation", detail_txt)
    if runtime and runtime.get("step_pct") is not None:
        table.add_row("Operation Progress", _render_progress_bar(runtime["step_pct"], 100))
    if runtime and runtime.get("total"):
        table.add_row("Current Run Progress", _render_progress_bar(runtime.get("done", 0), runtime["total"]))
    table.add_row("Backup Progress", _render_progress_bar(local_mirrors_count, total_gh_repos))
    return table


def _build_live_log_panel(runtime, max_lines=12):
    """Render recent real-time log entries in a bordered panel safely."""
    logs = runtime.get("logs") if isinstance(runtime, dict) else None
    if logs:
        body = Text()
        for idx, line in enumerate(logs[-max_lines:]):
            if idx > 0:
                body.append("\n")
            s = str(line)
            if " [x] " in s or "[MISSING]" in s or "[ERROR]" in s:
                style = "red"
            elif " [!] " in s or "[SKIPPED]" in s:
                style = "yellow"
            else:
                style = "green"
            body.append(s, style=style)
    elif runtime:
        body = Text("Waiting for detailed log events from active backup...", style="dim")
    else:
        body = Text("No active backup log stream.", style="dim")
    return Panel(body, title="[bold blue]Live Activity Log[/bold blue]", border_style="blue")


def _get_status_context():
    ensure_auth()
    gh_user = get_github_user()
    try:
        res = subprocess.run([GLAB_CMD, "api", "user"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        err_out = f"{res.stdout or ''}\n{res.stderr or ''}"
        if res.returncode != 0 and is_glab_auth_expired_error(err_out) and refresh_glab_oauth_if_expired():
            res = subprocess.run([GLAB_CMD, "api", "user"], capture_output=True, text=True, encoding="utf-8", errors="replace")
            err_out = f"{res.stdout or ''}\n{res.stderr or ''}"
        if res.returncode == 0 and res.stdout.strip():
            glab_user = json.loads(res.stdout.strip()).get("username", "Unknown")
        elif is_rate_limit_error(err_out):
            glab_user = "[bold yellow]Rate Limited (HTTP 429)[/bold yellow]"
        elif is_glab_auth_expired_error(err_out):
            glab_user = "[bold red]Session Expired (run glab auth login)[/bold red]"
        else:
            glab_user = "[bold red]Not Authenticated[/bold red]"
    except Exception:
        glab_user = "[bold red]CLI Not Found[/bold red]"

    script_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    backup_dir = os.path.join(script_dir, "repos")

    total_gh_repos = 0
    try:
        gh_res = subprocess.run(
            ["gh", "repo", "list", gh_user, "--limit", "1000", "--json", "name"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10
        )
        if gh_res.returncode == 0 and gh_res.stdout.strip():
            total_gh_repos = len(json.loads(gh_res.stdout.strip()))
    except Exception:
        pass
    return gh_user, glab_user, backup_dir, total_gh_repos


def run_status_check():
    console.print("\n[bold blue]Checking System Status, Live Backups & Credentials...[/bold blue]\n")
    gh_user, glab_user, backup_dir, total_gh_repos = _get_status_context()
    running_procs = _get_running_gitback_processes()
    net_online = is_network_available(timeout=1.5)
    runtime = _validate_runtime_state(read_runtime_state(), running_procs)
    console.print(_build_status_table(gh_user, glab_user, backup_dir, total_gh_repos, running_procs=running_procs, net_online=net_online))
    if runtime:
        console.print(_build_live_log_panel(runtime))
    console.print()


def _resolve_active_state():
    """Return (running_procs, validated_runtime) using fast PID liveness before WMI scan."""
    runtime_raw = read_runtime_state()
    fast_procs = _runtime_pid_entries(runtime_raw)
    if fast_procs:
        return fast_procs, runtime_raw
    running_procs = _get_running_gitback_processes()
    return running_procs, _validate_runtime_state(runtime_raw, running_procs)


def trigger_skip():
    """Send a skip signal for the currently active repository."""
    running_procs, runtime = _resolve_active_state()
    if not running_procs:
        console.print("[bold red]No active backup or verification process is running.[/bold red]")
        return False
    target_repo = runtime.get("repo") if runtime else None
    if not request_skip(repo=target_repo):
        console.print("[bold red]Failed to send skip signal.[/bold red]")
        return False
    label = escape_markup(str(target_repo or "current repository"))
    console.print(f"[bold yellow]Skip signal sent for: {label}[/bold yellow]")
    return True


def run_live_progress():
    import time
    console.print("\n[bold blue]Starting Live Backup Progress Monitor...[/bold blue]\n")
    gh_user, glab_user, backup_dir, total_gh_repos = _get_status_context()
    cached_procs, _ = _resolve_active_state()
    cached_online = is_network_available(timeout=1.5)
    last_notice = ""
    notice_until = 0.0

    def _render_live():
        runtime = _validate_runtime_state(read_runtime_state(), cached_procs)
        table = _build_status_table(
            gh_user,
            glab_user,
            backup_dir,
            total_gh_repos,
            running_procs=cached_procs,
            net_online=cached_online,
        )
        log_panel = _build_live_log_panel(runtime, max_lines=6)
        controls = Text.from_markup(
            "[bold yellow]Controls:[/] Press [bold green][S][/] to skip active repo | Press [bold red][Ctrl+C][/] to exit"
        )
        items = [table, log_panel, controls]
        if last_notice and time.monotonic() < notice_until:
            items.append(Text.from_markup(last_notice))
        return Group(*items)

    try:
        with cbreak_stdin(), Live(_render_live(), refresh_per_second=4, console=console) as live:
            last_fast = time.monotonic()
            last_probe = last_fast
            while True:
                time.sleep(0.2)
                if poll_skip_key():
                    cached_procs, runtime = _resolve_active_state()
                    if cached_procs:
                        target_repo = runtime.get("repo") if runtime else None
                        if request_skip(repo=target_repo):
                            safe_label = escape_markup(str(target_repo or "current repo"))
                            last_notice = f"[bold yellow][SKIP] Requested skip for: {safe_label}[/bold yellow]"
                        else:
                            last_notice = "[bold red]Failed to write skip signal.[/bold red]"
                    else:
                        last_notice = "[bold red]No active backup process running to skip.[/bold red]"
                    notice_until = time.monotonic() + 5.0
                    live.update(_render_live())
                    continue

                now = time.monotonic()
                if now - last_probe >= 2.0:
                    last_probe = now
                    cached_procs, _ = _resolve_active_state()
                    cached_online = is_network_available(timeout=1.5)
                    if (total_gh_repos == 0 or "[bold red]" in str(glab_user)) and cached_online:
                        gh_user, glab_user, backup_dir, total_gh_repos = _get_status_context()
                if now - last_fast >= 0.4:
                    last_fast = now
                    live.update(_render_live())
    except KeyboardInterrupt:
        console.print("\n[bold green]Exited live progress monitor.[/bold green]\n")

def interactive_menu(args=None):
    direct = bool(getattr(args, "direct", False))
    ignore_network = bool(getattr(args, "ignore_network", False))
    skip_repos = getattr(args, "skip", None)
    while True:
        console.print(Panel.fit(
            "[bold cyan]GITBACK - GitHub to GitLab Backup & Sync Tool[/bold cyan]\n"
            "[dim]Manage, backup, and verify your repository mirrors easily.[/dim]",
            border_style="cyan"
        ))

        console.print("[bold yellow]Please select an action:[/bold yellow]")
        console.print("  [cyan]1.[/cyan] Run Full Backup (GitHub -> GitLab)")

        console.print("  [cyan]2.[/cyan] Run Targeted Backup (Specific repositories)")
        console.print("  [cyan]d.[/cyan] Run Direct Import Backup (GitHub -> GitLab API)")

        console.print("  [cyan]3.[/cyan] Verify Backups & Sync Missing Repos")
        console.print("  [cyan]4.[/cyan] Quick Status Check")
        console.print("  [cyan]5.[/cyan] Exit\n")

        choice = Prompt.ask("Enter choice", choices=["1", "2", "d", "3", "4", "5"], default="1")

        extra_skip = {"skip_repos": skip_repos} if skip_repos else {}
        if choice == "1":
            console.print("\n[bold cyan]Starting full repository backup...[/bold cyan]\n")
            run_backup(direct_import=direct, ignore_network=ignore_network, **extra_skip)

        elif choice == "d":
            console.print("\n[bold cyan]Starting direct import backup (no local download)...[/bold cyan]\n")
            run_backup(direct_import=True, ignore_network=True, **extra_skip)
        elif choice == "2":
            repos_input = Prompt.ask("\nEnter repository names separated by space (e.g. repo1 repo2)")
            repos_list = [r.strip() for r in repos_input.split() if r.strip()]
            if repos_list:
                console.print(f"\n[bold cyan]Starting targeted backup for {len(repos_list)} repositories...[/bold cyan]\n")
                run_backup(target_repos=repos_list, direct_import=direct, ignore_network=ignore_network, **extra_skip)
            else:
                console.print("[yellow]No repository names entered.[/yellow]\n")
        elif choice == "3":
            console.print("\n[bold cyan]Starting backup verification...[/bold cyan]\n")
            auto_fix = Confirm.ask("Automatically back up any missing repos or releases found?", default=True)
            new_args = [sys.argv[0]]
            if auto_fix:
                new_args.append("-y")
            if direct:
                new_args.append("-d")
            if ignore_network:
                new_args.append("--ignore-network")
            if skip_repos:
                new_args.extend(["--skip"] + skip_repos)
            sys.argv = new_args
            verify_main()
        elif choice == "4":
            run_status_check()
        elif choice == "5":
            console.print("[green]Goodbye![/green]")
            break

        if not Confirm.ask("\nPerform another action?", default=False):
            console.print("[green]Goodbye![/green]")
            break

def main():
    parser = argparse.ArgumentParser(
        description="GITBACK - Easy GitHub to GitLab Backup & Verification CLI",
        formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("command", nargs="?", choices=["status", "progress", "skip", "backup", "verify"], help="Optional subcommand (status, progress, skip, backup, verify)")
    parser.add_argument("-b", "--backup", action="store_true", help="Run backup process for GitHub repositories to GitLab")
    parser.add_argument("-r", "--repos", nargs="*", help="Specific repository names to target for backup")
    parser.add_argument("--skip", nargs="*", help="Specific repository names to skip")
    parser.add_argument("-v", "--verify", action="store_true", help="Run verification report comparing GitHub and GitLab")
    parser.add_argument("-y", "--yes", action="store_true", help="Auto-confirm backing up missing repos when verifying")
    parser.add_argument("-s", "--status", action="store_true", help="Display system authentication and local cache status")
    parser.add_argument("-d", "--direct", action="store_true", help="Direct import from GitHub to GitLab without downloading locally")
    parser.add_argument("--ignore-network", action="store_true", help="Ignore network check (allow running on 4G)")


    args = parser.parse_args()

    if args.command == "progress":
        run_live_progress()
        return
    elif args.command == "skip":
        trigger_skip()
        return
    elif args.command == "status":
        args.status = True
    elif args.command == "backup":
        args.backup = True
    elif args.command == "verify":
        args.verify = True

    # If any specific command flag is passed, execute command non-interactively
    if args.status:
        run_status_check()
    elif args.verify:
        new_args = [sys.argv[0]]
        if args.yes: new_args.append("-y")
        if args.direct: new_args.append("-d")
        if args.ignore_network: new_args.append("--ignore-network")
        if args.skip: new_args.extend(["--skip"] + args.skip)
        sys.argv = new_args
        verify_main()
    elif args.backup or args.repos:
        run_backup(target_repos=args.repos if args.repos else None, direct_import=args.direct, ignore_network=args.ignore_network, skip_repos=args.skip)
    else:
        # Fallback to interactive mode
        interactive_menu(args)

if __name__ == "__main__":
    main()
