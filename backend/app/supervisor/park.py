"""Park an idle server's process tree in place (issue #554, ADR-0006).

Parking freezes every thread of every process in a tree with ptrace, copies their
private anonymous memory to a dump file, and has each process drop those pages with a
``madvise(MADV_DONTNEED)`` it is made to run itself. The processes stay stopped, so
their PIDs, pipes, sockets and sessions survive. Waking writes the pages back through
``/proc/<pid>/mem`` and detaches. No privileges beyond tracing our own descendants.

x86-64 only: register layout, syscall number, and the ``syscall`` instruction found in
the process's own vDSO.

ptrace binds a tracee to the THREAD that attached it, so every call here runs on one
dedicated tracer thread (``_TRACER``). The public functions block until it is done; an
asyncio caller wraps them in ``asyncio.to_thread``. Tracees are seized with
``PTRACE_O_EXITKILL``: if that thread or this process dies, the kernel kills them rather
than letting them run with their memory gone.

Every failure is fail closed. A park that fails writes back what it dumped and detaches
(``ParkError.clean``), or, if it can't, kills the tree. A wake that can't restore every
process kills the whole tree and returns False.
"""

from __future__ import annotations

import asyncio.unix_events
import contextlib
import ctypes
import errno
import os
import platform
import select
import signal
import struct
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

from app.supervisor import resources

_libc = ctypes.CDLL(None, use_errno=True)
_libc.ptrace.restype = ctypes.c_long
_libc.ptrace.argtypes = [ctypes.c_long, ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p]
_libc.syscall.restype = ctypes.c_long

PTRACE_SINGLESTEP = 9
PTRACE_GETREGS = 12
PTRACE_SETREGS = 13
PTRACE_DETACH = 17
PTRACE_SEIZE = 0x4206
PTRACE_INTERRUPT = 0x4207
PTRACE_O_EXITKILL = 1 << 20
PTRACE_GET_RSEQ_CONFIGURATION = 0x420F
_WALL = 0x40000000
_SYS_MADVISE = 28
_SYS_TGKILL = 234
_MADV_DONTNEED = 4

PAGE = os.sysconf("SC_PAGE_SIZE")
_PM_PRESENT = 1 << 63
_PM_SWAPPED = 1 << 62
_PM_FILE = 1 << 61  # a file page or shared anon: the kernel can bring it back itself
# A guard marker (MADV_GUARD_INSTALL, which glibc uses for thread stack guards): it
# reads as swapped, holds no data, faults on any read, and MADV_DONTNEED keeps it.
_PM_GUARD = 1 << 58
_CHUNK = 512  # pages per pagemap read
_ZERO_PAGEMAP = bytes(_CHUNK * 8)
# Kernel-provided mappings: no memory of the process's own lives there.
_SPECIAL = {"[vdso]", "[vvar]", "[vvar_vclock]", "[vsyscall]", "[uprobes]"}
_STOP_TIMEOUT_S = 5.0

_TRACER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="park-tracer")


class _Regs(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_ulonglong)
        for name in (
            "r15 r14 r13 r12 rbp rbx r11 r10 r9 r8 rax rcx rdx rsi rdi orig_rax rip cs"
            " eflags rsp ss fs_base gs_base ds es fs gs"
        ).split()
    ]


class ParkError(RuntimeError):
    """A park failed. ``clean`` is True when every process was restored and detached
    (it runs on as if nothing happened), False when the tree had to be killed."""

    def __init__(self, message: str, *, clean: bool = True) -> None:
        super().__init__(message)
        self.clean = clean


@dataclass
class Parked:
    """A parked tree. Lives only in memory: it can't outlive the tracer thread."""

    path: str
    threads: dict[int, int] = field(default_factory=dict)  # tid -> process id
    regions: dict[int, list[tuple[int, int, bool, str]]] = field(default_factory=dict)
    # process id -> (address, dump offset, length) of every page run written to the dump
    segments: dict[int, list[tuple[int, int, int]]] = field(default_factory=dict)
    regs: dict[int, _Regs] = field(default_factory=dict)  # tid -> registers to restore
    signals: dict[int, list[int]] = field(default_factory=dict)  # tid -> to re-deliver
    bytes: int = 0
    madvise_failures: int = 0


def _ptrace(request: int, tid: int, addr: int = 0, data: int = 0) -> int:
    ctypes.set_errno(0)
    result = _libc.ptrace(request, tid, addr, data)
    if result == -1:
        err = ctypes.get_errno()
        raise OSError(err, f"ptrace({request:#x}, {tid}): {os.strerror(err)}")
    return result


def _getregs(tid: int) -> _Regs:
    regs = _Regs()
    _ptrace(PTRACE_GETREGS, tid, 0, ctypes.addressof(regs))
    return regs


def _setregs(tid: int, regs: _Regs) -> None:
    _ptrace(PTRACE_SETREGS, tid, 0, ctypes.addressof(regs))


def _waitpid(tid: int, deadline: float) -> Optional[int]:
    """The next wait status of ``tid``, or None once it is gone (reaped elsewhere)."""
    while True:
        try:
            got, status = os.waitpid(tid, os.WNOHANG | _WALL)
        except ChildProcessError:
            return None
        if got:
            return status
        if time.monotonic() > deadline:
            raise ParkError(f"thread {tid} did not stop in time")
        time.sleep(0.0005)


def _ppid(pid: int) -> int:
    with open(f"/proc/{pid}/stat", "rb") as f:
        data = f.read()
    return int(data[data.rindex(b")") + 2 :].split()[1])


def _tree(roots: Sequence[int]) -> list[int]:
    table = resources.snapshot()
    if table is None:
        return []
    return sorted(set().union(*(table.members(pid) for pid in roots)))


def _threads(pid: int) -> list[int]:
    try:
        return [int(tid) for tid in os.listdir(f"/proc/{pid}/task")]
    except OSError:
        return []


def _regions(pid: int) -> list[tuple[int, int, bool, str]]:
    """``(start, end, anonymous, maps line)`` of every private mapping whose pages the
    process can read through its own permissions. The rest stay resident and out of
    the dump: kernel mappings, I/O and PFN maps (``io``/``pf``, which /proc/<pid>/mem
    refuses), and regions without read permission (readable only by a forced access
    some kernels refuse)."""
    out, header = [], None
    with open(f"/proc/{pid}/smaps") as f:
        for line in f:
            if line.startswith("VmFlags:"):
                parts = header.split(maxsplit=5)
                path = parts[5].strip() if len(parts) > 5 else ""
                flags = set(line.split()[1:])
                if (
                    parts[1][0] == "r"
                    and parts[1][3] == "p"
                    and path not in _SPECIAL
                    and not flags & {"io", "pf"}
                ):
                    start, end = (int(x, 16) for x in parts[0].split("-"))
                    out.append((start, end, parts[4] == "0", header.strip()))
            elif not line.split(maxsplit=1)[0].endswith(":"):
                header = line
    return out


class _RseqConfig(ctypes.Structure):
    _fields_ = [
        ("rseq_abi_pointer", ctypes.c_uint64),
        ("rseq_abi_size", ctypes.c_uint32),
        ("signature", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("pad", ctypes.c_uint32),
    ]


def _rseq_area(tid: int) -> Optional[tuple[int, int]]:
    """``(address, size)`` of a stopped thread's registered rseq area, or None when it
    has none (or the kernel predates the query, and with it the ids that matter)."""
    config = _RseqConfig()
    ctypes.set_errno(0)
    got = _libc.ptrace(
        PTRACE_GET_RSEQ_CONFIGURATION, tid, ctypes.sizeof(config), ctypes.addressof(config)
    )
    if got <= 0 or not config.rseq_abi_pointer or not config.rseq_abi_size:
        return None
    return config.rseq_abi_pointer, config.rseq_abi_size


# --- park ------------------------------------------------------------------- #


def _park(roots: Sequence[int], path: str) -> Parked:
    parked = Parked(path=path)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        with open(fd, "wb", buffering=1 << 20) as out:
            _freeze(roots, parked)
            _dump(parked, out)
        _drop(parked)
    except BaseException as exc:
        clean = _release(parked)
        raise ParkError(f"park failed: {exc}", clean=clean) from exc
    return parked


def _freeze(roots: Sequence[int], parked: Parked) -> None:
    """Stop every thread in the tree; repeat until a pass finds none new, since a
    thread or child could be mid-creation when its parent stopped."""
    deadline = time.monotonic() + _STOP_TIMEOUT_S
    while True:
        new = []
        for pid in _tree(roots):
            for tid in _threads(pid):
                if tid in parked.threads:
                    continue
                try:
                    _ptrace(PTRACE_SEIZE, tid, 0, PTRACE_O_EXITKILL)
                except OSError as exc:
                    if exc.errno == errno.ESRCH:
                        continue  # exited between the listing and the seize
                    raise
                parked.threads[tid] = pid
                with contextlib.suppress(OSError):
                    _ptrace(PTRACE_INTERRUPT, tid)
                new.append(tid)
        if not new:
            break
        for tid in new:
            status = _waitpid(tid, deadline)
            if status is None or not os.WIFSTOPPED(status):
                parked.threads.pop(tid, None)  # the thread exited
            elif status >> 16 == 0:
                # Stopped delivering a signal: we hold it, so send it again on release.
                parked.signals.setdefault(tid, []).append(os.WSTOPSIG(status))
    if not parked.threads:
        raise ParkError("no process to park")


def _dump(parked: Parked, out) -> None:
    for pid in sorted(set(parked.threads.values())):
        # One list decides both what is saved and what is dropped.
        regions = parked.regions[pid] = _without(
            _regions(pid), _kernel_owned(t for t, p in parked.threads.items() if p == pid)
        )
        segments = parked.segments[pid] = []
        with open(f"/proc/{pid}/pagemap", "rb", buffering=0) as pagemap, open(
            f"/proc/{pid}/mem", "rb", buffering=0
        ) as mem:
            for start, end, anonymous, line in regions:
                try:
                    for addr, data in _pages(pagemap.fileno(), mem.fileno(), start, end, anonymous):
                        out.write(data)
                        segments.append((addr, parked.bytes, len(data)))
                        parked.bytes += len(data)
                except OSError as exc:
                    # An eligible page we can't read: abort, naming the region.
                    raise ParkError(f"cannot read process {pid} region [{line}]: {exc}") from exc
    out.flush()


def _kernel_owned(tids) -> set[int]:
    """Pages holding a thread's rseq area. The kernel writes the thread's ids there on
    every return to user space, including the injected madvise's, so a copy written back
    on wake would hold ids the kernel no longer agrees with (newer kernels kill the
    thread for it). These pages stay resident, out of the dump and the drop."""
    pages = set()
    for tid in tids:
        area = _rseq_area(tid)
        if area is not None:
            addr, size = area
            pages.update(range(addr // PAGE * PAGE, addr + size, PAGE))
    return pages


def _without(regions, pages: set[int]):
    """``regions`` with ``pages`` cut out, each piece keeping its region's details."""
    out = []
    for start, end, anonymous, line in regions:
        cuts = sorted(page for page in pages if start <= page < end)
        for page in cuts:
            if start < page:
                out.append((start, page, anonymous, line))
            start = page + PAGE
        if start < end:
            out.append((start, end, anonymous, line))
    return out


def _pages(pagemap: int, mem: int, start: int, end: int, anonymous: bool):
    """``(address, bytes)`` runs of the region's pages that only memory holds: present
    or swapped, and not a file page the kernel can read back. An anonymous region's
    all-zero pages are skipped too (they come back as zero pages); a file-backed one's
    are kept, since dropping them brings back the file's bytes."""
    first, count = start // PAGE, (end - start) // PAGE
    for offset in range(0, count, _CHUNK):
        raw = os.pread(pagemap, min(_CHUNK, count - offset) * 8, (first + offset) * 8)
        if raw == _ZERO_PAGEMAP[: len(raw)]:
            continue
        entries = struct.unpack(f"<{len(raw) // 8}Q", raw)
        run = None
        for i, entry in enumerate((*entries, 0)):
            keep = entry & (_PM_PRESENT | _PM_SWAPPED) and not entry & (_PM_FILE | _PM_GUARD)
            if keep and run is None:
                run = i
            elif not keep and run is not None:
                addr = (first + offset + run) * PAGE
                data = os.pread(mem, (i - run) * PAGE, addr)
                if len(data) != (i - run) * PAGE:
                    raise ParkError(f"short read at {addr:#x} in [{start:#x}-{end:#x}]")
                yield from (_nonzero(addr, data) if anonymous else [(addr, data)])
                run = None


def _nonzero(addr: int, data: bytes):
    run = None
    for i in range(0, len(data) + PAGE, PAGE):
        keep = i < len(data) and data.count(0, i, i + PAGE) != PAGE
        if keep and run is None:
            run = i
        elif not keep and run is not None:
            yield addr + run, data[run:i]
            run = None


def _drop(parked: Parked) -> None:
    """Have one stopped thread of each process run ``madvise(MADV_DONTNEED)`` over each
    dumped region, then put its registers back."""
    for pid, regions in parked.regions.items():
        tid = pid if parked.threads.get(pid) == pid else min(
            t for t, p in parked.threads.items() if p == pid
        )
        regs = parked.regs[tid] = _getregs(tid)
        syscall = _vdso_syscall(pid)
        for start, end, _, _ in regions:
            if _madvise(tid, regs, syscall, start, end - start, parked) != 0:
                parked.madvise_failures += 1  # the pages stay; the dump still has them
        _setregs(tid, regs)


def _vdso_syscall(pid: int) -> int:
    with open(f"/proc/{pid}/maps") as f:
        vdso = next((line for line in f if line.rstrip().endswith("[vdso]")), None)
    if vdso is None:
        raise ParkError(f"process {pid} has no vDSO")
    start, end = (int(x, 16) for x in vdso.split()[0].split("-"))
    with open(f"/proc/{pid}/mem", "rb", buffering=0) as mem:
        at = os.pread(mem.fileno(), end - start, start).find(b"\x0f\x05")
    if at < 0:
        raise ParkError(f"no syscall instruction in process {pid}'s vDSO")
    return start + at


def _madvise(tid: int, saved: _Regs, syscall: int, start: int, length: int, parked: Parked) -> int:
    regs = _Regs.from_buffer_copy(saved)
    regs.rip, regs.rax, regs.orig_rax = syscall, _SYS_MADVISE, (1 << 64) - 1
    regs.rdi, regs.rsi, regs.rdx = start, length, _MADV_DONTNEED
    _setregs(tid, regs)
    _step(tid, syscall + 2, parked)
    return ctypes.c_longlong(_getregs(tid).rax).value


def _step(tid: int, expect: int, parked: Parked) -> None:
    """Single-step ``tid`` over the injected syscall. A signal that arrives first stops
    it before the instruction runs: hold it for release and step again."""
    for _ in range(16):
        _ptrace(PTRACE_SINGLESTEP, tid)
        status = _waitpid(tid, time.monotonic() + _STOP_TIMEOUT_S)
        if status is None or not os.WIFSTOPPED(status):
            parked.threads.pop(tid, None)
            raise ParkError(f"thread {tid} exited during the park")
        if status >> 16:
            continue  # a pending ptrace stop came first
        sig = os.WSTOPSIG(status)
        if sig == signal.SIGTRAP and _getregs(tid).rip == expect:
            return
        parked.signals.setdefault(tid, []).append(sig)
    raise ParkError(f"thread {tid} would not step")


# --- release ---------------------------------------------------------------- #


def _restore(parked: Parked) -> bool:
    """Write every dumped page back. False if any process couldn't take its pages."""
    try:
        dump = os.open(parked.path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return not any(parked.segments.values())
    try:
        for pid, segments in parked.segments.items():
            mem = os.open(f"/proc/{pid}/mem", os.O_RDWR | os.O_CLOEXEC)
            try:
                for addr, offset, length in segments:
                    data = os.pread(dump, length, offset)
                    if len(data) != length or os.pwrite(mem, data, addr) != length:
                        return False
            finally:
                os.close(mem)
    except OSError:
        return False
    finally:
        os.close(dump)
    return True


def _release(parked: Parked) -> bool:
    """Restore and detach the whole tree, or kill it. True when it runs on intact."""
    try:
        ok = _restore(parked)
        if ok:
            for tid, regs in parked.regs.items():
                _setregs(tid, regs)
    except OSError:
        ok = False
    if not ok:
        _kill(parked)
        return False
    for tid in list(parked.threads):
        try:
            _ptrace(PTRACE_DETACH, tid)
        except OSError:
            ok = False  # it died while stopped
    for tid, signals in parked.signals.items():
        for sig in signals:
            _libc.syscall(_SYS_TGKILL, parked.threads.get(tid, tid), tid, sig)
    if not ok:
        _kill(parked)
    parked.threads.clear()
    _unlink(parked.path)
    return ok


def _kill(parked: Parked) -> None:
    """SIGKILL every parked process and reap the traced threads, which stay zombies
    until their tracer waits on them. A thread-group leader whose parent is this process
    is left to that parent's own wait (asyncio's child watcher, or Popen)."""
    me = os.getpid()
    ours = set()
    for pid in set(parked.threads.values()):
        with contextlib.suppress(OSError, ValueError):
            if _ppid(pid) == me:
                ours.add(pid)
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + _STOP_TIMEOUT_S
    # Other threads first: a leader isn't reported until its group is empty.
    for tid, pid in sorted(parked.threads.items(), key=lambda item: item[0] == item[1]):
        if tid == pid and pid in ours:
            continue
        with contextlib.suppress(ParkError, OSError):
            _waitpid(tid, deadline)
    parked.threads.clear()
    _unlink(parked.path)


def _unlink(path: str) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)


# --- public API (each runs on the tracer thread) ---------------------------- #


def park(roots: Sequence[int], path: os.PathLike | str) -> Parked:
    """Freeze, dump and drop the tree under ``roots``. Raises :class:`ParkError`."""
    return _TRACER.submit(_park, list(roots), os.fspath(path)).result()


def wake(parked: Parked) -> bool:
    """Write the pages back and resume the tree. Never raises: False means the tree
    could not be restored whole and was killed."""
    try:
        return _TRACER.submit(_release, parked).result()
    except Exception:
        return False


def discard(parked: Parked) -> None:
    """Kill a parked tree and delete its dump."""
    _TRACER.submit(_kill, parked).result()


def probe(
    dump_dir: os.PathLike | str, argv: Optional[Sequence[str]] = None, env=None, *, loop=None
) -> Optional[str]:
    """None when parking works here, else why not. Parks and wakes a throwaway child
    (``argv``, already wrapped for the child user when there is one). ``loop`` is the
    event loop that spawns the servers' bridges."""
    if platform.machine() != "x86_64":
        return f"parking needs x86-64 (this host is {platform.machine()})"
    try:
        scope = int(Path("/proc/sys/kernel/yama/ptrace_scope").read_text())
    except (OSError, ValueError):
        scope = 0
    if scope >= 2:
        return f"Yama ptrace_scope is {scope}"
    # A thread-based child watcher would reap ptrace stops out from under the tracer.
    can_use_pidfd = getattr(asyncio.unix_events, "can_use_pidfd", None)
    if can_use_pidfd is None or not can_use_pidfd():
        return "asyncio can't watch child processes through pidfds"
    # uvloop (uvicorn's default whenever it is installed) reaps its subprocesses with
    # waitpid on every SIGCHLD, and a ptrace stop is reported to any waitpid in the
    # tracer's process: it would take the bridge's stop and record the bridge as exited.
    # The probe's own child isn't the loop's, so a test park can't catch this.
    if loop is not None and type(loop).__module__.partition(".")[0] != "asyncio":
        return (
            f"the control plane runs on {type(loop).__module__}, which reaps child processes"
            " itself and would take the stops a park waits for; run uvicorn with --loop asyncio"
        )
    argv = list(argv or [sys.executable, "-c", PROBE_SCRIPT])
    try:
        child = subprocess.Popen(
            argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError as exc:
        return f"probe child could not start: {exc}"

    def answer() -> bytes:
        ready, _, _ = select.select([child.stdout], [], [], 10)
        return child.stdout.readline().strip() if ready else b""

    try:
        digest = answer()
        if not digest:
            return "probe child did not start"
        path = os.path.join(os.fspath(dump_dir), f".probe-{os.getpid()}.mem")
        # Several rounds, each checked: a host where a park corrupts or kills a process
        # must never park, even if it only does so now and then.
        for _ in range(_PROBE_ROUNDS):
            try:
                parked = park([child.pid], path)
            except (ParkError, OSError) as exc:
                if isinstance(exc, PermissionError) or isinstance(exc.__cause__, PermissionError):
                    # Root can't trace another user's process without CAP_SYS_PTRACE.
                    return ("the kernel refused to trace the test process. If servers run as "
                            "another user (MCPE_CHILD_UID), give the container --cap-add=SYS_PTRACE")
                return f"a test park failed: {exc}"
            if not wake(parked):
                return "a test wake failed"
            try:
                child.stdin.write(b"\n")
                child.stdin.flush()
            except OSError:
                return "the probe child died across a test park"
            got = answer()
            if got != digest:
                return "the probe child died across a test park" if not got else (
                    "the probe child's memory changed across a test park"
                )
        return None
    finally:
        with contextlib.suppress(OSError):
            child.kill()
        child.wait()
        with contextlib.suppress(OSError):
            child.stdin.close()
        child.stdout.close()


_PROBE_ROUNDS = 3
# Known memory plus a thread, like a server: answers each stdin line with its digest.
PROBE_SCRIPT = (
    "import hashlib, os, sys, threading, time\n"
    "data = bytearray(os.urandom(1 << 22))\n"
    "threading.Thread(target=lambda: [time.sleep(0.01) for _ in iter(int, 1)], daemon=True).start()\n"
    "print(hashlib.sha256(data).hexdigest(), flush=True)\n"
    "for _ in sys.stdin:\n"
    "    print(hashlib.sha256(data).hexdigest(), flush=True)\n"
)
