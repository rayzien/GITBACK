from contextvars import ContextVar
import os
import subprocess
import json
import sys
import argparse

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

import shutil
from .logger import BackupLogger
from .network import (
    SkipRequested,
    consume_skip,
    poll_skip_key,
    run_subprocess_abortable,
    run_with_network_pause,
    sleep_abortable,
)

def get_glab_cmd():
    glab_in_path = shutil.which("glab")
    if glab_in_path:
        return glab_in_path
    default_path = r"C:\Users\Roset\AppData\Local\Programs\glab\glab.exe"
    if os.path.exists(default_path):
        return default_path
    return "glab"

GLAB_CMD = get_glab_cmd()
_active_abort_check = ContextVar("_active_abort_check", default=None)


def get_github_token():
    try:
        res = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return ""

def get_github_user(wait_for_net=False):
    if wait_for_net:
        code, out, _ = run_cmd_status(["gh", "api", "user", "-q", ".login"], retries=3, check=True)
        if code == 0 and out:
            return out
    try:
        res = subprocess.run(["gh", "api", "user", "-q", ".login"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return "pheonix14"


def check_network_allowed():
    try:
        res = subprocess.run(["getprop", "gsm.network.type"], capture_output=True, text=True)
        if res.returncode == 0:
            net_type = res.stdout.strip().upper()
            if "LTE" in net_type or "4G" in net_type:
                return False
    except Exception:
        pass
    return True

def ensure_auth():
    if "GITHUB_TOKEN" in os.environ:
        del os.environ["GITHUB_TOKEN"]
    try:
        user = get_github_user()
        subprocess.run(["gh", "auth", "switch", "-u", user], capture_output=True)
    except Exception:
        pass

def run_cmd_status(cmd, cwd=None, retries=3, check=False, capture_output=True):
    abort_check = _active_abort_check.get()

    def _exec_once():
        return run_subprocess_abortable(
            cmd,
            cwd=cwd,
            check=check,
            capture_output=capture_output,
            abort_check=abort_check,
            run_fn=subprocess.run,
            popen_cls=subprocess.Popen,
        )

    def _on_pause():
        print("Network lost! Pausing until GitHub & GitLab are reachable again...")

    def _on_resume(elapsed):
        print(f"Network restored after {elapsed:.0f}s! Resuming...")

    code, out, err = run_with_network_pause(
        _exec_once,
        retries=retries,
        on_pause=_on_pause,
        on_resume=_on_resume,
        stop_on_non_network=not check,
        abort_check=abort_check,
    )
    return code, (out.strip() if out else ""), (err.strip() if err else "")


def run_cmd(cmd, cwd=None, check=True, capture_output=True, retries=3):
    code, out, err = run_cmd_status(cmd, cwd=cwd, retries=retries, check=check, capture_output=capture_output)
    if code == 0:
        return out
    if check:
        print(f"Error running command: {' '.join(cmd)}")
        print(f"Output: {out}")
        print(f"Error: {err}")
        sys.exit(1)
    return out


def allow_gitlab_force_push(glab_user, glab_repo_name, logger=None):
    """Allow force-pushing protected branches on the GitLab backup mirror."""
    import urllib.parse
    code, branches_json, _ = run_cmd_status(
        [GLAB_CMD, "api", f"/projects/{glab_user}%2F{glab_repo_name}/protected_branches"],
        retries=1,
    )
    if code != 0 or not branches_json:
        return False
    try:
        branches = json.loads(branches_json)
    except Exception:
        return False
    if not isinstance(branches, list) or not branches:
        return False

    updated = False
    for br in branches:
        bname = br.get("name")
        if not bname:
            continue
        encoded = urllib.parse.quote(bname, safe="")
        patch_code, _, _ = run_cmd_status(
            [GLAB_CMD, "api", "-X", "PATCH", f"/projects/{glab_user}%2F{glab_repo_name}/protected_branches/{encoded}", "-f", "allow_force_push=true"],
            retries=1,
        )
        if patch_code == 0:
            updated = True
            if logger:
                logger.log_info(f"Enabled force-push mirror sync on protected GitLab branch '[bold]{bname}[/]' for {glab_repo_name}.")
            continue
        del_code, _, _ = run_cmd_status(
            [GLAB_CMD, "api", "-X", "DELETE", f"/projects/{glab_user}%2F{glab_repo_name}/protected_branches/{encoded}"],
            retries=1,
        )
        if del_code == 0:
            updated = True
            if logger:
                logger.log_info(f"Removed branch protection on GitLab branch '[bold]{bname}[/]' for {glab_repo_name}.")
    return updated


def sanitize_glab_name(name):
    """GitLab strictly forbids repo names starting/ending with hyphens, dots, or underscores, or having sequential hyphens."""
    import re
    sanitized = re.sub(r'[-._]+', '-', name).strip("-._").lower()
    return sanitized if sanitized else "repo-backup"

def check_gitlab_up_to_date(repo_path):
    """
    Verifies if all local branches (refs/heads/*) and tags (refs/tags/*)
    already exist on GitLab with matching commit SHAs.
    """
    local_refs_out = run_cmd(["git", "show-ref"], cwd=repo_path, check=False)
    if not local_refs_out:
        return True # empty local repo
        
    local_refs = {}
    for line in local_refs_out.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            sha, ref = parts[0], parts[1]
            if ref.startswith("refs/heads/") or ref.startswith("refs/tags/"):
                local_refs[ref] = sha
                
    if not local_refs:
        return True
        
    remote_refs_out = run_cmd(["git", "ls-remote", "gitlab"], cwd=repo_path, check=False)
    if not remote_refs_out:
        return False # remote failed or empty
        
    remote_refs = {}
    for line in remote_refs_out.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            sha, ref = parts[0], parts[1]
            remote_refs[ref] = sha
            
    for ref, sha in local_refs.items():
        if ref not in remote_refs or remote_refs[ref] != sha:
            return False
            
    return True

def get_glab_releases(glab_user, glab_repo_name):
    releases = []
    page = 1
    while True:
        res_json = run_cmd([GLAB_CMD, "api", f"/projects/{glab_user}%2F{glab_repo_name}/releases?per_page=100&page={page}"], check=False)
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

def ensure_gitlab_repo(glab_user, glab_repo_name, logger=None):
    glab_check = run_cmd([GLAB_CMD, "api", f"/projects/{glab_user}%2F{glab_repo_name}"], check=False)
    if glab_check and "message" in glab_check and "404" in glab_check:
        if logger:
            logger.log_info(f"Creating missing private GitLab repo: [bold]{glab_repo_name}[/bold]...")
        for attempt in range(5):
            code, out, err = run_cmd_status([GLAB_CMD, "repo", "create", glab_repo_name, "--private"], retries=1)
            if code == 0:
                return True
            if "429" in err or "429" in out or "too many times" in err.lower() or "rate limit" in out.lower():
                if logger:
                    logger.log_warning(f"GitLab API rate limited when creating {glab_repo_name}. Retrying in 5 seconds (Attempt {attempt+1}/5)...")
                sleep_abortable(5, abort_check=_active_abort_check.get())
            else:
                if logger:
                    logger.log_warning(f"GitLab repo create output for {glab_repo_name}: {err or out}")
                break
        return False
    try:
        parsed = json.loads(glab_check)
        if isinstance(parsed, dict) and "id" in parsed:
            return True
    except Exception:
        pass
    if logger and glab_check:
        logger.log_warning(f"Unexpected GitLab API check response for {glab_repo_name}: {glab_check[:200]}")
    return False

def migrate_releases(repo_name, github_user, glab_user, logger, ignore_network=False):
    import tempfile
    import shutil
    
    ensure_auth()

    if not ignore_network:
        if not check_network_allowed():
            print("Network detector: You are currently on 4G/LTE.")
            try:
                ans = input("Do you want to bypass this and use your mobile data anyway? (y/N): ")
                if ans.strip().lower() not in ['y', 'yes']:
                    print("Backup aborted to save data.")
                    sys.exit(0)
            except Exception:
                print("Backup aborted to save data.")
                sys.exit(0)

    
    def _skip_now():
        return poll_skip_key() or consume_skip(repo_name)

    tok = _active_abort_check.set(_skip_now)
    try:
        # Fetch github releases
        releases_json = run_cmd(["gh", "release", "list", "-R", f"{github_user}/{repo_name}", "--json", "tagName,name", "--limit", "1000"], check=False)
        if not releases_json:
            return
        try:
            gh_releases = json.loads(releases_json)
        except Exception:
            return

        if not gh_releases:
            return

        # Fetch gitlab releases with pagination
        glab_repo_name = sanitize_glab_name(repo_name)
        glab_tags = get_glab_releases(glab_user, glab_repo_name)

        gh_tags = [r["tagName"] for r in gh_releases]
        already_exist = [t for t in gh_tags if t in glab_tags]
        missing = [t for t in gh_tags if t not in glab_tags]

        logger.log_info(f"Release versions found on GitHub for [bold]{repo_name}[/]: [cyan]{', '.join(gh_tags)}[/cyan]")
        if already_exist:
            logger.log_info(f"Release versions existing already on GitLab: [green]{', '.join(already_exist)}[/green] (Updated already / exists already)")
        
        if not missing:
            logger.log_info(f"All release versions for [bold]{repo_name}[/] exist already and updated already on GitLab.")
            return

        logger.log_info(f"Release versions to update/migrate to GitLab: [yellow]{', '.join(missing)}[/yellow]")

        for rel in gh_releases:
            tag = rel["tagName"]
            rel_name = rel.get("name", tag)
            if not rel_name:
                rel_name = tag
                
            if tag not in missing:
                continue
            if _skip_now():
                raise SkipRequested(repo_name)
                
            logger.log_info(f"Updating missing Release version [bold]{tag}[/] for {repo_name}...")
            
            temp_dir = tempfile.mkdtemp()
            notes_file = os.path.join(temp_dir, "notes.md")
            
            try:
                # 1. Download assets (ignore errors if no assets exist)
                logger.run_command(["gh", "release", "download", tag, "--clobber", "-D", temp_dir, "-R", f"{github_user}/{repo_name}"], description=f"Downloading assets for {tag}", retries=3)
                
                # 2. Get notes
                notes = run_cmd(["gh", "release", "view", tag, "--json", "body", "-q", ".body", "-R", f"{github_user}/{repo_name}"], check=False)
                with open(notes_file, "w", encoding="utf-8") as f:
                    f.write(notes if notes else f"Release {tag}")
                    
                # 3. Create on GitLab
                assets = [os.path.join(temp_dir, f) for f in os.listdir(temp_dir) if f != "notes.md"]
                glab_cmd = [GLAB_CMD, "release", "create", tag, "--name", rel_name, "--notes-file", notes_file, "-R", f"{glab_user}/{glab_repo_name}"] + assets
                
                code, out = logger.run_command(glab_cmd, description=f"Uploading release {tag}", retries=3)
                if code == 0:
                    logger.log_info(f"Release version [bold]{tag}[/] updated successfully on GitLab.")
                else:
                    logger.log_warning(f"Failed to upload release {tag} to GitLab. (Ensure the git tag is pushed first)")
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)
    finally:
        _active_abort_check.reset(tok)

def run_backup(target_repos=None, direct_import=False, ignore_network=False, skip_repos=None):
    ensure_auth()

    if not ignore_network:
        if not check_network_allowed():
            print("Network detector: You are currently on 4G/LTE.")
            try:
                ans = input("Do you want to bypass this and use your mobile data anyway? (y/N): ")
                if ans.strip().lower() not in ['y', 'yes']:
                    print("Backup aborted to save data.")
                    sys.exit(0)
            except Exception:
                print("Backup aborted to save data.")
                sys.exit(0)

    
    if subprocess.run(["gh", "--version"], capture_output=True).returncode != 0:
        print("Error: GitHub CLI (gh) is not installed or not found in PATH.")
        sys.exit(1)

    if subprocess.run([GLAB_CMD, "--version"], capture_output=True).returncode != 0:
        print("Error: GitLab CLI (glab) is not found at the expected path.")
        sys.exit(1)

    try:
        glab_user_json = run_cmd([GLAB_CMD, "api", "user"])
        glab_user = json.loads(glab_user_json)["username"]
    except Exception as e:
        print("Error getting GitLab user. Are you logged in? Run the login command first.")
        sys.exit(1)
        
    script_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    backup_dir = os.path.join(script_dir, "repos")
    if not os.path.exists(backup_dir):
        os.makedirs(backup_dir)
        
    github_user = get_github_user(wait_for_net=True)
    repos_json = run_cmd(["gh", "repo", "list", github_user, "--limit", "1000", "--json", "name,visibility,url,diskUsage"])
    repos = json.loads(repos_json)
    
    if target_repos:
        target_set = set(target_repos)
        repos = [r for r in repos if r["name"] in target_set]
        if not repos:
            print(f"No matching repositories found on GitHub for targets: {target_repos}")
            return

    if skip_repos:
        skip_set = set(skip_repos)
        repos = [r for r in repos if r["name"] not in skip_set]
        if not repos:
            print("All repositories were excluded via --skip.")
            return
            
    # Initialize the rich logger
    with BackupLogger(total_repos=len(repos)) as logger:
        logger.log_info("Starting GitHub to GitLab Backup Script...")
        logger.log_info("[bold yellow]Skip control: Press [S] here or run 'gitback skip' in another terminal to skip the active repo.[/bold yellow]")
        logger.log_info(f"Authenticated as GitLab user: {glab_user}")
        if target_repos:
            logger.log_info(f"Targeted backup for {len(repos)} specific repositories: [bold]{', '.join([r['name'] for r in repos])}[/bold]")
        else:
            logger.log_info(f"Found {len(repos)} repositories to process.")
        
        for repo in repos:
            name = repo["name"]
            visibility = repo["visibility"].lower()
            github_url = repo["url"]
            
            size_kb = repo.get("diskUsage", 0)
            if size_kb > 1024:
                size_str = f"{size_kb / 1024:.1f} MB"
            else:
                size_str = f"{size_kb} KB"
                
            logger.set_current_repo(name)
            logger.log_info(f"Processing: [bold]{name}[/] ({visibility}) - Size: [yellow]{size_str}[/]")
            
            repo_path = os.path.join(backup_dir, f"{name}.git")
            retries_used = 0
            is_valid_repo = os.path.exists(repo_path) and os.path.exists(os.path.join(repo_path, "HEAD"))
            clone_completed = is_valid_repo
            abort_tok = _active_abort_check.set(lambda r=name: poll_skip_key() or consume_skip(r))

            try:
                if poll_skip_key() or consume_skip(name):
                    raise SkipRequested(name)

                # Setup GitLab repo cleanly
                glab_repo_name = sanitize_glab_name(name)
                
                if direct_import:
                    logger.log_info(f"Direct import selected for [bold]{name}[/]. Triggering GitLab API...")
                    token = get_github_token()
                    if not token:
                        logger.log_error(f"Failed to get GitHub token for direct import of {name}")
                        logger.update_overall()
                        continue
                    import_url = f"https://oauth2:{token}@github.com/{github_user}/{name}.git"
                    
                    glab_check = run_cmd([GLAB_CMD, "api", f"/projects/{glab_user}%2F{glab_repo_name}"], check=False)
                    if glab_check and "message" in glab_check and "404" in glab_check:
                        imp_code, _, imp_err = run_cmd_status(
                            [GLAB_CMD, "api", "/projects", "-X", "POST", "-f", f"path={glab_repo_name}", "-f", f"name={glab_repo_name}", "-f", f"import_url={import_url}", "-f", "visibility=private"],
                            retries=3,
                        )
                        if imp_code == 0:
                            logger.log_info(f"Successfully started direct import for {name} on GitLab servers.")
                            logger.update_stats(status="success", retries_used=0)
                        else:
                            logger.log_error(f"Failed to trigger direct import: {imp_err}")
                            logger.update_stats(status="failed", retries_used=0)
                    else:
                        logger.log_info(f"Repo {name} already exists on GitLab. Skipping direct import (it handles initial copy).")
                        logger.update_stats(status="success", retries_used=0)
                    logger.update_overall()
                    continue

                if not ensure_gitlab_repo(glab_user, glab_repo_name, logger=logger):
                    logger.log_error(f"Could not verify or create GitLab repo for {name}. Skipping.")
                    logger.update_stats(status="failed", retries_used=0)
                    logger.update_overall()
                    continue

                is_failed = False
                
                # 1. Verification of GitHub -> Local
                if not is_valid_repo:
                    logger.log_info(f"Local mirror for [bold]{name}[/] does not exist. Cloning from GitHub...")
                    if os.path.exists(repo_path):
                        try:
                            shutil.rmtree(repo_path, ignore_errors=True)
                        except Exception:
                            pass
                            
                    for attempt in range(3):
                        code, out = logger.run_command(["git", "clone", "--mirror", "--progress", github_url, f"{name}.git"], cwd=backup_dir, description=f"Cloning {name} (Attempt {attempt+1})")
                        if code == 0:
                            clone_completed = True
                            break
                        retries_used += 1
                        logger.log_warning(f"Clone attempt {attempt+1} failed for {name}.")
                        try:
                            shutil.rmtree(repo_path, ignore_errors=True)
                        except Exception:
                            pass
                    
                    if code != 0:
                        logger.log_error(f"Failed to clone {name} after 3 attempts. Skipping.")
                        logger.update_stats(status="failed", retries_used=retries_used)
                        logger.update_overall()
                        continue
                else:
                    code, out = logger.run_command(["git", "fetch", "--tags", "--prune", "origin"], cwd=repo_path, description=f"Verifying & fetching updates for {name}", retries=3)
                    if code != 0:
                        logger.log_error(f"Failed to update {name}. Skipping.")
                        logger.update_stats(status="failed", retries_used=retries_used)
                        logger.update_overall()
                        continue
                    logger.log_info(f"Local mirror for [bold]{name}[/] exists already and updated already (GitHub -> Local).")
                    
                remotes = run_cmd(["git", "remote"], cwd=repo_path).splitlines()
                gitlab_url = f"https://gitlab.com/{glab_user}/{glab_repo_name}.git"
                
                if "gitlab" not in remotes:
                    run_cmd(["git", "remote", "add", "gitlab", gitlab_url], cwd=repo_path)
                else:
                    run_cmd(["git", "remote", "set-url", "gitlab", gitlab_url], cwd=repo_path)
                    
                # 2. Verification of Local -> GitLab
                has_commits = run_cmd(["git", "rev-list", "-n", "1", "--all"], cwd=repo_path)
                if not has_commits:
                    logger.log_info(f"Repository [bold]{name}[/] is empty. Skipping code push.")
                else:
                    glab_is_up_to_date = check_gitlab_up_to_date(repo_path)
                    if glab_is_up_to_date:
                        logger.log_info(f"GitLab remote for [bold]{name}[/] exists already and updated already (Local -> GitLab). Skipping push.")
                    else:
                        logger.log_info(f"GitLab remote for [bold]{name}[/] is missing refs or out of date. Pushing updates...")
                        protected_handled = False
                        attempts_left = 3
                        attempt_num = 0
                        while attempts_left > 0:
                            attempt_num += 1
                            code, out = logger.run_command(["git", "push", "gitlab", "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*", "--progress"], cwd=repo_path, description=f"Pushing {name} (Attempt {attempt_num})")
                            if code == 0:
                                break
                            if not protected_handled and "protected branch" in (out or "").lower():
                                protected_handled = True
                                if allow_gitlab_force_push(glab_user, glab_repo_name, logger=logger):
                                    continue
                            attempts_left -= 1
                            retries_used += 1
                            logger.log_warning(f"Push attempt {attempt_num} failed for {name}.")
                        
                        if code != 0:
                            logger.log_error(f"Failed to push {name} after 3 attempts. See logs for details.")
                            is_failed = True
                    
                if is_failed:
                    logger.update_stats(status="failed", retries_used=retries_used)
                else:
                    # Migrate releases before recording final success so skipping release upload doesn't double-count.
                    migrate_releases(name, github_user, glab_user, logger, ignore_network=ignore_network)
                    logger.update_stats(status="success", retries_used=retries_used)
            except SkipRequested:
                logger.log_warning(f"[bold yellow][SKIP][/bold yellow] Skipped [bold]{name}[/bold] by user request.")
                if not clone_completed and os.path.exists(repo_path):
                    shutil.rmtree(repo_path, ignore_errors=True)
                logger.update_stats(status="skipped", retries_used=retries_used)
            finally:
                _active_abort_check.reset(abort_tok)
                
            logger.update_overall()
            
        logger.log_info(f"Backup complete! All local mirrors are kept in: {backup_dir}")

def main():
    parser = argparse.ArgumentParser(description="Backup GitHub repos to GitLab")
    parser.add_argument("--repos", nargs="*", help="Specific repository names to backup")
    parser.add_argument("--skip", nargs="*", help="Specific repository names to skip")
    args, unknown = parser.parse_known_args()
    
    target_repos = args.repos if args.repos else unknown
    run_backup(target_repos=target_repos if target_repos else None, skip_repos=args.skip)

if __name__ == "__main__":
    main()


