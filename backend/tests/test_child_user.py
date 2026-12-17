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
    assert child_user.wrap(["npx", "-y", "pkg"], {"LD_PRELOAD": "x"}) == (
        ["npx", "-y", "pkg"], {"LD_PRELOAD": "x"}
    )
    assert child_user.env(True) == {}
    child_user.prepare()  # no-op, even when not root


def test_rejects_root_ids(monkeypatch):
    monkeypatch.setenv("MCPE_CHILD_UID", "0")
    with pytest.raises(ValueError):
        get_settings.__wrapped__()


def test_wrap_drops_to_the_child_user(child_uid):
    assert child_user.wrap(["npx", "-y", "pkg"], {"PATH": "/bin"}) == (
        [
            child_user.SETPRIV, "--reuid=99", "--regid=100", "--clear-groups",
            "--inh-caps=-all", "--no-new-privs", "--", "npx", "-y", "pkg",
        ],
        {"PATH": "/bin"},
    )


def test_setpriv_never_sees_loader_or_locale_variables(child_uid):
    """setpriv runs as root until it drops: LD_PRELOAD pointed at a server's own cache
    would run that library as root. Such variables are renamed for setpriv and put
    back by a sh step after the drop, by name only."""
    import subprocess

    env = {
        "PATH": os.environ["PATH"],
        "LD_PRELOAD": "/data/cache/s1/evil.so",
        "LC_ALL": "/data/cache/s1/locale",
        "GCONV_PATH": "/data/cache/s1",
        "TOKEN": "keep me",
        "LD_ODD_VALUE": "a b\nc \"$(id)\"",
    }
    argv, root_env = child_user.wrap(["/usr/bin/env"], env)
    assert not any(child_user._unsafe_as_root(key) for key in root_env)
    assert root_env["TOKEN"] == "keep me"
    assert not any(value in " ".join(argv) for value in env.values() if value != env["PATH"])

    # Run everything after setpriv: what the dropped process does.
    after = argv[argv.index("--") + 1:]
    out = subprocess.run(after, env=root_env, capture_output=True, text=True, check=True).stdout
    seen = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    for key in ("LD_PRELOAD", "LC_ALL", "GCONV_PATH", "TOKEN"):
        assert seen[key] == env[key]
    assert env["LD_ODD_VALUE"] in out
    assert not any(key.startswith("MCPE_HELD_") for key in seen)
    home = str(get_settings().data_dir.resolve() / "home")
    assert child_user.env(True) == {"HOME": home}
    assert child_user.env(False) == {}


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
    assert kwargs["env"]["HOME"] == child_user.env(True)["HOME"]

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
    for child_owned in (
        "cache", "cache/s1", "cache/s1/model.bin", "repos", ".npm-cache", "workspaces",
        "state",
    ):
        assert owners[str(data / child_owned)] == (99, 100)
    assert (data / "repos").is_dir() and (data / ".npm-cache").is_dir()


@pytest.mark.parametrize(
    ("key", "where", "message"),
    [
        ("UV_CACHE_DIR", "..", "child user"),  # an ancestor of the data dir
        ("MCPE_DB_PATH", "cache/registry.db", "child user"),  # the registry in a child root
        ("npm_config_cache", "shared/npm", "directly in"),  # behind a root-only folder
    ],
)
def test_prepare_refuses_unsafe_layouts(child_uid, tmp_path, monkeypatch, key, where, message):
    data = tmp_path.resolve() / "data"
    data.mkdir()
    monkeypatch.setenv("MCPE_DATA_DIR", str(data))
    monkeypatch.setenv(key, str((data / where).resolve()) if where != ".." else str(tmp_path.resolve()))
    get_settings.cache_clear()
    old_umask = os.umask(0o022)
    try:
        with (
            patch.object(os, "geteuid", return_value=0),
            patch.object(os, "access", return_value=True),
            patch.object(os, "chown") as chown,
            patch.object(os, "lchown") as lchown,
            pytest.raises(RuntimeError, match=message),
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
    # Nothing changed: the roots are re-owned, their contents aren't walked again,
    # except the hand-provisioned plugin workspaces, which every boot hands over.
    notebook = data / "workspaces" / "org.example/studio" / "srv" / "0" / "notebook.sqlite"
    notebook.parent.mkdir(parents=True)
    notebook.write_text("")
    again = walked()
    assert str(data / "cache") in again and str(data / "cache" / "s1") not in again
    assert str(notebook) in again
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
    # Not the cache dir: clearing the cache must not delete a server's saved state.
    assert unit._effective_child_env()["HOME"] == child_user.env(True)["HOME"]
    with pytest.raises(_AttemptFailed):
        await unit._run_shell("setup", "true", cwd=str(tmp_path), timeout=5, attempt=1, max_attempts=1)
    with pytest.raises(OSError):
        await unit._health_command("true", 5)
    assert [argv[0] for argv in spawned] == [child_user.SETPRIV, child_user.SETPRIV]
    assert all(argv[-4:-1] == ("/bin/sh", "-e", "-c") for argv in spawned)

    unit.cache_dir = None  # what a docker/remote unit has
    assert unit._child_exec("/bin/sh", "-c", "x")[0] == ["/bin/sh", "-c", "x"]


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


def test_permission_errors_hint_at_the_child_user(child_uid):
    from app.supervisor.hints import startup_hint

    lines = [
        "[mcpelevator] attempt 1/1: setup",
        "npm error code EACCES",
        "npm error path /usr/local/lib/node_modules",
    ]
    hint = startup_hint(lines, "npx", setup_failed=True)
    assert hint and "MCPE_CHILD_UID 99" in hint and hint.startswith("the setup script")
    assert "MCPE_APT_PACKAGES" in hint


def test_permission_errors_get_no_hint_when_off():
    from app.supervisor.hints import startup_hint

    lines = ["[mcpelevator] attempt 1/1: setup", "PermissionError: [Errno 13] Permission denied"]
    assert startup_hint(lines, "command", setup_failed=True) is None


def test_permission_hint_only_for_runners_that_drop(child_uid):
    from app.supervisor.hints import startup_hint

    lines = ["[mcpelevator] attempt 1/1: bridge", "Error: EACCES: permission denied, open '/x'"]
    assert startup_hint(lines, "command")
    assert startup_hint(lines, "docker") is None

async def test_plugin_workers_drop_too(child_uid, monkeypatch):
    """Authoring workers run the plugin author's code: third-party, like a server."""
    from types import SimpleNamespace

    from app.plugins import worker

    spawned: list[tuple] = []
    owned: list = []

    async def refuse(*argv, **kwargs):
        spawned.append((argv, kwargs))
        raise OSError("not spawned in this test")

    monkeypatch.setattr(worker.asyncio, "create_subprocess_exec", refuse)
    monkeypatch.setattr(child_user, "own", owned.append)
    author = SimpleNamespace(runtime="python", source="print('hi')")
    with pytest.raises(OSError):
        await worker.invoke(author, None, {}, None, request_id="probe")
    (argv, kwargs), = spawned
    assert argv[0] == child_user.SETPRIV and "--reuid=99" in argv
    assert argv[-1] == "print('hi')" and kwargs["env"] == {}
    assert [str(path) for path in owned] == [kwargs["cwd"]]


async def test_plugin_workers_unchanged_when_off(monkeypatch):
    from types import SimpleNamespace

    from app.plugins import worker

    spawned: list[tuple] = []

    async def refuse(*argv, **kwargs):
        spawned.append(argv)
        raise OSError("not spawned in this test")

    monkeypatch.setattr(worker.asyncio, "create_subprocess_exec", refuse)
    with pytest.raises(OSError):
        await worker.invoke(SimpleNamespace(runtime="python", source="x"), None, {}, None, request_id="p")
    assert spawned[0][0] != child_user.SETPRIV and spawned[0][-1] == "x"


def test_publication_runtime_keeps_the_child_ids(child_uid):
    """Its minimal env drops MCPE_*, yet its workflow steps start authoring workers."""
    from app.db.models import Server
    from app.runners import publication

    server = Server(id="p1", slug="p1", name="p1", runner="publication", command="rev", env={})
    assert publication.build(server).env == {"MCPE_CHILD_UID": "99", "MCPE_CHILD_GID": "100"}


def test_publication_runtime_env_empty_when_off():
    from app.db.models import Server
    from app.runners import publication

    server = Server(id="p1", slug="p1", name="p1", runner="publication", command="rev", env={})
    assert publication.build(server).env == {}
