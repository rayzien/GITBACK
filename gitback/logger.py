import queue
import subprocess
import re
import sys
import threading
import time

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass

from rich.progress import Progress, SpinnerColumn, TextColumn, BarColumn, TaskProgressColumn, TimeElapsedColumn, TimeRemainingColumn
from rich.text import Text
from .network import (
    SkipRequested,
    cbreak_stdin,
    clear_runtime_state,
    clear_skip,
    consume_skip,
    poll_skip_key,
    run_with_network_pause,
    terminate_process_tree,
    write_runtime_state,
)

class BackupLogger:
    def __init__(self, total_repos):
        self._cbreak_ctx = None
        self.stats = {"success": 0, "skipped": 0, "failed": 0, "retries": 0, "total": total_repos}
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
        self.current_detail = None
        self.step_pct = None
        self.step_line = None
        self.recent_logs = []
        self._last_state_flush = 0.0
        self.overall_task = self.progress.add_task(self.get_overall_desc(), total=total_repos)
        self.current_task = self.progress.add_task("[cyan]Initializing...", total=100)

    def _clean_message(self, message):
        try:
            return Text.from_markup(str(message)).plain
        except Exception:
            return str(message)

    def _append_log(self, tag, message):
        clean = self._clean_message(message).strip()
        if not clean:
            return
        entry = f"[{time.strftime('%H:%M:%S')}] {tag} {clean}"
        self.recent_logs = (self.recent_logs + [entry])[-15:]
        self._sync_state(getattr(self, "state_name", "RUNNING"))

    def _sync_state(self, state_name="RUNNING", detail=None, step_pct=None, step_line=None):
        self.state_name = state_name
        if detail is not None:
            self.current_detail = detail
        if step_pct is not None:
            self.step_pct = step_pct
        if step_line is not None:
            self.step_line = step_line
        payload = {
            "state": state_name,
            "repo": self.current_repo,
            "done": self.done_repos,
            "total": self.total_repos,
            "logs": list(self.recent_logs),
        }
        if self.current_detail:
            payload["detail"] = self.current_detail
        if self.step_pct is not None:
            payload["step_pct"] = self.step_pct
        if self.step_line:
            payload["step_line"] = self.step_line
        self._last_state_flush = time.monotonic()
        write_runtime_state(payload)

    def set_current_repo(self, repo_name):
        self.current_repo = repo_name
        self.current_detail = None
        self.step_pct = None
        self.step_line = None
        self._sync_state("RUNNING")

    def get_overall_desc(self):
        return (
            f"[bold blue]Total: {self.stats['total']}[/] | "
            f"[bold green]Success: {self.stats['success']}[/] | "
            f"[bold yellow]Skipped: {self.stats['skipped']}[/] | "
            f"[bold yellow]Retries: {self.stats['retries']}[/] | "
            f"[bold red]Failed: {self.stats['failed']}[/]"
        )

    def update_stats(self, status="success", retries_used=0):
        if status in self.stats:
            self.stats[status] += 1
        self.stats["retries"] += retries_used
        self.progress.update(self.overall_task, description=self.get_overall_desc())

    def __enter__(self):
        clear_skip()
        self._cbreak_ctx = cbreak_stdin()
        self._cbreak_ctx.__enter__()
        self.progress.start()
        self._sync_state("RUNNING")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if self._cbreak_ctx is not None:
                self._cbreak_ctx.__exit__(exc_type, exc_val, exc_tb)
                self._cbreak_ctx = None
        finally:
            clear_skip()
            clear_runtime_state()
            self.progress.stop()

    def update_overall(self, advance=1):
        self.done_repos += advance
        self.progress.update(self.overall_task, advance=advance)
        self._sync_state("RUNNING")

    def log_info(self, message):
        self.progress.console.print(f"[green][i][/green] {message}")
        self._append_log("[i]", message)

    def log_warning(self, message):
        self.progress.console.print(f"[yellow][!][/yellow] {message}")
        self._append_log("[!]", message)

    def log_error(self, message):
        self.progress.console.print(f"[red][x][/red] {message}")
        self._append_log("[x]", message)

    def _is_skip_requested(self):
        return poll_skip_key() or consume_skip(self.current_repo)

    def _terminate_process(self, process):
        terminate_process_tree(process)

    def run_command(self, cmd, cwd=None, description="Running...", network_pause=True, retries=1):
        """Runs a command with progress parsing, live skip button, and automatic pause/resume on network loss."""
        def _exec_once():
            if self._is_skip_requested():
                raise SkipRequested(self.current_repo)
            self.progress.update(
                self.current_task,
                description=f"[cyan]{description}[/] [bold yellow](Press [S] to skip)[/]",
                completed=0,
            )
            self.step_pct = 0
            self.step_line = None
            self.current_detail = description
            self.log_info(description)
            try:
                process = subprocess.Popen(
                    cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0
                )
            except OSError as exc:
                return 1, "", str(exc)

            byte_q = queue.Queue()

            def _reader():
                try:
                    while True:
                        ch = process.stdout.read(1)
                        if ch:
                            byte_q.put(ch)
                        elif process.poll() is not None:
                            break
                        else:
                            time.sleep(0.05)
                except Exception:
                    pass
                finally:
                    byte_q.put(None)

            threading.Thread(target=_reader, daemon=True).start()

            buffer = b""
            percent_re = re.compile(rb'(\d+)%')
            output_log = []
            last_skip_check = time.monotonic()

            try:
                while True:
                    now = time.monotonic()
                    if now - last_skip_check >= 0.1:
                        last_skip_check = now
                        if self._is_skip_requested():
                            self._terminate_process(process)
                            raise SkipRequested(self.current_repo)
                    try:
                        char = byte_q.get(timeout=0.15)
                    except queue.Empty:
                        last_skip_check = time.monotonic()
                        if self._is_skip_requested():
                            self._terminate_process(process)
                            raise SkipRequested(self.current_repo)
                        if process.poll() is not None and byte_q.empty():
                            break
                        continue

                    if char is None:
                        break
                    if char in (b'\r', b'\n'):
                        matches = percent_re.findall(buffer)
                        if matches:
                            try:
                                percent = int(matches[-1])
                                self.progress.update(self.current_task, completed=percent)
                                self.step_pct = min(100, max(0, percent))
                            except ValueError:
                                pass
                        if buffer:
                            line_str = buffer.decode('utf-8', errors='replace')
                            output_log.append(line_str)
                            clean_line = line_str.strip()
                            if clean_line:
                                self.step_line = clean_line[:120]
                            if matches or (time.monotonic() - self._last_state_flush >= 0.5):
                                self._sync_state("RUNNING")
                        buffer = b""
                        last_skip_check = time.monotonic()
                        if self._is_skip_requested():
                            self._terminate_process(process)
                            raise SkipRequested(self.current_repo)
                    else:
                        buffer += char
            finally:
                close_fn = getattr(getattr(process, "stdout", None), "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

            if buffer:
                line_str = buffer.decode('utf-8', errors='replace')
                output_log.append(line_str)
                if line_str.strip():
                    self.step_line = line_str.strip()[:120]

            process.wait()
            joined = "\n".join(output_log)
            if process.returncode == 0:
                self.progress.update(self.current_task, completed=100)
                self._sync_state("RUNNING", step_pct=100)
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
            abort_check=self._is_skip_requested,
        )
        return code, out
