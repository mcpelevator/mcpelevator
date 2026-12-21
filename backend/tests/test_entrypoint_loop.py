"""The shipped entrypoint pins the control plane to the stdlib event loop."""

import os
import subprocess
from pathlib import Path

ENTRYPOINT = Path(__file__).parents[2] / "scripts/docker-entrypoint.sh"


def _loop_seen_by_the_cmd(tmp_path, **extra) -> str:
    env = {
        "MCPE_DATA_DIR": str(tmp_path / "data"),
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/synthetic-session",
        **extra,
    }
    done = subprocess.run(
        ["sh", str(ENTRYPOINT), "sh", "-c", 'printf %s "${UVICORN_LOOP-unset}"'],
        env=env, capture_output=True, text=True, check=True,
    )
    return done.stdout


def test_a_recreated_container_with_an_old_cmd_still_runs_asyncio(tmp_path):
    """A container recreated from its old config (docker's own recreate, Unraid's
    update tools) keeps the CMD it was created with, which may predate `--loop
    asyncio`. On uvloop idle mode park fails and leaks servers (ADR-0006), so the
    entrypoint, which always comes from the current image, sets uvicorn's loop."""
    assert _loop_seen_by_the_cmd(tmp_path) == "asyncio"


def test_an_operator_can_still_choose_the_loop(tmp_path):
    assert _loop_seen_by_the_cmd(tmp_path, UVICORN_LOOP="uvloop") == "uvloop"
