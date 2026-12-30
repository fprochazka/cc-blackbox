"""Which session each of Claude Code's per-session temp folders belongs to, for tools that clean them up.

A session has up to two folders under ``<tmp root>``, which is ``<temp dir>/claude-<uid>``: ``<project slug>/<session
id>/`` and ``s/<number>/``, see :func:`~cc_blackbox.paths.session_folder_number`. This is observed behavior, not
documented by Claude Code. One session can use both at once: its scratchpad in one, its background tasks' output in the
other.

Callers delete files because of these answers. So nothing here is a guess: a doubt is a ``None``, and a source that
cannot be read is an error, because a running session could be missing from the rest.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from itertools import islice
from pathlib import Path
from typing import Any, Literal

from cc_blackbox.errors import ClaudeBlackboxError, SessionFoldersError
from cc_blackbox.paths import claude_tmp_root, default_config_dir, env_config_dir, node_tmpdir, session_folder_number
from cc_blackbox.profiles import ClaudeProfile, _looks_like_config_dir, list_profiles, read_auth_switch_config
from cc_blackbox.sessions._launch import announced_scratchpads
from cc_blackbox.sessions._tail import records_backward
from cc_blackbox.sessions.active import list_active_sessions
from cc_blackbox.sessions.liveness import _proc_stat_start, is_session_process_alive, own_pid_domain
from cc_blackbox.transcripts.entries import parse_timestamp
from cc_blackbox.transcripts.layout import is_session_file_name, is_session_id

__all__ = ["SessionFolder", "list_session_folders", "write_session_marker"]

MARKER_FILE = ".session-id.txt"

_NUMBER = re.compile(r"[0-9]{12}")
_RECORD_NAME = re.compile(r"(?:0|[1-9][0-9]*)\.json")
# Claude Code can be in the middle of writing a registry record.
_RETRY_AFTER_SECONDS = 0.1
# Reading a file or listing a dir must not renew its access time: a tmpfiles rule that counts it would never clean up.
_NOATIME = getattr(os, "O_NOATIME", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


@dataclass(frozen=True, slots=True)
class SessionFolder:
    """One per-session temp folder of Claude Code, the parent of ``scratchpad/`` or of other files such as ``tasks/``.

    A snapshot: a session can be resumed at any moment, so list again right before you delete anything.
    """

    path: Path
    session_id: str | None
    """The session the folder belongs to, or ``None`` when that is unknown or in doubt."""
    session_id_source: Literal["path", "hash", "file"] | None
    """How :attr:`session_id` is known: the folder's ``path`` holds it, the ``hash`` of a known session's id is the
    folder's number, or only the marker ``file`` names it, and its hash fits."""
    running: bool | None
    """Whether a running session uses the folder: its own, or another one that was given its scratchpad.

    ``None`` when that is not known: :attr:`session_id` is ``None``, no profile has the session's transcript, or its
    registry record may come from another pid namespace, such as a container. A running session that has not written its
    transcript yet counts for its own folder only. After ``/clear`` the process goes on under a new session id, and
    background tasks it started before can still write into the old session's folder, which counts as not running."""
    session_last_touched_at: datetime | None
    """When the session was last touched, not the folder: the later of the newest entry in its transcripts and their
    newest modification time, over its subagents' transcripts and the copies in every profile. ``None`` when no
    transcript is known."""
    marker: Literal["present", "missing", "contradicts"]
    """The state of the ``.session-id.txt`` file, see :func:`write_session_marker`. ``contradicts`` means that it does
    not hold the id of a session this folder can belong to; :attr:`session_id` is then ``None``."""


def list_session_folders(*, tmp_dirs: Iterable[str | os.PathLike[str]] | None = None) -> list[SessionFolder]:
    """List every per-session temp folder of this user with the session it belongs to, sorted by path.

    Without ``tmp_dirs`` it looks in the temp dirs that running sessions, the profiles' settings and this process use,
    and in the system's default one. With ``tmp_dirs`` it looks only there; each is what ``CLAUDE_CODE_TMPDIR`` would
    be. It works without any environment variable but ``HOME``, starts no program, and writes nothing.

    The profiles are those of :func:`~cc_blackbox.list_profiles`. One that only the ``CLAUDE_CONFIG_DIR`` of its own
    sessions names is not among them, for example when this runs from cron. Its sessions are not seen as running.

    An id counts as known when a transcript or a running session of any profile has it. Transcripts are not searched for
    folder paths, because every folder Claude Code was seen to name in one is also found by the hash of a known id.

    Raises:
        SessionFoldersError: a profile, a sessions registry, a transcript dir or a temp root exists but cannot be read,
            a registry record or a profile's settings cannot be parsed, or profiles seem to be missing. A running
            session could then look ended, so there is no partial answer.
        TypeError: ``tmp_dirs`` is a single path.
    """
    if isinstance(tmp_dirs, str | bytes | os.PathLike):
        raise TypeError("tmp_dirs takes a list of directories, not a single one.")
    try:
        profiles = _profiles()
        # The running sessions first, so one that ends meanwhile still counts as running.
        running = _running_sessions(profiles)
        transcripts = _transcripts(profiles)
        try:
            in_use = _announced_folders(running, transcripts)
        except FileNotFoundError:
            # A session that changes directory moves its transcript.
            transcripts = _transcripts(profiles)
            in_use = _announced_folders(running, transcripts)
        roots = _tmp_roots(profiles) if tmp_dirs is None else {_tmp_root(os.path.expanduser(t)) for t in tmp_dirs}
        by_number: dict[str, set[str]] = {}
        for session_id in {*transcripts, *running}:
            by_number.setdefault(session_folder_number(session_id), set()).add(session_id)

        @cache  # a session can have a folder in each layout, and thousands of subagent transcripts
        def last_touched(session_id: str) -> datetime | None:
            return _last_touched(transcripts.get(session_id, _Transcripts()))

        return [
            _describe(path, running, transcripts, in_use, by_number, last_touched)
            for root in sorted(roots)
            for path in _folders_under(root)
        ]
    except (OSError, ValueError, OverflowError, ClaudeBlackboxError) as e:
        raise SessionFoldersError(f"Cannot tell which session each temp folder belongs to: {e}") from e


def write_session_marker(folder: SessionFolder) -> bool:
    """Write the session id of ``folder`` into its ``.session-id.txt``, and return whether that was done.

    The marker lets you search from a folder to its session and back, also after the transcript is gone. Nothing is
    written when the id is not known, a marker is there already, or the folder is gone. An existing file is never
    changed, no directory is created, and a symlink is not followed.

    The marker gets the folder's old times. The folder gets them back too, so that it does not look fresh, unless a
    session is or may be running in it or something else changed it meanwhile. A change within the clock tick of the
    write, a few milliseconds, cannot be told apart. Needs a POSIX system.

    Raises:
        OSError: the marker cannot be written.
    """
    if folder.session_id is None or folder.marker != "missing":
        return False
    try:
        folder_fd = os.open(folder.path, os.O_RDONLY | _DIRECTORY | _NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        before = os.fstat(folder_fd)
        times = (before.st_atime_ns, before.st_mtime_ns)
        try:
            marker_fd = os.open(MARKER_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=folder_fd)
        except (FileExistsError, FileNotFoundError):
            return False
        created_at = os.fstat(folder_fd).st_mtime_ns
        try:
            with os.fdopen(marker_fd, "wb") as handle:
                handle.write(f"{folder.session_id}\n".encode())
                handle.flush()
                os.utime(handle.fileno(), ns=times)
        except BaseException:
            os.unlink(MARKER_FILE, dir_fd=folder_fd)
            raise
        if folder.running is False and os.fstat(folder_fd).st_mtime_ns == created_at:
            os.utime(folder_fd, ns=times)
        return True
    finally:
        os.close(folder_fd)


def _open_quietly(path: Path, flags: int) -> int:
    try:
        return os.open(path, flags | _NOATIME)
    except PermissionError:
        # Only the owner of a file may open it with O_NOATIME.
        return os.open(path, flags)


def _names(path: Path) -> list[str]:
    """Return the names in the dir ``path``, and none when it does not exist. A dangling symlink is an error, and so is
    a dir whose files cannot be reached."""
    try:
        if not _DIRECTORY:
            return os.listdir(path)
        fd = _open_quietly(path, os.O_RDONLY | _DIRECTORY)
    except FileNotFoundError:
        if os.path.islink(path):
            raise
        return []
    try:
        os.stat(".", dir_fd=fd)
        return os.listdir(fd)
    finally:
        os.close(fd)


def _profiles() -> list[ClaudeProfile]:
    # list_profiles() leaves out what it cannot read, so every place it looks in is read here first.
    default_dir, switch_dir = default_config_dir(), Path.home() / ".claude-profiles"
    for place in (default_dir, env_config_dir(), switch_dir):
        _names(place)
    for path in (default_dir / "auth-switch.yaml", switch_dir / "config.yaml"):
        _refuse_dangling(path)
    config = read_auth_switch_config()
    if config is None:
        for name in _names(switch_dir):
            if _looks_like_config_dir(switch_dir / name):
                raise SessionFoldersError(
                    f"{switch_dir} holds profiles, but there is no claude-code-auth-switch config"
                )
    elif not config.profiles:
        raise SessionFoldersError(f"{config.path} names no profile, as when it is only partly written")
    else:
        for name in _names(config.profiles_dir):
            with suppress(NotADirectoryError):
                _names(config.profiles_dir / name)
    profiles = list_profiles()
    if not profiles:
        raise SessionFoldersError("no Claude Code profile was found")
    return profiles


def _refuse_dangling(path: Path) -> None:
    if path.is_symlink():
        path.stat()


@dataclass(frozen=True, slots=True)
class _Running:
    certain: bool
    """``False`` for a session that may run in another pid namespace."""
    started_at_ms: float | None


def _running_sessions(profiles: Iterable[ClaudeProfile]) -> dict[str, _Running]:
    """Return the sessions that run or may run, by their id in lower case."""
    found: dict[str, _Running] = {}
    for sessions_dir in {Path(os.path.realpath(p.sessions_dir)): p.sessions_dir for p in profiles}.values():
        for name in _names(sessions_dir):
            if _RECORD_NAME.fullmatch(name) is None:
                continue
            path = sessions_dir / name
            data = _read_json(path)
            state = _is_running(int(name.removesuffix(".json")), data) if data is not None else False
            if data is None or state is False:
                continue
            session_id = data.get("sessionId")
            if not isinstance(session_id, str) or not is_session_id(session_id):
                raise SessionFoldersError(f"the record {path} of a running session has no session id")
            session_id, started = session_id.lower(), data.get("startedAt")
            current = _Running(state is True, started if isinstance(started, int | float) else None)
            other = found.get(session_id)
            if other is not None:
                # Two processes: either may be the running one, so go back to the start of the earlier.
                starts = [t for t in (current.started_at_ms, other.started_at_ms) if t is not None]
                current = _Running(current.certain or other.certain, min(starts) if len(starts) == 2 else None)
            found[session_id] = current
    return found


def _read_json(path: Path) -> dict[str, Any] | None:
    """Return the JSON object in the file at ``path``, or ``None`` when there is no file."""
    problem = ""
    for attempt in range(2):
        if attempt:
            time.sleep(_RETRY_AFTER_SECONDS)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            _refuse_dangling(path)
            return None
        except ValueError as e:
            problem = str(e)
            continue
        if isinstance(data, dict):
            return data
        problem = "not a JSON object"
    raise SessionFoldersError(f"cannot parse {path}: {problem}")


def _is_running(pid: int, data: dict[str, Any]) -> bool | None:
    domain, started = data.get("pidDomain"), data.get("procStart")
    domain = domain if isinstance(domain, str) and domain else None
    started = started if isinstance(started, str) and started else None
    on_linux = sys.platform.startswith("linux")
    # Only Linux names a machine and a pid namespace here, in "linux:<machine>:<namespace>".
    if domain is not None and (domain != own_pid_domain() if on_linux else domain.count(":") >= 2):
        return None
    if is_session_process_alive(pid, started, domain):
        return True
    # Without a domain the pid may be one of a container. And a process whose start time cannot be read is not known to
    # be another one than the record's.
    if domain is None or (on_linux and os.path.exists(f"/proc/{pid}") and _proc_stat_start(pid) is None):
        return None
    return False


@dataclass(frozen=True, slots=True)
class _Transcripts:
    main: list[Path] = field(default_factory=list)
    sidecar_dirs: list[Path] = field(default_factory=list)
    """The dirs that hold ``subagents/``. One can be without a main transcript beside it, because the main transcript
    moves to another project dir with ``/cd``."""


def _transcripts(profiles: Iterable[ClaudeProfile]) -> dict[str, _Transcripts]:
    """Return the transcripts of every session, by its id in lower case."""
    found: dict[str, _Transcripts] = {}
    for projects_dir in {Path(os.path.realpath(p.projects_dir)): p.projects_dir for p in profiles}.values():
        for project in _names(projects_dir):
            folder = projects_dir / project
            try:
                names = _names(folder)
            except NotADirectoryError:
                continue
            for name in names:
                if is_session_file_name(name):
                    found.setdefault(name[: -len(".jsonl")].lower(), _Transcripts()).main.append(folder / name)
                elif is_session_id(name):
                    found.setdefault(name.lower(), _Transcripts()).sidecar_dirs.append(folder / name)
    return found


def _announced_folders(running: dict[str, _Running], transcripts: dict[str, _Transcripts]) -> set[Path]:
    """Return the folders whose scratchpad a running session was given, which can be another session's.

    That is every one named since its process started, and the last one before, which a resumed session may still use.

    Raises:
        FileNotFoundError: a transcript has moved since it was listed.
    """
    found = set()
    for session_id, session in running.items():
        for path in transcripts.get(session_id, _Transcripts()).main:
            for moment, scratchpad in announced_scratchpads(path):
                found.add(Path(os.path.realpath(scratchpad.parent)))
                started = session.started_at_ms
                if moment is not None and started is not None and moment.timestamp() * 1000 < started:
                    break
    return found


def _tmp_root(tmpdir: str | os.PathLike[str]) -> Path:
    # claude_tmp_root() resolves symlinks, after which a dangling one looks like a root that is not there yet.
    _refuse_dangling(Path(tmpdir))
    _refuse_dangling(Path(tmpdir) / f"claude-{os.getuid() if hasattr(os, 'getuid') else 0}")
    return claude_tmp_root(tmpdir=tmpdir)


def _tmp_roots(profiles: Iterable[ClaudeProfile]) -> set[Path]:
    tmpdirs = {os.environ.get("CLAUDE_CODE_TMPDIR") or node_tmpdir(), "/tmp"}
    for profile in profiles:
        env = (_read_json(profile.config_dir / "settings.json") or {}).get("env")
        value = env.get("CLAUDE_CODE_TMPDIR") if isinstance(env, dict) else None
        if isinstance(value, str) and value:
            tmpdirs.add(value)
    roots = {_tmp_root(t) for t in tmpdirs}
    # Both layouts put the scratchpad three levels below the root.
    roots.update(s.scratchpad_dir.parents[2] for s in list_active_sessions() if s.scratchpad_dir is not None)
    return roots


def _folders_under(root: Path) -> Iterator[Path]:
    for group in sorted(_names(root)):
        if not _is_real_dir(root / group):
            continue
        for name in sorted(_names(root / group)):
            belongs = _NUMBER.fullmatch(name) is not None if group == "s" else is_session_id(name)
            if belongs and _is_real_dir(root / group / name):
                yield root / group / name


def _is_real_dir(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _describe(
    path: Path,
    running_sessions: dict[str, _Running],
    transcripts: dict[str, _Transcripts],
    in_use: set[Path],
    by_number: dict[str, set[str]],
    last_touched: Callable[[str], datetime | None],
) -> SessionFolder:
    numbered = path.parent.name == "s"
    marked = _read_marker(path / MARKER_FILE)
    source: Literal["path", "hash", "file"] | None = None
    if numbered:
        known = by_number.get(path.name, set())
        ids = known | ({marked} if marked and session_folder_number(marked) == path.name else set())
        source = "hash" if known else "file"
    else:
        ids, source = {path.name.lower()}, "path"
    marker: Literal["present", "missing", "contradicts"] = "missing"
    if marked is not None:
        marker = "present" if marked in ids else "contradicts"
    session_id = next(iter(ids)) if len(ids) == 1 and marker != "contradicts" else None

    registered = [running_sessions[i] for i in ids if i in running_sessions]
    running: bool | None = None
    if path in in_use or any(r.certain for r in registered):
        running = True
    elif session_id in transcripts and transcripts[session_id].main and not registered:
        # A session without a transcript may belong to a profile that is not known here.
        running = False
    return SessionFolder(
        path=path,
        session_id=session_id,
        session_id_source=source if session_id is not None else None,
        running=running,
        session_last_touched_at=last_touched(session_id) if session_id is not None else None,
        marker=marker,
    )


def _read_marker(path: Path) -> str | None:
    """Return the session id in the marker at ``path``, ``""`` when it holds none, or ``None`` without a marker."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return ""
        with os.fdopen(_open_quietly(path, os.O_RDONLY | _NOFOLLOW), "rb") as handle:
            line = handle.read(1024).split(b"\n")[0].strip()
    except FileNotFoundError:
        return None
    value = line.decode("ascii", errors="replace").lower()
    return value if is_session_id(value) else ""


def _last_touched(transcripts: _Transcripts) -> datetime | None:
    files = list(transcripts.main)
    for sidecar_dir in transcripts.sidecar_dirs:
        with suppress(NotADirectoryError):
            subagents_dir = sidecar_dir / "subagents"
            files += [subagents_dir / n for n in _names(subagents_dir) if n.endswith(".jsonl")]
    moments: list[datetime] = []
    for file in files:
        try:
            moments.append(datetime.fromtimestamp(file.stat().st_mtime, tz=UTC))
            entries = (parse_timestamp(r.get("timestamp")) for r in records_backward(file, (b'"timestamp"',)))
            moments += islice((e for e in entries if e is not None), 1)
        except FileNotFoundError:
            return None  # moved or deleted since it was listed, so another copy could be out of date
    return max(moments, default=None)
