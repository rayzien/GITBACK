import subprocess
import re
import sys

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn, TimeElapsedColumn, TimeRemainingColumn
from .network import clear_runtime_state, run_with_network_pause, write_runtime_state

class BackupLogger:
    def __init__(self, total_repos):
        self.stats = {"success": 0, "failed": 0, "retries": 0, "total": total_repos}
        self.progress = Progress(
            SpinnerColumn(),
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TaskProgressColumn(),
            TimeElapsedColumn(),
            TimeRemainingColumn(),
        )
        self.total_repos = total_repos
        self.done_repos = 0
        self.current_repo = None
        self.overall_task = self.progress.add_task(self.get_overall_desc(), total=total_repos)
        self.current_task = self.progress.add_task("[cyan]Initializing...", total=100)

    def _sync_state(self, state_name="RUNNING", detail=None):
        payload = {
            "state": state_name,
            "repo": self.current_repo,
            "done": self.done_repos,
            "total": self.total_repos,
        }
        if detail:
            payload["detail"] = detail
        write_runtime_state(payload)

    def set_current_repo(self, repo_name):
        self.current_repo = repo_name
        self._sync_state("RUNNING")

    def get_overall_desc(self):
        return f"[bold blue]Total: {self.stats['total']}[/] | [bold green]Success: {self.stats['success']}[/] | [bold yellow]Retries: {self.stats['retries']}[/] | [bold red]Failed: {self.stats['failed']}[/]"

    def update_stats(self, status="success", retries_used=0):
        if status in self.stats:
            self.stats[status] += 1
        self.stats["retries"] += retries_used
        self.progress.update(self.overall_task, description=self.get_overall_desc())

    def __enter__(self):
        self.progress.start()
        self._sync_state("RUNNING")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        clear_runtime_state()
        self.progress.stop()

    def update_overall(self, advance=1):
        self.done_repos += advance
        self.progress.update(self.overall_task, advance=advance)
        self._sync_state("RUNNING")

    def log_info(self, message):
        self.progress.console.print(f"[green][i][/green] {message}")

    def log_warning(self, message):
        self.progress.console.print(f"[yellow][!][/yellow] {message}")

    def log_error(self, message):
        self.progress.console.print(f"[red][x][/red] {message}")

    def run_command(self, cmd, cwd=None, description="Running...", network_pause=True, retries=1):
        """Runs a command with progress parsing and automatic pause/resume on network loss."""
        def _exec_once():
            self.progress.update(self.current_task, description=f"[cyan]{description}", completed=0)
            self.log_info(description)
            try:
                process = subprocess.Popen(
                    cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0
                )
            except OSError as exc:
                return 1, "", str(exc)
            buffer = b""
            percent_re = re.compile(rb'(\d+)%')
            output_log = []

            while True:
                char = process.stdout.read(1)
                if not char and process.poll() is not None:
                    break
                if char in (b'\r', b'\n'):
                    matches = percent_re.findall(buffer)
                    if matches:
                        try:
                            percent = int(matches[-1])
                            self.progress.update(self.current_task, completed=percent)
                        except ValueError:
                            pass
                    if buffer:
                        output_log.append(buffer.decode('utf-8', errors='replace'))
                    buffer = b""
                else:
                    buffer += char

            if buffer:
                output_log.append(buffer.decode('utf-8', errors='replace'))

            process.wait()
            joined = "\n".join(output_log)
            if process.returncode == 0:
                self.progress.update(self.current_task, completed=100)
            return process.returncode, joined, ""

        if not network_pause:
            code, out, _ = _exec_once()
            return code, out

        def _on_pause():
            self._sync_state("PAUSED_NETWORK", detail=description)
            self.progress.update(self.current_task, description=f"[bold red]PAUSED (Waiting for network) - {description}")
            self.log_warning("Network connection lost! Pausing backup until GitHub & GitLab are reachable...")

        def _on_resume(elapsed):
            self._sync_state("RUNNING", detail=description)
            self.log_info(f"[bold green]Network restored after {elapsed:.0f}s! Resuming: {description}[/bold green]")

        code, out, _ = run_with_network_pause(
            _exec_once,
            retries=retries,
            on_pause=_on_pause,
            on_resume=_on_resume,
        )
        return code, out
