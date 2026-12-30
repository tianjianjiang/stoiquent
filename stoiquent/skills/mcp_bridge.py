from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import uuid
from typing import Any, cast

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import CONNECTION_CLOSED

from stoiquent.skills.models import MCPServerDef

logger = logging.getLogger(__name__)

_REAP_TIMEOUT_SECONDS = 5.0
_pgrep_unusable_warned = False


def _direct_children() -> set[int]:
    """Direct child PIDs of this process via `pgrep -P`; empty set on failure.

    POSIX-only. When pgrep is missing/erroring, the bridge's reap path
    becomes a no-op for newly-spawned subprocesses; we log once so silent
    degradation is observable in CI."""
    global _pgrep_unusable_warned
    try:
        result = subprocess.run(
            ["pgrep", "-P", str(os.getpid())],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:  # pragma: no cover
        if not _pgrep_unusable_warned:
            logger.warning(
                "MCPBridge cannot enumerate child PIDs via pgrep (%s); "
                "subprocess reap will rely solely on stdio_client teardown.",
                type(e).__name__,
            )
            _pgrep_unusable_warned = True
        return set()
    if result.returncode not in (0, 1):  # 0=found, 1=none, >=2=error
        if not _pgrep_unusable_warned:  # pragma: no cover
            logger.warning(
                "MCPBridge pgrep returned rc=%d; orphan reap disabled.",
                result.returncode,
            )
            _pgrep_unusable_warned = True
        return set()  # pragma: no cover
    return {int(p) for p in result.stdout.split() if p.strip()}


def _leads_process_group(pid: int) -> bool:
    """Tell an MCP server from the app's other children, such as sandbox jobs.

    stdio_client starts each server with start_new_session=True; the sandbox
    backends leave their children in the app's own process group."""
    try:
        return os.getpgid(pid) == pid
    except ProcessLookupError:
        return False


async def _reap_pgroup(pid: int, timeout: float = _REAP_TIMEOUT_SECONDS) -> bool:
    """Belt-and-suspenders reap after stdio_client teardown.

    The MCP stdio_client (via `mcp.os.posix.utilities.terminate_posix_process_tree`)
    already SIGTERM/SIGKILL-escalates internally, but its reap can return
    before the OS releases the PID/FDs, leaving a window where the next
    test sees stale state. Returns True if cleanly gone, False if SIGKILL
    fallback fired (or could not deliver)."""
    if pid <= 1:  # 0 == own pgroup, 1 == init: refuse to signal these
        return True
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            # PID exists but isn't ours (recycled to another UID); stop polling.
            return True
        await asyncio.sleep(0.05)
    # Prefer killpg (relies on stdio_client's start_new_session=True so
    # pid == pgid); fall back to plain kill if the child escaped its session.
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return True
    target_killpg = pgid == pid
    try:
        if target_killpg:
            os.killpg(pgid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except PermissionError:
        logger.error(
            "MCPBridge could not SIGKILL orphan pid=%d (PermissionError); "
            "subprocess may be leaking.",
            pid,
        )
        return False
    logger.warning(
        "MCPBridge force-killed orphan subprocess pid=%d (via %s) after %.1fs",
        pid, "killpg" if target_killpg else "kill", timeout,
    )
    return False


class MCPBridge:
    """Manages connections to MCP servers declared in skill metadata.

    Each server is owned by one task that opens its transport and session,
    serves until its `serving` scope is cancelled, then closes them and reaps
    the subprocesses it tracked at startup. Cancelling `serving` is the only
    close request, at startup or later: it ends the startup or the wait, never
    the teardown, so the SDK can always terminate the subprocess. The owner
    also ends, and cleans up, when startup fails or the transport raises. A
    server that exits silently is noticed when a later call reports the
    connection closed, which evicts it. Any task may call or stop a server.
    Only the owner enters and exits the transport and the session, as the MCP
    SDK requires (https://py.sdk.modelcontextprotocol.io/troubleshooting/)."""

    def __init__(self) -> None:
        self._servers: dict[str, _ServerConnection] = {}
        self._owners: dict[asyncio.Task[None], anyio.CancelScope] = {}

    async def start_server(self, server_def: MCPServerDef) -> str:
        server_id = uuid.uuid4().hex[:8]
        params = StdioServerParameters(
            command=server_def.command,
            args=server_def.args,
            env=server_def.env if server_def.env else None,
        )
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        serving = anyio.CancelScope()
        owner = asyncio.create_task(
            self._own_connection(server_id, server_def, params, ready, serving),
            name=f"mcp-server-{server_id}",
        )
        self._owners[owner] = serving

        def _owner_done(task: asyncio.Task[None]) -> None:
            self._owners.pop(task, None)
            if not ready.done():
                ready.set_exception(
                    RuntimeError(f"MCP server '{server_id}' ended before it was ready")
                )

        owner.add_done_callback(_owner_done)
        try:
            await asyncio.shield(ready)
        except BaseException:
            ready.cancel()
            serving.cancel()
            raise
        return server_id

    async def _own_connection(
        self,
        server_id: str,
        server_def: MCPServerDef,
        params: StdioServerParameters,
        ready: asyncio.Future[None],
        serving: anyio.CancelScope,
    ) -> None:
        pids: frozenset[int] = frozenset()
        try:
            children_before = _direct_children()
            async with (
                stdio_client(params) as (read_stream, write_stream),
                ClientSession(read_stream, write_stream) as session,
            ):
                with serving:
                    await session.initialize()
                    response = await session.list_tools()
                    tools = [
                        _mcp_tool_to_openai(tool, server_id) for tool in response.tools
                    ]
                    pids = frozenset(
                        pid
                        for pid in _direct_children() - children_before
                        if _leads_process_group(pid)
                    )
                    self._servers[server_id] = _ServerConnection(
                        server_id=server_id,
                        session=session,
                        serving=serving,
                        owner=cast("asyncio.Task[None]", asyncio.current_task()),
                        tools=tools,
                        pids=pids,
                    )
                    logger.info(
                        "Started MCP server '%s' (id=%s) with %d tools",
                        server_def.command,
                        server_id,
                        len(tools),
                    )
                    ready.set_result(None)
                    await anyio.sleep_forever()
        except asyncio.CancelledError:
            logger.debug("MCP server '%s' owner task ended by cancellation", server_id)
            raise
        except Exception as e:
            if ready.cancelled():
                logger.debug("MCP server '%s' startup abandoned: %r", server_id, e)
            elif not ready.done():
                ready.set_exception(_single_leaf(e))
            elif serving.cancel_called:
                logger.exception("MCP server '%s' cleanup failed", server_id)
            else:
                logger.exception("MCP server '%s' connection lost", server_id)
        finally:
            self._servers.pop(server_id, None)
            await _reap_server_pids(server_id, server_def, pids)

    def get_tools(self, server_id: str | None = None) -> list[dict[str, Any]]:
        if server_id is not None:
            conn = self._servers.get(server_id)
            return list(conn.tools) if conn else []
        tools: list[dict[str, Any]] = []
        for conn in self._servers.values():
            tools.extend(conn.tools)
        return tools

    def find_server_for_tool(self, tool_name: str) -> str | None:
        for server_id, conn in self._servers.items():
            for tool in conn.tools:
                if tool["function"]["name"] == tool_name:
                    return server_id
        return None

    async def call_tool(
        self, server_id: str, tool_name: str, arguments: dict[str, Any]
    ) -> str:
        conn = self._servers.get(server_id)
        if conn is None:
            return f"Error: MCP server '{server_id}' not found"

        try:
            result = await conn.session.call_tool(tool_name, arguments)
            parts = []
            for content in result.content:
                if hasattr(content, "text"):
                    parts.append(content.text)
                else:
                    parts.append(str(content))
            return "\n".join(parts) if parts else ""
        except Exception as e:
            if _connection_is_dead(e):
                logger.error(
                    "MCP server '%s' appears dead (tool '%s'): %r",
                    server_id, tool_name, e,
                )
                self._servers.pop(server_id, None)
                conn.serving.cancel()
                return f"Error: MCP server for '{tool_name}' is no longer available: {e}"
            logger.exception("MCP tool call '%s' failed on server '%s'", tool_name, server_id)
            return f"Error: MCP tool '{tool_name}' failed: {e}"

    async def stop_server(self, server_id: str) -> None:
        conn = self._servers.pop(server_id, None)
        if conn is None:
            return
        conn.serving.cancel()
        await asyncio.wait({conn.owner})

    async def stop_all(self) -> None:
        self._servers.clear()
        for serving in self._owners.values():
            serving.cancel()
        await asyncio.shield(asyncio.gather(*self._owners, return_exceptions=True))

    @property
    def server_ids(self) -> list[str]:
        return list(self._servers)


async def _reap_server_pids(
    server_id: str, server_def: MCPServerDef, pids: frozenset[int]
) -> None:
    if not pids:
        logger.debug(
            "MCPBridge server '%s' (command=%r) had no tracked PIDs; "
            "orphan reap skipped (startup incomplete, wrapper command or pgrep unavailable).",
            server_id, server_def.command,
        )
        return
    for pid in pids:
        try:
            if not await _reap_pgroup(pid):
                logger.warning(
                    "MCPBridge server '%s' (command=%r) required SIGKILL fallback for pid=%d",
                    server_id, server_def.command, pid,
                )
        except Exception:
            logger.exception(
                "MCPBridge reap raised for server '%s' pid=%d",
                server_id, pid,
            )


def _single_leaf(error: Exception) -> Exception:
    while isinstance(error, ExceptionGroup) and len(error.exceptions) == 1:
        error = error.exceptions[0]
    return error


def _connection_is_dead(error: Exception) -> bool:
    if isinstance(error, McpError):
        return (
            error.error.code == CONNECTION_CLOSED
            and error.error.message == "Connection closed"
        )
    return isinstance(
        error,
        (ConnectionError, EOFError, anyio.ClosedResourceError, anyio.BrokenResourceError),
    )


class _ServerConnection:
    __slots__ = ("server_id", "session", "serving", "owner", "tools", "pids")

    def __init__(
        self,
        server_id: str,
        session: ClientSession,
        serving: anyio.CancelScope,
        owner: asyncio.Task[None],
        tools: list[dict[str, Any]],
        pids: frozenset[int] = frozenset(),
    ) -> None:
        self.server_id = server_id
        self.session = session
        self.serving = serving
        self.owner = owner
        self.tools = tools
        self.pids = pids


def _mcp_tool_to_openai(
    tool: Any, server_id: str
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": tool.inputSchema or {"type": "object", "properties": {}},
        },
        "_mcp_server_id": server_id,
    }
