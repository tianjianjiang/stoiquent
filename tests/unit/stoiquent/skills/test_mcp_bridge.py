from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from stoiquent.skills.mcp_bridge import MCPBridge, _mcp_tool_to_openai, _reap_pgroup
from stoiquent.skills.models import MCPServerDef

ECHO_SERVER = str(
    Path(__file__).resolve().parents[3] / "fixtures" / "mcp_servers" / "echo_server.py"
)


@pytest.fixture(autouse=True)
def _reset_pgrep_warning_flag():
    # Module-global one-shot flag persists across the interpreter; resetting
    # per test avoids cross-test coupling where the first test that
    # exercises a pgrep-unusable path silences warnings for all later tests.
    import stoiquent.skills.mcp_bridge as bridge_mod
    bridge_mod._pgrep_unusable_warned = False
    yield
    bridge_mod._pgrep_unusable_warned = False


@dataclass
class FakeMCPTool:
    """Mimics the MCP SDK tool object shape without importing MCP types."""
    name: str
    description: str | None = ""
    inputSchema: dict[str, Any] | None = field(
        default_factory=lambda: {"type": "object", "properties": {"message": {"type": "string"}}}
    )


def test_mcp_tool_to_openai_format() -> None:
    tool = FakeMCPTool("echo", "Echo back a message")
    result = _mcp_tool_to_openai(tool, "srv_1")
    assert result["type"] == "function"
    assert result["function"]["name"] == "echo"
    assert result["function"]["description"] == "Echo back a message"
    assert result["_mcp_server_id"] == "srv_1"


def test_mcp_tool_to_openai_with_empty_description() -> None:
    tool = FakeMCPTool("echo")
    tool.description = None
    result = _mcp_tool_to_openai(tool, "srv_1")
    assert result["function"]["description"] == ""


def test_mcp_tool_to_openai_with_no_schema() -> None:
    tool = FakeMCPTool("echo")
    tool.inputSchema = None
    result = _mcp_tool_to_openai(tool, "srv_1")
    assert result["function"]["parameters"] == {"type": "object", "properties": {}}


@pytest.mark.asyncio
async def test_bridge_starts_empty() -> None:
    bridge = MCPBridge()
    assert bridge.server_ids == []
    assert bridge.get_tools() == []
    assert bridge.find_server_for_tool("anything") is None


@pytest.mark.asyncio
async def test_bridge_stop_nonexistent_server() -> None:
    bridge = MCPBridge()
    await bridge.stop_server("nonexistent")


@pytest.mark.asyncio
async def test_bridge_call_tool_unknown_server() -> None:
    bridge = MCPBridge()
    result = await bridge.call_tool("nonexistent", "echo", {"message": "hi"})
    assert "not found" in result


@pytest.mark.asyncio
async def test_bridge_start_and_stop_real_server() -> None:
    """Integration-style test using the real echo MCP server."""
    bridge = MCPBridge()
    server_def = MCPServerDef(
        command=sys.executable,
        args=[ECHO_SERVER],
    )
    server_id = await bridge.start_server(server_def)

    assert server_id in bridge.server_ids
    tools = bridge.get_tools(server_id)
    assert len(tools) >= 1
    tool_names = [t["function"]["name"] for t in tools]
    assert "echo" in tool_names

    await bridge.stop_server(server_id)
    assert server_id not in bridge.server_ids


@pytest.mark.asyncio
async def test_bridge_call_tool_evicts_dead_server(monkeypatch) -> None:
    """When the MCP session dies mid-call, the bridge must evict the dead
    server and surface a typed error string. Becomes load-bearing under E2's
    aggressive reap: a subprocess could be SIGKILLed mid-call."""
    bridge = MCPBridge()
    sid = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )

    async def _broken_call_tool(*_args, **_kwargs):
        raise BrokenPipeError("simulated dead server")

    monkeypatch.setattr(bridge._servers[sid].session, "call_tool", _broken_call_tool)

    owner = bridge._servers[sid].owner
    result = await bridge.call_tool(sid, "echo", {"message": "hi"})
    assert "no longer available" in result
    assert sid not in bridge.server_ids, "dead server must be evicted from registry"
    await asyncio.wait_for(owner, timeout=10)


@pytest.mark.asyncio
async def test_bridge_call_tool_keeps_live_server_on_generic_error(monkeypatch) -> None:
    """Inverse of the dead-server eviction contract: generic tool errors
    (schema validation, bad arguments, etc.) must NOT evict the server —
    a single bad call shouldn't kill an otherwise-healthy connection."""
    bridge = MCPBridge()
    sid = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )

    async def _failing_call_tool(*_args, **_kwargs):
        raise ValueError("bad arguments")

    monkeypatch.setattr(bridge._servers[sid].session, "call_tool", _failing_call_tool)

    result = await bridge.call_tool(sid, "echo", {"message": "hi"})
    assert "failed" in result
    assert sid in bridge.server_ids, "live server must NOT be evicted on generic tool errors"

    await bridge.stop_all()


@pytest.mark.asyncio
async def test_bridge_call_tool_real_server() -> None:
    """Call a tool on the real echo MCP server."""
    bridge = MCPBridge()
    server_def = MCPServerDef(
        command=sys.executable,
        args=[ECHO_SERVER],
    )
    server_id = await bridge.start_server(server_def)

    result = await bridge.call_tool(server_id, "echo", {"message": "hello"})
    assert "Echo: hello" in result

    await bridge.stop_all()
    assert bridge.server_ids == []


@pytest.mark.asyncio
async def test_bridge_find_server_for_tool() -> None:
    bridge = MCPBridge()
    server_def = MCPServerDef(
        command=sys.executable,
        args=[ECHO_SERVER],
    )
    server_id = await bridge.start_server(server_def)

    found = bridge.find_server_for_tool("echo")
    assert found == server_id

    assert bridge.find_server_for_tool("nonexistent") is None

    await bridge.stop_all()


@pytest.mark.asyncio
async def test_bridge_stop_all() -> None:
    bridge = MCPBridge()
    server_def = MCPServerDef(
        command=sys.executable,
        args=[ECHO_SERVER],
    )
    await bridge.start_server(server_def)
    await bridge.start_server(server_def)
    assert len(bridge.server_ids) == 2

    await bridge.stop_all()
    assert bridge.server_ids == []


@pytest.mark.asyncio
async def test_bridge_get_tools_all_servers() -> None:
    bridge = MCPBridge()
    server_def = MCPServerDef(
        command=sys.executable,
        args=[ECHO_SERVER],
    )
    await bridge.start_server(server_def)

    all_tools = bridge.get_tools()
    assert len(all_tools) >= 2
    names = {t["function"]["name"] for t in all_tools}
    assert "echo" in names
    assert "add" in names

    await bridge.stop_all()


@pytest.mark.asyncio
async def test_bridge_start_server_failure() -> None:
    bridge = MCPBridge()
    server_def = MCPServerDef(
        command="/nonexistent/binary",
        args=[],
    )
    with pytest.raises(FileNotFoundError):
        await asyncio.wait_for(bridge.start_server(server_def), timeout=10)
    assert bridge.server_ids == []


@pytest.mark.asyncio
async def test_reap_pgroup_returns_true_when_pid_already_gone() -> None:
    # Spawn-then-wait gives a guaranteed-exited PID without signalling init,
    # which would be unsafe under root (e.g., container dev/CI environments).
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert await _reap_pgroup(proc.pid, timeout=0.05) is True


@pytest.mark.asyncio
async def test_reap_pgroup_refuses_to_signal_sentinel_pids() -> None:
    # Guards against `_direct_children()` ever leaking 0/1 into `pids`,
    # which would otherwise SIGKILL our own process group / init.
    assert await _reap_pgroup(0, timeout=0.05) is True
    assert await _reap_pgroup(1, timeout=0.05) is True


@pytest.mark.asyncio
async def test_reap_pgroup_force_kills_runaway_subprocess() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        result = await _reap_pgroup(proc.pid, timeout=0.2)
        assert result is False, "SIGKILL fallback should have fired"
        proc.wait(timeout=2.0)
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:  # pragma: no cover
            proc.kill()
            proc.wait()


@pytest.mark.asyncio
async def test_reap_pgroup_uses_kill_when_not_session_leader() -> None:
    # Spawn without start_new_session so child shares parent's pgid;
    # _reap_pgroup must detect pgid != pid and use os.kill, not os.killpg
    # (which would target the test runner's group).
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
    )
    assert os.getpgid(proc.pid) != proc.pid, "child unexpectedly is its own session leader"
    try:
        result = await _reap_pgroup(proc.pid, timeout=0.2)
        assert result is False
        proc.wait(timeout=2.0)
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:  # pragma: no cover
            proc.kill()
            proc.wait()


def test_direct_children_handles_no_matches(monkeypatch) -> None:
    # pgrep returns rc=1 with empty stdout when there are no children.
    import stoiquent.skills.mcp_bridge as bridge_mod
    import types

    def _fake_run(*_args, **_kwargs):
        return types.SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(bridge_mod.subprocess, "run", _fake_run)
    assert bridge_mod._direct_children() == set()


def test_direct_children_parses_pgrep_output(monkeypatch) -> None:
    import stoiquent.skills.mcp_bridge as bridge_mod
    import types

    def _fake_run(*_args, **_kwargs):
        return types.SimpleNamespace(returncode=0, stdout="123\n456\n", stderr="")

    monkeypatch.setattr(bridge_mod.subprocess, "run", _fake_run)
    assert bridge_mod._direct_children() == {123, 456}


def _session_raising_on_exit(error: BaseException) -> type:
    import stoiquent.skills.mcp_bridge as bridge_mod

    class _Session(bridge_mod.ClientSession):
        async def __aexit__(self, *exc_info):
            await super().__aexit__(*exc_info)
            raise error

    return _Session


@pytest.mark.asyncio
async def test_stop_server_logs_session_exit_failure_at_error(monkeypatch, caplog) -> None:
    import stoiquent.skills.mcp_bridge as bridge_mod

    monkeypatch.setattr(
        bridge_mod,
        "ClientSession",
        _session_raising_on_exit(RuntimeError("simulated session exit failure")),
    )
    bridge = MCPBridge()
    sid = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )

    reap_calls: list[int] = []
    real_reap = bridge_mod._reap_pgroup

    async def _counting_reap(pid: int, timeout: float = 5.0) -> bool:
        reap_calls.append(pid)
        return await real_reap(pid, timeout)

    monkeypatch.setattr(bridge_mod, "_reap_pgroup", _counting_reap)

    with caplog.at_level("ERROR", logger="stoiquent.skills.mcp_bridge"):
        await bridge.stop_server(sid)
    assert any(
        "cleanup failed" in r.message and r.levelname == "ERROR"
        for r in caplog.records
    ), f"expected ERROR log; got {[(r.levelname, r.message) for r in caplog.records]}"
    assert reap_calls, "reap loop did not run after the session exit raised"
    assert bridge.server_ids == []


@pytest.mark.asyncio
async def test_stop_server_logs_session_exit_cancelled_at_debug(monkeypatch, caplog) -> None:
    import stoiquent.skills.mcp_bridge as bridge_mod

    monkeypatch.setattr(
        bridge_mod, "ClientSession", _session_raising_on_exit(asyncio.CancelledError())
    )
    bridge = MCPBridge()
    sid = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )
    with caplog.at_level("DEBUG", logger="stoiquent.skills.mcp_bridge"):
        await bridge.stop_server(sid)
    assert any(
        "owner task ended by cancellation" in r.message and r.levelname == "DEBUG"
        for r in caplog.records
    )
    assert not any(r.levelname == "ERROR" for r in caplog.records)
    assert bridge.server_ids == []


@pytest.mark.asyncio
async def test_stop_server_logs_when_reap_raises(monkeypatch, caplog) -> None:
    import stoiquent.skills.mcp_bridge as bridge_mod

    bridge = MCPBridge()
    sid = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )

    async def _boom(_pid: int, timeout: float = 5.0) -> bool:
        raise RuntimeError("simulated reap failure")

    monkeypatch.setattr(bridge_mod, "_reap_pgroup", _boom)
    with caplog.at_level("ERROR", logger="stoiquent.skills.mcp_bridge"):
        await bridge.stop_server(sid)
    # Reap exception should be logged with server context, not propagated.
    assert any("MCPBridge reap raised" in r.message for r in caplog.records)
    assert bridge.server_ids == []


def _count_open_fds() -> int:
    """POSIX-only open-FD count for the current process; -1 if unsupported."""
    pid = os.getpid()
    for path in (f"/proc/{pid}/fd", "/dev/fd"):
        try:
            return len(os.listdir(path))
        except (FileNotFoundError, OSError):
            continue
    return -1  # pragma: no cover


@pytest.mark.asyncio
async def test_bridge_start_stop_tight_loop_no_subprocess_or_fd_leak() -> None:
    """E2 acceptance: 100 start/stop cycles leak no subprocesses or FDs.

    Targets the de-flake plan's 'MCP subprocess stdio race on
    teardown-vs-next-start' root cause; if FDs/processes leak, a
    session-scoped event loop carries dirty state into the next test."""
    server_def = MCPServerDef(command=sys.executable, args=[ECHO_SERVER])

    # Warm up once so first-iteration imports/caches don't skew FD count.
    warmup = MCPBridge()
    await warmup.start_server(server_def)
    await warmup.stop_all()

    initial_fd_count = _count_open_fds()
    if initial_fd_count < 0:  # pragma: no cover
        pytest.skip("FD introspection unavailable on this platform")
    leaked_pids: list[int] = []

    for _ in range(100):
        bridge = MCPBridge()
        sid = await bridge.start_server(server_def)
        tracked = bridge._servers[sid].pids
        # Loud failure if PID tracking ever silently degrades to set();
        # otherwise the leak-detection assertion would vacuously pass.
        assert tracked, "bridge did not capture spawned PIDs; reap path unverifiable"
        await bridge.stop_all()
        for pid in tracked:
            try:
                os.kill(pid, 0)
            except (ProcessLookupError, PermissionError):
                # ProcessLookupError = gone; PermissionError = PID recycled
                # to another UID's process (not our leak).
                continue
            leaked_pids.append(pid)

    assert leaked_pids == [], f"Subprocess leak across 100 cycles: {leaked_pids}"

    final_fd_count = _count_open_fds()
    # Allow small fluctuation (logging handlers, etc.); guard against O(N) leak.
    assert final_fd_count - initial_fd_count < 10, (
        f"FD leak across 100 cycles: {initial_fd_count} -> {final_fd_count}"
    )


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _gate_session_initialize(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    import stoiquent.skills.mcp_bridge as bridge_mod

    entered = asyncio.Event()
    gate = asyncio.Event()

    class _GatedSession(bridge_mod.ClientSession):
        async def initialize(self):
            entered.set()
            await gate.wait()
            return await super().initialize()

    monkeypatch.setattr(bridge_mod, "ClientSession", _GatedSession)
    return entered, gate


def _bridge_errors(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "ERROR" and r.name == "stoiquent.skills.mcp_bridge"
    ]


@pytest.mark.asyncio
async def test_stop_server_from_another_task_closes_cleanly(caplog) -> None:
    bridge = MCPBridge()
    sid = await asyncio.create_task(
        bridge.start_server(MCPServerDef(command=sys.executable, args=[ECHO_SERVER]))
    )
    server_pids = bridge._servers[sid].pids
    assert server_pids
    with caplog.at_level("DEBUG", logger="stoiquent.skills.mcp_bridge"):
        await asyncio.create_task(bridge.stop_server(sid))
    assert bridge.server_ids == []
    assert _bridge_errors(caplog) == []
    assert not any(_pid_alive(pid) for pid in server_pids)


@pytest.mark.asyncio
async def test_call_tool_from_another_task_evicts_dead_server_cleanly(
    monkeypatch, caplog
) -> None:
    bridge = MCPBridge()
    sid = await asyncio.create_task(
        bridge.start_server(MCPServerDef(command=sys.executable, args=[ECHO_SERVER]))
    )

    async def _broken_call_tool(*_args, **_kwargs):
        raise BrokenPipeError("simulated dead server")

    monkeypatch.setattr(bridge._servers[sid].session, "call_tool", _broken_call_tool)
    server_pids = bridge._servers[sid].pids
    owner = bridge._servers[sid].owner
    assert server_pids
    with caplog.at_level("DEBUG", logger="stoiquent.skills.mcp_bridge"):
        result = await asyncio.create_task(
            bridge.call_tool(sid, "echo", {"message": "hi"})
        )
        await asyncio.wait_for(owner, timeout=10)
    assert "no longer available" in result
    assert bridge.server_ids == []
    assert not any(_pid_alive(pid) for pid in server_pids)
    assert [m for m in _bridge_errors(caplog) if "appears dead" not in m] == []


@pytest.mark.asyncio
async def test_evicting_one_server_keeps_the_other_usable(monkeypatch) -> None:
    bridge = MCPBridge()
    first = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )
    second = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )
    try:
        async def _broken_call_tool(*_args, **_kwargs):
            raise BrokenPipeError("simulated dead server")

        monkeypatch.setattr(
            bridge._servers[first].session, "call_tool", _broken_call_tool
        )
        assert "no longer available" in await bridge.call_tool(
            first, "echo", {"message": "a"}
        )
        assert await bridge.call_tool(second, "echo", {"message": "still here"}) == (
            "Echo: still here"
        )
    finally:
        await bridge.stop_all()


@pytest.mark.asyncio
async def test_stop_server_reraises_caller_cancellation_and_still_closes() -> None:
    bridge = MCPBridge()
    sid = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )
    owner = bridge._servers[sid].owner
    server_pids = bridge._servers[sid].pids
    assert server_pids
    stopping = asyncio.create_task(bridge.stop_server(sid))
    await asyncio.sleep(0)
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    await asyncio.wait_for(owner, timeout=10)
    assert bridge.server_ids == []
    assert not any(_pid_alive(pid) for pid in server_pids)


@pytest.mark.asyncio
async def test_cancelled_start_server_leaves_no_owner_or_subprocess(
    monkeypatch,
) -> None:
    import stoiquent.skills.mcp_bridge as bridge_mod

    entered, gate = _gate_session_initialize(monkeypatch)
    children_before = bridge_mod._direct_children()
    bridge = MCPBridge()
    starting = asyncio.create_task(
        bridge.start_server(MCPServerDef(command=sys.executable, args=[ECHO_SERVER]))
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        owners = list(bridge._owners)
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting
        await asyncio.wait_for(
            asyncio.gather(*owners, return_exceptions=True), timeout=10
        )
        assert bridge._owners == {}
        assert bridge.server_ids == []
        assert bridge_mod._direct_children() - children_before == set()
    finally:
        gate.set()
        starting.cancel()
        await asyncio.gather(starting, return_exceptions=True)
        await asyncio.wait_for(bridge.stop_all(), timeout=10)


@pytest.mark.asyncio
async def test_stop_all_waits_for_evicted_server_owner(monkeypatch) -> None:
    bridge = MCPBridge()
    sid = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )
    server_pids = bridge._servers[sid].pids
    assert server_pids

    async def _broken_call_tool(*_args, **_kwargs):
        raise BrokenPipeError("simulated dead server")

    monkeypatch.setattr(bridge._servers[sid].session, "call_tool", _broken_call_tool)
    await bridge.call_tool(sid, "echo", {"message": "hi"})
    await asyncio.wait_for(bridge.stop_all(), timeout=10)
    assert bridge._owners == {}
    assert not any(_pid_alive(pid) for pid in server_pids)


@pytest.mark.asyncio
async def test_evicting_dead_server_spares_child_started_during_startup(
    monkeypatch,
) -> None:
    import stoiquent.skills.mcp_bridge as bridge_mod

    sandbox_jobs: list[asyncio.subprocess.Process] = []

    class _SessionWithConcurrentSandboxJob(bridge_mod.ClientSession):
        async def initialize(self):
            sandbox_jobs.append(await asyncio.create_subprocess_exec("sleep", "60"))
            return await super().initialize()

    monkeypatch.setattr(bridge_mod, "ClientSession", _SessionWithConcurrentSandboxJob)
    bridge = MCPBridge()
    try:
        sid = await asyncio.wait_for(
            bridge.start_server(
                MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
            ),
            timeout=10,
        )
        server_pids = bridge._servers[sid].pids
        assert server_pids

        async def _broken_call_tool(*_args, **_kwargs):
            raise BrokenPipeError("simulated dead server")

        monkeypatch.setattr(
            bridge._servers[sid].session, "call_tool", _broken_call_tool
        )
        await bridge.call_tool(sid, "echo", {"message": "hi"})
        await asyncio.wait_for(bridge.stop_all(), timeout=15)
        assert not any(_pid_alive(pid) for pid in server_pids)
        assert [job.returncode for job in sandbox_jobs] == [None]
        assert _pid_alive(sandbox_jobs[0].pid)
    finally:
        await asyncio.wait_for(bridge.stop_all(), timeout=15)
        for job in sandbox_jobs:
            if job.returncode is None:
                job.kill()
            await job.wait()


@pytest.mark.asyncio
async def test_start_server_raises_when_pid_scan_fails(monkeypatch) -> None:
    import stoiquent.skills.mcp_bridge as bridge_mod

    def _denied() -> set[int]:
        raise PermissionError("simulated pgrep denial")

    monkeypatch.setattr(bridge_mod, "_direct_children", _denied)
    bridge = MCPBridge()
    with pytest.raises(PermissionError):
        await asyncio.wait_for(
            bridge.start_server(
                MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
            ),
            timeout=10,
        )
    assert bridge.server_ids == []


@pytest.mark.asyncio
async def test_call_tool_evicts_server_whose_process_died() -> None:
    bridge = MCPBridge()
    sid = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )
    owner = bridge._servers[sid].owner
    server_pids = bridge._servers[sid].pids
    for pid in server_pids:
        os.kill(pid, 9)
    result = await asyncio.wait_for(
        bridge.call_tool(sid, "echo", {"message": "hi"}), timeout=10
    )
    assert "no longer available" in result
    assert bridge.server_ids == []
    await asyncio.wait_for(owner, timeout=10)


@pytest.mark.asyncio
async def test_call_tool_keeps_server_on_non_connection_mcp_error(monkeypatch) -> None:
    from mcp.shared.exceptions import McpError
    from mcp.types import INTERNAL_ERROR, ErrorData

    bridge = MCPBridge()
    sid = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )
    try:
        async def _tool_error(*_args, **_kwargs):
            raise McpError(ErrorData(code=INTERNAL_ERROR, message="tool blew up"))

        monkeypatch.setattr(bridge._servers[sid].session, "call_tool", _tool_error)
        result = await bridge.call_tool(sid, "echo", {"message": "hi"})
        assert "failed" in result
        assert bridge.server_ids == [sid]
    finally:
        await bridge.stop_all()


@pytest.mark.asyncio
async def test_start_server_fails_cleanly_when_second_pid_scan_fails(monkeypatch) -> None:
    import stoiquent.skills.mcp_bridge as bridge_mod

    real_scan = bridge_mod._direct_children
    children_before = real_scan()
    scans: list[int] = []

    def _fail_second_scan() -> set[int]:
        scans.append(1)
        if len(scans) == 2:
            raise PermissionError("simulated pgrep denial after spawn")
        return real_scan()

    monkeypatch.setattr(bridge_mod, "_direct_children", _fail_second_scan)
    bridge = MCPBridge()
    with pytest.raises(Exception) as raised:
        await asyncio.wait_for(
            bridge.start_server(
                MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
            ),
            timeout=10,
        )
    assert isinstance(raised.value, PermissionError)
    await asyncio.wait_for(
        asyncio.gather(*bridge._owners, return_exceptions=True), timeout=10
    )
    assert bridge.server_ids == []
    assert real_scan() - children_before == set()


@pytest.mark.asyncio
async def test_stop_all_cancels_a_server_stuck_starting(monkeypatch) -> None:
    import stoiquent.skills.mcp_bridge as bridge_mod

    entered, gate = _gate_session_initialize(monkeypatch)
    children_before = bridge_mod._direct_children()
    bridge = MCPBridge()
    starting = asyncio.create_task(
        bridge.start_server(MCPServerDef(command=sys.executable, args=[ECHO_SERVER]))
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        await asyncio.wait_for(bridge.stop_all(), timeout=10)
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(starting, timeout=10)
        assert bridge._owners == {}
        assert bridge.server_ids == []
    finally:
        gate.set()
        starting.cancel()
        await asyncio.gather(starting, return_exceptions=True)
        await asyncio.wait_for(bridge.stop_all(), timeout=10)
    assert bridge_mod._direct_children() - children_before == set()


@pytest.mark.asyncio
async def test_start_server_reports_plain_error_for_server_that_exits() -> None:
    from mcp.shared.exceptions import McpError

    bridge = MCPBridge()
    with pytest.raises(McpError):
        await asyncio.wait_for(
            bridge.start_server(
                MCPServerDef(command=sys.executable, args=["-c", "import sys; sys.exit(0)"])
            ),
            timeout=10,
        )
    assert bridge.server_ids == []


@pytest.mark.asyncio
async def test_stop_all_before_owner_runs_does_not_strand_start_server() -> None:
    bridge = MCPBridge()
    starting = asyncio.create_task(
        bridge.start_server(MCPServerDef(command=sys.executable, args=[ECHO_SERVER]))
    )
    await asyncio.sleep(0)
    await asyncio.wait_for(bridge.stop_all(), timeout=10)
    with pytest.raises(RuntimeError):
        await asyncio.wait_for(starting, timeout=10)
    assert bridge._owners == {}
    assert bridge.server_ids == []


@pytest.mark.asyncio
async def test_call_tool_keeps_server_on_application_error_with_code_32000(
    monkeypatch,
) -> None:
    from mcp.shared.exceptions import McpError
    from mcp.types import CONNECTION_CLOSED, ErrorData

    bridge = MCPBridge()
    sid = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )
    try:
        async def _server_error(*_args, **_kwargs):
            raise McpError(ErrorData(code=CONNECTION_CLOSED, message="quota exceeded"))

        monkeypatch.setattr(bridge._servers[sid].session, "call_tool", _server_error)
        result = await bridge.call_tool(sid, "echo", {"message": "hi"})
        assert "failed" in result
        assert bridge.server_ids == [sid]
    finally:
        await asyncio.wait_for(bridge.stop_all(), timeout=10)


@pytest.mark.asyncio
async def test_cancelled_stop_all_still_closes_every_server() -> None:
    bridge = MCPBridge()
    first = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )
    second = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )
    server_pids = bridge._servers[first].pids | bridge._servers[second].pids
    owners = list(bridge._owners)
    assert len(server_pids) >= 2
    stopping = asyncio.create_task(bridge.stop_all())
    await asyncio.sleep(0)
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    await asyncio.wait(owners, timeout=10)
    still_alive = [pid for pid in server_pids if _pid_alive(pid)]
    await asyncio.wait_for(bridge.stop_all(), timeout=10)
    assert still_alive == []
    assert bridge.server_ids == []


REJECTS_INITIALIZE_AND_IGNORES_EOF = """
import json, sys, time
request = json.loads(sys.stdin.readline())
print(json.dumps({
    "jsonrpc": "2.0",
    "id": request["id"],
    "error": {"code": -32603, "message": "bad init"},
}), flush=True)
time.sleep(30)
"""


async def _start_until_failed_startup_is_closing(
    monkeypatch, bridge: MCPBridge
) -> asyncio.Task[str]:
    import stoiquent.skills.mcp_bridge as bridge_mod

    closing = asyncio.Event()

    class _Session(bridge_mod.ClientSession):
        async def __aexit__(self, *exc_info):
            try:
                return await super().__aexit__(*exc_info)
            finally:
                closing.set()

    monkeypatch.setattr(bridge_mod, "ClientSession", _Session)
    starting = asyncio.create_task(
        bridge.start_server(
            MCPServerDef(
                command=sys.executable, args=["-c", REJECTS_INITIALIZE_AND_IGNORES_EOF]
            )
        )
    )
    await asyncio.wait_for(closing.wait(), timeout=10)
    await asyncio.sleep(0.1)
    return starting


@pytest.mark.asyncio
async def test_stop_all_during_failed_startup_teardown_keeps_the_real_error(
    monkeypatch,
) -> None:
    from mcp.shared.exceptions import McpError

    import stoiquent.skills.mcp_bridge as bridge_mod

    children_before = bridge_mod._direct_children()
    bridge = MCPBridge()
    starting = await _start_until_failed_startup_is_closing(monkeypatch, bridge)
    await asyncio.wait_for(bridge.stop_all(), timeout=10)
    with pytest.raises(McpError, match="bad init"):
        await asyncio.wait_for(starting, timeout=10)
    assert bridge._owners == {}
    assert bridge_mod._direct_children() - children_before == set()


@pytest.mark.asyncio
async def test_cancelled_start_during_failed_startup_teardown_kills_the_subprocess(
    monkeypatch,
) -> None:
    import stoiquent.skills.mcp_bridge as bridge_mod

    children_before = bridge_mod._direct_children()
    bridge = MCPBridge()
    starting = await _start_until_failed_startup_is_closing(monkeypatch, bridge)
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    await asyncio.wait_for(bridge.stop_all(), timeout=10)
    assert bridge._owners == {}
    assert bridge_mod._direct_children() - children_before == set()


@pytest.mark.asyncio
async def test_dead_server_log_names_the_exception_type(monkeypatch, caplog) -> None:
    import anyio

    bridge = MCPBridge()
    sid = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )

    async def _closed(*_args, **_kwargs):
        raise anyio.ClosedResourceError

    monkeypatch.setattr(bridge._servers[sid].session, "call_tool", _closed)
    with caplog.at_level("ERROR", logger="stoiquent.skills.mcp_bridge"):
        await bridge.call_tool(sid, "echo", {"message": "hi"})
    await asyncio.wait_for(bridge.stop_all(), timeout=10)
    assert any("ClosedResourceError" in message for message in _bridge_errors(caplog))


@pytest.mark.asyncio
async def test_start_server_cancelled_as_startup_succeeds_closes_the_server() -> None:
    bridge = MCPBridge()
    starting = asyncio.create_task(
        bridge.start_server(MCPServerDef(command=sys.executable, args=[ECHO_SERVER]))
    )
    async with asyncio.timeout(10):
        while not bridge._servers:
            await asyncio.sleep(0)
    server_pids = next(iter(bridge._servers.values())).pids
    owners = list(bridge._owners)
    assert server_pids
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting
    _, still_running = await asyncio.wait(owners, timeout=10)
    still_alive = [pid for pid in server_pids if _pid_alive(pid)]
    await asyncio.wait_for(bridge.stop_all(), timeout=10)
    assert still_running == set()
    assert still_alive == []
    assert bridge.server_ids == []


@pytest.mark.asyncio
async def test_transport_failure_while_serving_evicts_and_reaps(
    monkeypatch, caplog
) -> None:
    from contextlib import asynccontextmanager

    import anyio

    import stoiquent.skills.mcp_bridge as bridge_mod

    real_stdio_client = bridge_mod.stdio_client
    fail = asyncio.Event()

    async def _fail_when_told() -> None:
        await fail.wait()
        raise RuntimeError("simulated transport failure")

    @asynccontextmanager
    async def _failing_stdio_client(params):
        async with real_stdio_client(params) as streams, anyio.create_task_group() as tg:
            tg.start_soon(_fail_when_told)
            yield streams

    monkeypatch.setattr(bridge_mod, "stdio_client", _failing_stdio_client)
    bridge = MCPBridge()
    sid = await bridge.start_server(
        MCPServerDef(command=sys.executable, args=[ECHO_SERVER])
    )
    owner = bridge._servers[sid].owner
    server_pids = bridge._servers[sid].pids
    assert server_pids
    with caplog.at_level("ERROR", logger="stoiquent.skills.mcp_bridge"):
        fail.set()
        await asyncio.wait_for(owner, timeout=10)
    assert any("connection lost" in message for message in _bridge_errors(caplog))
    assert bridge.server_ids == []
    assert not any(_pid_alive(pid) for pid in server_pids)


def test_connection_is_dead_for_every_closed_transport_error() -> None:
    import anyio

    import stoiquent.skills.mcp_bridge as bridge_mod

    assert bridge_mod._connection_is_dead(BrokenPipeError())
    assert bridge_mod._connection_is_dead(EOFError())
    assert bridge_mod._connection_is_dead(anyio.ClosedResourceError())
    assert bridge_mod._connection_is_dead(anyio.BrokenResourceError())
    assert not bridge_mod._connection_is_dead(RuntimeError("tool blew up"))
