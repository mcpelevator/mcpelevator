"""Run local servers' children as an unprivileged user (``MCPE_CHILD_UID`` / ``MCPE_CHILD_GID``).

Opt-in. Off (the default), every npx/uvx/command child (the setup, checkout and health
shells and the stdio server itself) runs as the control plane's own user, which is root in
the image. On, each one starts through ``setpriv`` as that UID/GID, with no supplementary
groups, no inheritable capabilities and ``no_new_privs``. A compromised package then can't
read the control plane's ``/proc/<pid>/environ``, the data directory's keys and database, or
a mounted Docker socket (unless the socket is world-writable or owned by that GID).

The bridge stays root: it is mcpelevator's own code and reads the registry. Docker-runner
servers and remote/openapi/graphql servers launch no local child and are unchanged. Every
local server shares the one UID, so servers are isolated from the control plane, not from
each other.
"""

from __future__ import annotations

import contextlib
import os
import stat
from collections.abc import Sequence
from pathlib import Path

from app.config import get_settings
from app.runners.cache import cache_root
from app.runners.repo import REPOS_DIRNAME

SETPRIV = "/usr/bin/setpriv"
# Root-only, in the data dir: the ids and child roots of the last full chown, so a boot
# with nothing changed skips the walk. Removed when the option is off, since root then
# writes into those directories again.
_MARKER = ".child-user"
# Image-wide caches every local child writes to (see the Dockerfile's ENV).
_SHARED_CACHE_ENV = ("npm_config_cache", "UV_CACHE_DIR")


def ids() -> tuple[int, int] | None:
    """``(uid, gid)`` children drop to, or ``None`` when the option is off."""
    settings = get_settings()
    if settings.child_uid is None:
        return None
    gid = settings.child_gid if settings.child_gid is not None else settings.child_uid
    return settings.child_uid, gid


def wrap(argv: Sequence[str]) -> list[str]:
    """``argv``, prefixed with the ``setpriv`` call that drops to the child user."""
    who = ids()
    if who is None:
        return list(argv)
    uid, gid = who
    return [
        SETPRIV,
        f"--reuid={uid}",
        f"--regid={gid}",
        "--clear-groups",
        "--inh-caps=-all",
        "--no-new-privs",
        "--",
        *argv,
    ]


def env(home: str | os.PathLike | None) -> dict[str, str]:
    """``HOME`` for a dropped child (root's home isn't writable to it): the server's cache
    directory. Empty when the option is off, so nothing changes for root children."""
    if ids() is None or home is None:
        return {}
    return {"HOME": str(home)}


def own(path: Path) -> None:
    """Hand a directory the control plane just created to the child user."""
    who = ids()
    if who is not None:
        os.lchown(path, *who)


def child_roots(data_dir: Path) -> set[Path]:
    """The directories the children write to: per-server caches, checkouts, and the shared
    npm/uv caches."""
    data = data_dir.resolve()
    roots = {cache_root(data), data / REPOS_DIRNAME}
    roots |= {Path(os.environ[k]).resolve() for k in _SHARED_CACHE_ENV if os.environ.get(k)}
    return roots


def prepare() -> None:
    """At boot, before the supervisor starts any child: make the data directory private to
    root and give the child user its own directories. No-op when the option is off."""
    who = ids()
    if who is None:
        with contextlib.suppress(OSError):
            (get_settings().data_dir.resolve() / _MARKER).unlink()
        return
    if os.geteuid() != 0:
        raise RuntimeError("MCPE_CHILD_UID needs mcpelevator to run as root, as it does in the image")
    if not os.access(SETPRIV, os.X_OK):
        raise RuntimeError(f"MCPE_CHILD_UID needs {SETPRIV} (Debian's util-linux)")
    # Everything the control plane creates from now on is private to it.
    os.umask(0o077)
    settings = get_settings()
    data = settings.data_dir.resolve()
    data.mkdir(parents=True, exist_ok=True)
    roots = child_roots(data)
    db = settings.resolved_db_path.resolve()
    for root in roots:
        # A cache env var pointed at the data dir (or above it), or a database inside a
        # child root, would hand the keys and the registry to the child user.
        if data.is_relative_to(root) or db.is_relative_to(root):
            raise RuntimeError(
                f"MCPE_CHILD_UID: {root} would give the child user the data directory or "
                f"the database; move it (npm_config_cache, UV_CACHE_DIR, MCPE_DB_PATH)"
            )
    # Traversable, not listable, so children reach their own directories and nothing else.
    os.chown(data, 0, 0)
    os.chmod(data, 0o711)
    private = {entry for entry in data.iterdir() if entry not in roots}
    private |= {Path(f"{db}{suffix}") for suffix in ("", "-wal", "-shm")}
    for entry in private:
        if not os.path.lexists(entry):
            continue
        os.lchown(entry, 0, 0)
        if not entry.is_symlink():
            os.chmod(entry, stat.S_IMODE(entry.stat().st_mode) & 0o700)
    marker = data / _MARKER
    done = " ".join([f"{who[0]}:{who[1]}", *sorted(map(str, roots))])
    for root in roots:
        root.mkdir(parents=True, exist_ok=True)
        os.lchown(root, *who)  # cheap, and covers a root deleted since the last walk
    if marker.is_file() and marker.read_text() == done:
        return
    for root in roots:
        _chown_tree(root, *who)
    marker.write_text(done)


def _chown_tree(root: Path, uid: int, gid: int) -> None:
    # lchown and no followlinks: a child can plant symlinks here.
    os.lchown(root, uid, gid)
    for dirpath, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            os.lchown(os.path.join(dirpath, name), uid, gid)
