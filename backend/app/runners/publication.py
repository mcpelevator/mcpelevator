"""Launch the host's read-only publication runtime for one Server revision."""

import sys
from pathlib import Path

from app.config import get_settings
from app.db.models import Server
from app.runners import child_user
from app.runners.base import ProcessSpec, register


@register("publication")
def build(server: Server) -> ProcessSpec:
    runtime = Path(__file__).resolve().parents[1] / "plugins" / "publication_runtime.py"
    return ProcessSpec(
        command=sys.executable,
        args=[
            "-I",
            str(runtime),
            str(get_settings().resolved_db_path.resolve()),
            server.id,
            server.command,
            str(get_settings().data_dir.resolve() / "plugins"),
        ],
        minimal_env=True,
        # The minimal env drops MCPE_*, but the runtime's workflow steps start authoring
        # workers (app.plugins.worker), which must still drop to MCPE_CHILD_UID.
        env=_child_user_env(),
        publication_revision=f"{server.id}/{server.owner_generation}/{server.command}",
        disabled_tools=list(server.disabled_tools or []),
        tool_overrides=dict(server.tool_overrides or {}),
    )


def _child_user_env() -> dict[str, str]:
    who = child_user.ids()
    if who is None:
        return {}
    return {"MCPE_CHILD_UID": str(who[0]), "MCPE_CHILD_GID": str(who[1])}
