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
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from app.config import get_settings
from app.runners.cache import cache_root, state_root
from app.runners.repo import REPOS_DIRNAME

SETPRIV = "/usr/bin/setpriv"
# Root-only, in the data dir: the ids and child roots of the last full chown, so a boot
# with nothing changed skips the walk. Removed when the option is off, since root then
# writes into those directories again.
_MARKER = ".child-user"
HOME_DIRNAME = "home"
# The Secret Service keyring scripts/docker-entrypoint.sh starts, as the child user when
# this is on, so dropped servers can reach their saved sessions.
VAULT_DIRNAME = "account-vault"
# Plugin workspaces (app.plugins.changes.workspace_directory): an approved plugin's worker
# reads and writes the bound Server's workspace, and so does that Server, both as the
# child user. Operators add them by hand, so prepare() hands them over on every boot.
WORKSPACES_DIRNAME = "workspaces"
# Held back from setpriv's root stage and restored after the drop: every LD_*/LC_* and
# locale variable, plus the rest of what glibc itself ignores for a setuid program
# (unsecvars.h). All are plain shell names, so ``export`` can put them back.
_LOADER_VAR = re.compile(r"(LD|LC)_[A-Za-z0-9_]+")
_GLIBC_UNSECURE = frozenset({
    "GCONV_PATH", "GETCONF_DIR", "GLIBC_TUNABLES", "HOSTALIASES", "LANG", "LANGUAGE",
    "LOCALDOMAIN", "LOCPATH", "MALLOC_TRACE", "NIS_PATH", "NLSPATH", "RESOLV_HOST_CONF",
    "RES_OPTIONS", "TMPDIR", "TZDIR",
})
_HELD = "MCPE_HELD_"
# Image-wide caches every local child writes to (see the Dockerfile's ENV).
_SHARED_CACHE_ENV = ("npm_config_cache", "UV_CACHE_DIR")


def ids() -> tuple[int, int] | None:
    """``(uid, gid)`` children drop to, or ``None`` when the option is off."""
    settings = get_settings()
    if settings.child_uid is None:
        return None
    gid = settings.child_gid if settings.child_gid is not None else settings.child_uid
    return settings.child_uid, gid


def wrap(argv: Sequence[str], env: Mapping[str, str]) -> tuple[list[str], dict[str, str]]:
    """``(argv, env)`` that run ``argv`` with ``env`` as the child user.

    ``setpriv`` starts as root, so it must never see a variable that makes the loader or
    libc load code or data from a path the child controls (``LD_PRELOAD`` into a server's
    own cache, say): those are renamed out of the way and a ``sh`` step put back after the
    drop, by name only, so no value ever reaches a command line."""
    who = ids()
    if who is None:
        return list(argv), dict(env)
    uid, gid = who
    held = sorted(key for key in env if _unsafe_as_root(key))
    safe = {key: value for key, value in env.items() if key not in held}
    safe.update({_HELD + key: env[key] for key in held})
    if held:
        restore = "".join(f'export {k}="${{{_HELD}{k}}}"; unset {_HELD}{k}; ' for k in held)
        argv = ["/bin/sh", "-c", restore + 'exec "$@"', "sh", *argv]
    drop = [
        SETPRIV,
        f"--reuid={uid}",
        f"--regid={gid}",
        "--clear-groups",
        "--inh-caps=-all",
        "--no-new-privs",
        "--",
    ]
    return [*drop, *argv], safe


def _unsafe_as_root(key: str) -> bool:
    return bool(_LOADER_VAR.fullmatch(key)) or key in _GLIBC_UNSECURE


def env(dropped: bool) -> dict[str, str]:
    """``HOME`` for a dropped child, since root's isn't writable to it: one persistent
    ``<data>/home`` they all share, as root's children shared ``/root``. Not the server's
    cache, which clearing deletes. Empty when the option is off or the child isn't dropped."""
    if ids() is None or not dropped:
        return {}
    return {"HOME": str(get_settings().data_dir.resolve() / HOME_DIRNAME)}


def own(path: Path) -> None:
    """Hand a directory the control plane just created to the child user."""
    who = ids()
    if who is not None:
        os.lchown(path, *who)


def child_roots(data_dir: Path) -> set[Path]:
    """The directories the children write to: per-server caches and state folders,
    checkouts, their home, the account vault, plugin workspaces, and the shared npm/uv
    caches."""
    data = data_dir.resolve()
    roots = {
        cache_root(data), state_root(data), data / REPOS_DIRNAME, data / HOME_DIRNAME, data / VAULT_DIRNAME,
        data / WORKSPACES_DIRNAME,
    }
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
        # Below a folder inside the data dir, it would sit behind a root-only parent.
        if root.is_relative_to(data) and root.parent != data:
            raise RuntimeError(
                f"MCPE_CHILD_UID: {root} must be directly in {data} or outside it "
                f"(npm_config_cache, UV_CACHE_DIR)"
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
    # Workspaces are provisioned by hand, usually as root and after a boot, so walk them
    # every time. Safe here: no child runs yet to swap a path for a symlink mid-walk.
    _chown_tree(data / WORKSPACES_DIRNAME, *who)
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
