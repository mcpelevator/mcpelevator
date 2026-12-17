"""The park engine against real processes (issue #554).

Each test runs a Python child that holds ~100 MB of state, a worker thread that keeps
counting, a SIGUSR1 counter, and a grandchild holding its own memory. The child answers
"sum" on stdin with a digest of its state, its tick count and the signals it saw.
"""

from __future__ import annotations

import os
import platform
import select
import signal
import stat
import subprocess
import sys
import time

import pytest

from app.supervisor import park

_CHILD = r"""
import hashlib, os, signal, subprocess, sys, threading, time
data = bytearray(os.urandom(1 << 20)) * 100
ticks = [0]
def work():
    while True:
        ticks[0] += 1
        time.sleep(0.005)
threading.Thread(target=work, daemon=True).start()
seen = []
signal.signal(signal.SIGUSR1, lambda *_: seen.append(1))
grandchild = subprocess.Popen([sys.executable, "-c",
    "import os, time; x = bytearray(os.urandom(1 << 20)) * 30; time.sleep(3600)"])
time.sleep(0.5)
print(grandchild.pid, flush=True)
for line in sys.stdin:
    print(hashlib.sha256(data).hexdigest(), ticks[0], len(seen), flush=True)
"""


def _rss_anon_kb(pid: int) -> int:
    with open(f"/proc/{pid}/status") as f:
        for line in f:
            if line.startswith("RssAnon:"):
                return int(line.split()[1])
    raise AssertionError("no RssAnon")


def _status(pid: int, key: str) -> str:
    with open(f"/proc/{pid}/status") as f:
        for line in f:
            if line.startswith(key + ":"):
                return line.split(":", 1)[1].strip()
    raise AssertionError(key)


def _answer(proc: subprocess.Popen) -> str:
    """The child's next line. A child that stopped answering fails the test with how it
    ended (or each thread's state, if it's stuck) instead of hanging the run. Its
    stderr (``-X faulthandler``) shows a fatal signal's stack in the captured output."""
    ready, _, _ = select.select([proc.stdout], [], [], 30)
    line = proc.stdout.readline() if ready else ""
    if line:
        return line
    end = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    if end is not None:
        how = {os.CLD_EXITED: "exited", os.CLD_KILLED: "killed by", os.CLD_DUMPED: "dumped core on"}
        raise AssertionError(
            f"child {proc.pid} {how.get(end.si_code, end.si_code)} {end.si_status}"
            f" (kernel {platform.release()})"
        )
    states = []
    for tid in sorted(os.listdir(f"/proc/{proc.pid}/task")):
        base = f"/proc/{proc.pid}/task/{tid}"
        with open(f"{base}/status") as f:
            status = dict(line.split(":", 1) for line in f if ":" in line)
        with open(f"{base}/wchan") as f:
            wchan = f.read()
        states.append(f"{tid} {status['State'].strip()} tracer={status['TracerPid'].strip()} {wchan}")
    raise AssertionError(f"child {proc.pid} did not answer: {'; '.join(states)}")


class _Child:
    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-X", "faulthandler", "-c", _CHILD],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        self.grandchild = int(_answer(self.proc))

    def ask(self) -> tuple[str, int, int]:
        self.proc.stdin.write("sum\n")
        self.proc.stdin.flush()
        digest, ticks, seen = _answer(self.proc).split()
        return digest, int(ticks), int(seen)

    def close(self) -> None:
        for pid in (self.grandchild, self.proc.pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.proc.wait(timeout=10)


@pytest.fixture
def child():
    c = _Child()
    yield c
    c.close()


def test_probe_passes_on_this_host(tmp_path):
    assert park.probe(tmp_path) is None


def test_probe_fails_when_a_park_kills_its_child(tmp_path, monkeypatch):
    # A host where parking kills processes, even now and then, must never park.
    real = park.wake

    def wake_then_die(parked):
        ok = real(parked)
        for pid in set(parked.threads.values()) | {p for p in parked.segments}:
            os.kill(pid, signal.SIGKILL)
        return ok

    monkeypatch.setattr(park, "wake", wake_then_die)
    assert park.probe(tmp_path) == "the probe child died across a test park"


def test_probe_fails_when_a_park_changes_its_childs_memory(tmp_path, monkeypatch):
    real = park._restore

    def restore_all_but_the_data(parked):
        # The 4 MiB buffer is the largest run: leave it dropped, so it reads back zero.
        for segments in parked.segments.values():
            if segments:
                segments.remove(max(segments, key=lambda segment: segment[2]))
        return real(parked)

    monkeypatch.setattr(park, "_restore", restore_all_but_the_data)
    assert park.probe(tmp_path) == "the probe child's memory changed across a test park"


def test_park_drops_memory_and_wake_restores_state_and_thread(child, tmp_path):
    digest, _, _ = child.ask()
    assert _rss_anon_kb(child.proc.pid) > 90_000
    dump = tmp_path / "parked" / "s.mem"
    dump.parent.mkdir(mode=0o700)

    parked = park.park([child.proc.pid], dump)

    assert _rss_anon_kb(child.proc.pid) < 5_000
    assert _rss_anon_kb(child.grandchild) < 5_000
    assert stat.S_IMODE(dump.stat().st_mode) == 0o600
    assert parked.bytes > 120 * (1 << 20)
    assert _status(child.proc.pid, "State").startswith("t")

    assert park.wake(parked) is True

    assert not dump.exists()
    assert _status(child.proc.pid, "TracerPid") == "0"
    assert _status(child.grandchild, "TracerPid") == "0"
    after, ticks1, _ = child.ask()
    assert after == digest
    time.sleep(0.2)
    _, ticks2, _ = child.ask()
    assert ticks2 > ticks1  # the worker thread runs again
    assert _rss_anon_kb(child.grandchild) > 25_000


def test_wake_reports_failure_when_the_child_died_while_parked(child, tmp_path):
    dump = tmp_path / "s.mem"
    parked = park.park([child.proc.pid], dump)
    os.kill(child.proc.pid, signal.SIGKILL)
    time.sleep(0.1)

    assert park.wake(parked) is False

    assert not dump.exists()
    assert child.proc.wait(timeout=10) == -signal.SIGKILL
    # The grandchild was killed rather than released with its memory dropped.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            if _status(child.grandchild, "State").startswith("Z"):
                break
        except FileNotFoundError:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("grandchild survived a failed wake")


def test_a_signal_sent_while_parked_is_delivered_after_wake(child, tmp_path):
    parked = park.park([child.proc.pid], tmp_path / "s.mem")
    os.kill(child.proc.pid, signal.SIGUSR1)
    time.sleep(0.2)
    assert park.wake(parked) is True
    time.sleep(0.1)
    _, _, seen = child.ask()
    assert seen == 1


def test_a_park_that_fails_midway_leaves_the_tree_running_and_detached(
    child, tmp_path, monkeypatch
):
    digest, _, _ = child.ask()
    real = park._madvise
    calls = []

    def fail_later(*args):
        calls.append(1)
        if len(calls) > 5:
            raise OSError("injected failure")
        return real(*args)

    monkeypatch.setattr(park, "_madvise", fail_later)
    dump = tmp_path / "s.mem"
    with pytest.raises(park.ParkError) as err:
        park.park([child.proc.pid], dump)

    assert err.value.clean is True
    assert len(calls) > 5  # it failed after it had started dropping memory
    assert not dump.exists()
    for pid in (child.proc.pid, child.grandchild):
        assert _status(pid, "TracerPid") == "0"
        assert not _status(pid, "State").startswith("t")
    after, ticks1, _ = child.ask()
    assert after == digest
    time.sleep(0.2)
    assert child.ask()[1] > ticks1


def test_discard_kills_the_parked_tree(child, tmp_path):
    dump = tmp_path / "s.mem"
    parked = park.park([child.proc.pid], dump)
    park.discard(parked)
    assert not dump.exists()
    assert child.proc.wait(timeout=10) == -signal.SIGKILL


_ODD = r"""
import ctypes, mmap, sys
libc = ctypes.CDLL(None, use_errno=True)
libc.mmap.restype = ctypes.c_void_p
libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]
libc.madvise.argtypes = libc.mprotect.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
P, n = mmap.PAGESIZE, 64 * mmap.PAGESIZE
def region(fill):
    a = libc.mmap(None, n, 3, 0x22, -1, 0)  # PROT_READ|WRITE, MAP_PRIVATE|ANONYMOUS
    ctypes.memset(a, fill, n)
    return a
guarded, hidden = region(7), region(9)
assert libc.madvise(guarded + 8 * P, P, 102) == 0, ctypes.get_errno()  # MADV_GUARD_INSTALL
assert libc.mprotect(hidden, n, 0) == 0
print(guarded, hidden, flush=True)
for line in sys.stdin:
    libc.mprotect(hidden, n, 1)
    seen = ctypes.string_at(guarded, 8 * P).count(7) + ctypes.string_at(guarded + 9 * P, n - 9 * P).count(7)
    print(seen, ctypes.string_at(hidden, n).count(9), flush=True)
"""


def test_guard_pages_and_unreadable_regions_stay_out_of_the_dump(tmp_path):
    # Newer glibc guards thread stacks with MADV_GUARD_INSTALL: the guard page reads
    # as swapped in pagemap but faults on read, which failed every park on CI. A
    # region the process can't read itself needs a forced read that some kernels
    # refuse. Both stay resident and out of the dump; the rest of the tree parks.
    proc = subprocess.Popen(
        [sys.executable, "-X", "faulthandler", "-c", _ODD], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        guarded, hidden = map(int, _answer(proc).split())
        parked = park.park([proc.pid], str(tmp_path / "odd.mem"))
        assert not any(r[0] <= hidden < r[1] for r in parked.regions[proc.pid])
        assert any(r[0] <= guarded < r[1] for r in parked.regions[proc.pid])
        assert park.wake(parked)
        proc.stdin.write("sum\n")
        proc.stdin.flush()
        page = os.sysconf("SC_PAGE_SIZE")
        assert _answer(proc).split() == [str(63 * page), str(64 * page)]
    finally:
        proc.kill()
        proc.wait(timeout=10)


def test_pages_holding_a_threads_rseq_area_stay_out_of_the_dump_and_drop(child, tmp_path):
    # The kernel writes each thread's rseq area (its CPU and concurrency ids) on every
    # return to user space, which the injected madvise causes. Written back from the
    # dump, the area would hold ids the kernel no longer agrees with, and newer kernels
    # kill the thread for that: those pages stay resident, untouched by park and wake.
    pid = child.proc.pid
    areas = park._TRACER.submit(lambda: _rseq_areas(pid)).result()
    assert areas, "glibc registers an rseq area for every thread"
    parked = park.park([pid], str(tmp_path / "rseq.mem"))
    try:
        for start, end, _, _ in parked.regions[pid]:
            for addr, size in areas:
                assert end <= addr // park.PAGE * park.PAGE or start >= addr + size
    finally:
        assert park.wake(parked)
    assert child.ask()[0]


def _rseq_areas(pid: int) -> list[tuple[int, int]]:
    out = []
    for tid in map(int, os.listdir(f"/proc/{pid}/task")):
        park._ptrace(park.PTRACE_SEIZE, tid)
        park._ptrace(park.PTRACE_INTERRUPT, tid)
        park._waitpid(tid, time.monotonic() + 5)
        try:
            area = park._rseq_area(tid)
        finally:
            park._ptrace(park.PTRACE_DETACH, tid)
        if area:
            out.append(area)
    return out
