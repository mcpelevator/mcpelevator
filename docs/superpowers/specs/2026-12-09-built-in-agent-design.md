# Built-in agent design

## Intent

mcpelevator gets a built-in AI agent that can do anything the built-in control MCP can do
(install, start, stop, restart and reconfigure servers, read logs, run diagnostics, manage
groups, tokens, users and settings, search the catalog, call a hosted server's tools), driven
by a model the operator connects to over an AI API. mcpelevator never runs the model itself:
it connects to vLLM, NanoGPT, OpenCode Zen, OpenRouter, Ollama, OpenAI, Anthropic and as many
other providers as possible.

The agent is used three ways:

- **Chat.** A chat panel that can be opened from any page of the SPA.
- **Event triggers.** The agent runs on its own when something happens to the instance (a
  server fails, goes unhealthy, a config changes...).
- **Schedules.** Cron-style runs ("every morning, check health and summarize problems").

What the agent may do is governed by role-based controls, and an unattended run that wants to
change something follows the rule the operator chose: **the trigger's pre-authorized tool set
runs without asking; anything outside it pauses for approval instead of failing.**

## Goals

- One agent, three entry points (chat, event trigger, schedule), all producing the same kind
  of persisted **Agent run**: a conversation with its tool calls, readable in the chat panel.
- Every tool the control MCP exposes is available to the agent, and nothing else.
- The agent never exceeds the permissions of the user it acts for. All its tool calls pass
  through the same `/api` routes and `policy` checks as the UI and the control MCP.
- Role-based limits on top of that ceiling: per-profile tool tier, allow/deny lists, and which
  calls need a confirmation.
- Maximum provider coverage by configuration, not code: a provider is a preset (data), and
  three wire formats cover nearly every provider.
- Runs survive a restart, including a run paused for approval.

## Non-goals

- A model baked into the image. The optional **Local model** (see below) is a separate
  download an admin starts; the image carries no engine and no weights. Bigger local models
  are reached by pointing a provider at Ollama/LM Studio/vLLM elsewhere.
- GPU inference for the Local model. It is a CPU build for simple tasks.
- Hardcoded model lists, a default model, or a per-model capability table anywhere in the
  code. (The Local model's choices live in the external model registry, not the code.)
- Native cloud-auth-only providers (AWS Bedrock with SigV4, Vertex AI with service accounts)
  in v1. They are reachable through OpenRouter or a LiteLLM proxy and can be a fourth wire
  format later.
- New tools beyond the control MCP's. The agent's power grows when the control MCP's does.
- Isolation. Like the rest of mcpelevator, this is authorization, not isolation.

## Anti-goals (a failure even if it works)

- The agent can do something its user couldn't do in the UI.
- An unattended run silently performs a change outside its trigger's pre-authorized set.
- A provider API key, a sealed server secret or a control credential appears in a run
  transcript, a log line, or a response to the browser.
- A crash-looping server spawns an unbounded number of agent runs (cost and noise storm).
- Adding a provider requires writing code; using a new model requires an mcpelevator release.

## Constraints

- Backend dependencies stay lean (lockfile-driven, `uv lock`). Provider adapters are written
  on `httpx`, already a dependency. No agent framework.
- SQLite is the source of truth. Agent configuration and runs are DB rows.
- `principal.resolve` is the ONE place WHO is resolved; `policy` is the ONE place WHAT is
  allowed. The agent adds no parallel rule set for the control plane; its own extra limits
  (tiers, allow/deny, confirmations) are enforced in one agent-side gate.
- Secrets follow `sealed.py`: provider API keys are sealed, masked as `<hidden>`, `<hidden>`
  sent back keeps them, and they are decrypted only in the provider client. Sealed server
  values are decrypted only in `runners.build_spec` and in `sealed.open_for_execution`, which
  only the approval executor calls (see Approvals).
- Debug mode logs pass through `debug.scrub`; never log a usable credential.
- Svelte 5 runes; shared components rather than per-page copies; UI copy uses `GLOSSARY.md`
  terms (add **Agent**, **Agent profile**, **Agent run**, **Agent trigger**, **Provider**,
  **Approval** to it).
- A new meaning for an existing control MCP tool, or a new tool, keeps the control MCP's
  descriptions and `INSTRUCTIONS` current — the agent sees exactly those descriptions as its
  tool docs, the same as an external agent.
- Prompt injection is real here: server logs, catalog entries, repository READMEs and
  `call_server_tool` results are untrusted text the model reads. The pre-authorized set and
  approvals are the mitigation; the design must not rely on the model ignoring instructions
  in tool output.

## Approaches considered

1. **In-process agent in the control plane with our own small provider adapters (chosen).**
   A `backend/app/agent/` package runs agent loops as asyncio tasks in the control-plane
   process; runs and approvals are SQLite rows; tools are the control MCP's, called
   in-process under the run's identity so the `/api` + `policy` path is reused; three wire
   formats on `httpx`. No new dependencies; we own the adapters and their per-backend quirks.
2. **Same, with pydantic-ai as the model layer.** More native providers out of the box and
   built-in approval-deferred tools, but a large, fast-moving dependency in a deliberately
   lean backend, and its message model would need converting to persist and resume runs.
3. **A separate agent process speaking to `/api/mcp` over HTTP.** Fault isolation and exact
   parity with external agents, but needs a new short-lived user-bound credential per run,
   IPC for streaming and approvals, and buys little because agent loops are I/O-bound.

The operator chose 1, with a provider registry for breadth (below).

## Design

### Providers

A **Provider** is a configured connection to an AI API: a name, a preset (or "custom"), a
base URL, a wire format, an auth style, a sealed API key (optional: local servers often need
none), and optional extra headers (sealed per key like server headers).

**Wire formats** (one adapter each, `backend/app/agent/providers/`):

- `openai_chat` — OpenAI Chat Completions with `tools`/`tool_calls`, streaming. Covers vLLM,
  NanoGPT, OpenCode Zen's unified endpoint, OpenRouter, Groq, Together, Fireworks, DeepSeek,
  Mistral, xAI, Cerebras, DeepInfra, Gemini's OpenAI-compatible endpoint, Ollama, LM Studio,
  llama.cpp server, a LiteLLM proxy, and OpenAI itself.
- `anthropic_messages` — Anthropic Messages with `tool_use`/`tool_result`, streaming. Covers
  Anthropic and Anthropic-compatible endpoints (e.g. OpenCode Zen's `/zen/v1/messages`).
- `openai_responses` — OpenAI Responses API with function tools. Covers OpenAI's newer API and
  providers that route some models there (OpenCode Zen GPT models, NanoGPT).

Adapters translate between one internal message/tool-call model (what runs persist) and the
wire format, and normalize usage (input/output tokens) and stop reasons.

**Auth styles:** `bearer` (`Authorization: Bearer`), `x-api-key` (Anthropic), `api-key`
header (Azure OpenAI), `none`, plus arbitrary extra headers.

**Presets** are data: one entry per provider with display name, default base URL, wire
format, auth style, and how to list models (path + response shape). They live in one module
(`agent/presets.py`), one entry per provider, like catalog sources are one module + one line.
v1 ships roughly 25 presets, including vLLM, NanoGPT, OpenCode Zen, Synthetic, OpenRouter, Ollama, LM
Studio, llama.cpp, LiteLLM proxy, OpenAI, Anthropic, Gemini (OpenAI-compatible), Groq,
Together, Fireworks, DeepSeek, Mistral, xAI, Cerebras, DeepInfra and Azure OpenAI, plus
**Custom (OpenAI-compatible)**, **Custom (Anthropic-compatible)** and **Custom (OpenAI
Responses)**. Preset base URLs must be checked against the provider's live docs when written
(sources disagree for NanoGPT's host and for which OpenCode Zen endpoint serves Claude);
every preset field stays editable on the provider. A preset's model-listing endpoint is
independent of its wire format: Synthetic, for example, is documented (secondhand) as listing
models at the OpenAI-style `https://api.synthetic.new/openai/v1/models` while serving inference
over Anthropic Messages at `https://api.synthetic.new/anthropic`.

**Models are never hardcoded.** The model picker loads the provider's model list live
(`GET <base>/models` or the preset's listing path), cached for a few minutes with a refresh
control, and always allows typing a model id by hand (for providers that don't list, or list
wrongly). There is no default model: a new profile or trigger has an empty model until one is
chosen. Capabilities (tool calling, context length) come from the provider's listing metadata
when it carries them (OpenRouter's `supported_parameters`, for example) and otherwise from the
**Test** action.

**Test** sends a tiny tool-calling request to the chosen provider+model and reports: reachable,
authenticated, model exists, tool calls work. A failure names the likely cause (for vLLM: not
started with `--enable-auto-tool-choice` and a `--tool-call-parser`). Test never stores
anything.

Provider calls go out from the control plane with no caller headers forwarded, with timeouts,
and honor the container's proxy settings like other outbound `httpx` calls.

### Agent profiles

An **Agent profile** is a named, reusable configuration: provider, model, system prompt
(appended to a fixed base prompt that describes mcpelevator and the tool rules), sampling
options (temperature, max output tokens, and a free-form JSON object of extra request
parameters passed through verbatim — this is where vLLM/OpenRouter-specific options such as
`top_k`, `repetition_penalty`, `reasoning` or provider routing go), and limits (max steps per
run, max total tokens per run, wall-clock timeout).

Its **tool policy**:

- **Tier ceiling**, derived from the annotations every control MCP tool already carries:
  `read` (`_READ`), `add` (`_ADD`), `write` (`_WRITE`), `destructive` (`_DESTRUCTIVE`). A
  profile at `add` can use read and add tools only.
- **Allow / deny lists** by tool name, applied after the tier (deny wins).
- **One exhaustive tool classification.** The agent gate keys off a single table in the
  agent package with an entry for EVERY control MCP tool: its tier, and three flags that the
  annotations can't express: *writes launch config* (host-code, below), *invokes a hosted
  tool* (`call_server_tool`, health-check edits, below), and *changes privilege* (settings,
  users, tokens, credentials, identity links). A test fails CI when a tool registered on the
  control MCP has no entry (like `test_create_server_names_every_runner`), so a new tool can't
  slip past the gate by being missing from a name list. Privilege-changing tools are in the
  default confirm set, and the agent's own configuration is never editable by its runs.
- **Host-code calls**: calls that make the host execute something are classified apart from
  their annotation tier, because they are where prompt injection from a catalog entry or a
  README would land. Every tool flagged *writes launch config* (today: `create_server`,
  `update_server`, `clone_server`, `import_servers`, `import_server_definition`,
  `commit_blueprint`, `install_from_catalog`, `install_from_repository`) is host-code when the
  call creates a local-runner or `docker` server, or changes any field of one that is NOT on a
  named safe list. Creating a server disabled doesn't make it safe (import-then-enable would
  bypass the gate), so the classification is on the write itself. A test covers
  `import_server_definition` followed by `enable_server`. The safe
  list is an allowlist of fields that cannot make the host run anything (name, slug,
  `disabled_tools`, `tool_overrides`, idle timeout, auth provider, exposure, timeouts...);
  everything else, including `command`, `args`,
  `runner`, `env` (e.g. `LD_PRELOAD`, `NODE_OPTIONS`), `setup_script`, `repo_url`, `repo_ref`,
  `post_clone_script`, `health_check_command` and the image, is host-code. An allowlist, not a
  denylist, so a launch field added later is host-code until someone decides otherwise. A test
  enumerates every `ServerCreate`/`ServerUpdate` field and fails when one is on neither list
  (like `test_portable_covers_every_launch_field`), and covers single-field updates such as a
  `setup_script`-only change. The gate inspects the arguments to decide. (These tools are
  `_ADD`/`_WRITE`, so a name-only tier would leave them unconfirmed.)
- **`call_server_tool`** is a gateway to every tool on every hosted server, so its policy is
  keyed on (server, tool), not the name alone: a profile allows it per server (or per server +
  tool), and it is in no tier by default. The built-in `mcpelevator` server is never a valid
  target, so a deny list can't be bypassed by calling a control tool through it.
- **Deferred hosted-tool calls** get the same gate. Setting or changing `health_check_tool`
  or `health_check_arguments` (on any runner, remote included) makes the supervisor call that
  hosted tool later, at startup and on every interval (`unit._health_tool_call`), with no
  restart. So the gate treats such an edit exactly as a `call_server_tool(server, tool)` with
  those arguments, for the policy, the confirm set and pre-authorized sets. The general rule:
  any argument that makes mcpelevator invoke a hosted tool later is gated as that invocation.
  A test covers configuring a tool the profile forbids as a health check.
- **Confirm set**: calls that need a human yes before they run, defaulting to every
  `destructive` tool and every host-code call. Every confirmation, in chat or unattended, is
  an Approval (below); in chat it shows inline in the run, so a closed drawer just leaves the
  run paused with a badge.

Tools outside the profile's policy are not offered to the model at all (not listed), and are
refused if the model calls one anyway.

Admins create providers and profiles. Each profile has a visibility: admins only, or all users
with the agent enabled. Members use profiles; they don't see provider API keys or base URL
headers.

### Local model (optional download)

An admin can download a small CPU model and run it inside the container, for simple tasks
with tool calling when no AI API is wanted. Nothing ships in the image and nothing is
downloaded until an admin asks.

**Two parts.** The *engine* is llama.cpp's prebuilt CPU `llama-server` (OpenAI-compatible,
tool calling with `--jinja`). The *model* is one GGUF file.

**The model registry** is a separate public repository,
[`mcpelevator/model-registry`](https://github.com/mcpelevator/model-registry), holding one `registry.json`, so the choice of models changes
without an mcpelevator release and no model list lives in this codebase. Each entry has: id,
display name, one-line "good for" text, download URL (a Hugging Face `resolve` URL or a path
relative to the registry), size in bytes, SHA-256, quantization, context length, minimum free
RAM, license name and URL, an optional chat template (Jinja text), whether to turn the
model's thinking off (sent per request as `chat_template_kwargs`), the minimum engine build,
and when and on which engine build the registry's CI last verified it. The document has a `schema_version`;
mcpelevator refuses a version it doesn't know.

- **Data only, never a command line.** An entry has no free-form `llama-server` arguments.
  mcpelevator builds the whole argv itself from typed fields: the context length (capped by
  the instance setting), the chat template (written by mcpelevator to a file it names and
  passed with `--jinja --chat-template-file`), and its own loopback host, port, API key,
  thread cap and model path. The API key is hex, so it can never start with `-` and be read
  as a flag. No entry field can name a host, port, key or file path, so a
  registry can't expose the server, change its key, or make it read or write elsewhere. A
  setting a future model needs becomes a new typed field and a schema version, not argv.
  Download URLs must be `https`; text fields are shown as plain text, never as HTML.

- **Signed.** The registry publishes `registry.json.sig`, an Ed25519 signature made with a
  key held by the maintainer, not by CI. mcpelevator embeds the public key and refuses an
  unsigned or badly signed registry (`cryptography` is already a dependency).
- **Verified by CI.** The registry repo's CI checks the schema, downloads every file, checks
  size and hash, then starts the pinned engine with each model and runs a small tool-calling
  check (pick the right tool from several, pass well-formed arguments, answer without a tool
  when none fits, act on a tool's result), on x64 and arm64. The build step publishes only
  entries with a passing report and stamps each with when and on which engine build it
  passed. "Capable of tool calling" is a tested fact, not a claim. The registry's CI pins its
  own engine (`engine.json`); it and mcpelevator's pin move together.
- **Overridable.** Settings carry the registry URL and public key, so a fork, a company mirror
  or an air-gapped copy (with files served relative to it) works the same way.
- **No rollback, no freeze.** The signed document carries a `sequence` that every published
  version increases, and an `expires_at` (90 days after the build; the maintainer re-signs,
  and the registry's weekly CI run fails three weeks ahead as the reminder).
  mcpelevator refuses a registry whose sequence is below its **floor**, so a replayed older
  file can't bring back a withdrawn entry. The floor is the higher of two values:
  - the highest sequence this instance has accepted for that public key, kept in the
    database (not in the cache, so clearing the cache or `<data_dir>/local-model/` doesn't
    lower it, and switching the URL to a mirror of the same key doesn't either);
  - for the default key only, a minimum sequence embedded in each mcpelevator release and
    raised when one ships. A fresh install or a wiped database therefore starts at the
    registry as it stood at that release, not at zero.

  The cached copy is only ever replaced by a newer verified one. Past `expires_at` (a blocked
  or stale fetch), nothing new can be downloaded; models already downloaded keep working. A
  different public key (a fork or company registry) is a different lineage: its floor starts
  at zero, so its first fetch trusts any unexpired document signed by that key. That is stated
  in Settings when the key is changed, and `expires_at` bounds how old that document can be.
  Withdrawing a model therefore also means releasing mcpelevator with a raised floor when
  the withdrawal is urgent.
- **Withdrawal.** An entry the newer registry drops or marks `withdrawn` (with a reason) can't
  be downloaded. If it's already downloaded, the Local model refuses to start it and shows
  the reason; the admin removes it or picks another model.
- The registry is cached in `<data_dir>`, refreshed on opening the Local model page and at
  most daily, and the last good copy is used when the fetch fails (subject to the rules
  above).

**The engine is pinned in mcpelevator's code, not the registry.** The engine is executable
code; a model is data. Pinning the engine (release tag plus per-architecture asset URL and
SHA-256) in a reviewed module means a compromised registry can't make an instance download
and run a new binary. Bumping it is an ordinary PR, like a lockfile. A registry entry that
needs a newer engine than the instance pins shows "needs a newer mcpelevator" and can't be
downloaded. An architecture without a prebuilt asset shows the feature as unavailable.

**Download.** Settings → Agent → Local model lists the registry's entries with size, RAM need,
license and "good for" text. Download checks free disk first, fetches the engine (if not
present) and the model into `<data_dir>/local-model/`, resumes an interrupted transfer, and
verifies size and SHA-256 before moving the file into place; a mismatch deletes it. Progress
streams to the page. **Remove** deletes the files. One model is active at a time; others can
stay downloaded.

**Running.** A supervised process (`agent/local_model.py`), not an MCP server unit:

- Loopback only, on a free port, with a random per-process API key (`--api-key`) so other
  local processes can't use it.
- Started on demand by the first request, held until ready (like idle wake), and stopped
  after an idle timeout (default 10 minutes).
- Bounded: a thread cap (default half the cores), lowered CPU priority (`nice`), the entry's
  context length capped by a setting, one request at a time with the rest queued. Before
  starting, it checks free RAM against the entry's minimum and refuses with a clear reason.
- Its log is kept like a server's log, and its start/stop/failure reach the container log.

**As a provider.** An active local model appears as a built-in provider named **Local model**
(`openai_chat`, locality `local`, base URL and key managed by mcpelevator, not editable). It
is picked in profiles and triggers like any provider; the model id is the registry entry.
Test works as for any provider. Everything else (tiers, approvals, data exposure) applies
unchanged; small models pick wrong tools more often, so approvals remain the backstop.

**Licensing.** mcpelevator downloads on the admin's request and redistributes nothing; the
license is shown and must be acknowledged before the first download of an entry.

### Data exposure (operator's choice)

What the model sees, and what the agent may write in plain text, are settings rather than
fixed rules. Admins set them; a trigger or schedule owner may tighten them for their own
trigger, never loosen them.

**What reaches the model** — two settings:

- *Provider locality* (per provider): `local` or `remote`, shown next to every provider in
  Settings and the profile picker so it's clear where a run's data goes. Presets default
  sensibly (Ollama, LM Studio, llama.cpp and vLLM `local`; hosted APIs `remote`); the admin can
  change it (a vLLM on another network is `remote`).
- *Result masking* (per profile, applied only when the profile's provider is `remote`):
  - `standard` (default): tool results go to the model as returned, except credentials (below).
  - `masked`: additionally, before a result is sent to the provider, log lines are passed
    through the server's own secret-value hiding (`sealed`'s stream hiding) plus
    `debug.scrub`, and plain env/header values are replaced with `<value withheld>` (keys stay
    visible). The UI states the trade-off: the agent diagnoses failures less well, because the
    log tail is usually the answer.

**Credentials** — per profile:

- `withhold` (default): credential-minting tools (`create_token`, `create_user_credential`,
  and any tool the classification flags as returning a credential) run, but the model receives
  "credential created, shown to the user"; the plaintext goes only to the chat panel (shown
  once, like the UI's token dialog) and is never stored in the transcript.
- `disabled`: those tools are not offered to the model at all.

There is no setting that sends a minted credential to the model.

**Plain values the agent writes** — per profile:

- `allow` (default): the agent may write plain (non-secret) env values, headers and scripts,
  and approvers see them in full (see Approvals).
- `secret_only`: every env value and header value the agent writes is sealed (treated as if
  listed in `secret_env`); scripts and commands stay visible because an approver must read
  them to judge them. Approvers then never see an env value the model wrote, at the cost that
  those values can't be read back later in the UI either.

**Where the values live and when they're read.** The admin's values are on the profile (masking,
credentials, plain values) and the provider (locality). A trigger or schedule owner's tighter
values are nullable columns on the trigger row (NULL = use the profile's); a write that would
loosen one is refused. At run start the *effective* values are resolved once: profile, then
the trigger's tighter overrides, plus the provider's locality. They go into the run snapshot
with the rest of the profile. A change made mid-run can only tighten that run, never loosen
it. Each provider call uses the stricter of the snapshot and the current values, so flipping a
provider from `local` to `remote` masks the very next request of a run already in progress,
and flipping it back does not unmask that run. Tests cover each mode, including that `withhold` keeps the plaintext
out of the provider request and the stored transcript, and that `masked` applies only to
`remote` providers.

### RBAC: the run's identity

Every run acts **as a user**: the person chatting, or the owner of the trigger/schedule
(`owner_id`, NULL = admin-owned, same convention as `Server.owner_id`). The run's tool calls
go to the control MCP's tool implementations, which call `/api` in-process; they must resolve
to that user through `principal.resolve`, so visibility, the local-runner permission, member
token-scope limits and every other `policy` predicate apply unchanged. The effective
permission is the intersection of (the user's permissions) ∩ (the profile's tool policy) ∩
(for triggers, the pre-authorized set, with approval as the escape hatch).

Switches, mirroring the control MCP's:

- A global **agent** runtime setting (off by default).
- A per-user `User.agent` flag (admin-set, like `local_runners` and `control_mcp`).
- Both are checked at the start of every run and before every tool call, so turning the agent
  off stops runs in progress at their next step.

A user deleted or deactivated stops their runs and disables their triggers.

**Enforcement off.** When control-plane enforcement is off, `principal.resolve` resolves
every request to the synthetic local admin, and the UI is admin for everyone. The agent
follows the same model rather than adding a branch ahead of the enforcement check: runs act
as admin, the per-user flag doesn't apply, and the global switch and the profile/trigger
policies still do. Triggers keep their `owner_id`, so turning enforcement on restores
per-owner behaviour without migration.

### Agent runs

An **Agent run** row: id, origin (`chat` / `trigger` / `schedule`), user it acts as, profile
(snapshotted: provider id, model, policy and limits copied at start so editing a profile
doesn't change a run mid-way), status (`running`, `awaiting_approval`, `succeeded`,
`failed`, `cancelled`, `timed_out`, `stopped_by_limit`), created/finished times, token usage
totals, the triggering event (for trigger runs), and the page context (for chat). Messages and
tool calls are child rows in the internal message model.

Runs execute as asyncio tasks owned by an agent supervisor in the control plane. On boot,
runs that were `running` are marked failed with "interrupted by restart" (a model call in
flight can't be resumed); runs `awaiting_approval` stay paused and resume when answered.

Concurrency limits: a global cap on concurrently running runs, and at most one active run per
trigger per server. Retention: a runtime setting for how long finished runs are kept
(default 30 days), swept like usage buckets.

Transcripts store tool arguments and results as returned by the control MCP, which already
never returns sealed values. They are scrubbed with `debug.scrub` before storage as a second
line of defence. Provider API keys never enter the transcript.

### Chat panel

A drawer that opens from any page: a header button, the command palette, and a keyboard
shortcut. One shared component mounted in the root layout. It shows the user's conversations
(their chat runs) and the runs of triggers they own, lets them pick a profile visible to them,
and streams the agent's text and each tool call (name, arguments, result, collapsed by
default) as it happens. The run continues on the backend if the drawer closes, the page
changes or the tab closes; reopening shows the current state.

**Page context.** The panel sends the current route as context (e.g. server id on
`/server/<id>`, group name on a group page, the Activity item selected), added to the run as
a short system note, so "why did this fail?" means this server.

Confirmations in chat appear inline as an action card naming the tool and its arguments with
**Approve** / **Deny**. A user can also **Stop** a running run.

Streaming: SSE from the backend, the same pattern the logs route uses, carrying run events
(text deltas, tool call started/finished, status changes). The stream is read-only; the
backend run is the source of truth.

### Event triggers

An **Agent trigger**: name, owner, profile, instruction (the prompt), enabled flag, an event
filter, a **pre-authorized tool set**, and a cooldown.

**Event source: the lifecycle journal** (`lifecycle/store.py`). It already records every
server state transition (including `recovered`), config saves, and token/user changes, in
order with a cursor. The agent supervisor keeps its own cursor (a row like
`SubscriberDelivery`) and reads new events after each append, so a restart neither drops nor
repeats an event. A trigger's filter matches on event kind (transition / config / access),
target state (`failed`, `unhealthy`, `stopped`, `idle`, `running`, and the journal's
`recovered` kind), and scope: one server, a group's
members, or any server the owner can see (visibility is checked through `policy`, so a member's
trigger never sees an admin's server). The matched event is given to the run as structured
context.

**Lossless delivery** needs two changes to the journal:

- *Retention honours the agent cursor.* `_append` today prunes `deliver=False` rows older than
  `LOCAL_HISTORY_LIMIT` without consulting any subscriber, and config/access events (and every
  transition when the lifecycle webhook is unconfigured) are `deliver=False`. While the agent
  is enabled, pruning must not delete rows above the agent cursor. If the agent falls behind
  far enough that this matters, it is behind on work anyway; the cap on concurrent runs and
  cooldowns keep that bounded.
- *Exactly-once firing.* Creating a trigger's runs for an event and advancing the agent cursor
  past it commit in one transaction, so a crash between the two can neither drop the event nor
  fire it twice.

When the agent switch is turned on (or first enabled), its cursor starts at the journal's head:
it does not replay history it was off for.

**Storm control.** A cooldown only spaces runs out, so it can't bound them alone. Three layers:

- *Cooldown* (default 10 minutes) per trigger per server, and at most one active run per
  trigger per server. Events arriving during a cooldown are coalesced into a count passed to
  the next run.
- *Run budget*: a hard cap per trigger per window (defaults 6 per hour and 24 per day). When it
  is exhausted the trigger **pauses itself**, which shows in Activity and the agent webhook as
  "trigger paused: budget exhausted", and stays paused until a person resumes it.
- *No self-triggering*: events caused by a run's own actions are attributed to that run and
  never fire the trigger that started it. Config/access events recorded through `/api` under a
  run's credential carry the run id. A server restart or start requested by a run records the
  server's activation generation, and the transitions of that generation are attributed to the
  run. The mechanism is the builder's, but the rule and a test for it (a trigger on `failed`
  whose run restarts the server into another failure doesn't fire again) are required.

The global cap on concurrent runs still applies on top.

**Pre-authorized tool set:** a subset of the profile's allowed tools that the trigger's runs
may call without asking. A call inside the profile's policy but outside this set pauses the
run as an Approval. A call outside the profile's policy is refused. This is the operator's
chosen rule: pre-authorized per trigger, approval as the backstop.

### Schedules

An **Agent schedule** is the same as a trigger with a schedule instead of an event filter:
standard 5-field cron in a chosen time zone, plus the same profile, instruction,
pre-authorized set and owner. A missed fire (instance down) runs once at startup if it was
missed by less than a grace period, otherwise skipped and noted. Triggers and schedules can
share one table with a `kind` column; the builder's call.

### Approvals

When an unattended run reaches a call that needs one, it records an **Approval** (run, tool,
arguments, requested at, expires at) and the run moves to `awaiting_approval`. Approvals show:

- in the chat panel (a badge count and the action card in the run),
- in the Activity feed as a new category,
- through an optional **agent webhook** (its own URL + token setting, its own payload
  carrying `kind`, run and trigger ids, the tool name and a link, never arguments), so an operator can be notified
  at 3am. The existing lifecycle webhook is left untouched: its documented payload has no
  `kind` and only carries server transitions, so mixing approvals into it would break
  receivers. The agent webhook reuses `lifecycle/delivery.py`'s retry/backoff code.

**What an Approval shows.** The approver has to read what they're approving (a
`setup_script` they can't see can't be judged), and they could already see a server's plain
env and scripts in the UI. So the rule follows `sealed.py`, not a blanket mask:

- Values that WILL be secret after the call are sealed before the Approval row is written
  and shown as `<hidden>` everywhere: the row, the chat card, the run stream. "Will be secret"
  is the effective classification against the target server's stored config, not just what the
  call names: keys in the call's `secret_env`, or, when the call omits `secret_env`, every key
  already sealed on the server (`sealed.resolve` keeps a key as secret as it was), plus
  recognized HTTP credential headers. This is computed by ONE function in `sealed.py` that
  `sealed.resolve` itself uses, so the approval mask and the save can't disagree. The plaintext
  never sits in an Approval row. On **Approve**, the executor unseals those values in memory
  immediately before invoking the tool, because the save path (`sealed.resolve`) rightly refuses
  an incoming value that is already a sealed token; the tool then seals them again on save.
  This is the one other place a value is decrypted besides `runners.build_spec`: one helper in
  `sealed.py` (e.g. `open_for_execution`), called only by the approval executor, never in a
  response, log line or transcript. CLAUDE.md's "Secret env" paragraph is updated to name it.
  A test covers approving a `create_server` with a new secret and an `update_server` that
  replaces one.
  A test covers an `update_server` that replaces an existing secret under an innocuous key
  without sending `secret_env`.
- Plain env values, scripts and commands are shown in full in the chat card and the run view,
  to the users allowed to answer.
- The Activity feed shows the run, trigger and tool name only, never arguments.
- The agent webhook leaves the box, so it carries only ids, names, the tool name and a link
  back to the run: no arguments at all.
- Everything stored or streamed also passes `debug.scrub` as a second line of defence. A test
  covers a secret under an innocuous env key marked secret, and a webhook payload with no
  arguments.

Who may answer: the run's user, or any admin. **Approve** runs the call and the loop
continues; **Deny** returns a refusal to the model as the tool result and the loop continues
(the model can report or try something else). An approval expires after a configurable
timeout (default 24 hours) and is treated as Deny. The approver and decision are recorded on
the run.

### Settings and UI surfaces

- **Settings → Agent** (admin): global switch, providers (add from preset, edit, Test),
  profiles, concurrency cap, run retention, default approval timeout.
- **Agent page** (or a tab under an existing page): triggers and schedules the user owns
  (admins see all), each with its run history.
- **User editor**: the per-user agent flag.
- **Activity**: agent runs started by triggers/schedules and approvals requested/answered.
- **Chat drawer**: as above.

### Control plane API

New routers under `/api/agent/*` (providers, models listing, test, profiles, triggers,
schedules, runs, run events stream, approvals), registered above the SPA catch-all.
Provider/profile writes are admin-only via `policy`. Whether the agent's own configuration is
exposed as control MCP tools (so an external agent can set up triggers) is the builder's call;
if it is, the agent's runs must not be able to edit their own profile, trigger, approvals, or
the agent switches (no self-escalation), and those tools follow the "a new tool updates the
control MCP docs" convention.

## Decided by the operator

- What reaches the model, credential handling, and whether the agent may write plain values
  are choices the admin (and, tighter only, the trigger owner) makes, not fixed rules.

- The agent connects to AI APIs. A small CPU model is an optional, separate download, run
  inside the container on request.
- The Local model's choices come from a small registry in its own repository, not the code.
- As many providers as possible, including NanoGPT and OpenCode Zen.
- No hardcoded model lists.
- Role-based controls on what the agent can do.
- The agent can do anything the control MCP can.
- A chat panel that can be opened from any page.
- Event triggers and schedules, in addition to chat.
- Unattended runs: pre-authorized per trigger, with approval as the backstop.
- Approach 1: in-process agent, own adapters, provider registry.

## Calls made in this design (not yet confirmed by the operator)

- Data exposure defaults: `standard` masking, `withhold` credentials, `allow` plain values;
  provider locality defaulted per preset. (The operator chose that these are admin/user
  settings rather than fixed rules; the defaults are my call.)

- Three wire formats; Bedrock/Vertex deferred.
- Admins own providers and profiles; members use visible profiles.
- Global agent switch off by default; a per-user agent flag.
- Tier ceiling from the existing tool annotations; destructive tools need confirmation by
  default.
- Profile snapshot per run; `running` runs fail on restart, paused runs survive.
- Triggers built on the lifecycle journal with their own cursor; 10-minute default cooldown,
  a 6/hour and 24/day run budget that pauses the trigger, and no self-triggering.
- Approvals: run's user or any admin; 24-hour default expiry treated as Deny; notified through
  the chat badge, the Activity feed and an optional separate agent webhook (the lifecycle
  webhook contract is unchanged).
- Host-code calls confirmed by default, decided by inspecting arguments.
- `call_server_tool` allowed per (server, tool); the built-in server is never a target.
- Chat confirmations are Approvals, so they survive a closed drawer.
- Enforcement off: runs act as the local admin, matching the rest of the control plane.
- 30-day default run retention.
- Local model: llama.cpp `llama-server` as the engine, pinned in code; argv built only by
  mcpelevator from typed registry fields; a signed registry with a rising `sequence` (floor kept in the
  database per key, plus a release-embedded minimum for the default key) and an `expires_at`
  (maintainer-held Ed25519 key) verified by its own CI; loopback with a per-process key,
  start on demand, 10-minute idle stop, thread cap and `nice`, one request at a time.

## Left to the builder

- How the run's identity reaches `principal.resolve` for in-process tool calls. The control
  MCP's tools read the caller's headers from `get_http_request()`, so they need a real
  (ASGI) request: e.g. the agent acts as an MCP client of `/api/mcp` over
  `httpx.ASGITransport` with a run-scoped credential. Whatever the mechanism, it must resolve
  in `principal.resolve`, be unusable from outside the process, die with the run, and carry
  exactly the user's identity. It must not depend on the control MCP's own global/per-user
  switches (the agent has its own), and the outer gate must not reject it when the control
  MCP is disabled for external clients (`_Gate._authorize` 404s today when the built-in
  server is disabled or absent, e.g. `MCPE_CONTROL_MCP=false`). A run paused for approval
  across a restart gets a fresh credential when it resumes.
- The internal message model and how each adapter maps streaming tool-call deltas.
- The cron parser (a small in-house parser or a dependency, weighed against the lean-deps
  constraint).
- The exact preset list and each preset's model-listing response shape.
- SSE event schema for the chat stream.
- Table layout (one table vs. two for triggers/schedules; messages as rows vs. JSON).
- Whether agent configuration is also exposed as control MCP tools (see above).
- ADR: record "agent runs act as a user through the existing `/api` + `policy` path" and
  "triggers read the lifecycle journal" as `docs/adr/0006-*.md`.
- Which models stay in the registry. It starts with Qwen3 1.7B (Q8_0) and Qwen3 4B (Q4_K_M),
  both Apache-2.0, pending their first CI check against the pinned engine.
- Whether the pinned engine's prebuilt Linux assets run on the image's base (glibc, shared
  libraries in the archive) for both amd64 and arm64, and the fallback when one doesn't.
