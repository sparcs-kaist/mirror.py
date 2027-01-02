import os
import signal
import subprocess
import threading
import time
import logging
from typing import BinaryIO, Optional
from pathlib import Path

logger = logging.getLogger(__name__)

# Global registry of jobs and its lock
_jobs: dict[str, 'Job'] = {}
_jobs_lock = threading.Lock()
_results: dict[str, dict] = {}

# Maximum notification attempts before force-pruning a finished job.
# The manage() loop retries once per second, so this is roughly a 40s window
# for the master to re-establish its notification connection and accept the
# completion. Beyond that the job is dropped; the master-side reconciliation
# then marks the package ERROR and it re-syncs on the next cycle.
NOTIFY_ATTEMPT_BUDGET = 40
HELPER_DRAIN_TIMEOUT = 5.0
PIPELINE_STDOUT_LIMIT = 64 * 1024
PIPELINE_RESULT_LIMIT = 1024

# Seconds to wait for log helper to terminate before sending SIGKILL.
FOREGROUND_HELPER_KILL_TIMEOUT = 5.0
_PROC_ROOT = Path("/proc")


def _process_group_has_only_zombies(pgid: int) -> bool:
    """Confirm zombie-only membership after the group leader has exited."""
    found_zombie = False
    try:
        for entry in _PROC_ROOT.iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                if os.getpgid(int(entry.name)) != pgid:
                    continue
                stat = (entry / "stat").read_bytes()
            except (FileNotFoundError, ProcessLookupError):
                # A process can exit between enumeration and reading its state.
                continue

            # The command may contain parentheses and non-UTF-8 bytes. Recheck
            # the group in case the PID was reused between getpgid and read.
            _, details = stat.rsplit(b")", 1)
            state, _, group, *_ = details.split(maxsplit=3)
            if int(group) != pgid or state not in {b"X", b"Z"}:
                return False
            found_zombie = True
    except (OSError, ValueError) as exc:
        logger.debug("Could not inspect process group %s: %s", pgid, exc)
        return False
    return found_zombie


def _should_clear_groups(uid: Optional[int], gid: Optional[int]) -> bool:
    """Return whether a requested identity must drop supplementary groups."""
    root_with_explicit_identity = os.geteuid() == 0 and (uid is not None or gid is not None)
    uid_changes = uid is not None and uid != os.geteuid()
    gid_changes = gid is not None and gid != os.getegid()
    return root_with_explicit_identity or uid_changes or gid_changes


def _make_preexec(uid: Optional[int], gid: Optional[int], nice: int, clear_groups: bool):
    """Return a preexec closure that applies niceness and child credentials.

    The closure applies os.nice(nice) first (only when nice is truthy so that a
    zero adjustment is skipped), clears supplementary groups when requested,
    then applies GID and UID. Any OSError is logged and re-raised so the Popen
    call fails visibly.

    Args:
        uid(int | None): User ID to set, or None to skip setuid.
        gid(int | None): Group ID to set, or None to skip setgid.
        nice(int): Niceness increment; skipped when falsy (i.e. 0).
        clear_groups(bool): Whether to clear inherited supplementary groups.

    Returns:
        preexec(callable): Zero-argument callable for subprocess preexec_fn.
    """
    def preexec():
        # Apply niceness before changing identity so the setuid call cannot
        # lose the privilege needed to renice.
        if nice:
            try:
                os.nice(nice)
            except OSError as e:
                logger.error(f"Failed to set niceness to {nice}: {e}")
                raise e

        if clear_groups:
            try:
                os.setgroups([])
            except OSError as e:
                logger.error(f"Failed to clear supplementary groups: {e}")
                raise e

        if gid is not None:
            try:
                os.setgid(gid)
            except OSError as e:
                logger.error(f"Failed to set GID to {gid}: {e}")
                raise e

        if uid is not None:
            try:
                os.setuid(uid)
            except OSError as e:
                logger.error(f"Failed to set UID to {uid}: {e}")
                raise e

    return preexec


def _identity_popen_kwargs(uid: Optional[int], gid: Optional[int], nice: int) -> dict:
    """Return Popen identity kwargs for the given uid/gid/nice combination.

    When nice == 0 the native Popen user/group keyword arguments are used so
    that no preexec_fn overhead is incurred.  When nice is non-zero a
    preexec_fn built by _make_preexec is used instead because Popen has no
    native nice support.

    Args:
        uid(int | None): User ID, or None to run as the current user.
        gid(int | None): Group ID, or None to run as the current group.
        nice(int): Niceness increment.

    Returns:
        kwargs(dict): Keyword arguments to spread into subprocess.Popen.
    """
    clear_groups = _should_clear_groups(uid, gid)
    if nice == 0:
        kwargs = {"group": gid, "user": uid}
        if clear_groups:
            kwargs["extra_groups"] = []
        return kwargs
    return {"preexec_fn": _make_preexec(uid, gid, nice, clear_groups)}


class Job:
    """Represents a worker process."""

    def __init__(
        self,
        job_id: str,
        commandline: list[str],
        env: dict[str, str],
        uid: Optional[int],
        gid: Optional[int],
        nice: int,
        log_path: Optional[Path] = None,
        log_helper_command: Optional[list[str]] = None,
    ) -> None:
        self.id = job_id
        self.commandline = commandline
        self.env = env
        self.uid = uid
        self.gid = gid
        self.nice = nice
        self.log_path = log_path
        self.log_helper_command = log_helper_command
        self.process: Optional[subprocess.Popen] = None
        self.log_helper_process: Optional[subprocess.Popen] = None
        self.start_time: Optional[float] = None
        self.end_time: Optional[float] = None
        self._notify_attempts: int = 0
        self._main_finished_at: Optional[float] = None
        self._helper_stop_requested_at: Optional[float] = None
        self._lock = threading.RLock()
        self._process_group_id: Optional[int] = None

        if nice < 0 and os.geteuid() != 0:
            raise PermissionError(
                f"Job {job_id}: negative nice ({nice}) requires root EUID"
            )

    def start(self) -> None:
        """Spawn the subprocess with the configured command, uid, gid, and niceness."""
        if self.uid is None or self.gid is None:
            raise ValueError(f"Job {self.id}: explicit uid and gid are required")

        run_env = os.environ.copy()
        if self.env:
            run_env.update(self.env)

        self.start_time = time.time()

        stdout_dest = subprocess.DEVNULL
        stderr_dest = subprocess.DEVNULL
        log_file_handle = None

        if self.log_path:
            missing_parents = self._missing_directories(self.log_path.parent)
            file_existed = self.log_path.exists()
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            for directory in missing_parents:
                self._apply_job_owner(directory)
            log_file_handle = open(self.log_path, "ab")
            if not file_existed:
                self._apply_job_owner(self.log_path)
            stdout_dest = log_file_handle
            stderr_dest = subprocess.STDOUT

        try:
            with self._lock:
                if self.log_helper_command:
                    self.log_helper_process = subprocess.Popen(
                        self.log_helper_command,
                        **self._popen_kwargs(
                            os.environ.copy(),
                            subprocess.DEVNULL,
                            subprocess.DEVNULL,
                        ),
                    )

                popen_kwargs = self._popen_kwargs(run_env, stdout_dest, stderr_dest)
                self.process = subprocess.Popen(self.commandline, start_new_session=True, **popen_kwargs)
                self._process_group_id = self.process.pid

            # Close our handle to the log file now that subprocess has it
            if log_file_handle:
                log_file_handle.close()

            logger.info(f"Started worker {self.id} (PID {self.process.pid})")
        except Exception as e:
            if log_file_handle:
                log_file_handle.close()
            self._stop_log_helper(timeout=1)
            logger.error(f"Failed to start worker: {e}")
            self.end_time = time.time()
            raise e

    def _popen_kwargs(self, env, stdout_dest, stderr_dest) -> dict:
        popen_kwargs = {
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": stdout_dest,
            "stderr": stderr_dest,
            "bufsize": 0,
        }
        # Popen has user/group support but no nice kwarg; only use
        # preexec_fn when a niceness adjustment is actually needed.
        popen_kwargs.update(_identity_popen_kwargs(self.uid, self.gid, self.nice))
        return popen_kwargs

    def _missing_directories(self, directory: Path) -> list[Path]:
        missing = []
        current = directory
        while not current.exists():
            missing.append(current)
            parent = current.parent
            if parent == current:
                break
            current = parent
        return list(reversed(missing))

    def _apply_job_owner(self, path: Path) -> None:
        if os.geteuid() != 0 or self.uid is None or self.gid is None:
            return
        try:
            os.chown(path, self.uid, self.gid, follow_symlinks=False)
        except OSError as e:
            logger.warning(f"Failed to chown {path}: {e}")

    def get_pipe(self, stream: str) -> Optional[int]:
        """Return the file descriptor for the specified stream.

        Args:
            stream(str): One of 'stdin', 'stdout', 'stderr'

        Returns:
            fd(int | None): File descriptor, or None if unavailable
        """
        if self.process is None:
            return None

        if stream == "stdin" and self.process.stdin:
            return self.process.stdin.fileno()
        elif stream == "stdout" and self.process.stdout:
            return self.process.stdout.fileno()
        elif stream == "stderr" and self.process.stderr:
            return self.process.stderr.fileno()
        return None

    @property
    def pid(self) -> Optional[int]:
        return self.process.pid if self.process else None

    @property
    def is_running(self) -> bool:
        with self._lock:
            main_running = self.process is not None and self.process.poll() is None
            helper_running = (
                self.log_helper_process is not None
                and self.log_helper_process.poll() is None
            )
            return main_running or helper_running or self._group_exists_locked()

    @property
    def returncode(self) -> Optional[int]:
        if self.process:
            return self.process.returncode
        return None

    def stop(self, timeout: int = 5) -> None:
        """Terminate the worker process, killing it if it does not stop in time.

        Args:
            timeout(int, optional): Seconds to wait before sending SIGKILL. Defaults to 5.
        """
        with self._lock:
            if self._process_group_id is not None:
                self._stop_process_group_locked(timeout)

            self._stop_log_helper_locked(timeout=timeout)

            if self.process:
                self.end_time = time.time()

    def _group_exists_locked(self) -> bool:
        """Forget a finished group so subsequent stops cannot target a recycled ID."""
        pgid = self._process_group_id
        if pgid is None:
            return False
        if self.process is not None and self.process.poll() is None:
            return True
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            self._process_group_id = None
            return False
        except OSError:
            # Permission and transient kernel errors cannot prove completion.
            return True

        # Recheck for children forked while their parent was exiting during the scan.
        for _ in range(2):
            if not _process_group_has_only_zombies(pgid):
                return True
        self._process_group_id = None
        return False

    def _stop_process_group_locked(self, timeout: float) -> None:
        """Terminate the group even if its leader has already exited."""
        pgid = self._process_group_id
        if pgid is None or self.process is None:
            return
        try:
            os.killpg(pgid, signal.SIGTERM)
            deadline = time.monotonic() + timeout
            while self._group_exists_locked():
                if time.monotonic() >= deadline:
                    os.killpg(pgid, signal.SIGKILL)
                    break
                time.sleep(0.01)
        except ProcessLookupError:
            pass
        self._process_group_id = None
        self.process.wait()

    def reap(self) -> None:
        """Advance helper lifecycle after the main process exits."""
        with self._lock:
            main_done = self.process is not None and self.process.poll() is not None
            if main_done and self._group_exists_locked():
                return
            main_failed_to_start = self.process is None and self.end_time is not None
            main_done = main_done or main_failed_to_start
            if main_done and self._main_finished_at is None:
                self._main_finished_at = time.time()

            helper = self.log_helper_process
            if helper is None:
                if main_done and self.end_time is None:
                    self.end_time = time.time()
                return

            if not main_done:
                return

            if helper.poll() is None and self._helper_stop_requested_at is None:
                helper.terminate()
                self._helper_stop_requested_at = time.time()

            if helper.poll() is None and self._helper_stop_requested_at is not None:
                if time.time() - self._helper_stop_requested_at >= HELPER_DRAIN_TIMEOUT:
                    helper.kill()
                    helper.wait()

            if helper.poll() is not None and self.end_time is None:
                self.end_time = time.time()

    def _stop_log_helper(self, timeout: int = 5) -> None:
        with self._lock:
            self._stop_log_helper_locked(timeout)

    def _stop_log_helper_locked(self, timeout: int = 5) -> None:
        helper = self.log_helper_process
        if helper is None or helper.poll() is not None:
            return
        helper.terminate()
        try:
            helper.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            helper.kill()
            helper.wait()

    def info(self) -> dict:
        """Return a snapshot dict of the job's current state.

        Returns:
            data(dict): Job metadata including id, pid, running status, and uptime.
        """
        with self._lock:
            main_running = self.process is not None and self.process.poll() is None
            helper = self.log_helper_process
            helper_pid = helper.pid if helper else None
            helper_running = helper is not None and helper.poll() is None
            helper_returncode = helper.returncode if helper else None

        return {
            "id": self.id,
            "pid": self.pid,
            "commandline": self.commandline,
            "uid": self.uid,
            "gid": self.gid,
            "nice": self.nice,
            "running": self.is_running,
            "main_running": main_running,
            "helper_pid": helper_pid,
            "helper_running": helper_running,
            "helper_returncode": helper_returncode,
            "start_time": self.start_time,
            "uptime": (
                (time.time() - self.start_time)
                if self.is_running and self.start_time
                else 0
            ),
        }

    @property
    def returncodes(self) -> list[Optional[int]]:
        """Return the exit status for each command in execution order."""
        return [self.returncode]

    @property
    def retain_result(self) -> bool:
        """Return whether completion must be collected through result polling."""
        return False


class PipelineJob(Job):
    """Run a sequence of commands connected by binary pipes."""

    def __init__(
        self,
        job_id: str,
        commands: list[list[str]],
        env: dict[str, str],
        uid: Optional[int],
        gid: Optional[int],
        nice: int,
        log_path: Optional[Path] = None,
        capture_output: bool = False,
    ) -> None:
        valid_commands = (
            isinstance(commands, list)
            and commands
            and all(
                isinstance(command, list)
                and command
                and all(isinstance(argument, str) for argument in command)
                for command in commands
            )
        )
        if not valid_commands:
            raise ValueError("commands must contain at least one non-empty command")
        super().__init__(job_id, ["<redacted>"], env, uid, gid, nice, log_path)
        self.commands = commands
        self.capture_output = capture_output
        self.processes: list[subprocess.Popen] = []
        self._process_group_ids: list[int] = []
        self._stdout_buffer = bytearray()
        self._stdout_overflow = False
        self._stdout_thread: Optional[threading.Thread] = None

    def start(self) -> None:
        """Spawn all pipeline stages and connect adjacent standard streams."""
        if self.uid is None or self.gid is None:
            raise ValueError(f"Job {self.id}: explicit uid and gid are required")

        run_env = os.environ.copy()
        run_env.update(self.env)
        self.start_time = time.time()
        log_file_handle = self._open_log()
        previous_stdout = None

        try:
            with self._lock:
                for index, command in enumerate(self.commands):
                    is_last = index == len(self.commands) - 1
                    stdout_dest = (
                        subprocess.PIPE if is_last and self.capture_output else
                        log_file_handle if is_last and log_file_handle else
                        subprocess.DEVNULL if is_last else subprocess.PIPE
                    )
                    stderr_dest = log_file_handle or subprocess.DEVNULL
                    kwargs = {
                        "env": run_env,
                        "stdin": previous_stdout or subprocess.DEVNULL,
                        "stdout": stdout_dest,
                        "stderr": stderr_dest,
                        "bufsize": 0,
                        "start_new_session": True,
                    }
                    kwargs.update(_identity_popen_kwargs(self.uid, self.gid, self.nice))
                    stage = subprocess.Popen(command, **kwargs)
                    if previous_stdout is not None:
                        previous_stdout.close()
                    previous_stdout = stage.stdout
                    self.processes.append(stage)
                    self._process_group_ids.append(stage.pid)

                self.process = self.processes[-1]
                self._process_group_id = self.process.pid
                if self.capture_output:
                    self._stdout_thread = threading.Thread(
                        target=self._drain_stdout,
                        name=f"PipelineOutput-{self.id}",
                    )
                    self._stdout_thread.start()
            logger.info("Started pipeline %s (PIDs %s)", self.id, [p.pid for p in self.processes])
        except Exception:
            if previous_stdout is not None:
                previous_stdout.close()
            self._stop_pipeline_locked(timeout=1)
            self.end_time = time.time()
            raise
        finally:
            if log_file_handle:
                log_file_handle.close()

    def _open_log(self) -> Optional[BinaryIO]:
        if not self.log_path:
            return None
        missing_parents = self._missing_directories(self.log_path.parent)
        file_existed = self.log_path.exists()
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        for directory in missing_parents:
            self._apply_job_owner(directory)
        handle = open(self.log_path, "ab")
        if not file_existed:
            self._apply_job_owner(self.log_path)
        return handle

    def _drain_stdout(self) -> None:
        stream = self.processes[-1].stdout
        if stream is None:
            return
        try:
            while chunk := stream.read(64 * 1024):
                remaining = PIPELINE_STDOUT_LIMIT - len(self._stdout_buffer)
                if remaining > 0:
                    self._stdout_buffer.extend(chunk[:remaining])
                if len(chunk) > remaining:
                    self._stdout_overflow = True
        finally:
            stream.close()

    @property
    def is_running(self) -> bool:
        with self._lock:
            active_groups = []
            running = False
            for stage in self.processes:
                if stage.poll() is None:
                    active_groups.append(stage.pid)
                    running = True
                    continue
                try:
                    os.killpg(stage.pid, 0)
                except ProcessLookupError:
                    continue
                except OSError:
                    active_groups.append(stage.pid)
                    running = True
                    continue
                if not _process_group_has_only_zombies(stage.pid):
                    active_groups.append(stage.pid)
                    running = True
            self._process_group_ids = active_groups
            return running

    @property
    def returncode(self) -> Optional[int]:
        codes = self.returncodes
        if any(code is None for code in codes):
            return None
        return 0 if all(code == 0 for code in codes) else next(
            code for code in reversed(codes) if code != 0
        )

    @property
    def returncodes(self) -> list[Optional[int]]:
        return [stage.poll() for stage in self.processes]

    @property
    def retain_result(self) -> bool:
        return True

    def stop(self, timeout: int = 5) -> None:
        """Terminate every pipeline stage."""
        with self._lock:
            self._stop_pipeline_locked(timeout)
            self.end_time = time.time()

    def _stop_pipeline_locked(self, timeout: float) -> None:
        for pgid in self._process_group_ids:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + timeout
        for stage in self.processes:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                stage.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(stage.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        for stage in self.processes:
            stage.wait()
        self._process_group_ids.clear()

    def reap(self) -> None:
        with self._lock:
            if self.processes and not self.is_running:
                if self._stdout_thread is not None:
                    self._stdout_thread.join()
                if self.end_time is None:
                    self.end_time = time.time()

    def info(self) -> dict:
        data = super().info()
        data.update({
            "stages": [
                {
                    "pid": stage.pid,
                    "running": stage.poll() is None,
                    "returncode": stage.returncode,
                }
                for stage in self.processes
            ],
        })
        return data

    def collect_result(self) -> dict:
        """Return bounded final output collected by the drain thread."""
        if not self.capture_output:
            return {}
        if self._stdout_overflow:
            return {"output_error": "stdout_limit_exceeded"}
        try:
            return {"stdout": bytes(self._stdout_buffer).decode("utf-8")}
        except UnicodeDecodeError:
            return {"output_error": "stdout_not_utf8"}


def run_foreground(
    job_id: str,
    commandline: list[str],
    env: dict[str, str],
    uid: Optional[int],
    gid: Optional[int],
    nice: int,
    log_path: Optional[Path] = None,
    log_helper_command: Optional[list[str]] = None,
) -> int:
    """Run a command synchronously in the foreground and return its exit code.

    Unlike Job/create(), this inherits the parent's stdout/stderr (live console
    output), does not register in the _jobs table, and permits uid/gid == None
    (no privilege change).  Optional log_helper_command is started first and
    terminated after the main process exits (parity with ftpsync log merge).

    Args:
        job_id(str): Identifier used only for logging; not registered in _jobs.
        commandline(list[str]): Command to run in the foreground.
        env(dict[str, str]): Extra environment variables merged into os.environ.
        uid(int | None): User ID for the subprocess; None skips setuid.
        gid(int | None): Group ID for the subprocess; None skips setgid.
        nice(int): Niceness increment; 0 means no adjustment.
        log_path(Path, optional): Unused in foreground mode (reserved for
            future --log FILE support); accepted for API symmetry.
        log_helper_command(list[str], optional): Helper command started before
            the main process.  Always terminated/killed in a finally block.

    Returns:
        returncode(int): Exit code of the main process.
    """
    run_env = os.environ.copy()
    if env:
        run_env.update(env)

    identity_kwargs = _identity_popen_kwargs(uid, gid, nice)

    log_helper_proc: Optional[subprocess.Popen] = None
    try:
        if log_helper_command:
            log_helper_proc = subprocess.Popen(
                log_helper_command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                **identity_kwargs,
            )

        result = subprocess.run(
            commandline,
            env=run_env,
            stdin=subprocess.DEVNULL,
            **identity_kwargs,
        )
        return result.returncode
    finally:
        if log_helper_proc is not None and log_helper_proc.poll() is None:
            log_helper_proc.terminate()
            try:
                log_helper_proc.wait(timeout=FOREGROUND_HELPER_KILL_TIMEOUT)
            except subprocess.TimeoutExpired:
                log_helper_proc.kill()
                log_helper_proc.wait()


def create(
    job_id: str,
    commandline: list[str],
    env: dict[str, str],
    uid: Optional[int],
    gid: Optional[int],
    nice: int,
    log_path: Optional[Path] = None,
    log_helper_command: Optional[list[str]] = None,
) -> Job:
    """Create and start a new worker.

    Args:
        job_id(str): Unique identifier for the job
        commandline(list[str]): Command to execute
        env(dict[str, str]): Extra environment variables
        uid(int | None): User ID for the subprocess
        gid(int | None): Group ID for the subprocess
        nice(int): Niceness value
        log_path(Path, optional): File to redirect stdout/stderr into

    Returns:
        job(Job): The started Job instance

    Raises:
        ValueError: If a job with the given ID already exists
    """
    job = Job(job_id, commandline, env, uid, gid, nice, log_path, log_helper_command)
    # Publish the reservation before spawning, but serialize stop with launch.
    with job._lock:
        with _jobs_lock:
            if job_id in _jobs:
                raise ValueError(f"Worker with ID '{job_id}' already exists.")
            _jobs[job_id] = job

        try:
            job.start()
        except Exception:
            with _jobs_lock:
                if _jobs.get(job_id) is job:
                    _jobs.pop(job_id)
            raise

    return job


def create_pipeline(
    job_id: str,
    commands: list[list[str]],
    env: dict[str, str],
    uid: Optional[int],
    gid: Optional[int],
    nice: int,
    log_path: Optional[Path] = None,
    capture_output: bool = False,
) -> PipelineJob:
    """Create and start a retained-result pipeline job."""
    job = PipelineJob(job_id, commands, env, uid, gid, nice, log_path, capture_output)
    with job._lock:
        with _jobs_lock:
            if job_id in _jobs or job_id in _results:
                raise ValueError(f"Worker with ID '{job_id}' already exists.")
            retained_jobs = sum(
                bool(getattr(existing, "retain_result", False))
                for existing in _jobs.values()
            )
            if len(_results) + retained_jobs >= PIPELINE_RESULT_LIMIT:
                raise RuntimeError("Worker retained-result capacity is exhausted")
            _jobs[job_id] = job
        try:
            job.start()
        except Exception:
            with _jobs_lock:
                if _jobs.get(job_id) is job:
                    _jobs.pop(job_id)
            raise
    return job


def get(job_id: str) -> Optional[Job]:
    """Retrieve a worker by ID.

    Args:
        job_id(str): Job identifier

    Returns:
        job(Job | None): The Job, or None if not found
    """
    with _jobs_lock:
        return _jobs.get(job_id)


def get_all() -> list[Job]:
    """Return a snapshot list of all registered jobs.

    Returns:
        jobs(list[Job]): All current jobs
    """
    with _jobs_lock:
        return list(_jobs.values())


def get_result(job_id: str) -> Optional[dict]:
    """Return a copy of a retained result, if available."""
    with _jobs_lock:
        result = _results.get(job_id)
        return dict(result) if result is not None else None


def acknowledge_result(job_id: str) -> bool:
    """Delete a retained result after the caller persists it."""
    with _jobs_lock:
        return _results.pop(job_id, None) is not None


def prune_finished():
    """Remove finished jobs from the registry after notifying clients.

    Notification is attempted via mirror.socket.worker.send_finished_notification.
    If notification fails, the attempt counter is incremented. After
    NOTIFY_ATTEMPT_BUDGET consecutive failures the job is force-pruned.
    """
    import mirror.socket.worker

    with _jobs_lock:
        jobs = list(_jobs.items())
    finished = []
    for wid, job in jobs:
        # A reservation without a subprocess is still starting or rolling back.
        if job.process is None:
            continue
        job.reap()
        if not job.is_running:
            finished.append((wid, job))

    with _jobs_lock:
        claimed: list[tuple[str, "Job"]] = []
        for wid, job in finished:
            if _jobs.get(wid) is job:
                _jobs.pop(wid)
                claimed.append((wid, job))

    for wid, job in claimed:
        returncode = job.returncode
        returncodes = getattr(job, "returncodes", [returncode])
        success = returncode == 0 and all(code == 0 for code in returncodes)
        if getattr(job, "retain_result", False):
            extra_result = (
                job.collect_result() if isinstance(job, PipelineJob) else {}
            )
            success = success and "output_error" not in extra_result
            with _jobs_lock:
                _results[wid] = {
                    "job_id": wid,
                    "success": success,
                    "returncode": returncode,
                    "returncodes": returncodes,
                    "finished_at": job.end_time,
                    **extra_result,
                }
            continue
        try:
            mirror.socket.worker.send_finished_notification(wid, success, returncode)
        except Exception as exc:
            job._notify_attempts += 1
            if job._notify_attempts >= NOTIFY_ATTEMPT_BUDGET:
                logger.warning(
                    f"Force-pruning {wid} after {NOTIFY_ATTEMPT_BUDGET} "
                    f"failed notifications: {exc}"
                )
            else:
                with _jobs_lock:
                    if wid in _jobs:
                        logger.warning(
                            f"Cannot re-queue {wid} for retry: a new job "
                            f"has taken this id; dropping stale finished job ({exc})"
                        )
                    else:
                        _jobs[wid] = job
