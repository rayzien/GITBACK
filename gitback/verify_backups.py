from contextvars import ContextVar
import os
import sys
import json
import subprocess
import argparse
import time

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

import shutil
from rich.console import Console
from rich.table import Table
from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn
from rich.panel import Panel
from rich.text import Text
from .network import (
    SkipRequested,
    cbreak_stdin,
    clear_runtime_state,
    clear_skip,
    consume_skip,
    poll_skip_key,
    run_subprocess_abortable,
    run_with_network_pause,
    write_runtime_state,
)

console = Console()
_verify_ctx = ContextVar("_verify_ctx", default=None)

def get_glab_cmd():
    glab_in_path = shutil.which("glab")
    if glab_in_path:
        return glab_in_path
    default_path = r"C:\Users\Roset\AppData\Local\Programs\glab\glab.exe"
    if os.path.exists(default_path):
        return default_path
    return "glab"

GLAB_CMD = get_glab_cmd()

def get_github_user():
    try:
        res = subprocess.run(["gh", "api", "user", "-q", ".login"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return "pheonix14"

def ensure_auth():
    if "GITHUB_TOKEN" in os.environ:
        del os.environ["GITHUB_TOKEN"]
    try:
        user = get_github_user()
        subprocess.run(["gh", "auth", "switch", "-u", user], capture_output=True)
    except Exception:
        pass

def run_cmd(cmd, check=False, retries=3):
    ctx = _verify_ctx.get()
    repo_name = ctx["repo"] if ctx else None
    abort_fn = (lambda r=repo_name: poll_skip_key() or consume_skip(r)) if ctx else None

    def _exec_once():
        return run_subprocess_abortable(
            cmd,
            check=False,
            capture_output=True,
            abort_check=abort_fn,
            run_fn=subprocess.run,
            popen_cls=subprocess.Popen,
        )

    def _on_pause():
        if ctx:
            write_runtime_state({
                "state": "PAUSED_NETWORK",
                "repo": ctx["repo"],
                "done": ctx["done"],
                "total": ctx["total"],
                "detail": ctx.get("detail"),
                "logs": list(ctx.get("logs", [])),
            })
        console.print("\n[bold red]Network lost during verification! Pausing until connection is back...[/bold red]")

    def _on_resume(elapsed):
        if ctx:
            write_runtime_state({
                "state": "RUNNING",
                "repo": ctx["repo"],
                "done": ctx["done"],
                "total": ctx["total"],
                "detail": ctx.get("detail"),
                "logs": list(ctx.get("logs", [])),
            })
        console.print(f"[bold green]Network restored after {elapsed:.0f}s! Resuming verification...[/bold green]")

    code, out, _ = run_with_network_pause(
        _exec_once,
        retries=retries,
        on_pause=_on_pause,
        on_resume=_on_resume,
        stop_on_non_network=not check,
        abort_check=abort_fn,
    )
    if code != 0 and check:
        sys.exit(code)
    return out.strip() if out else ""

def sanitize_glab_name(name):
    """GitLab strictly forbids repo names starting/ending with hyphens, dots, or underscores, or having sequential hyphens."""
    import re
    sanitized = re.sub(r'[-._]+', '-', name).strip("-._").lower()
    return sanitized if sanitized else "repo-backup"

def get_all_glab_releases(glab_user, glab_repo_name):
    releases = []
    page = 1
    while True:
        res_json = run_cmd([GLAB_CMD, "api", f"/projects/{glab_user}%2F{glab_repo_name}/releases?per_page=100&page={page}"])
        if not res_json or "404" in res_json:
            break
        try:
            data = json.loads(res_json)
            if not isinstance(data, list) or not data:
                break
            releases.extend(data)
            if len(data) < 100:
                break
            page += 1
        except Exception:
            break
    return [r.get("tag_name") for r in releases if isinstance(r, dict) and "tag_name" in r]

def main():
    parser = argparse.ArgumentParser(description="GitBack Verification Script")

    parser.add_argument("-y", "--yes", action="store_true", help="Automatically confirm backing up missing repositories")
    parser.add_argument("-d", "--direct", action="store_true", help="Use direct import for fixing missing backups")
    parser.add_argument("--ignore-network", action="store_true", help="Ignore network limits")
    parser.add_argument("--skip", nargs="*", help="Specific repository names to skip")

    args = parser.parse_args()

    ensure_auth()
    console.print(Panel.fit("[bold cyan]GitBack Verifier[/bold cyan]\nVerifying that all repositories and releases are backed up to GitLab.", border_style="cyan"))
    
    # 1. Get Github User
    gh_user_output = run_cmd(["gh", "api", "user", "-q", ".login"])
    if not gh_user_output:
        console.print("[red]Error: Could not get GitHub user. Make sure you are authenticated with `gh auth login`.[/red]")
        sys.exit(1)
    github_user = gh_user_output.strip()

    # 2. Get GitLab User
    glab_user_output = run_cmd([GLAB_CMD, "api", "user"])
    if not glab_user_output:
        console.print("[red]Error: Could not get GitLab user. Make sure you are authenticated with `glab auth login`.[/red]")
        sys.exit(1)
    
    try:
        glab_user = json.loads(glab_user_output)["username"]
    except:
        console.print("[red]Error: Failed to parse GitLab user.[/red]")
        sys.exit(1)

    console.print(f"[green][OK][/green] Authenticated as GitHub: [bold]{github_user}[/] | GitLab: [bold]{glab_user}[/]")
    
    # 3. Get all Github repos
    console.print("Fetching list of all GitHub repositories...")
    gh_repos_json = run_cmd(["gh", "repo", "list", github_user, "--json", "name", "--limit", "1000"])
    
    if not gh_repos_json:
        console.print("[red]No repositories found or failed to fetch.[/red]")
        sys.exit(1)
        
    repos = json.loads(gh_repos_json)
    if args.skip:
        skip_set = set(args.skip)
        repos = [r for r in repos if r["name"] not in skip_set]
    
    table = Table(title="Backup Verification Report")
    table.add_column("Repository", justify="left", style="cyan")
    table.add_column("Code Backup", justify="center")
    table.add_column("Releases Synced", justify="center")
    
    missing_repos = []
    missing_releases_dict = {}
    skipped_repos = []
    error_repos = []
    recent_logs = []

    def _push_verify_log(tag, text, repo_name, idx):
        entry = f"[{time.strftime('%H:%M:%S')}] {tag} {text}"
        recent_logs[:] = (recent_logs + [entry])[-15:]
        write_runtime_state({
            "state": "RUNNING",
            "repo": repo_name,
            "done": idx + 1,
            "total": len(repos),
            "detail": text,
            "logs": list(recent_logs),
        })

    clear_skip()
    try:
        with cbreak_stdin(), Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            console=console,
        ) as progress:
            task = progress.add_task("[cyan]Verifying backups...", total=len(repos))

            for idx, repo in enumerate(repos):
                name = repo["name"]
                detail_msg = f"Verifying {name} against GitLab mirror & releases..."
                write_runtime_state({
                    "state": "RUNNING",
                    "repo": name,
                    "done": idx,
                    "total": len(repos),
                    "detail": detail_msg,
                    "logs": list(recent_logs),
                })
                progress.update(task, description=f"[cyan]Verifying {name}... [bold yellow](Press [S] to skip)[/]")
                tok = _verify_ctx.set({
                    "repo": name,
                    "done": idx,
                    "total": len(repos),
                    "detail": detail_msg,
                    "logs": recent_logs,
                })
                try:
                    if poll_skip_key() or consume_skip(name):
                        raise SkipRequested(name)

                    glab_repo_name = sanitize_glab_name(name)

                    # Check if repo exists on GitLab
                    glab_repo_check = run_cmd([GLAB_CMD, "api", f"/projects/{glab_user}%2F{glab_repo_name}"])
                    proj_info = None
                    if glab_repo_check:
                        try:
                            proj_info = json.loads(glab_repo_check)
                        except Exception:
                            proj_info = None

                    if "message" in glab_repo_check and "404" in glab_repo_check:
                        repo_status = "[red][MISSING][/red]"
                        missing_repos.append(name)
                        release_status = "-"
                    elif isinstance(proj_info, dict) and "id" in proj_info:
                        repo_status = "[green][SYNCED][/green]"

                        # Check Releases
                        gh_releases_json = run_cmd(["gh", "release", "list", "-R", f"{github_user}/{name}", "--json", "tagName", "--limit", "1000"])
                        if gh_releases_json:
                            try:
                                gh_releases = json.loads(gh_releases_json)
                            except Exception:
                                gh_releases = []
                            if gh_releases:
                                gh_tags = [r["tagName"] for r in gh_releases]
                                glab_tags = get_all_glab_releases(glab_user, glab_repo_name)

                                missing_tags = [t for t in gh_tags if t not in glab_tags]

                                if missing_tags:
                                    release_status = f"[red][MISSING {len(missing_tags)}/{len(gh_tags)}][/red]"
                                    missing_releases_dict[name] = missing_tags
                                else:
                                    release_status = f"[green][SYNCED {len(gh_tags)}/{len(gh_tags)}][/green]"
                            else:
                                release_status = "[dim]No Releases[/dim]"
                        else:
                            release_status = "[dim]No Releases[/dim]"
                    else:
                        repo_status = "[red][ERROR][/red]"
                        release_status = "-"
                        error_repos.append(name)

                    plain_repo = Text.from_markup(repo_status).plain
                    plain_rel = Text.from_markup(release_status).plain
                    log_tag = "[x]" if ("MISSING" in plain_repo or "MISSING" in plain_rel or "ERROR" in plain_repo) else "[i]"
                    _push_verify_log(log_tag, f"{name}: {plain_repo} | {plain_rel}", name, idx)
                except SkipRequested:
                    repo_status = "[yellow][SKIPPED][/yellow]"
                    release_status = "-"
                    skipped_repos.append(name)
                    _push_verify_log("[!]", f"{name}: [SKIPPED] by user request", name, idx)
                finally:
                    _verify_ctx.reset(tok)

                table.add_row(name, repo_status, release_status)
                progress.advance(task)
    finally:
        clear_skip()
        clear_runtime_state()

    console.print(table)
    
    if error_repos:
        console.print(
            f"\n[bold red]Warning: Could not verify {len(error_repos)} repository(ies) due to GitLab API errors "
            f"({', '.join(error_repos[:10])}{'...' if len(error_repos) > 10 else ''}).[/bold red]"
        )

    if missing_repos or missing_releases_dict:
        console.print("\n[bold red]Action Required:[/bold red]")
        if missing_repos:
            console.print(f" - The following {len(missing_repos)} repositories are NOT backed up to GitLab:")
            for m in missing_repos:
                console.print(f"   - {m}")
        if missing_releases_dict:
            console.print(" - The following repositories have missing releases on GitLab:")
            for m, tags in missing_releases_dict.items():
                console.print(f"   - {m}: Missing {', '.join(tags)}")
                
        target_repos = sorted(list(set(missing_repos + list(missing_releases_dict.keys()))))
        console.print(f"\n[yellow]Found {len(target_repos)} repositories requiring backup/sync: {', '.join(target_repos)}[/yellow]")
        
        do_backup = False
        if args.yes:
            do_backup = True
        else:
            try:
                answer = input(f"\nDo you want to back up these {len(target_repos)} specific repositories now? (y/N): ").strip().lower()
                if answer in ("y", "yes"):
                    do_backup = True
            except (EOFError, KeyboardInterrupt):
                do_backup = False
                
        if do_backup:
            console.print("\n[bold cyan]Starting targeted backup for missing repositories/releases...[/bold cyan]\n")
            from .backup_script import run_backup
            run_backup(target_repos=target_repos, direct_import=args.direct, ignore_network=args.ignore_network, skip_repos=args.skip)
            console.print("\n[bold green]Targeted backup complete! Running re-verification...[/bold green]\n")
            reverify_cmd = [sys.executable, "-m", "gitback.verify_backups", "--yes", "-d"]
            if args.ignore_network:
                reverify_cmd.append("--ignore-network")
            if args.skip:
                reverify_cmd.extend(["--skip"] + args.skip)
            subprocess.run(reverify_cmd)
        else:
            console.print("\n[yellow]Skipped targeted backup. You can run `gitback verify -y` anytime to perform automated backup.[/yellow]")
    else:
        if error_repos or skipped_repos:
            parts = []
            if error_repos:
                parts.append(f"{len(error_repos)} errored")
            if skipped_repos:
                parts.append(f"{len(skipped_repos)} skipped repo(s) ({', '.join(skipped_repos)})")
            console.print(
                f"\n[bold yellow]Verification Complete with {', '.join(parts)}. All other checked repositories are backed up on GitLab.[/bold yellow]"
            )
        else:
            console.print("\n[bold green]Verification Complete! 100% of your code and releases are safely backed up on GitLab![/bold green]")

if __name__ == "__main__":
    main()

