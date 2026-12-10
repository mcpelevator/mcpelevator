"""MCPE_CHILD_UID: local children drop to an unprivileged user (app.runners.child_user)."""

from __future__ import annotations

import os
import stat
from unittest.mock import patch

import pytest

from app.bridge import host
from app.config import get_settings
from app.runners import cache as server_cache
from app.runners import child_user


@pytest.fixture
def child_uid(monkeypatch):
    monkeypatch.setenv("MCPE_CHILD_UID", "99")
    monkeypatch.setenv("MCPE_CHILD_GID", "100")
    get_settings.cache_clear()
    assert child_user.ids() == (99, 100)  # cached before a test clears os.environ
    yield
    monkeypatch.delenv("MCPE_CHILD_UID")
    monkeypatch.delenv("MCPE_CHILD_GID")
    get_settings.cache_clear()


def test_off_by_default_changes_nothing():
    assert child_user.ids() is None
    assert child_user.wrap(["npx", "-y", "pkg"]) == ["npx", "-y", "pkg"]
    assert child_user.env("/data/cache/x") == {}
    child_user.prepare()  # no-op, even when not root


def test_rejects_root_ids(monkeypatch):
    monkeypatch.setenv("MCPE_CHILD_UID", "0")
    with pytest.raises(ValueError):
        get_settings.__wrapped__()


def test_wrap_drops_to_the_child_user(child_uid):
    assert child_user.wrap(["npx", "-y", "pkg"]) == [
        child_user.SETPRIV, "--reuid=99", "--regid=100", "--clear-groups",
        "--inh-caps=-all", "--no-new-privs", "--", "npx", "-y", "pkg",
    ]
    assert child_user.env("/data/cache/x") == {"HOME": "/data/cache/x"}


def test_bridge_drops_local_children_but_never_the_docker_cli(child_uid):
    local = {"PATH": "/bin", "HOME": "/root", server_cache.BRIDGE_ENV_KEY: "/data/cache/s1"}
    with (
        patch.dict(host.os.environ, local, clear=True),
        patch.object(host, "_SharedStdioTransport", autospec=True) as stdio,
    ):
        host._build_transport({"command": "npx", "args": ["-y", "pkg"], "env": {}})
    kwargs = stdio.call_args.kwargs
    assert kwargs["command"] == child_user.SETPRIV
    assert kwargs["args"][-3:] == ["npx", "-y", "pkg"]
    assert kwargs["env"]["HOME"] == "/data/cache/s1"

    # The docker runner gets no cache dir: its CLI keeps root and the daemon socket.
    with (
        patch.dict(host.os.environ, {"PATH": "/bin"}, clear=True),
        patch.object(host, "_SharedStdioTransport", autospec=True) as stdio,
    ):
        host._build_transport({"command": "docker", "args": ["run"], "env": {}, "minimal_env": True})
    assert stdio.call_args.kwargs["command"] == "docker"


def test_prepare_hides_the_data_dir_and_hands_over_child_dirs(child_uid, tmp_path, monkeypatch):
    data = tmp_path.resolve() / "data"
    (data / "oauth").mkdir(parents=True)
    (data / "env.key").write_text("k")
    (data / "env.key").chmod(0o644)
    (data / "mcpelevator.db").write_text("")
    (data / "cache" / "s1").mkdir(parents=True)
    (data / "cache" / "s1" / "model.bin").write_text("")
    monkeypatch.setenv("MCPE_DATA_DIR", str(data))
    monkeypatch.setenv("npm_config_cache", str(data / ".npm-cache"))
    monkeypatch.delenv("MCPE_DB_PATH", raising=False)
    get_settings.cache_clear()

    owners: dict[str, tuple[int, int]] = {}

    def record(path, uid, gid):
        owners[os.fspath(path)] = (uid, gid)

    old_umask = os.umask(0o022)
    try:
        with (
            patch.object(os, "geteuid", return_value=0),
            patch.object(os, "access", return_value=True),
            patch.object(os, "chown", record),
            patch.object(os, "lchown", record),
        ):
            child_user.prepare()
        assert os.umask(0o022) == 0o077
    finally:
        os.umask(old_umask)

    def mode(path):
        return stat.S_IMODE(path.stat().st_mode)

    assert mode(data) == 0o711
    assert mode(data / "env.key") == 0o600
    assert mode(data / "oauth") & 0o077 == 0
    for private in ("", "env.key", "oauth", "mcpelevator.db"):
        assert owners[str(data / private).rstrip("/")] == (0, 0)
    for child_owned in ("cache", "cache/s1", "cache/s1/model.bin", "repos", ".npm-cache"):
        assert owners[str(data / child_owned)] == (99, 100)
    assert (data / "repos").is_dir() and (data / ".npm-cache").is_dir()


@pytest.mark.parametrize("key", ["UV_CACHE_DIR", "MCPE_DB_PATH"])
def test_prepare_refuses_to_hand_over_the_data_dir_or_database(child_uid, tmp_path, monkeypatch, key):
    data = tmp_path.resolve() / "data"
    data.mkdir()
    monkeypatch.setenv("MCPE_DATA_DIR", str(data))
    if key == "UV_CACHE_DIR":
        monkeypatch.setenv(key, str(tmp_path))  # an ancestor of the data dir
    else:
        monkeypatch.setenv(key, str(data / "cache" / "registry.db"))
    get_settings.cache_clear()
    old_umask = os.umask(0o022)
    try:
        with (
            patch.object(os, "geteuid", return_value=0),
            patch.object(os, "access", return_value=True),
            patch.object(os, "chown") as chown,
            patch.object(os, "lchown") as lchown,
            pytest.raises(RuntimeError, match="child user"),
        ):
            child_user.prepare()
    finally:
        os.umask(old_umask)
    chown.assert_not_called()
    lchown.assert_not_called()


def test_blank_values_mean_off(monkeypatch):
    monkeypatch.setenv("MCPE_CHILD_UID", "")
    monkeypatch.setenv("MCPE_CHILD_GID", " ")
    settings = get_settings.__wrapped__()
    assert settings.child_uid is None and settings.child_gid is None


def test_prepare_skips_the_walk_until_something_changes(child_uid, tmp_path, monkeypatch):
    data = tmp_path.resolve() / "data"
    (data / "cache" / "s1").mkdir(parents=True)
    monkeypatch.setenv("MCPE_DATA_DIR", str(data))
    monkeypatch.delenv("npm_config_cache", raising=False)
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.delenv("MCPE_DB_PATH", raising=False)
    get_settings.cache_clear()

    def walked() -> set[str]:
        owned: set[str] = set()
        old_umask = os.umask(0o022)
        try:
            with (
                patch.object(os, "geteuid", return_value=0),
                patch.object(os, "access", return_value=True),
                patch.object(os, "chown"),
                patch.object(os, "lchown", lambda path, uid, gid: owned.add(os.fspath(path))),
            ):
                child_user.prepare()
        finally:
            os.umask(old_umask)
        return owned

    assert str(data / "cache" / "s1") in walked()
    # Nothing changed: the roots are re-owned, their contents aren't walked again.
    again = walked()
    assert str(data / "cache") in again and str(data / "cache" / "s1") not in again
    # Turning the option off forgets the walk, so turning it back on walks again.
    monkeypatch.delenv("MCPE_CHILD_UID")
    get_settings.cache_clear()
    child_user.prepare()
    assert not (data / ".child-user").exists()
    monkeypatch.setenv("MCPE_CHILD_UID", "99")
    get_settings.cache_clear()
    assert str(data / "cache" / "s1") in walked()


async def test_unit_shells_drop_for_local_runners_only(child_uid, tmp_path, monkeypatch):
    import sys

    from app.db.models import Server
    from app.supervisor import unit as unit_module
    from app.supervisor.unit import ServerUnit, _AttemptFailed

    spawned: list[tuple] = []

    async def refuse(*argv, **kwargs):
        spawned.append(argv)
        raise OSError("not spawned in this test")

    monkeypatch.setattr(unit_module.asyncio, "create_subprocess_exec", refuse)
    unit = ServerUnit(Server(
        id="u1", slug="u1", name="u1", runner="command", command=sys.executable,
        args=[], env={}, setup_script="true", config_hash="h",
    ))
    assert unit.cache_dir is not None
    assert unit._effective_child_env()["HOME"] == str(unit.cache_dir)
    with pytest.raises(_AttemptFailed):
        await unit._run_shell("setup", "true", cwd=str(tmp_path), timeout=5, attempt=1, max_attempts=1)
    with pytest.raises(OSError):
        await unit._health_command("true", 5)
    assert [argv[0] for argv in spawned] == [child_user.SETPRIV, child_user.SETPRIV]
    assert all(argv[-4:-1] == ("/bin/sh", "-e", "-c") for argv in spawned)

    unit.cache_dir = None  # what a docker/remote unit has
    assert unit._child_argv("/bin/sh", "-c", "x") == ["/bin/sh", "-c", "x"]


async def test_account_setup_commands_drop_too(child_uid, tmp_path, monkeypatch):
    from app.account_setup import runtime

    spawned: list[tuple] = []

    async def refuse(*argv, **kwargs):
        spawned.append(argv)
        raise OSError("not spawned in this test")

    monkeypatch.setattr(runtime.asyncio, "create_subprocess_exec", refuse)
    desktop = runtime.Desktop(tmp_path, {})
    with pytest.raises(Exception):
        await desktop.run(["git", "rev-parse", "HEAD"])
    assert spawned[0][0] == child_user.SETPRIV and spawned[0][-3:] == ("git", "rev-parse", "HEAD")
