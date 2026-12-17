# Quiesce inactive Servers and wake them on request

An enabled Server whose idle window (its own `idle_timeout_s`, else the global
setting; 0 = never) passes with no authenticated proxy traffic is quiesced by the
reconciler: the bridge stops, the observed state becomes `idle`, and the cached
tool list is kept for the UI. Quiescence is desired-state-aware — the Server stays
enabled, and the reconciler deliberately does not restart it — so "enabled" now
means "available on demand", not "process resident". The next `/s` request wakes
it: the proxy requests an activation and holds the request until readiness (bounded
by the startup timeout), reusing ADR-0001's bounded-activation machinery for the
wake path. Group (`/g`) traffic marks members active but does not wake them, since
a bundle mounts only running members and remounts on the reconcile after a wake.
Operator actions (stop, disable, delete, edit, retry) always override quiescence.

An open handshake-era MCP session on `/s` also holds quiescence off. Such a session
sits between requests with no stream open, and it lives in the bridge, so stopping the
bridge would end it under the client. The proxy opens a session when a response carries
`mcp-session-id` and closes it on the client's `DELETE`, and any stop of the unit clears
that server's sessions, since they died with the bridge. Clients often never send the
`DELETE`, so a session that no response has carried for an hour (`_SESSION_ABANDON_S`)
stops counting. That ceiling trades a server that never sleeps for one that may stop
under a client that pauses longer than an hour. Sessionless `2026-07-28` traffic has no
session to hold. Group (`/g`) sessions are not tracked: the hub's sessions live in the
control plane, not in a member's bridge, and group traffic does not wake members anyway.
A request that wakes a server counts as in flight from before the wake, so a startup
that outlasts the idle window can't quiesce the server again before that request gets
there.

What a server loses on quiescence is its process memory. Two things soften that. Local
(npx, uvx, command) servers get a state folder, `<data_dir>/state/<id>`, as
`XDG_DATA_HOME` and `XDG_STATE_HOME`, which survives quiescence, restarts and a cache
clear, and goes only when the server is deleted, so a server can keep an index or a
login on disk. And the startup health check runs on every activation, a wake included,
before the held request is released, so a check that loads what the server needs
doubles as a warm-up.

Quiescence has two modes (`idle_mode`, per Server or the runtime default). `stop`,
the default, is everything above. `park` keeps the processes, frozen, with their memory
moved to disk, and the wake resumes them in place; ADR-0006 covers it.
