"""Owned staging, transactional publication and timing logs for city builds."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import hashlib
import itertools
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import tempfile
from threading import current_thread, main_thread
from time import perf_counter
import uuid

CACHE_NAME = ".3dtiles-converter-cache"
LOG_NAME = "scene_build.log"
CANCEL_FILE_ENV = "TILES_SCENE_CANCEL_FILE"
_LOG_FORMAT = "3dtiles-converter/scene-build-v1"
_current_run = ContextVar("scene_build_run", default=None)
_cancel_check = ContextVar("scene_build_cancel_check", default=None)


class SceneCancelled(KeyboardInterrupt):
    """A cancellation request delivered at a safe checkpoint."""


@contextmanager
def cli_cancellation():
    """Defer CLI Ctrl+C and GUI token cancellation to application checkpoints."""
    name = os.environ.get(CANCEL_FILE_ENV)
    file = Path(name) if name else None
    requested = False

    def request(*_):
        nonlocal requested
        requested = True

    token = _cancel_check.set(lambda: requested or (file is not None and file.exists()))
    old_handler = (signal.signal(signal.SIGINT, request)
                   if current_thread() is main_thread() else None)
    try:
        yield
    finally:
        if old_handler is not None:
            signal.signal(signal.SIGINT, old_handler)
        _cancel_check.reset(token)


def cancellation_enabled():
    return _cancel_check.get() is not None


def init_worker_cancellation(event):
    if event is not None:
        _cancel_check.set(event.is_set)


def check_cancelled():
    callback = _cancel_check.get()
    if callback is not None and callback():
        raise SceneCancelled("转换已取消")


@contextmanager
def scene_stage(name, **details):
    """Record a stage if called inside a scene build; keep private APIs standalone."""
    run = _current_run.get()
    if run is None:
        yield
    else:
        with run.stage(name, **details):
            yield


def scene_durations(stats, names, **details):
    """Record timings already measured by a geometry layer without timing it twice."""
    run = _current_run.get()
    if run is not None:
        for name in names:
            if name in stats:
                run._record("phase_timing", stage=name.removesuffix("_seconds"),
                            duration_seconds=stats[name], status="success", **details)


def is_link(path):
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _owned_log(directory):
    path = directory / LOG_NAME
    if not path.is_file() or is_link(path):
        return None
    try:
        if path.stat().st_nlink != 1:
            return None
        with path.open("r", encoding="utf-8") as stream:
            first = json.loads(stream.readline(4096))
        if isinstance(first, dict) and first.get("format") == _LOG_FORMAT:
            return path
    except (OSError, ValueError):
        pass
    return None


def empty_or_log_only(directory):
    """Allow a retry into an empty directory or one bearing only an owned log."""
    directory = Path(directory)
    entries = list(itertools.islice(directory.iterdir(), 2))
    return not entries or (len(entries) == 1 and entries[0].name == LOG_NAME
                           and _owned_log(directory) is not None)


def _warn(message):
    print(message, file=sys.stderr, flush=True)


@contextmanager
def _lock(path):
    """Keep a stable lock inode: unlinking it can let two writers hold different locks."""
    if is_link(path):
        raise ValueError(f"缓存锁不能是链接：{path}")
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            if stream.seek(0, os.SEEK_END) == 0:
                stream.write(b"\0")
                stream.flush()
            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise ValueError("另一个转换进程正在写入此输出目录") from error
        else:
            import fcntl
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                raise ValueError("另一个转换进程正在写入此输出目录") from error
        yield


def _status(error):
    return "cancelled" if isinstance(error, KeyboardInterrupt) else "failed"


def _duration(started):
    return round(perf_counter() - started, 6)


class SceneRun:
    def __init__(self, out_dir, generator, is_scene=None):
        output = Path(out_dir).absolute()
        # Resolve the parent for aliases to the same destination, never follow
        # a link at the destination itself.
        if not output.name or output.name in (".", "..") or is_link(output):
            raise ValueError(f"请选择有效的输出目录，不可使用符号链接：{output}")
        self.output = output.parent.resolve() / output.name
        self.cache = self.output.parent / CACHE_NAME
        if os.path.normcase(self.output.name) == os.path.normcase(CACHE_NAME):
            raise ValueError("输出目录不能与应用缓存同名")
        self.key = hashlib.sha256(os.fsencode(os.path.normcase(str(self.output)))).hexdigest()[:24]
        self.generator = generator
        self.is_scene = is_scene
        self.records = []
        self.run_id = uuid.uuid4().hex
        self.started = perf_counter()
        self.workspace = None
        self.staging = None
        self.published = False
        self.unrestored_backup = None

    def _record(self, event, **data):
        self.records.append({"timestamp": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                             "format": _LOG_FORMAT, "run_id": self.run_id, "generator": self.generator,
                             "event": event, **data})

    def _eligible(self):
        output = self.output
        return (not is_link(output) and (not output.exists() or
                (output.is_dir() and (empty_or_log_only(output) or
                 (self.is_scene is not None and self.is_scene(output))))))

    def validate_output(self):
        if not self._eligible():
            if self.is_scene is not None:
                raise ValueError("输出目录已有其他数据，请选择空目录或已有 OSM 场景目录")
            raise ValueError("请选择一个新的或空的输出目录，不会覆盖已有数据")

    @contextmanager
    def run(self):
        # This is a destination-local app cache, not the system temp directory;
        # staging and backup must be on the destination volume for rename.
        self.cache.mkdir(parents=True, exist_ok=True)
        if is_link(self.cache):
            raise ValueError(f"应用缓存目录不能是链接：{self.cache}")
        with _lock(self.cache / (self.key + ".lock")):
            token = _current_run.set(self)
            error = None
            self._record("start", output=str(self.output))
            try:
                yield self
            except BaseException as exc:
                error = exc
                raise
            finally:
                try:
                    with self.stage("cleanup", check=False):
                        if self.workspace is not None:
                            shutil.rmtree(self.workspace)
                except OSError as exc:
                    message = f"任务临时目录清理未完成，保留 {self.workspace}：{exc}"
                    self._record("warning", message=message)
                    _warn(message)
                finally:
                    values = ({"status": _status(error), "error_type": type(error).__name__,
                               "message": str(error)} if error is not None else {"status": "success"})
                    self._record("finish", duration_seconds=_duration(self.started), **values)
                    try:
                        self._write_log()
                    finally:
                        _current_run.reset(token)

    @contextmanager
    def stage(self, name, *, check=True, **details):
        started = perf_counter()
        self._record("stage_start", stage=name, **details)
        try:
            if check:
                check_cancelled()
            yield
        except BaseException as error:
            self._record("stage_finish", stage=name, status=_status(error),
                         duration_seconds=_duration(started), **details)
            raise
        else:
            self._record("stage_finish", stage=name, status="success",
                         duration_seconds=_duration(started), **details)

    def make_staging(self):
        self.workspace = Path(tempfile.mkdtemp(prefix=self.key + ".run-", dir=self.cache))
        self.staging = self.workspace / "scene.staging-output"
        return self.staging

    def recover(self):
        # OSM alone supports replacing an existing generated scene. Preserve its
        # pre-existing interrupted-publish recovery, including legacy locations.
        if self.is_scene is None or self.output.exists() or is_link(self.output):
            return
        candidates = [*self.cache.glob(self.key + ".previous-*"),
                      *(path for path in self.output.parent.iterdir()
                        if path.name.startswith(self.output.name + ".previous-"))]
        previous = [path for path in candidates if not is_link(path) and path.is_dir() and self.is_scene(path)]
        if previous:
            max(previous, key=lambda path: path.stat().st_mtime).rename(self.output)

    def publish(self):
        with self.stage("publish"):
            self.validate_output()
            old_log = _owned_log(self.output)
            if old_log is not None:
                shutil.copyfile(old_log, self.staging / LOG_NAME)
            elif (self.output / LOG_NAME).exists() or is_link(self.output / LOG_NAME):
                raise ValueError(f"已有同名文件，不会覆盖：{self.output / LOG_NAME}")
            check_cancelled()  # No further cancellation checkpoints in the swap.
            backup = self.cache / (self.key + ".previous-" + self.run_id)
            try:
                if self.output.exists():
                    self.output.rename(backup)
                    # Recheck after taking the destination out of service: a
                    # non-cooperating writer could have just populated an empty output.
                    if is_link(backup) or not (empty_or_log_only(backup) or
                            (self.is_scene is not None and self.is_scene(backup))):
                        raise ValueError("输出目录已被其他程序写入，不会覆盖已有数据")
                self.staging.rename(self.output)
                self.published = True
            except BaseException:
                if backup.exists() or is_link(backup):
                    try:
                        if self.output.exists() or is_link(self.output):
                            raise FileExistsError(self.output)
                        backup.rename(self.output)
                    except OSError as error:
                        self.unrestored_backup = backup
                        _warn(f"场景回滚未完成，旧输出保留在 {backup}：{error}")
                        raise OSError(f"场景回滚未完成，旧输出保留在 {backup}：{error}") from error
                raise
            if backup.exists():
                try:
                    shutil.rmtree(backup)
                except OSError as error:
                    self._record("warning", message=f"旧输出清理未完成，保留 {backup}：{error}")
                    _warn(f"场景已发布，旧输出清理未完成，保留 {backup}：{error}")

    def _write_log(self):
        try:
            if self.unrestored_backup is not None:
                # Do not log into the backup or create a log-only destination
                # that would mask the retained scene during recovery.
                return
            if is_link(self.output) or (not self.published and not self._eligible()):
                return
            self.output.mkdir(exist_ok=True)
            owned = _owned_log(self.output)
            # Never overwrite a file/link of the same name that predates this log.
            path = owned or self.output / LOG_NAME
            with path.open("a" if owned else "x", encoding="utf-8", newline="\n") as stream:
                stream.writelines(json.dumps(record, ensure_ascii=False) + "\n" for record in self.records)
        except (OSError, ValueError) as error:
            _warn(f"未能写入场景转换日志 {self.output / LOG_NAME}：{error}")
