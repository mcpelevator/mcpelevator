"""How much memory each server's processes hold, and how many there are (issue #551).

Every bridge is launched with ``start_new_session=True`` (``ServerUnit._launch_bridge``),
so its PID leads its own session and process group, and the stdio child (``npx``,
``uvx``, ``command``, the ``setpriv`` wrapper under ``MCPE_CHILD_UID``, the ``docker
run`` client) and everything that child starts sit under it. A server's processes are
therefore:

- the bridge and its descendants by parent PID, which also follows a grandchild that
  called ``setsid`` into a session of its own, and
- every process in a session that the bridge or one of those descendants leads, which
  also follows a process whose parent exited (it is reparented to PID 1 or a subreaper
  but keeps its session).

One read of ``/proc`` serves every server in a listing (``snapshot``), and the figures
are RSS summed over those processes. Pages two processes share (a shared library, a
forked parent's untouched heap) count once per process, so the sum can exceed what
stopping the server would free. A ``docker`` server's container runs under the Docker
daemon, not under the bridge, so only the ``docker run`` client is counted for it.

Linux only: with no readable ``/proc`` (a macOS dev box) every figure is ``None``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

PROC = Path("/proc")


@dataclass(frozen=True)
class Usage:
    rss_bytes: int
    processes: int


@dataclass(frozen=True)
class _Entry:
    ppid: int
    sid: int
    rss_bytes: int


def _page_size() -> int:
    try:
        return os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, ValueError, OSError):
        return 4096


def _parse_stat(text: str, page_size: int) -> Optional[_Entry]:
    """``/proc/<pid>/stat``: the command name sits in parentheses and may itself hold
    spaces and parentheses, so the fixed fields are read after the LAST ``)``."""
    end = text.rfind(")")
    if end < 0:
        return None
    fields = text[end + 1 :].split()
    # fields[0] is field 3 (state); ppid is field 4, session 6, rss (pages) 24.
    try:
        return _Entry(ppid=int(fields[1]), sid=int(fields[3]), rss_bytes=int(fields[21]) * page_size)
    except (IndexError, ValueError):
        return None


class ProcessTable:
    """One read of every process's parent, session and RSS."""

    def __init__(self, entries: dict[int, _Entry]):
        self._entries = entries
        self._children: dict[int, list[int]] = {}
        self._sessions: dict[int, list[int]] = {}
        for pid, entry in entries.items():
            self._children.setdefault(entry.ppid, []).append(pid)
            self._sessions.setdefault(entry.sid, []).append(pid)

    def usage(self, root: Optional[int]) -> Optional[Usage]:
        """The bridge ``root``'s processes (see the module docstring), or ``None`` when
        it isn't in the table (it exited between the unit's check and the read)."""
        if root is None or root not in self._entries:
            return None
        seen = self.members(root)
        return Usage(
            rss_bytes=sum(self._entries[pid].rss_bytes for pid in seen),
            processes=len(seen),
        )

    def members(self, root: int) -> set[int]:
        """The PIDs of ``root``'s processes (see the module docstring)."""
        seen: set[int] = set()
        stack = [root]
        while stack:
            pid = stack.pop()
            if pid in seen or pid not in self._entries:
                continue
            seen.add(pid)
            stack.extend(self._children.get(pid, ()))
            # A session this process leads (the bridge's own, or one a descendant
            # started with setsid) holds its orphans too.
            stack.extend(self._sessions.get(pid, ()))
        return seen


def snapshot(proc: Optional[Path] = None) -> Optional[ProcessTable]:
    """Read every process once. ``None`` when there is no ``/proc`` to read. A process
    that exits mid-read, or whose entry can't be read, is left out."""
    proc = proc or PROC
    try:
        names = os.listdir(proc)
    except OSError:
        return None
    page_size = _page_size()
    entries: dict[int, _Entry] = {}
    for name in names:
        if not name.isdigit():
            continue
        try:
            text = (proc / name / "stat").read_text(errors="replace")
        except OSError:
            continue
        entry = _parse_stat(text, page_size)
        if entry is not None:
            entries[int(name)] = entry
    if not entries:
        return None
    return ProcessTable(entries)
