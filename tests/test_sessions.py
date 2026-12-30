from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from records import SAMPLE_RECORD, dead_pid, live_record, make_profile_dir, write_profile_start, write_record
from transcript_records import BASE_TIME, CWD, assistant, envelope, text, user, write_transcript

from cc_blackbox import (
    ActiveSession,
    AmbiguousSession,
    ClaudeProfile,
    ProfileNotFound,
    SessionNotFound,
    current_session,
    find_session,
    list_active_sessions,
    list_profiles,
    scratchpad_dir,
)
from cc_blackbox.sessions.liveness import own_pid_domain

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc")

STARTED_AT_MS = int(BASE_TIME.timestamp() * 1000)
PROJECT_A = "/home/user/project-a"
PROJECT_B = "/home/user/project-b"


def write_launch_transcript(config: Path, *, cwd: str = CWD, launch_cwd: str | None = None) -> Path:
    """Write the transcript of a session started at :data:`STARTED_AT_MS` in ``launch_cwd`` and now in ``cwd``.

    Like Claude Code, it stamps the first record a few milliseconds before the registry record's startedAt, and stores
    the file under the project dir of the current ``cwd``.
    """
    launched = launch_cwd if launch_cwd is not None else cwd
    records = [
        envelope("attachment", minutes=-0.005 / 60, cwd=launched, attachment={"type": "hook_success"}),
        user("first prompt", minutes=1, cwd=launched),
    ]
    if launched != cwd:
        records.append(user("/cd", minutes=2, cwd=cwd))
    return write_transcript(config / "projects", records, cwd=cwd)


@pytest.fixture
def profiles(home: Path) -> list[ClaudeProfile]:
    make_profile_dir(home / ".claude")
    (home / ".claude" / "auth-switch.yaml").write_text("profiles:\n  personal: {}\n  work: {}\n", encoding="utf-8")
    make_profile_dir(home / ".claude-profiles" / "personal")
    make_profile_dir(home / ".claude-profiles" / "work")
    return list_profiles()


def config_dir(profiles: list[ClaudeProfile], name: str) -> Path:
    return next(p.config_dir for p in profiles if p.name == name)


def test_full_record_is_parsed(profiles: list[ClaudeProfile], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(tmp_path / "cc-tmp"))
    path = write_record(config_dir(profiles, "personal"), 4242, {**SAMPLE_RECORD, "pid": 4242})

    [session] = list_active_sessions(check_liveness=False)

    assert session.profile.name == "personal"
    assert session.pid == 4242
    assert session.session_id == "5f0c3a52-8d4e-4c1b-9a7e-2b6d1e0f4a11"
    assert session.name == "example-project-a1"
    assert session.name_source == "derived"
    assert session.cwd == Path("/home/user/projects/example")
    assert session.kind == "interactive"
    assert session.entrypoint == "cli"
    assert session.status == "idle"
    assert session.version == "2.1.319"
    assert session.started_at == datetime.fromtimestamp(1794100000.0, tz=UTC)
    assert session.updated_at == datetime.fromtimestamp(1794100360.0, tz=UTC)
    assert session.messaging_socket == Path("/run/user/1000/cc-socks/0.sock")
    assert session.peer_protocol == 1
    assert session.peer_features == frozenset({"notify_idle", "reply_across_default_dirs", "artifact_yield"})
    assert session.tmux == "example:@1.%1"
    assert session.bridge_session_id == "session_01ExampleBridgeId000000000"
    assert session.record_path == path
    assert session.raw["asksForConvertedSkills"] is False
    assert session.address == "personal/example-project-a1"
    assert session.scratchpad_dir is not None
    assert session.scratchpad_dir.parts[-3:] == (
        "-home-user-projects-example",
        "5f0c3a52-8d4e-4c1b-9a7e-2b6d1e0f4a11",
        "scratchpad",
    )


def test_partial_and_odd_records_are_tolerated(profiles: list[ClaudeProfile]) -> None:
    personal = config_dir(profiles, "personal")
    write_record(personal, 1, {})
    write_record(
        personal,
        2,
        {
            "cwd": "?",
            "startedAt": 0,
            "status": "something-new",
            "kind": 7,
            "peerProtocol": True,
            "peerFeatures": ["ok", 3],
            "messagingSocketPath": "",
            "futureField": {"nested": True},
        },
    )
    write_record(personal, 3, '{"pid": 3, "sessionId": "trunc')  # written half-way
    write_record(personal, 4, "[1, 2]")
    write_record(personal, 5, b"\xff\xfe".decode("latin-1"))
    sessions_dir = personal / "sessions"
    (sessions_dir / "007.json").write_text("{}", encoding="utf-8")  # not a canonical pid
    (sessions_dir / "8.0123abcd.key").write_text("not read", encoding="utf-8")
    (sessions_dir / ".fleetview-heartbeat").write_text("", encoding="utf-8")

    first, second = list_active_sessions(["personal"], check_liveness=False)

    assert first.pid == 1
    assert first.session_id is None
    assert first.cwd is None
    assert first.scratchpad_dir is None
    assert first.address == "personal/pid:1"
    assert first.can_receive_messages is False
    assert second.pid == 2
    assert second.cwd is None
    assert second.started_at is None
    assert second.status == "something-new"
    assert second.kind is None
    assert second.peer_protocol is None
    assert second.peer_features == frozenset({"ok"})
    assert second.messaging_socket is None
    assert second.raw["futureField"] == {"nested": True}


def test_missing_sessions_dir_gives_no_sessions(home: Path) -> None:
    (home / ".claude").mkdir()
    assert list_active_sessions(check_liveness=False) == []


def test_sessions_are_ordered_by_profile_then_start(profiles: list[ClaudeProfile]) -> None:
    personal, work = config_dir(profiles, "personal"), config_dir(profiles, "work")
    write_record(work, 30, {**SAMPLE_RECORD, "pid": 30, "startedAt": 1000})
    write_record(personal, 20, {**SAMPLE_RECORD, "pid": 20, "startedAt": 3000})
    write_record(personal, 10, {**SAMPLE_RECORD, "pid": 10, "startedAt": 2000})
    write_record(config_dir(profiles, "default"), 40, {**SAMPLE_RECORD, "pid": 40})

    assert [s.pid for s in list_active_sessions(check_liveness=False)] == [40, 10, 20, 30]
    assert [s.pid for s in list_active_sessions(["work", "personal"], check_liveness=False)] == [30, 10, 20]
    with pytest.raises(ProfileNotFound):
        list_active_sessions(["nope"])


def test_liveness_drops_dead_pids(profiles: list[ClaudeProfile]) -> None:
    personal = config_dir(profiles, "personal")
    me = os.getpid()
    write_record(personal, me, live_record(me))
    gone = dead_pid()
    write_record(personal, gone, live_record(me, pid=gone))

    alive = list_active_sessions()
    assert [s.pid for s in alive] == [me]
    assert len(list_active_sessions(check_liveness=False)) == 2


# Only Linux compares the pid domain. Elsewhere the record is judged by its pid alone, which may be a live process.
@linux_only
def test_liveness_drops_records_of_another_pid_domain(profiles: list[ClaudeProfile]) -> None:
    personal = config_dir(profiles, "personal")
    me = os.getpid()
    write_record(personal, me, live_record(me))
    write_record(personal, me + 1, live_record(me, pid=me + 1, pidDomain="linux:another-host:pid:[1]"))

    alive = list_active_sessions()
    assert [s.pid for s in alive] == [me]
    assert len(list_active_sessions(check_liveness=False)) == 2


@pytest.mark.parametrize("pid_domain", ["darwin", "linux", "linux:another-host:pid:[1]"])
def test_liveness_ignores_the_pid_domain_outside_linux(
    profiles: list[ClaudeProfile], monkeypatch: pytest.MonkeyPatch, pid_domain: str
) -> None:
    # Claude Code on macOS writes "darwin" in some versions and "linux" in others; macOS has no pid namespaces.
    monkeypatch.setattr(sys, "platform", "darwin")
    own_pid_domain.cache_clear()
    personal = config_dir(profiles, "personal")
    me = os.getpid()
    write_record(personal, me, {**live_record(me), "pidDomain": pid_domain})

    try:
        assert [s.pid for s in list_active_sessions()] == [me]
    finally:
        own_pid_domain.cache_clear()


@linux_only
def test_liveness_compares_proc_start(profiles: list[ClaudeProfile]) -> None:
    personal = config_dir(profiles, "personal")
    me = os.getpid()
    write_record(personal, me, live_record(me, procStart="1"))
    assert list_active_sessions() == []


@linux_only
def test_scratchpad_uses_the_tmpdir_from_the_target_process_environment(
    profiles: list[ClaudeProfile], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target_tmp = tmp_path / "target-tmp"
    scratchpad = scratchpad_dir(CWD, SAMPLE_RECORD["sessionId"], tmpdir=target_tmp)
    scratchpad.mkdir(parents=True)
    env = {**os.environ, "CLAUDE_CODE_TMPDIR": str(target_tmp)}
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(tmp_path / "own-tmp"))
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env) as child:
        try:
            personal = config_dir(profiles, "personal")
            write_record(personal, child.pid, live_record(child.pid, startedAt=STARTED_AT_MS))
            write_launch_transcript(personal)
            [session] = list_active_sessions()
        finally:
            child.kill()

    assert session.scratchpad_dir_inferred is False
    assert session.scratchpad_dir == scratchpad


@linux_only
@pytest.mark.parametrize(
    ("tmux", "socket", "server_pid"),
    [
        ("/tmp/tmux-1000/other,4242,0", Path("/tmp/tmux-1000/other"), 4242),
        (None, None, None),
        ("", None, None),
        ("./relative,4242,0", None, None),
        ("not a tmux value", None, None),
        ("/tmp/tmux-1000/other,pid,0", Path("/tmp/tmux-1000/other"), None),
        ("/tmp/tmux-1000/other,0,0", Path("/tmp/tmux-1000/other"), None),
    ],
)
def test_the_tmux_server_comes_from_the_target_process_environment(
    profiles: list[ClaudeProfile],
    monkeypatch: pytest.MonkeyPatch,
    tmux: str | None,
    socket: Path | None,
    server_pid: int | None,
) -> None:
    # This process's own TMUX must not leak into another session's values.
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1111,0")
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    if tmux is not None:
        env["TMUX"] = tmux
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env) as child:
        try:
            write_record(config_dir(profiles, "personal"), child.pid, live_record(child.pid))
            [session] = list_active_sessions()
        finally:
            child.kill()

    assert (session.tmux_socket, session.tmux_server_pid) == (socket, server_pid)


@linux_only
def test_the_tmux_server_is_unknown_without_the_process_environment(
    profiles: list[ClaudeProfile], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/default,1111,0")
    # A process that has ended has no environment to read.
    pid = dead_pid()
    write_record(config_dir(profiles, "personal"), pid, {**SAMPLE_RECORD, "pid": pid})

    [session] = list_active_sessions(check_liveness=False)

    assert (session.tmux_socket, session.tmux_server_pid) == (None, None)


def test_current_session_reads_the_tmux_server_from_this_process(
    profiles: list[ClaudeProfile], monkeypatch: pytest.MonkeyPatch
) -> None:
    me = os.getpid()
    write_record(config_dir(profiles, "default"), me, live_record(me))
    monkeypatch.setenv("CLAUDE_PID", str(me))
    monkeypatch.setenv("TMUX", "/tmp/tmux-1000/other,4242,3")

    session = current_session()

    assert session is not None
    assert (session.tmux_socket, session.tmux_server_pid) == (Path("/tmp/tmux-1000/other"), 4242)
    assert replace(session, tmux_server_pid=None).tmux_server_pid is None


def make_sessions(profiles: list[ClaudeProfile]) -> list[ActiveSession]:
    personal, work = config_dir(profiles, "personal"), config_dir(profiles, "work")
    write_record(personal, 11, {**SAMPLE_RECORD, "pid": 11, "sessionId": "aaaa1111-0000", "name": "Release Notes"})
    write_record(personal, 12, {**SAMPLE_RECORD, "pid": 12, "sessionId": "aaaa2222-0000", "name": "example-b2"})
    write_record(work, 21, {**SAMPLE_RECORD, "pid": 21, "sessionId": "bbbb1111-0000", "name": "example-b2"})
    write_record(work, 22, {**SAMPLE_RECORD, "pid": 22, "sessionId": "release notes"})
    return list_active_sessions(check_liveness=False)


@pytest.mark.parametrize(
    ("query", "pid"),
    [
        ("personal/example-b2", 12),
        ("work/example-b2", 21),
        ("work/pid:21", 21),
        ("pid:11", 11),
        ("aaaa2222-0000", 12),
        ("bbbb", 21),
        ("release-notes", 11),
        ("  RELEASE\tNotes ", 11),
        ("release notes", 22),  # an exact session id wins over a name
        ("personal/aaaa1", 11),
    ],
)
def test_find_session(profiles: list[ClaudeProfile], query: str, pid: int) -> None:
    sessions = make_sessions(profiles)
    assert find_session(query, sessions=sessions).pid == pid


def test_find_session_reports_ambiguity(profiles: list[ClaudeProfile]) -> None:
    sessions = make_sessions(profiles)
    with pytest.raises(AmbiguousSession) as error:
        find_session("example-b2", sessions=sessions)
    assert sorted(s.pid for s in error.value.candidates) == [12, 21]
    with pytest.raises(AmbiguousSession):
        find_session("aaaa", sessions=sessions)


@pytest.mark.parametrize("query", ["", "nothing", "pid:99", "pid:abc", "work/Release Notes", "nope/example-b2"])
def test_find_session_not_found(profiles: list[ClaudeProfile], query: str) -> None:
    sessions = make_sessions(profiles)
    with pytest.raises(SessionNotFound):
        find_session(query, sessions=sessions)


def test_name_normalisation_matches_claude_code(profiles: list[ClaudeProfile]) -> None:
    personal = config_dir(profiles, "personal")
    write_record(personal, 1, {**SAMPLE_RECORD, "pid": 1, "name": "ｆｕｌｌ\u200bwidth"})
    sessions = list_active_sessions(check_liveness=False)
    assert find_session("fullwidth", sessions=sessions).pid == 1


def test_current_session_outside_claude_code(profiles: list[ClaudeProfile]) -> None:
    assert current_session() is None


def test_current_session_by_pid(
    profiles: list[ClaudeProfile], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, home: Path
) -> None:
    work = config_dir(profiles, "work")
    me = os.getpid()
    write_record(work, me, live_record(me, cwd=PROJECT_B, startedAt=STARTED_AT_MS))
    write_launch_transcript(work, cwd=PROJECT_B, launch_cwd=PROJECT_A)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude-profiles" / "work"))
    monkeypatch.setenv("CLAUDE_PID", str(me))
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", str(tmp_path / "cc-tmp"))
    scratchpad = scratchpad_dir(PROJECT_A, SAMPLE_RECORD["sessionId"], tmpdir=tmp_path / "cc-tmp")
    scratchpad.mkdir(parents=True)

    session = current_session()

    assert session is not None
    assert session.pid == me
    assert session.profile.name == "work"
    assert session.cwd == Path(PROJECT_B)
    assert session.launch_cwd == Path(PROJECT_A)
    assert session.scratchpad_dir_inferred is False
    assert session.scratchpad_dir == scratchpad


def test_current_session_by_socket(profiles: list[ClaudeProfile], monkeypatch: pytest.MonkeyPatch) -> None:
    me = os.getpid()
    write_record(config_dir(profiles, "default"), me, live_record(me))
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", f"/run/user/1000/cc-socks/{me}.sock")
    session = current_session()
    assert session is not None
    assert session.pid == me
    monkeypatch.setenv("CLAUDE_CODE_MESSAGING_SOCKET", "/run/user/1000/cc-socks/1.sock")
    assert current_session() is None


def test_can_receive_messages(profiles: list[ClaudeProfile], tmp_path: Path) -> None:
    socket_file = tmp_path / "fake.sock"
    socket_file.touch()
    personal = config_dir(profiles, "personal")
    write_record(personal, 1, {**SAMPLE_RECORD, "pid": 1, "messagingSocketPath": str(socket_file)})
    write_record(personal, 2, {**SAMPLE_RECORD, "pid": 2, "messagingSocketPath": str(socket_file), "peerProtocol": 2})
    write_record(personal, 3, {**SAMPLE_RECORD, "pid": 3, "messagingSocketPath": str(tmp_path / "missing.sock")})
    assert [s.can_receive_messages for s in list_active_sessions(check_liveness=False)] == [True, False, False]


def test_scratchpad_tmpdir_from_settings_files(profiles: list[ClaudeProfile], tmp_path: Path) -> None:
    personal = config_dir(profiles, "personal")
    gone = dead_pid()
    project = tmp_path / "project"
    (project / ".claude").mkdir(parents=True)
    write_record(personal, gone, {**SAMPLE_RECORD, "pid": gone, "cwd": str(project), "startedAt": STARTED_AT_MS})
    write_launch_transcript(personal, cwd=str(project))
    session_id = SAMPLE_RECORD["sessionId"]

    for name in ("user", "proj"):
        scratchpad_dir(project, session_id, tmpdir=tmp_path / name).mkdir(parents=True)

    (personal / "settings.json").write_text(json.dumps({"env": {"CLAUDE_CODE_TMPDIR": str(tmp_path / "user")}}))
    [session] = list_active_sessions(check_liveness=False)
    assert session.scratchpad_dir_inferred is False
    assert session.scratchpad_dir == scratchpad_dir(project, session_id, tmpdir=tmp_path / "user")

    (project / ".claude" / "settings.json").write_text(
        json.dumps({"env": {"CLAUDE_CODE_TMPDIR": str(tmp_path / "proj")}})
    )
    [session] = list_active_sessions(check_liveness=False)
    assert session.scratchpad_dir == scratchpad_dir(project, session_id, tmpdir=tmp_path / "proj")


def test_scratchpad_follows_the_launch_cwd_after_cd(profiles: list[ClaudeProfile], tmp_path: Path) -> None:
    personal = config_dir(profiles, "personal")
    (personal / "settings.json").write_text(json.dumps({"env": {"CLAUDE_CODE_TMPDIR": str(tmp_path / "cc-tmp")}}))
    write_record(personal, 4242, {**SAMPLE_RECORD, "pid": 4242, "cwd": PROJECT_B, "startedAt": STARTED_AT_MS})
    write_launch_transcript(personal, cwd=PROJECT_B, launch_cwd=PROJECT_A)
    scratchpad_dir(PROJECT_A, SAMPLE_RECORD["sessionId"], tmpdir=tmp_path / "cc-tmp").mkdir(parents=True)

    [session] = list_active_sessions(check_liveness=False)

    assert session.cwd == Path(PROJECT_B)
    assert session.launch_cwd == Path(PROJECT_A)
    assert session.scratchpad_dir_inferred is False
    assert session.scratchpad_dir == scratchpad_dir(PROJECT_A, SAMPLE_RECORD["sessionId"], tmpdir=tmp_path / "cc-tmp")


@pytest.mark.parametrize("earlier_records", [3, 3000])
def test_launch_cwd_of_a_resumed_session_skips_the_earlier_runs(
    profiles: list[ClaudeProfile], tmp_path: Path, earlier_records: int
) -> None:
    # 3000 records make the transcript long enough to be bisected rather than read line by line.
    personal = config_dir(profiles, "personal")
    (personal / "settings.json").write_text(json.dumps({"env": {"CLAUDE_CODE_TMPDIR": str(tmp_path / "cc-tmp")}}))
    write_record(personal, 4242, {**SAMPLE_RECORD, "pid": 4242, "cwd": PROJECT_B, "startedAt": STARTED_AT_MS})
    earlier = [user(f"earlier prompt {n:04d}", minutes=-600 + n / 100, cwd=PROJECT_A) for n in range(earlier_records)]
    write_transcript(
        personal / "projects",
        [*earlier, {"type": "last-prompt", "lastPrompt": "earlier"}, user("resumed", minutes=0.5, cwd=PROJECT_B)],
        cwd=PROJECT_B,
    )
    scratchpad_dir(PROJECT_B, SAMPLE_RECORD["sessionId"], tmpdir=tmp_path / "cc-tmp").mkdir(parents=True)

    [session] = list_active_sessions(check_liveness=False)

    assert session.launch_cwd == Path(PROJECT_B)
    assert session.scratchpad_dir_inferred is False
    assert session.scratchpad_dir == scratchpad_dir(PROJECT_B, SAMPLE_RECORD["sessionId"], tmpdir=tmp_path / "cc-tmp")


@pytest.mark.parametrize("transcript", ["missing", "only-earlier-runs"])
def test_scratchpad_falls_back_to_the_record_cwd(
    profiles: list[ClaudeProfile], tmp_path: Path, transcript: str
) -> None:
    personal = config_dir(profiles, "personal")
    (personal / "settings.json").write_text(json.dumps({"env": {"CLAUDE_CODE_TMPDIR": str(tmp_path / "cc-tmp")}}))
    write_record(personal, 4242, {**SAMPLE_RECORD, "pid": 4242, "cwd": PROJECT_B, "startedAt": STARTED_AT_MS})
    if transcript == "only-earlier-runs":
        write_transcript(personal / "projects", [user("earlier", minutes=-600, cwd=PROJECT_A)], cwd=PROJECT_B)

    [session] = list_active_sessions(check_liveness=False)

    assert session.launch_cwd is None
    assert session.scratchpad_dir_inferred is True
    assert session.scratchpad_dir == scratchpad_dir(PROJECT_B, SAMPLE_RECORD["sessionId"], tmpdir=tmp_path / "cc-tmp")


# Sessions dirs shared between profiles, as claude-code-auth-switch sets up with share_sessions: each profile's
# sessions/ is a symlink to ~/.claude/sessions, and projects/ is shared the same way.

LAYOUTS = ["real", "symlinked", "mixed"]
SHARING = {"real": (), "symlinked": ("personal", "work", "other"), "mixed": ("personal", "work")}


def session_uuid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


@pytest.fixture
def layout_home(home: Path, request: pytest.FixtureRequest) -> Path:
    """``~/.claude`` and the auth-switch profiles personal, work and other, with sessions dirs per ``request.param``."""
    sharing = SHARING[request.param]
    (home / ".claude" / "sessions").mkdir(parents=True)
    (home / ".claude" / "projects").mkdir()
    (home / ".claude" / "auth-switch.yaml").write_text(
        "profiles:\n  personal: {}\n  work: {}\n  other: {}\n", encoding="utf-8"
    )
    for name in ("personal", "work", "other"):
        profile = home / ".claude-profiles" / name
        profile.mkdir(parents=True)
        (profile / "settings.json").write_text("{}", encoding="utf-8")
        (profile / "projects").symlink_to(home / ".claude" / "projects")
        if name in sharing:
            (profile / "sessions").symlink_to(home / ".claude" / "sessions")
        else:
            (profile / "sessions").mkdir()
    return home


def start_session(
    home: Path, owner: str, pid: int, n: int, *, log: bool = True, record: dict[str, Any] | None = None
) -> str:
    """Write the record of a session run by ``owner`` into its sessions dir, and its start log line if ``log``."""
    config = home / ".claude" if owner == "default" else home / ".claude-profiles" / owner
    sid = session_uuid(n)
    fields = {"pid": pid, "sessionId": sid, "name": f"{owner}-session", "startedAt": STARTED_AT_MS}
    write_record(config, pid, {**SAMPLE_RECORD, **(record or {}), **fields})
    if log:
        write_profile_start(
            home / ".claude" / "projects",
            sid,
            str(SAMPLE_RECORD["cwd"]),
            ts=STARTED_AT_MS + 300,
            pid=pid,
            profile=None if owner == "default" else owner,
            config_dir=None if owner == "default" else str(config),
        )
    return sid


@pytest.mark.parametrize("layout_home", LAYOUTS, indirect=True)
def test_every_layout_lists_each_session_once_under_its_owner(layout_home: Path) -> None:
    for n, owner in enumerate(("default", "personal", "work", "other"), start=1):
        start_session(layout_home, owner, 4000 + n, n)

    sessions = list_active_sessions(check_liveness=False)

    assert [s.address for s in sessions] == [
        "default/default-session",
        "personal/personal-session",
        "work/work-session",
        "other/other-session",
    ]
    assert find_session("work-session", sessions=sessions).pid == 4003
    assert find_session("personal/personal-session", sessions=sessions).pid == 4002
    assert [s.pid for s in list_active_sessions(["work"], check_liveness=False)] == [4003]
    assert [s.pid for s in list_active_sessions(["other", "personal"], check_liveness=False)] == [4004, 4002]


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_the_start_log_decides_the_owner_in_a_shared_dir(layout_home: Path) -> None:
    start_session(layout_home, "work", 4242, 1)

    [session] = list_active_sessions(check_liveness=False)

    assert session.profile.name == "work"
    assert session.profile_source == "log"
    assert session.profile_inferred is False
    assert list_active_sessions(["personal", "default"], check_liveness=False) == []


@pytest.mark.parametrize("layout_home", ["mixed"], indirect=True)
def test_a_profile_alone_in_its_dir_needs_no_log(layout_home: Path) -> None:
    start_session(layout_home, "other", 4242, 1, log=False)

    [session] = list_active_sessions(check_liveness=False)

    assert session.profile.name == "other"
    assert session.profile_source == "dir"


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_without_log_or_environ_the_owner_is_inferred(layout_home: Path) -> None:
    start_session(layout_home, "work", dead_pid(), 1, log=False)

    [session] = list_active_sessions(check_liveness=False)
    assert session.profile.name == "default"
    assert session.profile_source == "inferred"
    assert session.profile_inferred is True

    [session] = list_active_sessions(["work"], check_liveness=False)
    assert session.profile.name == "work"
    assert session.profile_inferred is True


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_a_resumed_session_takes_the_newest_start_of_its_own_process(layout_home: Path) -> None:
    sid = start_session(layout_home, "work", 4242, 1, log=False)
    projects = layout_home / ".claude" / "projects"
    cwd = str(SAMPLE_RECORD["cwd"])
    personal = str(layout_home / ".claude-profiles" / "personal")
    # An earlier run under personal, and an older process that had the same pid before it was reused.
    write_profile_start(
        projects, sid, cwd, ts=STARTED_AT_MS - 3_600_000, pid=1111, profile="personal", config_dir=personal
    )
    write_profile_start(
        projects, sid, cwd, ts=STARTED_AT_MS - 60_000, pid=4242, profile="personal", config_dir=personal
    )
    write_profile_start(
        projects,
        sid,
        cwd,
        ts=STARTED_AT_MS + 200,
        pid=4242,
        source="resume",
        profile="work",
        config_dir=str(layout_home / ".claude-profiles" / "work"),
    )

    [session] = list_active_sessions(check_liveness=False)

    assert (session.profile.name, session.profile_source) == ("work", "log")


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_a_log_line_is_read_before_the_transcript_exists(layout_home: Path) -> None:
    start_session(layout_home, "other", 4242, 1)
    assert not any((layout_home / ".claude" / "projects").glob("*/*.jsonl"))

    [session] = list_active_sessions(check_liveness=False)

    assert (session.profile.name, session.profile_source) == ("other", "log")


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_the_start_of_the_process_is_read_before_the_transcript_exists(layout_home: Path) -> None:
    sid = start_session(layout_home, "work", 4242, 1, log=False)
    projects = layout_home / ".claude" / "projects"
    cwd = str(SAMPLE_RECORD["cwd"])
    write_profile_start(projects, sid, cwd, ts=STARTED_AT_MS - 60_000, pid=1111, role="dispatcher")
    write_profile_start(projects, sid, cwd, ts=STARTED_AT_MS + 200, pid=4242, role="worker")
    # A later start of another process of the same session id: newest in the log, but not this process.
    write_profile_start(projects, sid, cwd, ts=STARTED_AT_MS + 9_000, pid=5555, role="reviewer")

    [session] = list_active_sessions(check_liveness=False)

    assert session.transcript_path is None
    assert [s.role for s in session.profile_starts()] == ["dispatcher", "worker", "reviewer"]
    start = session.process_start()
    assert start is not None
    assert (start.pid, start.role) == (4242, "worker")


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_the_start_of_the_process_follows_a_new_session_id(layout_home: Path) -> None:
    sid = start_session(layout_home, "work", 4242, 1)
    projects = layout_home / ".claude" / "projects"
    write_transcript(projects, [user("before the clear")], session_id=sid, cwd=str(SAMPLE_RECORD["cwd"]))
    [session] = list_active_sessions(check_liveness=False)
    assert session.transcript_path is not None

    # /clear: the registry record gets a new session id, the process and its startedAt stay.
    cleared = session_uuid(2)
    write_profile_start(
        projects, cleared, str(SAMPLE_RECORD["cwd"]), ts=STARTED_AT_MS + 60_000, pid=4242, source="clear", role="w"
    )
    after = replace(session, session_id=cleared)

    start = after.process_start()
    assert start is not None
    assert (start.session_id, start.source, start.role) == (cleared, "clear", "w")


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_a_session_without_a_start_log_has_no_starts(layout_home: Path) -> None:
    start_session(layout_home, "work", 4242, 1, log=False)

    [session] = list_active_sessions(check_liveness=False)

    assert session.profile_starts() == []
    assert session.process_start() is None


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_a_log_naming_a_profile_outside_the_dir_is_ignored(layout_home: Path, tmp_path: Path) -> None:
    sid = start_session(layout_home, "work", 4242, 1, log=False)
    write_profile_start(
        layout_home / ".claude" / "projects",
        sid,
        str(SAMPLE_RECORD["cwd"]),
        ts=STARTED_AT_MS + 200,
        pid=4242,
        config_dir=str(tmp_path / "elsewhere"),
    )

    [session] = list_active_sessions(check_liveness=False)

    assert session.profile_source == "inferred"


def run_child(env: dict[str, str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env)


@linux_only
@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_the_process_environment_decides_without_a_log(layout_home: Path) -> None:
    work = layout_home / ".claude-profiles" / "work"
    plain_env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CONFIG_DIR", "FP_CC_AUTH_SWITCH_PROFILE")}
    with run_child({**plain_env, "CLAUDE_CONFIG_DIR": str(work)}) as in_work, run_child(plain_env) as plain:
        try:
            start_session(layout_home, "work", in_work.pid, 1, log=False, record=live_record(in_work.pid))
            start_session(layout_home, "default", plain.pid, 2, log=False, record=live_record(plain.pid))
            sessions = list_active_sessions()
            only_personal = list_active_sessions(["personal"])
        finally:
            in_work.kill()
            plain.kill()

    by_pid = {s.pid: (s.profile.name, s.profile_source) for s in sessions}
    assert by_pid == {in_work.pid: ("work", "environ"), plain.pid: ("default", "environ")}
    assert only_personal == []


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_current_session_in_a_shared_dir_is_the_own_profile(layout_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    me = os.getpid()
    start_session(layout_home, "work", me, 1, log=False, record=live_record(me))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(layout_home / ".claude-profiles" / "work"))
    monkeypatch.setenv("CLAUDE_PID", str(me))

    session = current_session()

    assert session is not None
    assert (session.profile.name, session.profile_source) == ("work", "environ")


def write_claude_json(home: Path, owner: str, content: dict[str, Any] | str) -> None:
    """Write the ``.claude.json`` of ``owner``: ``~/.claude.json`` for default, inside the profile dir otherwise."""
    path = home / ".claude.json" if owner == "default" else home / ".claude-profiles" / owner / ".claude.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


def last_session(*session_ids: str) -> dict[str, Any]:
    return {
        "numStartups": 3,
        "projects": {
            f"/home/user/project-{n}": {"lastSessionId": sid, "lastCost": 0.5} for n, sid in enumerate(session_ids)
        },
    }


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_one_claude_json_naming_the_session_decides(layout_home: Path) -> None:
    sid = start_session(layout_home, "work", dead_pid(), 1, log=False)
    write_claude_json(layout_home, "work", last_session(session_uuid(9), sid))
    write_claude_json(layout_home, "personal", last_session(session_uuid(8)))

    [session] = list_active_sessions(check_liveness=False)

    assert (session.profile.name, session.profile_source) == ("work", "claude_json")
    assert list_active_sessions(["personal"], check_liveness=False) == []


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_the_default_profile_is_found_through_the_claude_json_next_to_its_dir(layout_home: Path) -> None:
    sid = start_session(layout_home, "default", dead_pid(), 1, log=False)
    write_claude_json(layout_home, "default", last_session(sid))
    (layout_home / ".claude" / ".claude.json").write_text(json.dumps(last_session(session_uuid(9))), encoding="utf-8")

    [session] = list_active_sessions(["work", "default"], check_liveness=False)

    assert (session.profile.name, session.profile_source) == ("default", "claude_json")


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_two_claude_jsons_naming_the_session_decide_nothing(layout_home: Path) -> None:
    sid = start_session(layout_home, "work", dead_pid(), 1, log=False)
    write_claude_json(layout_home, "work", last_session(sid))
    write_claude_json(layout_home, "other", last_session(sid))

    [session] = list_active_sessions(check_liveness=False)

    assert (session.profile.name, session.profile_source) == ("default", "inferred")


@pytest.mark.parametrize("broken", ['{"projects": {"/x": {"lastSess', "[1, 2]", '{"projects": [1]}', ""])
@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_a_broken_or_missing_claude_json_is_no_data(layout_home: Path, broken: str) -> None:
    sid = start_session(layout_home, "work", dead_pid(), 1, log=False)
    write_claude_json(layout_home, "personal", broken)
    write_claude_json(layout_home, "work", last_session(sid))  # "other" and "default" have none

    [session] = list_active_sessions(check_liveness=False)
    assert (session.profile.name, session.profile_source) == ("work", "claude_json")

    write_claude_json(layout_home, "work", broken)
    [session] = list_active_sessions(check_liveness=False)
    assert session.profile_source == "inferred"


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_the_start_log_wins_over_claude_json(layout_home: Path) -> None:
    sid = start_session(layout_home, "personal", 4242, 1)
    write_claude_json(layout_home, "work", last_session(sid))

    [session] = list_active_sessions(check_liveness=False)

    assert (session.profile.name, session.profile_source) == ("personal", "log")


@linux_only
@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_the_process_environment_wins_over_claude_json(layout_home: Path) -> None:
    work = layout_home / ".claude-profiles" / "work"
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_CONFIG_DIR", "FP_CC_AUTH_SWITCH_PROFILE")}
    with run_child({**env, "CLAUDE_CONFIG_DIR": str(work)}) as child:
        try:
            sid = start_session(layout_home, "work", child.pid, 1, log=False, record=live_record(child.pid))
            write_claude_json(layout_home, "personal", last_session(sid))
            [session] = list_active_sessions()
        finally:
            child.kill()

    assert (session.profile.name, session.profile_source) == ("work", "environ")


@pytest.mark.parametrize("layout_home", ["symlinked"], indirect=True)
def test_each_claude_json_is_parsed_at_most_once_per_listing(
    layout_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cc_blackbox.sessions import claude_json

    read = claude_json._read_last_session_ids
    calls: list[Path] = []

    def counting(path: Path) -> frozenset[str]:
        calls.append(path)
        return read(path)

    monkeypatch.setattr(claude_json, "_read_last_session_ids", counting)
    first = start_session(layout_home, "work", 4001, 1, log=False)
    second = start_session(layout_home, "other", 4002, 2, log=False)
    write_claude_json(layout_home, "work", last_session(first))
    write_claude_json(layout_home, "other", last_session(second))
    start_session(layout_home, "personal", 4003, 3)  # decided by its log

    sessions = list_active_sessions(check_liveness=False)

    assert [(s.profile.name, s.profile_source) for s in sessions] == [
        ("personal", "log"),
        ("work", "claude_json"),
        ("other", "claude_json"),
    ]
    assert sorted(calls) == sorted(set(calls))
    assert len(calls) == 4  # default, personal, work and other, each once

    calls.clear()
    list_active_sessions(["personal"], check_liveness=False)
    assert len(calls) == 4  # a new call reads the files again

    calls.clear()
    (layout_home / ".claude-profiles" / "work" / "sessions" / "4001.json").unlink()
    (layout_home / ".claude-profiles" / "work" / "sessions" / "4002.json").unlink()
    list_active_sessions(check_liveness=False)
    assert calls == []  # the log decided, so no .claude.json was read


def write_context_transcript(config: Path, *, used: int, model: str = "claude-opus-5") -> None:
    usage = {"input_tokens": used - 1000, "cache_read_input_tokens": 1000, "output_tokens": 50}
    records = [
        envelope("attachment", minutes=-0.005 / 60, attachment={"type": "hook_success"}),
        user("first prompt", minutes=1),
        assistant([text("an answer")], minutes=2, model=model, usage=usage),
    ]
    write_transcript(config / "projects", records)


@linux_only
def test_the_process_environment_can_disable_the_1m_context_window(profiles: list[ClaudeProfile]) -> None:
    personal = config_dir(profiles, "personal")
    write_context_transcript(personal, used=50_000)
    env = {**os.environ, "CLAUDE_CODE_DISABLE_1M_CONTEXT": "1"}
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env) as child:
        try:
            write_record(personal, child.pid, live_record(child.pid, startedAt=STARTED_AT_MS))
            [session] = list_active_sessions()
        finally:
            child.kill()

    window = session.context_window
    assert window is not None
    assert (window.size, window.size_source, window.used, window.percent) == (200_000, "env_disable_1m", 50_000, 25)
    assert session.transcript is not None and session.transcript.context_window is not None
    assert session.transcript.context_window.size == 1_000_000


def test_settings_can_disable_the_1m_context_window_unless_the_fill_proves_it(profiles: list[ClaudeProfile]) -> None:
    personal = config_dir(profiles, "personal")
    (personal / "settings.json").write_text(json.dumps({"env": {"CLAUDE_CODE_DISABLE_1M_CONTEXT": "true"}}))
    write_record(personal, 4242, {**SAMPLE_RECORD, "pid": 4242, "startedAt": STARTED_AT_MS})

    write_context_transcript(personal, used=150_000)
    [session] = list_active_sessions(check_liveness=False)
    assert session.context_window is not None
    assert (session.context_window.size_source, session.context_window.percent) == ("env_disable_1m", 75)

    # A fill above 200k shows that the 1M window is in use after all.
    write_context_transcript(personal, used=250_000)
    [session] = list_active_sessions(check_liveness=False)
    assert session.context_window is not None
    assert (session.context_window.size, session.context_window.size_source) == (1_000_000, "model_table")


def test_a_session_without_a_response_has_no_context_window(profiles: list[ClaudeProfile]) -> None:
    personal = config_dir(profiles, "personal")
    write_record(personal, 4242, {**SAMPLE_RECORD, "pid": 4242, "startedAt": STARTED_AT_MS})
    write_launch_transcript(personal)
    [session] = list_active_sessions(check_liveness=False)
    assert session.context_window is None
