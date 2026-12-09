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

from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.prompt import Prompt, Confirm

console = Console()

from .backup_script import run_backup, ensure_auth, GLAB_CMD, get_github_user
from .network import is_network_available, read_runtime_state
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
    monitor_flags = {"status", "progress", "-s", "--status", "-h", "--help"}
    skip_repo_values = False
    has_backup_intent = False
    for a in args:
        low = a.lower()
        if skip_repo_values:
            if low.startswith("-"):
                skip_repo_values = False
            else:
                continue
        if low in ("-r", "--repos"):
            skip_repo_values = True
            has_backup_intent = True
            continue
        if low in monitor_flags:
            return False
        if low in backup_flags:
            has_backup_intent = True
    return has_backup_intent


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
            res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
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


def _build_status_table(gh_user, glab_user, backup_dir, total_gh_repos):
    mirror_dirs = [os.path.join(backup_dir, f) for f in os.listdir(backup_dir) if f.endswith(".git")] if os.path.exists(backup_dir) else []
    local_mirrors_count = len(mirror_dirs)

    net_online = is_network_available(timeout=1.5)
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
    table.add_row("GitLab User", f"[bold green]{glab_user}[/bold green]" if not str(glab_user).startswith("[bold red]") else glab_user)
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

    if runtime and runtime.get("total"):
        table.add_row("Current Run Progress", _render_progress_bar(runtime.get("done", 0), runtime["total"]))
    table.add_row("Backup Progress", _render_progress_bar(local_mirrors_count, total_gh_repos))
    return table


def _get_status_context():
    ensure_auth()
    gh_user = get_github_user()
    try:
        res = subprocess.run([GLAB_CMD, "api", "user"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode == 0 and res.stdout.strip():
            glab_user = json.loads(res.stdout.strip()).get("username", "Unknown")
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
    console.print(_build_status_table(gh_user, glab_user, backup_dir, total_gh_repos))
    console.print()


def run_live_progress():
    import time
    console.print("\n[bold blue]Starting Live Backup Progress Monitor (Press Ctrl+C to exit)...[/bold blue]\n")
    gh_user, glab_user, backup_dir, total_gh_repos = _get_status_context()
    try:
        with Live(_build_status_table(gh_user, glab_user, backup_dir, total_gh_repos), refresh_per_second=1, console=console) as live:
            while True:
                time.sleep(2)
                if (total_gh_repos == 0 or "[bold red]" in str(glab_user)) and is_network_available(timeout=1.5):
                    gh_user, glab_user, backup_dir, total_gh_repos = _get_status_context()
                live.update(_build_status_table(gh_user, glab_user, backup_dir, total_gh_repos))
    except KeyboardInterrupt:
        console.print("\n[bold green]Exited live progress monitor.[/bold green]\n")

def interactive_menu(args=None):
    direct = bool(getattr(args, "direct", False))
    ignore_network = bool(getattr(args, "ignore_network", False))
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

        if choice == "1":
            console.print("\n[bold cyan]Starting full repository backup...[/bold cyan]\n")
            run_backup(direct_import=direct, ignore_network=ignore_network)

        elif choice == "d":
            console.print("\n[bold cyan]Starting direct import backup (no local download)...[/bold cyan]\n")
            run_backup(direct_import=True, ignore_network=True)
        elif choice == "2":
            repos_input = Prompt.ask("\nEnter repository names separated by space (e.g. repo1 repo2)")
            repos_list = [r.strip() for r in repos_input.split() if r.strip()]
            if repos_list:
                console.print(f"\n[bold cyan]Starting targeted backup for {len(repos_list)} repositories...[/bold cyan]\n")
                run_backup(target_repos=repos_list, direct_import=direct, ignore_network=ignore_network)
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
    parser.add_argument("command", nargs="?", choices=["status", "progress", "backup", "verify"], help="Optional subcommand (status, progress, backup, verify)")
    parser.add_argument("-b", "--backup", action="store_true", help="Run backup process for GitHub repositories to GitLab")
    parser.add_argument("-r", "--repos", nargs="*", help="Specific repository names to target for backup")
    parser.add_argument("-v", "--verify", action="store_true", help="Run verification report comparing GitHub and GitLab")
    parser.add_argument("-y", "--yes", action="store_true", help="Auto-confirm backing up missing repos when verifying")
    parser.add_argument("-s", "--status", action="store_true", help="Display system authentication and local cache status")
    parser.add_argument("-d", "--direct", action="store_true", help="Direct import from GitHub to GitLab without downloading locally")
    parser.add_argument("--ignore-network", action="store_true", help="Ignore network check (allow running on 4G)")


    args = parser.parse_args()

    if args.command == "progress":
        run_live_progress()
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
        sys.argv = new_args
        verify_main()
    elif args.backup or args.repos:
        run_backup(target_repos=args.repos if args.repos else None, direct_import=args.direct, ignore_network=args.ignore_network)
    else:
        # Fallback to interactive mode
        interactive_menu(args)

if __name__ == "__main__":
    main()
