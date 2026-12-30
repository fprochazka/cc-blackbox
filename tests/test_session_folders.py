"""The two layouts of Claude Code's per-session temp folders. Every id and folder here is invented."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from records import SAMPLE_RECORD, dead_pid, live_record, make_profile_dir, write_record
from transcript_records import (
    BASE_TIME,
    CWD,
    OTHER_SESSION_ID,
    SESSION_ID,
    attachment,
    user,
    write_subagent,
    write_transcript,
)

from cc_blackbox import (
    ActiveSession,
    SessionFolder,
    SessionFoldersError,
    list_active_sessions,
    list_session_folders,
    scratchpad_dir,
    write_session_marker,
)
from cc_blackbox.paths import claude_tmp_root, session_folder_number
from cc_blackbox.sessions import folders as folders_module
from cc_blackbox.sessions.liveness import own_pid_domain

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="pid namespaces")
not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")

STARTED_AT_MS = int(BASE_TIME.timestamp() * 1000)
OLD_TIME = datetime(2026, 10, 1, tzinfo=UTC).timestamp()


@pytest.fixture
def tmp_dir(tmp_path: Path) -> Path:
    return tmp_path / "cc-tmp"


@pytest.fixture
def profile(home: Path, tmp_dir: Path) -> Path:
    config_dir = make_profile_dir(home / ".claude")
    (config_dir / "settings.json").write_text(json.dumps({"env": {"CLAUDE_CODE_TMPDIR": str(tmp_dir)}}))
    return config_dir


def per_project(tmp_dir: Path, session_id: str = SESSION_ID) -> Path:
    return scratchpad_dir(CWD, session_id, tmpdir=tmp_dir)


def numbered(tmp_dir: Path, session_id: str = SESSION_ID) -> Path:
    return claude_tmp_root(tmpdir=tmp_dir) / "s" / session_folder_number(session_id) / "scratchpad"


def environment(scratchpad: Path, *, minutes: float) -> dict[str, Any]:
    return attachment({"type": "environment", "snapshot": {"scratchpadDirectory": str(scratchpad)}}, minutes=minutes)


def running_session(profile: Path, *records: dict[str, Any]) -> ActiveSession:
    """Return a session started at :data:`BASE_TIME` whose transcript holds ``records`` after its first prompt."""
    write_record(profile, os.getpid(), live_record(os.getpid(), startedAt=STARTED_AT_MS))
    write_transcript(profile / "projects", [*records, user("prompt", minutes=5)])
    [session] = list_active_sessions()
    return session


# The scratchpad in use.


@pytest.mark.parametrize("used", ["per_project", "numbered"])
def test_the_scratchpad_named_since_the_start_is_in_use(profile: Path, tmp_dir: Path, used: str) -> None:
    old, new = per_project(tmp_dir), numbered(tmp_dir)
    old.mkdir(parents=True)
    new.mkdir(parents=True)
    first, last = (new, old) if used == "per_project" else (old, new)

    session = running_session(profile, environment(first, minutes=1), environment(last, minutes=2))

    assert session.scratchpad_dir == last
    assert session.scratchpad_dir_inferred is False
    assert session.scratchpad_dirs == (last, first)


@pytest.mark.parametrize("layout", [per_project, numbered])
def test_the_only_scratchpad_is_in_use(profile: Path, tmp_dir: Path, layout: Any) -> None:
    only = layout(tmp_dir)
    only.mkdir(parents=True)

    session = running_session(profile)

    assert session.scratchpad_dir == only
    assert session.scratchpad_dir_inferred is False
    assert session.scratchpad_dirs == (only,)


def test_two_scratchpads_not_named_since_the_start_are_a_guess(profile: Path, tmp_dir: Path) -> None:
    old, new = per_project(tmp_dir), numbered(tmp_dir)
    old.mkdir(parents=True)
    new.mkdir(parents=True)

    session = running_session(profile, environment(new, minutes=-60))

    assert session.scratchpad_dir == old
    assert session.scratchpad_dir_inferred is True
    assert session.scratchpad_dirs == (old, new)


def test_without_a_scratchpad_the_layout_other_sessions_have_is_guessed(profile: Path, tmp_dir: Path) -> None:
    session = running_session(profile)
    assert session.scratchpad_dir == per_project(tmp_dir)
    assert session.scratchpad_dir_inferred is True
    assert session.scratchpad_dirs == ()

    numbered(tmp_dir, OTHER_SESSION_ID).mkdir(parents=True)
    [session] = list_active_sessions()
    assert session.scratchpad_dir == numbered(tmp_dir)
    assert session.scratchpad_dir_inferred is True
    assert session.scratchpad_dirs == ()


@pytest.mark.parametrize("layout", [per_project, numbered])
def test_another_sessions_scratchpad_is_never_in_use(profile: Path, tmp_dir: Path, layout: Any) -> None:
    # A fork's transcript starts with copies of its parent's records.
    parents = layout(tmp_dir, OTHER_SESSION_ID)
    parents.mkdir(parents=True)
    own = numbered(tmp_dir)
    own.mkdir(parents=True)

    session = running_session(profile, environment(own, minutes=1), environment(parents, minutes=2))

    assert session.scratchpad_dir == own
    assert session.scratchpad_dirs == (own,)


def test_the_only_scratchpad_is_a_guess_when_another_could_be_elsewhere(profile: Path, tmp_dir: Path) -> None:
    only = numbered(tmp_dir)
    only.mkdir(parents=True)
    write_record(profile, os.getpid(), live_record(os.getpid(), startedAt=STARTED_AT_MS))
    [session] = list_active_sessions()  # no transcript yet, so the launch directory is unknown
    assert (session.scratchpad_dir, session.scratchpad_dir_inferred) == (only, True)

    write_transcript(profile / "projects", [environment(only, minutes=1)])
    [session] = list_active_sessions()
    assert (session.scratchpad_dir, session.scratchpad_dir_inferred) == (only, False)


def test_a_scratchpad_in_a_guessed_temp_dir_is_a_guess(
    profile: Path, tmp_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (profile / "settings.json").unlink()
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(tmp_dir))
    only = numbered(tmp_dir)
    only.mkdir(parents=True)
    pid = dead_pid()  # so its environment cannot be read
    write_record(profile, pid, {**SAMPLE_RECORD, "pid": pid, "startedAt": STARTED_AT_MS})
    write_transcript(profile / "projects", [user("prompt", minutes=1)])
    [session] = list_active_sessions(check_liveness=False)
    assert session.launch_cwd is not None
    assert (session.scratchpad_dir, session.scratchpad_dir_inferred) == (only, True)


def test_a_named_scratchpad_that_is_gone_is_not_in_use(profile: Path, tmp_dir: Path) -> None:
    old = per_project(tmp_dir)
    old.mkdir(parents=True)
    session = running_session(profile, environment(numbered(tmp_dir), minutes=1))
    assert session.scratchpad_dir == old


def test_tool_dir_creates_only_itself(profile: Path, tmp_dir: Path) -> None:
    session = running_session(profile)
    assert session.tool_dir("my-tool") is None
    assert not tmp_dir.exists()

    scratchpad = numbered(tmp_dir)
    scratchpad.mkdir(parents=True)
    [session] = list_active_sessions()
    assert session.tool_dir("my-tool") == scratchpad / "my-tool"
    assert session.tool_dir("my-tool") == scratchpad / "my-tool"
    assert not per_project(tmp_dir).exists()

    (scratchpad / "my-tool").rmdir()
    scratchpad.rmdir()
    assert session.tool_dir("my-tool") is None
    assert not scratchpad.exists()


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "/a"])
def test_tool_dir_takes_a_single_name(profile: Path, tmp_dir: Path, name: str) -> None:
    session = running_session(profile)
    with pytest.raises(ValueError, match="single directory"):
        session.tool_dir(name)


# Which session a folder belongs to.


def folders(tmp_dir: Path) -> dict[Path, SessionFolder]:
    return {f.path: f for f in list_session_folders(tmp_dirs=[tmp_dir])}


def test_both_layouts_are_listed(profile: Path, tmp_dir: Path) -> None:
    write_transcript(profile / "projects", [user("prompt", minutes=0)], mtime=BASE_TIME)
    old, new = per_project(tmp_dir).parent, numbered(tmp_dir).parent
    (old / "tasks").mkdir(parents=True)
    new.mkdir(parents=True)
    unknown = numbered(tmp_dir, OTHER_SESSION_ID).parent
    unknown.mkdir()
    (new.parent / "not-a-number").mkdir()
    (old.parent / "not-a-session").mkdir()
    (old.parent / "file").touch()
    (new.parent / "000000000000").symlink_to(new)

    found = folders(tmp_dir)

    assert found == {
        old: SessionFolder(old, SESSION_ID, "path", False, BASE_TIME, "missing"),
        new: SessionFolder(new, SESSION_ID, "hash", False, BASE_TIME, "missing"),
        unknown: SessionFolder(unknown, None, None, None, None, "missing"),
    }


def test_temp_dirs_are_found_through_the_settings(profile: Path, tmp_dir: Path) -> None:
    folder = per_project(tmp_dir).parent
    folder.mkdir(parents=True)
    assert folder in [f.path for f in list_session_folders()]


def test_a_running_session_is_known_before_it_has_a_transcript(profile: Path, tmp_dir: Path) -> None:
    write_record(profile, os.getpid(), live_record(os.getpid()))
    folder = numbered(tmp_dir).parent
    folder.mkdir(parents=True)
    assert folders(tmp_dir)[folder] == SessionFolder(folder, SESSION_ID, "hash", True, None, "missing")


def test_a_folder_a_running_fork_uses_is_running(profile: Path, tmp_dir: Path) -> None:
    write_transcript(profile / "projects", [user("prompt", minutes=0)], session_id=OTHER_SESSION_ID)
    parents = numbered(tmp_dir, OTHER_SESSION_ID)
    parents.mkdir(parents=True)
    assert folders(tmp_dir)[parents.parent].running is False

    running_session(profile, environment(parents, minutes=-60))

    folder = folders(tmp_dir)[parents.parent]
    assert folder.running is True
    assert folder.session_id == OTHER_SESSION_ID


@linux_only
def test_a_session_of_another_pid_namespace_is_not_reported_as_ended(profile: Path, tmp_dir: Path) -> None:
    write_record(profile, 1, {**SAMPLE_RECORD, "pid": 1})
    folder = per_project(tmp_dir).parent
    folder.mkdir(parents=True)
    found = folders(tmp_dir)[folder]
    assert found.session_id == SESSION_ID
    assert found.running is None


def described(profile: Path, tmp_dir: Path) -> SessionFolder:
    """Return the per-project folder of :data:`SESSION_ID`, which has a transcript."""
    write_transcript(profile / "projects", [user("prompt")])
    folder = per_project(tmp_dir).parent
    folder.mkdir(parents=True, exist_ok=True)
    return folders(tmp_dir)[folder]


def test_a_dead_record_that_names_no_pid_namespace_is_in_doubt(profile: Path, tmp_dir: Path) -> None:
    pid = dead_pid()
    write_record(profile, pid, live_record(os.getpid(), pid=pid))
    assert described(profile, tmp_dir).running is False
    write_record(profile, pid, live_record(os.getpid(), pid=pid, pidDomain=None))
    assert described(profile, tmp_dir).running is None


def test_a_record_of_a_linux_container_on_another_system_is_in_doubt(
    profile: Path, tmp_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    pid = dead_pid()
    write_record(profile, pid, {**SAMPLE_RECORD, "pid": pid})
    assert described(profile, tmp_dir).running is None
    write_record(profile, pid, {**SAMPLE_RECORD, "pid": pid, "pidDomain": "darwin"})
    assert described(profile, tmp_dir).running is False


@linux_only
def test_a_process_whose_start_time_cannot_be_read_is_in_doubt(
    profile: Path, tmp_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_record(profile, os.getpid(), live_record(os.getpid(), procStart="1"))
    assert described(profile, tmp_dir).running is False  # the pid was reused
    monkeypatch.setattr("cc_blackbox.sessions.liveness._proc_stat_start", lambda pid: None)
    monkeypatch.setattr(folders_module, "_proc_stat_start", lambda pid: None)
    assert described(profile, tmp_dir).running is None


def test_a_session_without_a_transcript_or_a_record_is_in_doubt(profile: Path, tmp_dir: Path) -> None:
    folder = per_project(tmp_dir).parent
    folder.mkdir(parents=True)
    assert folders(tmp_dir)[folder] == SessionFolder(folder, SESSION_ID, "path", None, None, "missing")


@linux_only
@pytest.mark.parametrize("first", ["own", "foreign"])
def test_one_running_record_of_two_is_enough(profile: Path, home: Path, tmp_dir: Path, first: str) -> None:
    (profile / "auth-switch.yaml").write_text("profiles:\n  work: {}\n", encoding="utf-8")
    work = make_profile_dir(home / ".claude-profiles" / "work")
    own, foreign = (profile, work) if first == "own" else (work, profile)
    write_record(own, os.getpid(), live_record(os.getpid()))
    write_record(foreign, 1, {**SAMPLE_RECORD, "pid": 1})
    assert described(profile, tmp_dir).running is True


def test_ids_are_compared_without_case(profile: Path, tmp_dir: Path) -> None:
    write_record(profile, os.getpid(), live_record(os.getpid(), sessionId=SESSION_ID.upper()))
    old, new = per_project(tmp_dir).parent, numbered(tmp_dir).parent
    old.mkdir(parents=True)
    new.mkdir(parents=True)
    assert [folders(tmp_dir)[f].running for f in (old, new)] == [True, True]
    (profile / "sessions" / f"{os.getpid()}.json").unlink()

    write_transcript(profile / "projects", [user("prompt")], session_id=SESSION_ID.upper())
    assert [(folders(tmp_dir)[f].session_id, folders(tmp_dir)[f].running) for f in (old, new)] == [
        (SESSION_ID, False),
        (SESSION_ID, False),
    ]


def test_every_folder_a_running_session_was_given_is_protected(profile: Path, tmp_dir: Path) -> None:
    ids = [f"0b6e2d1f-3c4a-4e5b-8f9a-00000000000{n}" for n in range(4)]
    given = [numbered(tmp_dir, i) for i in ids]
    for session_id, scratchpad in zip(ids, given, strict=True):
        scratchpad.mkdir(parents=True)
        write_transcript(profile / "projects", [user("prompt")], session_id=session_id)
    minutes = [-60, -30, 1, 2]  # two before the process started, two since
    running_session(profile, *(environment(p, minutes=m) for p, m in zip(given, minutes, strict=True)))
    assert [folders(tmp_dir)[p.parent].running for p in given] == [False, True, True, True]


def test_a_folder_given_through_a_symlink_is_protected(profile: Path, tmp_dir: Path, tmp_path: Path) -> None:
    write_transcript(profile / "projects", [user("prompt")], session_id=OTHER_SESSION_ID)
    parents = numbered(tmp_dir, OTHER_SESSION_ID)
    parents.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(tmp_dir)
    given = link / f"claude-{os.getuid()}" / parents.relative_to(claude_tmp_root(tmpdir=tmp_dir))
    running_session(profile, environment(given, minutes=1))
    assert folders(tmp_dir)[parents.parent].running is True


@linux_only
def test_listing_does_not_renew_access_times(profile: Path, tmp_dir: Path) -> None:
    folder = per_project(tmp_dir).parent
    folder.mkdir(parents=True)
    marker = folder / ".session-id.txt"
    marker.write_text(f"{SESSION_ID}\n")
    places = [marker, folder, folder.parent, claude_tmp_root(tmpdir=tmp_dir)]
    for path in places:
        os.utime(path, (OLD_TIME, OLD_TIME + 1))
    list_session_folders(tmp_dirs=[tmp_dir])
    assert [p.stat().st_atime for p in places] == [OLD_TIME] * 4


@linux_only
def test_a_session_of_another_pid_namespace_protects_the_folder_it_was_given(profile: Path, tmp_dir: Path) -> None:
    write_transcript(profile / "projects", [user("prompt")], session_id=OTHER_SESSION_ID)
    parents = numbered(tmp_dir, OTHER_SESSION_ID)
    parents.mkdir(parents=True)
    write_record(profile, 1, {**SAMPLE_RECORD, "pid": 1, "startedAt": STARTED_AT_MS})
    write_transcript(profile / "projects", [environment(parents, minutes=1)])
    assert folders(tmp_dir)[parents.parent].running is True


@pytest.mark.parametrize("moves", [1, 2])
def test_a_running_sessions_transcript_that_moves_is_looked_for_once_more(
    profile: Path, tmp_dir: Path, monkeypatch: pytest.MonkeyPatch, moves: int
) -> None:
    parents = numbered(tmp_dir, OTHER_SESSION_ID)
    parents.mkdir(parents=True)
    running_session(profile, environment(parents, minutes=1))
    transcripts = folders_module._transcripts
    moved = 0

    def move_after_listing(profiles: Any) -> Any:
        nonlocal moved
        found = transcripts(profiles)
        if moved < moves:
            moved += 1
            elsewhere = profile / "projects" / f"-elsewhere-{moved}"
            elsewhere.mkdir()
            [path] = found[SESSION_ID].main
            path.rename(elsewhere / path.name)
        return found

    monkeypatch.setattr(folders_module, "_transcripts", move_after_listing)
    if moves == 1:
        assert folders(tmp_dir)[parents.parent].running is True
    else:
        with pytest.raises(SessionFoldersError):
            folders(tmp_dir)


def test_a_session_that_ends_during_the_listing_still_counts_as_running(
    profile: Path, tmp_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = write_record(profile, os.getpid(), live_record(os.getpid()))
    transcripts = folders_module._transcripts

    def end_during_listing(profiles: Any) -> Any:
        record.unlink()
        return transcripts(profiles)

    monkeypatch.setattr(folders_module, "_transcripts", end_during_listing)
    assert described(profile, tmp_dir).running is True


def test_two_known_sessions_with_one_number_leave_it_unknown(
    profile: Path, tmp_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = numbered(tmp_dir).parent
    folder.mkdir(parents=True)
    for session_id in (SESSION_ID, OTHER_SESSION_ID):
        write_transcript(profile / "projects", [user("prompt")], session_id=session_id)
    monkeypatch.setattr(folders_module, "session_folder_number", lambda session_id: folder.name)
    assert folders(tmp_dir)[folder] == SessionFolder(folder, None, None, None, None, "missing")


def test_a_transcript_that_vanishes_leaves_the_time_unknown(
    profile: Path, home: Path, tmp_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (profile / "auth-switch.yaml").write_text("profiles:\n  work: {}\n", encoding="utf-8")
    copy = make_profile_dir(home / ".claude-profiles" / "work") / "projects"
    stale = write_transcript(copy, [user("prompt")], mtime=BASE_TIME)
    transcripts = folders_module._transcripts

    def vanish(profiles: Any) -> Any:
        found = transcripts(profiles)
        for path in found[SESSION_ID].main:
            if path != stale:
                path.unlink()
        return found

    monkeypatch.setattr(folders_module, "_transcripts", vanish)
    assert described(profile, tmp_dir).session_last_touched_at is None


def test_last_touched_counts_every_subagent(profile: Path, tmp_dir: Path) -> None:
    folder = numbered(tmp_dir).parent
    folder.mkdir(parents=True)
    before = (BASE_TIME - timedelta(days=1)).timestamp()
    main = write_transcript(profile / "projects", [user("prompt")])
    # The one with the newest entry is not the one that was modified last.
    for name, minutes, mtime in (("a1", 30, before - 5), ("a2", 10, before)):
        os.utime(write_subagent(main, name, [user("task", minutes=minutes)]), (mtime, mtime))
    os.utime(main, (before, before))
    assert folders(tmp_dir)[folder].session_last_touched_at == BASE_TIME + timedelta(minutes=30)

    # /cd moves the main transcript to another project dir, and the subagents' ones can stay behind.
    left = profile / "projects" / "-left-behind" / SESSION_ID
    os.utime(write_subagent(left.with_suffix(".jsonl"), "a3", [user("task", minutes=40)]), (before, before))
    assert folders(tmp_dir)[folder].session_last_touched_at == BASE_TIME + timedelta(minutes=40)


def test_last_touched_is_the_latest_of_entries_and_modification_times(profile: Path, home: Path, tmp_dir: Path) -> None:
    def touched() -> datetime | None:
        return folders(tmp_dir)[folder].session_last_touched_at

    folder = numbered(tmp_dir).parent
    folder.mkdir(parents=True)
    before = BASE_TIME - timedelta(days=1)
    main = write_transcript(profile / "projects", [user("prompt", minutes=1)], mtime=before)
    assert touched() == BASE_TIME + timedelta(minutes=1)

    agent = write_subagent(main, "a1", [user("task", minutes=2)])
    os.utime(agent, (before.timestamp(), before.timestamp()))
    assert touched() == BASE_TIME + timedelta(minutes=2)

    os.utime(agent, (BASE_TIME.timestamp() + 180, BASE_TIME.timestamp() + 180))
    assert touched() == BASE_TIME + timedelta(minutes=3)

    (home / ".claude" / "auth-switch.yaml").write_text("profiles:\n  work: {}\n", encoding="utf-8")
    copy = make_profile_dir(home / ".claude-profiles" / "work") / "projects"
    write_transcript(copy, [user("prompt", minutes=4)], cwd="/home/user/elsewhere", mtime=before)
    assert touched() == BASE_TIME + timedelta(minutes=4)


def test_marker_of_a_numbered_folder_counts_only_when_its_id_fits(profile: Path, tmp_dir: Path) -> None:
    folder = numbered(tmp_dir).parent
    folder.mkdir(parents=True)
    marker = folder / ".session-id.txt"

    marker.write_text(f"{SESSION_ID}\n")
    assert folders(tmp_dir)[folder] == SessionFolder(folder, SESSION_ID, "file", None, None, "present")

    for content in (f"{OTHER_SESSION_ID}\n", "", "no id\n"):
        marker.write_text(content)
        assert folders(tmp_dir)[folder] == SessionFolder(folder, None, None, None, None, "contradicts")

    # Also when the hash of a known session fits: one of the two is wrong.
    write_transcript(profile / "projects", [user("prompt")])
    assert folders(tmp_dir)[folder].session_id is None


def test_marker_that_contradicts_the_path_leaves_the_session_unknown(profile: Path, tmp_dir: Path) -> None:
    folder = per_project(tmp_dir).parent
    folder.mkdir(parents=True)
    (folder / ".session-id.txt").write_text(f"{OTHER_SESSION_ID}\n")
    assert folders(tmp_dir)[folder] == SessionFolder(folder, None, None, None, None, "contradicts")

    write_record(profile, os.getpid(), live_record(os.getpid()))
    assert folders(tmp_dir)[folder].running is True


# No answer rather than a wrong one.


@not_root
@pytest.mark.parametrize("unreadable", ["config", "sessions", "projects", "project", "root", "slug"])
def test_a_place_that_cannot_be_read_is_an_error(profile: Path, tmp_dir: Path, unreadable: str) -> None:
    transcript = write_transcript(profile / "projects", [user("prompt")])
    folder = per_project(tmp_dir).parent
    folder.mkdir(parents=True)
    place = {
        "config": profile,
        "sessions": profile / "sessions",
        "projects": profile / "projects",
        "project": transcript.parent,
        "root": claude_tmp_root(tmpdir=tmp_dir),
        "slug": folder.parent,
    }[unreadable]
    for mode in (0o000, 0o400):  # with 0o400 the names can be listed, but nothing behind them can be reached
        place.chmod(mode)
        try:
            with pytest.raises(SessionFoldersError, match="Permission denied"):
                list_session_folders(tmp_dirs=[tmp_dir])
        finally:
            place.chmod(0o700)


@not_root
def test_an_unreadable_profile_of_auth_switch_is_an_error(profile: Path, home: Path, tmp_dir: Path) -> None:
    (profile / "auth-switch.yaml").write_text("profiles:\n  work: {}\n", encoding="utf-8")
    work = make_profile_dir(home / ".claude-profiles" / "work")
    work.chmod(0o000)
    try:
        with pytest.raises(SessionFoldersError):
            list_session_folders(tmp_dirs=[tmp_dir])
    finally:
        work.chmod(0o700)


def test_a_dangling_sessions_link_is_an_error(profile: Path, tmp_dir: Path) -> None:
    (profile / "sessions").rmdir()
    (profile / "sessions").symlink_to(profile / "gone")
    with pytest.raises(SessionFoldersError):
        list_session_folders(tmp_dirs=[tmp_dir])


def test_a_record_that_cannot_be_understood_is_an_error(profile: Path, tmp_dir: Path) -> None:
    path = write_record(profile, dead_pid(), '{"pid": 3, "sessionId": "trunc')
    with pytest.raises(SessionFoldersError, match="cannot parse"):
        list_session_folders(tmp_dirs=[tmp_dir])
    path.unlink()

    path = write_record(profile, 10**20, {**SAMPLE_RECORD, "pidDomain": own_pid_domain()})
    with pytest.raises(SessionFoldersError):
        list_session_folders(tmp_dirs=[tmp_dir])
    path.unlink()

    write_record(profile, os.getpid(), live_record(os.getpid(), sessionId=None))
    with pytest.raises(SessionFoldersError, match="no session id"):
        list_session_folders(tmp_dirs=[tmp_dir])


def test_a_half_written_record_is_read_again(profile: Path, tmp_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_record(profile, os.getpid(), '{"pid": 3, "sessionId": "trunc')

    def finish(seconds: float) -> None:
        write_record(profile, os.getpid(), live_record(os.getpid()))

    monkeypatch.setattr("time.sleep", finish)
    assert described(profile, tmp_dir).running is True


@pytest.mark.parametrize("problem", ["dangling", "empty", "missing", "no profiles"])
def test_a_profile_that_would_be_overlooked_is_an_error(profile: Path, home: Path, tmp_dir: Path, problem: str) -> None:
    make_profile_dir(home / ".claude-profiles" / "work")
    config = profile / "auth-switch.yaml"
    config.write_text("profiles:\n  work: {}\n", encoding="utf-8")
    assert list_session_folders(tmp_dirs=[tmp_dir]) == []

    if problem == "dangling":
        config.unlink()
        config.symlink_to(home / "gone")
        (home / ".claude-profiles").rename(home / "profiles-named-in-the-lost-config")
    elif problem == "missing":
        config.unlink()
    else:
        config.write_text("" if problem == "empty" else "source_dir: ~/.claude\n", encoding="utf-8")
    with pytest.raises(SessionFoldersError):
        list_session_folders(tmp_dirs=[tmp_dir])


def test_a_profiles_settings_that_cannot_be_read_are_an_error(profile: Path, home: Path) -> None:
    settings = profile / "settings.json"
    settings.write_text('{"env": {"CLAUDE_CO')
    with pytest.raises(SessionFoldersError, match="cannot parse"):
        list_session_folders()
    settings.unlink()
    settings.symlink_to(home / "gone")
    with pytest.raises(SessionFoldersError):
        list_session_folders()


@pytest.mark.parametrize("link", ["temp dir", "root"])
def test_a_dangling_temp_root_is_an_error(profile: Path, home: Path, tmp_dir: Path, link: str) -> None:
    if link == "temp dir":
        tmp_dir.symlink_to(home / "gone")
    else:
        tmp_dir.mkdir()
        (tmp_dir / f"claude-{os.getuid()}").symlink_to(home / "gone")
    with pytest.raises(SessionFoldersError):
        list_session_folders(tmp_dirs=[tmp_dir])
    with pytest.raises(SessionFoldersError):
        list_session_folders()


def test_tmp_dirs_takes_a_list_and_expands_the_home_dir(profile: Path, home: Path) -> None:
    folder = per_project(home / "cc-tmp").parent
    folder.mkdir(parents=True)
    assert [f.path for f in list_session_folders(tmp_dirs=["~/cc-tmp"])] == [folder]
    for single in ("~/cc-tmp", home / "cc-tmp"):
        with pytest.raises(TypeError):
            list_session_folders(tmp_dirs=single)  # type: ignore[arg-type,unused-ignore]


@linux_only
def test_temp_dirs_are_those_of_the_system_and_of_running_sessions(
    profile: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (profile / "settings.json").unlink()
    seen: list[Path] = []

    def nothing_under(root: Path) -> list[Path]:
        seen.append(root)
        return []

    monkeypatch.setattr(folders_module, "_folders_under", nothing_under)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "own"))
    session_tmp = tmp_path / "of-the-session"
    environ = {**os.environ, "CLAUDE_CODE_TMPDIR": str(session_tmp)}
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=environ) as child:
        try:
            write_record(profile, child.pid, live_record(child.pid))
            list_session_folders()
        finally:
            child.kill()
    assert set(seen) == {claude_tmp_root(tmpdir=t) for t in ("/tmp", tmp_path / "own", session_tmp)}


def test_no_profile_is_an_error(home: Path, tmp_dir: Path) -> None:
    with pytest.raises(SessionFoldersError, match="no Claude Code profile"):
        list_session_folders(tmp_dirs=[tmp_dir])


def test_a_missing_temp_root_has_no_folders(profile: Path, tmp_dir: Path) -> None:
    assert list_session_folders(tmp_dirs=[tmp_dir]) == []


# The marker.


def tree(root: Path) -> set[Path]:
    return set(root.rglob("*"))


def test_marker_is_written_and_leaves_the_times_alone(profile: Path, tmp_dir: Path) -> None:
    write_transcript(profile / "projects", [user("prompt")])
    old, new = per_project(tmp_dir).parent, numbered(tmp_dir).parent
    for folder in (old, new):
        folder.mkdir(parents=True)
    before = tree(tmp_dir)
    for folder in (old, new):
        os.utime(folder, (OLD_TIME, OLD_TIME + 1))

    assert [write_session_marker(f) for f in list_session_folders(tmp_dirs=[tmp_dir])] == [True, True]

    markers = {old / ".session-id.txt", new / ".session-id.txt"}
    for path in (old, new, *markers):
        assert (path.stat().st_atime, path.stat().st_mtime) == (OLD_TIME, OLD_TIME + 1)
    assert tree(tmp_dir) - before == markers  # so no scratchpad/ and no other folder
    assert {m.read_text() for m in markers} == {f"{SESSION_ID}\n"}
    again = list_session_folders(tmp_dirs=[tmp_dir])
    assert {f.marker for f in again} == {"present"}
    assert [write_session_marker(f) for f in again] == [False, False]


def test_marker_does_not_touch_the_times_of_a_running_sessions_folder(profile: Path, tmp_dir: Path) -> None:
    write_record(profile, os.getpid(), live_record(os.getpid()))
    folder = per_project(tmp_dir).parent
    folder.mkdir(parents=True)
    os.utime(folder, (OLD_TIME, OLD_TIME))
    assert write_session_marker(folders(tmp_dir)[folder]) is True
    assert folder.stat().st_mtime > OLD_TIME


def test_folder_that_changes_during_the_write_keeps_its_new_time(
    profile: Path, tmp_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = described(profile, tmp_dir).path
    found = folders(tmp_dir)[folder]
    assert found.running is False
    changed = OLD_TIME + 1000
    real_utime = os.utime

    def utime(target: Any, *args: Any, **kwargs: Any) -> None:
        real_utime(target, *args, **kwargs)
        real_utime(folder, (changed, changed))  # another process writes right after the marker got its times

    monkeypatch.setattr(os, "utime", utime)
    assert write_session_marker(found) is True
    assert folder.stat().st_mtime == changed


def test_a_failed_write_leaves_no_marker(profile: Path, tmp_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = per_project(tmp_dir).parent
    folder.mkdir(parents=True)
    listed = folders(tmp_dir)[folder]

    def fail(*args: Any, **kwargs: Any) -> None:
        raise OSError("no space left")

    monkeypatch.setattr(os, "utime", fail)
    with pytest.raises(OSError, match="no space left"):
        write_session_marker(listed)
    assert list(folder.iterdir()) == []


def test_marker_is_never_overwritten(profile: Path, tmp_dir: Path) -> None:
    folder = per_project(tmp_dir).parent
    folder.mkdir(parents=True)
    listed_before = folders(tmp_dir)[folder]
    marker = folder / ".session-id.txt"
    marker.write_text("someone else's\n")
    assert write_session_marker(listed_before) is False
    assert write_session_marker(folders(tmp_dir)[folder]) is False
    assert marker.read_text() == "someone else's\n"


def test_marker_does_not_follow_symlinks(profile: Path, tmp_dir: Path, tmp_path: Path) -> None:
    folder = per_project(tmp_dir).parent
    folder.mkdir(parents=True)
    listed = folders(tmp_dir)[folder]

    target = tmp_path / "target"
    (folder / ".session-id.txt").symlink_to(target)
    assert write_session_marker(listed) is False
    assert not target.exists()
    assert folders(tmp_dir)[folder].marker == "contradicts"

    (folder / ".session-id.txt").unlink()
    folder.rmdir()
    target.mkdir()
    folder.symlink_to(target)
    with pytest.raises(OSError):
        write_session_marker(listed)
    assert list(target.iterdir()) == []
    assert folders(tmp_dir) == {}


def test_marker_needs_a_known_session_and_an_existing_folder(profile: Path, tmp_dir: Path) -> None:
    unknown, gone = numbered(tmp_dir).parent, per_project(tmp_dir).parent
    unknown.mkdir(parents=True)
    gone.mkdir(parents=True)
    found = folders(tmp_dir)
    gone.rmdir()
    assert write_session_marker(found[unknown]) is False
    assert write_session_marker(found[gone]) is False
    assert not gone.exists()
    assert list(unknown.iterdir()) == []
