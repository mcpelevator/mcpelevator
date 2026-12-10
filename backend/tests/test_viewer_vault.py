"""Exercise the shipped container entrypoint as an operator running a command."""

import os
import subprocess
from pathlib import Path


def test_serving_commands_share_the_image_vault_on_restart(tmp_path):
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, body in {
        "dbus-daemon": "echo unix:path=/synthetic-session",
        # Opaque fingerprint stands in for the OS vault unlocking on the same key.
        "gnome-keyring-daemon": 'cksum > "$XDG_DATA_HOME/fingerprint"',
    }.items():
        executable = tools / name
        executable.write_text("#!/bin/sh\n" + body + "\n")
        executable.chmod(0o755)
    env = {
        "MCPE_DATA_DIR": str(tmp_path / "data"),
        "PATH": f"{tools}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }
    entrypoint = Path(__file__).parents[2] / "scripts/docker-entrypoint.sh"
    command = [
        "sh",
        str(entrypoint),
        "sh",
        "-ec",
        (
            'test "$DBUS_SESSION_BUS_ADDRESS" = unix:path=/synthetic-session && '
            'cat "$MCPE_DATA_DIR/account-vault/fingerprint"'
        ),
    ]
    first = subprocess.run(
        command, env=env, capture_output=True, text=True, check=False
    )
    assert first.returncode == 0, first.stderr
    assert first.stdout.strip()
    second = subprocess.run(
        command, env=env, capture_output=True, text=True, check=True
    )
    assert first.stdout == second.stdout


def test_vault_runs_as_the_child_user_when_servers_do(tmp_path):
    """With MCPE_CHILD_UID, dropped servers must reach the bus and keyring: both daemons
    start through setpriv as that user, which owns the vault and the bus directory."""
    tools = tmp_path / "bin"
    tools.mkdir()
    log = tmp_path / "log"
    for name, body in {
        "chown": f'echo "chown $*" >> {log}',
        # The UID already has a passwd entry here, so /etc is left alone.
        "getent": "exit 0",
        # Record the drop, then run what follows "--" as the real setpriv would.
        "setpriv": f'echo "setpriv $*" >> {log}; while [ "$1" != -- ]; do shift; done; shift; exec "$@"',
        "dbus-daemon": "echo unix:path=/synthetic-session",
        "gnome-keyring-daemon": "cat > /dev/null",
    }.items():
        executable = tools / name
        executable.write_text("#!/bin/sh\n" + body + "\n")
        executable.chmod(0o755)
    data = tmp_path / "data"
    env = {
        "MCPE_DATA_DIR": str(data),
        "MCPE_CHILD_UID": "99",
        "MCPE_CHILD_GID": "",  # blank: the UID, as in the app
        "PATH": f"{tools}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
    }
    entrypoint = Path(__file__).parents[2] / "scripts/docker-entrypoint.sh"
    subprocess.run(
        ["sh", str(entrypoint), "sh", "-ec", 'test -n "$DBUS_SESSION_BUS_ADDRESS"'],
        env=env, capture_output=True, text=True, check=True,
    )
    lines = log.read_text().splitlines()
    assert lines[0].startswith(f"chown -R 99:99 {data}/account-vault {tmp_path}/mcpe-vault.")
    drop = "setpriv --reuid=99 --regid=99 --clear-groups --inh-caps=-all --no-new-privs --"
    assert [line.split(" -- ")[1].split()[0] for line in lines[1:]] == [
        "dbus-daemon", "gnome-keyring-daemon",
    ]
    assert all(line.startswith(drop) for line in lines[1:])
    assert data.stat().st_mode & 0o777 == 0o711
