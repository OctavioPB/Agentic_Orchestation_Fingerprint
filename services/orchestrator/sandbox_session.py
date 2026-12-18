"""Bind a candidate session to its sandbox container (review fix to Sprint 14 telemetry).

The command hook in the sandbox (``orchid_command_hook.sh``) emits CODE_EXECUTED only for
a known session. The candidate sandbox is a long-lived container, so the session cannot be
baked into its environment at ``docker run``: provisioning writes it to a file inside the
container, and teardown removes it, so commands typed outside a session are never
attributed to one.

Both calls go through ``docker exec`` (allowed by the restricted docker proxy, ADR-011).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable

import structlog

logger = structlog.get_logger(__name__)

SESSION_FILE = "/run/orchid/session_id"
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")

DockerCliFn = Callable[[list[str]], Awaitable[tuple[int, str]]]


async def _docker_cli(args: list[str]) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await proc.communicate()
    return proc.returncode or 0, out.decode(errors="replace")


async def bind_session(
    container_id: str, session_id: str, docker_cli: DockerCliFn | None = None
) -> None:
    """Make the sandbox attribute terminal commands to ``session_id``. Raises on failure:
    a session whose commands are not recorded would be scored without them."""
    if not _SESSION_ID_RE.match(session_id):
        raise ValueError(f"unsafe session id {session_id!r}")
    script = (
        'mkdir -p /run/orchid && printf "%s" "$1" > /run/orchid/session_id.tmp'
        " && chmod 644 /run/orchid/session_id.tmp"
        " && mv /run/orchid/session_id.tmp /run/orchid/session_id"
    )
    rc, out = await (docker_cli or _docker_cli)(
        ["exec", "-u", "root", container_id, "sh", "-c", script, "orchid-bind", session_id]
    )
    if rc != 0:
        raise RuntimeError(f"could not bind session to sandbox ({rc}): {out.strip()[:300]}")
    logger.info("sandbox_session_bound", session_id=session_id)


async def unbind_session(container_id: str, docker_cli: DockerCliFn | None = None) -> bool:
    """Stop attributing commands to any session. Best-effort: returns False on failure."""
    rc, out = await (docker_cli or _docker_cli)(
        ["exec", "-u", "root", container_id, "rm", "-f", SESSION_FILE]
    )
    if rc != 0:
        logger.warning("sandbox_session_unbind_failed", error=out.strip()[:300])
        return False
    return True
