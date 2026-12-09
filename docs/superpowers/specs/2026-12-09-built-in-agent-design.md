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
- Maximum provider coverage by data, not code: providers and their models come from the
  models.dev catalog, fetched at runtime rather than shipped, and three wire formats cover
  nearly every provider.
- Runs survive a restart, including a run paused for approval.

## Non-goals

- A model baked into the image. The optional **Local model** (see below) is a separate
  download an admin starts; the image carries no engine and no weights. Bigger local models
  are reached by pointing a provider at Ollama/LM Studio/vLLM elsewhere.
- GPU inference for the Local model. It is a CPU build for simple tasks.
- Hardcoded model lists, a default model, or a per-model capability table anywhere in the
  code. (Hosted providers' models and capabilities come from models.dev at runtime; the Local
  model's choices live in the external model registry.)
- Native cloud-auth-only providers (AWS Bedrock with SigV4, Vertex AI with service accounts)
  in v1. They are reachable through OpenRouter or a LiteLLM proxy and can be a fourth wire
  format later (pydantic-ai has models for both, behind extras we don't install yet).
- New tools beyond the control MCP's. The agent's power grows when the control MCP's does.
- Isolation. Like the rest of mcpelevator, this is authorization, not isolation.

## Anti-goals (a failure even if it works)

- The agent can do something its user couldn't do in the UI.
- An unattended run silently performs a change outside its trigger's pre-authorized set.
- A provider API key, a sealed server secret or a control credential appears in a run
  transcript, a log line, or a response to the browser.
- A crash-looping server spawns an unbounded number of agent runs (cost and noise storm).
- Adding a provider requires writing code; using a new model requires an mcpelevator release.
- A change on models.dev sends a stored API key to a new host without an admin accepting it.

## Constraints

- Prefer maintained packages over hand-written code. This is the operator's decision:
  outsource as much of the agent and the model registry as possible to dependency packages.
  Dependencies stay lockfile-driven (`uv lock`), and a package that releases fast is pinned
  exactly (`pydantic-ai-slim==<version>`; it releases near-daily), so every upgrade is a
  reviewed PR.
- SQLite is the source of truth. Agent configuration and runs are DB rows.
- `principal.resolve` is the ONE place WHO is resolved; `policy` is the ONE place WHAT is
  allowed. The agent adds no parallel rule set for the control plane; its own extra limits
  (tiers, allow/deny, confirmations) are enforced in one agent-side gate (pydantic-ai toolset
  wrappers, see Agent profiles).
- Secrets follow `sealed.py`: provider API keys are sealed, masked as `<hidden>`, `<hidden>`
  sent back keeps them, and they are decrypted only where the run's pydantic-ai provider is
  built. Sealed server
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

1. **In-process agent in the control plane, built on pydantic-ai (chosen).** A
   `backend/app/agent/` package runs pydantic-ai `Agent` runs as asyncio tasks in the
   control-plane process; runs and approvals are SQLite rows; tools are the control MCP's,
   reached in-process under the run's identity so the `/api` + `policy` path is reused.
   pydantic-ai (`pydantic-ai-slim[openai,anthropic,mcp]`, pinned exactly) supplies the model
   clients for the three wire formats, the tool-calling loop, the MCP client, streaming
   events, usage limits and approval-deferred tool calls. Its message history serializes to
   JSON, so a paused run persists and resumes after a restart. The cost is a large,
   fast-moving dependency, held by the exact pin.
2. **Same, with our own small provider adapters on `httpx`.** No new dependencies, but we
   would write and maintain the adapters, the loop, streaming deltas, approvals and every
   backend's quirks. Rejected by the operator's decision to outsource.
3. **LiteLLM as the model layer.** Wide provider coverage, but heavy (33 new dependencies),
   and its PyPI releases 1.82.7 and 1.82.8 were compromised on 2026-03-24
   ([security update](https://docs.litellm.ai/blog/security-update-march-2026)). Rejected.
4. **any-llm.** A provider layer only: no loop, MCP client or approvals, so we would still
   write those. Rejected.
5. **OpenAI Agents SDK.** A viable second choice (loop, MCP, approvals), but OpenAI-first:
   other providers go through an extra adapter layer.
6. **A separate agent process speaking to `/api/mcp` over HTTP.** Fault isolation and exact
   parity with external agents, but needs a new short-lived user-bound credential per run,
   IPC for streaming and approvals, and buys little because agent loops are I/O-bound.

The operator chose an in-process agent with a provider registry for breadth (below), and
asked to outsource whatever a maintained package can do; for the agent, that package is
pydantic-ai.

## Design

### Providers

A **Provider** is a configured connection to an AI API: a name, a catalog provider id (or
"custom"), a
base URL, a wire format, an auth style, a sealed API key (optional: local servers often need
none), and optional extra headers (sealed per key like server headers).

**Wire formats** map to pydantic-ai models. Each model is built with a pydantic-ai provider
object carrying the base URL, the API key and an HTTP client that holds the auth style and
extra headers (`backend/app/agent/providers.py` builds them; there are no adapters of our own):

- `openai_chat` — `OpenAIChatModel` (Chat Completions with tools, streaming), with
  `OpenAICompatibleProvider(name, base_url=, api_key=, http_client=)`, `OpenAIProvider` for
  OpenAI itself, or a named pydantic-ai provider. Covers vLLM, NanoGPT, OpenCode Zen's unified
  endpoint, OpenRouter, Groq, Together, Fireworks, DeepSeek, Mistral, xAI, Cerebras,
  DeepInfra, Gemini's OpenAI-compatible endpoint, Ollama, LM Studio, llama.cpp server, a
  LiteLLM proxy, and OpenAI itself.
- `anthropic_messages` — `AnthropicModel` with `AnthropicProvider(api_key=, base_url=,
  http_client=)`. Covers Anthropic and Anthropic-compatible endpoints (e.g. OpenCode Zen's
  `/zen/v1/messages`).
- `openai_responses` — `OpenAIResponsesModel` with `OpenAIProvider` or
  `OpenAICompatibleProvider`. Covers OpenAI's newer API and providers that route some models
  there (OpenCode Zen GPT models, NanoGPT).

pydantic-ai normalizes tool calls, streaming, usage (input/output tokens) and stop reasons
across the three. A run's message history is pydantic-ai's own list of `ModelMessage`s,
stored as JSON with `ModelMessagesTypeAdapter`; mcpelevator has no message model of its own.

**Auth styles:** `bearer` (`Authorization: Bearer`), `x-api-key` (Anthropic), `api-key`
header (Azure OpenAI), `none`, plus arbitrary extra headers. The API key goes to the
provider object; any other header goes on its HTTP client.

**The provider catalog is models.dev.** Provider presets and model metadata come from
[models.dev](https://models.dev), the open (MIT) database of AI providers and models that
OpenCode reads (source: `sst/models.dev`). One document, `https://models.dev/api.json`
(about 7 MB; 329 providers and 10,055 models on 2026-12-09), carries:

- per provider: id, name, docs link, the environment variable names its credentials go in
  (`env`), a base URL (`api`; absent for 25 providers whose SDK knows its own), and the AI
  SDK package that speaks to it (`npm`).
- per model: tool calling, reasoning and its effort options, structured output, input and
  output modalities, context and output limits, cost per million tokens (input, output,
  cache read/write), knowledge cutoff, release date and `status` (`deprecated`, `beta`).
  912 models also carry a `provider` override with their own `npm` and `api`. OpenCode,
  for example, serves its Claude models from `https://opencode.ai/inference/anthropic/v1`
  over Anthropic Messages, its GPT models over Responses and the rest over Chat Completions.

mcpelevator ships none of this data. `agent/catalog.py` fetches the document in the
background, once a day, as a conditional request on its ETag. The fetch goes through the
container's proxy settings and is capped at 32 MB. pydantic models validate only the fields
above and ignore the rest; a provider or model that fails validation is skipped instead of
failing the whole document. The last good copy is kept under `<data_dir>` as a cache, like
the MCP catalog mirror: deletable, never desired state. The source is the
`agent_model_catalog_url` runtime setting. It defaults to `https://models.dev/api.json`, can
point at a self-hosted copy, and can be cleared to turn the catalog off. Without a catalog
(off, air-gapped, or not fetched yet) everything still works through **Custom
(OpenAI-compatible)**, **Custom (Anthropic-compatible)** and **Custom (OpenAI Responses)**,
the live model listing, and typed model ids.

**Wire format from `npm`.** The only provider knowledge in code is one small table
(`agent/wire.py`) from a models.dev `npm` value to a wire format and a pydantic-ai provider:

- `@ai-sdk/openai-compatible` → `openai_chat` with `OpenAICompatibleProvider(base_url=api)`.
  This covers 288 providers, including NanoGPT, Synthetic, OpenCode, Ollama Cloud and LM
  Studio.
- `@ai-sdk/openai` → `openai_responses` with `OpenAIProvider`.
- `@ai-sdk/anthropic` → `anthropic_messages` with `AnthropicProvider`.
- `@openrouter/ai-sdk-provider` → `openai_chat` with pydantic-ai's `OpenRouterProvider`.
- Anything else with no `api` → pydantic-ai's named provider for the same id
  (`infer_provider_class` knows Groq, Mistral, xAI, Cerebras, Together, Cohere, Google,
  Bedrock and more), if it can be built with the installed extras.
- Otherwise the provider is listed as unsupported, with the reason, and Custom is the way
  to reach it.

A model's own `provider` override wins over its provider's, so the wire format and base URL
are resolved per (provider, model). A model whose resolved `npm` is unsupported (OpenCode's
Gemini models over `@ai-sdk/google`, while the google extra isn't installed) is shown
disabled, with the reason. A base URL with `${VAR}` placeholders (Cloudflare's
`.../accounts/${CLOUDFLARE_ACCOUNT_ID}/ai/v1`) becomes a form field per placeholder. The
remaining `env` name labels the API-key field (`NANO_GPT_API_KEY`). mcpelevator never reads
those variables from its own environment.

**The catalog only suggests.** models.dev is third-party data, and a base URL decides where
a sealed API key is sent. So:

- Adding a provider from the catalog copies its base URL, wire format and auth style into
  the Provider row, where the admin sees and can edit them before saving. Runs use the row,
  never the live catalog.
- A model override resolves the same way. When a profile picks a model, the resolved base
  URL and wire format are stored on the profile and shown, and runs use the stored values.
  If the override's host differs from the provider's own, an admin must confirm, because the
  provider's key would be sent there.
- If a later sync changes a base URL or wire format that a row or profile copied, Settings
  shows "models.dev now says ..." with Accept. Nothing changes until an admin accepts, and
  accepting changes only that field. Provider locality is never re-derived by an accept: if
  the new host would have defaulted to `local` (which turns result masking off), the dialog
  says so, and locality stays as set unless the admin changes it separately.
- Catalog text (names, descriptions) is display data. The UI escapes it and it is never
  placed in a prompt.
- Catalog metadata never grants or removes a permission. It only filters and labels the
  model picker.

**Models are never hardcoded.** The model picker shows the union of the catalog's models for
the provider and the provider's live listing. The listing goes through the SDK clients the
extras already install (`AsyncOpenAI(...).models.list()`, `AsyncAnthropic(...).models.list()`)
or `GET <base>/models`, and is cached for a few minutes with a refresh control. Where the
provider lists, its listing decides what is available, and the catalog supplies the metadata.
A listed model the catalog doesn't know is shown with unknown capabilities. By default the
picker hides models with `tool_call: false` (a run needs tool calls) and those with `status:
deprecated`, behind a "show all" toggle. A model id can always be typed by hand. There is no
default model: a new profile or trigger has an empty model until one is chosen.

**Capabilities and cost from the catalog.** `limit.context` is the window the run's history
must fit, and `limit.output` caps each response's tokens. `reasoning_options` fill the
profile's reasoning-effort choice, passed as pydantic-ai model settings. Where the catalog has
no metadata, the profile takes typed limits and the **Test** action checks tool calls. A
run's usage (pydantic-ai's input, output and cache tokens) times the model's `cost` gives an
estimated cost per run, summed per trigger and schedule in their run history. It is labelled
an estimate and is blank when the catalog has no cost. Token budgets remain the enforcement.

**Test** sends a tiny tool-calling request to the chosen provider+model, through the same
pydantic-ai model and provider a run would use, and reports: reachable,
authenticated, model exists, tool calls work. A failure names the likely cause (for vLLM: not
started with `--enable-auto-tool-choice` and a `--tool-call-parser`). Test never stores
anything.

Provider calls go out from the control plane with no caller headers forwarded, with timeouts,
and honor the container's proxy settings like other outbound HTTP calls (the HTTP client
mcpelevator hands each provider object is where both are set). `PYDANTIC_AI_NO_BANNER=1` is
set so the package prints no banner on the first run.

### Agent profiles

An **Agent profile** is a named, reusable configuration: provider, model, system prompt
(appended to a fixed base prompt that describes mcpelevator and the tool rules), sampling
options (temperature, max output tokens, and a free-form JSON object of extra request
parameters passed through verbatim as pydantic-ai's `ModelSettings(extra_body=...)` — this is
where vLLM/OpenRouter-specific options such as `top_k`, `repetition_penalty`, `reasoning` or
provider routing go), and limits (max steps per run, max total tokens per run, wall-clock
timeout). Steps and tokens are pydantic-ai `UsageLimits` (`request_limit`,
`tool_calls_limit`, `total_tokens_limit`), which end the run with `UsageLimitExceeded` (status
`stopped_by_limit`); the wall-clock timeout is ours, around the run's task.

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
- **A hosted tool is its upstream identity, not its exposed name.** `disabled_tools` and
  `tool_overrides` are safe fields, but they change which tool a name reaches: a rename may
  take a hidden tool's name (`bridge/host.py`'s `_ToolTransform._get_tool`), and an alias
  answers for a tool it isn't listed as. So hiding an allowed tool and renaming a forbidden
  one onto its name would turn an allowed name into a forbidden call. Every hosted-tool
  permission (a profile's per-tool allow, a trigger's pre-authorization, the check on a
  `health_check_tool` edit) is therefore keyed on (server, upstream tool name), the identity
  the bridge already stamps under `UPSTREAM_META_KEY`:
  - The gate maps the name the model uses to its upstream name with the same pure resolver
    the bridge uses (factored out of `_ToolTransform`, so the two can't drift), against the
    server's stored policy, and checks the policy on that.
  - The check binds at execution. The gate passes that upstream name with the call
    (`call_server_tool` gains an internal expected-identity field, sent as request `_meta`),
    and the bridge refuses the call if the tool the name resolves to has a different
    upstream identity. A bridge still running an older policy, or a policy edited between
    the check and the call, then fails closed instead of running another tool.
  - A health check stores the upstream identity it was approved for and passes it the same
    way, so a later rename onto that name makes the check fail with a clear reason
    instead of calling another tool on every interval.

  Tests cover hide-and-rename, a call through an alias, an edit racing the bridge's restart,
  and a rename onto a health check's tool name.
- **Confirm set**: calls that need a human yes before they run, defaulting to every
  `destructive` tool and every host-code call. Every confirmation, in chat or unattended, is
  an Approval (below); in chat it shows inline in the run, so a closed drawer just leaves the
  run paused with a badge.

Tools outside the profile's policy are not offered to the model at all (not listed), and are
refused if the model calls one anyway.

**The gate is pydantic-ai toolset wrappers** around the control MCP toolset (`MCPToolset`, see
RBAC), built per run from the snapshot and the classification table:

- a `FilteredToolset` whose filter function drops every tool outside the tier ceiling and the
  allow/deny lists, so it is never listed;
- an `ApprovalRequiredToolset` whose `approval_required_func(ctx, tool_def, args)` decides,
  from the table and the call's arguments, whether the call is in the confirm set (host-code,
  hosted-tool invocations, privilege changes, destructive tools) and, in an unattended run,
  whether it is outside the trigger's pre-authorized set. A call that needs one ends the run
  with `DeferredToolRequests` (see Approvals). Where the decision needs the target server's
  stored config, the gate's own `call_tool` may raise `ApprovalRequired` instead;
- the gate's own `WrapperToolset`, whose `call_tool(name, tool_args, ctx, tool)` refuses a
  call to a tool the filter dropped, re-checks the agent switches before every call, applies
  the credential rule and unseals approved values (Data exposure, Approvals).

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
display name, one-line "good for" text, the file on Hugging Face (`repo`, `revision` as a full
commit SHA, `filename`), size in bytes, SHA-256, quantization, context length, minimum free
RAM, license name and URL, an optional chat template (Jinja text), whether to turn the
model's thinking off (sent per request as `chat_template_kwargs`), the minimum engine build,
and when and on which engine build the registry's CI last verified it. The document has a `schema_version`;
mcpelevator refuses a version it doesn't know. The registry repo defines entries and the
document as pydantic models and generates the committed JSON Schema from them.

- **Data only, never a command line.** An entry has no free-form `llama-server` arguments.
  mcpelevator builds the whole argv itself from typed fields: the context length (capped by
  the instance setting), the chat template (written by mcpelevator to a file it names and
  passed with `--jinja --chat-template-file`), and its own loopback host, port, API key,
  thread cap and model path. The API key is hex, so it can never start with `-` and be read
  as a flag. No entry field can name a host, port, key or file path, so a
  registry can't expose the server, change its key, or make it read or write elsewhere. A
  setting a future model needs becomes a new typed field and a schema version, not argv.
  An entry names no URL either: the download host is Hugging Face or the mirror the instance
  sets, never the entry's. Text fields are shown as plain text, never as HTML.

- **Signed, keyless.** The registry is signed with Sigstore from the registry repo's release
  workflow, which runs in a GitHub Environment with required reviewers, so a person approves
  every release and no maintainer holds a long-lived key (there is no key to lose or leak).
  The release publishes `registry.json` with its bundle, `registry.json.sigstore.json`.
  mcpelevator verifies it with the `sigstore` package against the pinned signing identity
  (`https://github.com/mcpelevator/model-registry/.github/workflows/release.yml@refs/heads/main`,
  issuer `https://token.actions.githubusercontent.com`) using an offline trust root, so
  verification itself makes no network calls. An unsigned registry, a bad bundle or another
  identity is refused.
- **Verified by CI.** The registry repo's CI checks the schema (and that the committed JSON
  Schema matches the models), downloads every file, checks size and hash, then starts the
  pinned engine with each model and runs a small tool-calling check (pick the right tool from
  several, pass well-formed arguments, answer without a tool when none fits, act on a tool's
  result), on x64 and arm64. The check is a `pydantic-evals` dataset driving a pydantic-ai
  `Agent` with `OpenAIChatModel` and `OpenAICompatibleProvider(base_url=<llama-server>/v1)`
  and stub tools, so it tests the model through the same client stack mcpelevator's agent
  uses. The build step publishes only entries with a passing report and stamps each with
  when and on which engine build it passed. "Capable of tool calling" is a tested fact, not a
  claim. The registry's CI pins its own engine (`engine.json`); it and mcpelevator's pin move
  together.
- **Overridable.** Settings carry the registry URL and the expected signing identity
  (workflow identity and issuer) instead of a public key, so a fork, a company registry or an
  air-gapped copy works the same way. Model files come from a Hugging Face mirror set with
  `HF_ENDPOINT`.
- **No rollback, no freeze.** The signed document carries a `sequence` that every published
  version increases, and an `expires_at` (90 days after the build). Re-signing means running
  the release workflow and approving it; the registry's weekly CI run fails three weeks ahead
  as the reminder.
  mcpelevator refuses a registry whose sequence is below its **floor**, so a replayed older
  file can't bring back a withdrawn entry. The floor is the higher of two values:
  - the highest sequence this instance has accepted for that signing identity, kept in the
    database (not in the cache, so clearing the cache or `<data_dir>/local-model/` doesn't
    lower it, and switching the URL to a mirror signed by the same identity doesn't either);
  - for the default identity only, a minimum sequence embedded in each mcpelevator release
    and raised when one ships. A fresh install or a wiped database therefore starts at the
    registry as it stood at that release, not at zero.

  The cached copy is only ever replaced by a newer verified one. Past `expires_at` (a blocked
  or stale fetch), nothing new can be downloaded; models already downloaded keep working. A
  different signing identity (a fork or company registry) is a different lineage: its floor
  starts at zero, so its first fetch trusts any unexpired document signed by that identity.
  That is stated in Settings when the identity is changed, and `expires_at` bounds how old
  that document can be.
  Withdrawing a model therefore also means releasing mcpelevator with a raised floor when
  the withdrawal is urgent.
- **Withdrawal.** An entry the newer registry drops or marks `withdrawn` (with a reason) can't
  be downloaded. If it's already downloaded, the Local model refuses to start it and shows
  the reason; the admin removes it or picks another model.
- The registry is cached in `<data_dir>`, refreshed on opening the Local model page and at
  most daily, and the last good copy is used when the fetch fails (subject to the rules
  above).

**The engine is pinned in mcpelevator's code, not the registry.** The engine is executable
code; a model is data. The pin is a llama.cpp release tag (releases are semver tags such as
`v1.1.1` now, and their assets carry the build number, e.g.
`llama-b12977-bin-ubuntu-x64.tar.gz`), the per-architecture `.tar.gz` asset and its SHA-256.
When the pin is bumped, the assets are also checked against llama.cpp's build-provenance
attestations (`gh attestation verify --repo ggml-org/llama.cpp`). Keeping the pin in a
reviewed module means a compromised registry can't make an instance download and run a new
binary. Bumping it is an ordinary PR, like a lockfile. A registry entry that
needs a newer engine than the instance pins shows "needs a newer mcpelevator" and can't be
downloaded. An architecture without a prebuilt asset shows the feature as unavailable.

**Download.** Settings → Agent → Local model lists the registry's entries with size, RAM need,
license and "good for" text. Download checks free disk first, then fetches into
`<data_dir>/local-model/` the engine (if not present; the pinned asset, checked against its
pinned SHA-256) and the model, with `huggingface_hub.hf_hub_download(repo, filename,
revision=<commit>)`, which resumes an interrupted transfer and honors `HF_ENDPOINT` mirrors.
`hf_hub_download` checks size only, so mcpelevator verifies the entry's SHA-256 itself
(`hashlib`) before moving the file into place; a mismatch deletes it. Progress streams to the
page. **Remove** deletes the files. One model is active at a time; others can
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
  Settings and the profile picker so it's clear where a run's data goes. It defaults,
  once, when the provider is created, from the base URL's host: loopback, private (RFC 1918),
  link-local or `.local` → `local`, anything else `remote`. After that it changes only when
  the admin sets it (a vLLM on another network is `remote`), never as a side effect of editing
  or accepting a base URL.
- *Result masking* (per profile, applied only when the profile's provider is `remote`):
  - `standard` (default): tool results go to the model as returned, except credentials (below).
  - `masked`: additionally, before a result is sent to the provider, log lines are passed
    through the server's own secret-value hiding (`sealed`'s stream hiding) plus
    `debug.scrub`, and plain env/header values are replaced with `<value withheld>` (keys stay
    visible). The UI states the trade-off: the agent diagnoses failures less well, because the
    log tail is usually the answer.

  Masking runs in a pydantic-ai history processor (the `ProcessHistory` capability on the
  run's `Agent`), which runs before every model request: when the effective locality is
  `remote` and masking is `masked`, it masks every tool result in the messages about to be
  sent. Its output also replaces the run's history, so a result once masked stays masked.
  Because it runs per request, it can read the provider's current locality (see below).

**Credentials** — per profile:

- `withhold` (default): credential-minting tools (`create_token`, `create_user_credential`,
  and any tool the classification flags as returning a credential) run, but the model receives
  "credential created, shown to the user"; the plaintext goes only to the chat panel (shown
  once, like the UI's token dialog) and is never stored in the transcript. The gate's
  `call_tool` wrapper does the swap, so the plaintext never enters pydantic-ai's history.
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
go to the control MCP's tool implementations, which call `/api` in-process. The run reaches
them as an MCP client: `pydantic_ai.mcp.MCPToolset` pointed at `/api/mcp`, with an
`httpx2.AsyncClient` on `httpx2.ASGITransport(app)` onto the same FastAPI app and a run-scoped
credential header (`MCPToolset`'s `headers` may be a function of the run context). The calls
must resolve to that user through `principal.resolve`, so visibility, the local-runner
permission, member token-scope limits and every other `policy` predicate apply unchanged.
The effective permission is the intersection of (the user's permissions) ∩ (the profile's
tool policy) ∩ (for triggers, the pre-authorized set, with approval as the escape hatch).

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
totals, the triggering event (for trigger runs), and the page context (for chat). The
conversation is pydantic-ai's message history, stored on the run as
`ModelMessagesTypeAdapter` JSON (`result.all_messages()`), plus the pending
`DeferredToolRequests` when the run is paused.

Runs execute as asyncio tasks owned by an agent supervisor in the control plane. On boot,
runs that were `running` are marked failed with "interrupted by restart" (a model call in
flight can't be resumed); runs `awaiting_approval` stay paused and resume when answered, with
a fresh `Agent` built from the snapshot (see Approvals).

Concurrency limits: a global cap on concurrently running runs, and at most one active run per
trigger per server. Retention: a runtime setting for how long finished runs are kept
(default 30 days), swept like usage buckets.

Transcripts store tool arguments and results as returned by the control MCP, which already
never returns sealed values. Before the history JSON is written, values in tool-call
arguments that will be secret are sealed with the same `sealed.py` function Approvals use,
and everything is scrubbed with `debug.scrub` as a second line of defence. Provider API keys
never enter the transcript.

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
(text deltas, tool call started/finished, status changes). The run reads them from
`agent.run_stream_events()` (`PartStartEvent`/`PartDeltaEvent` for text,
`FunctionToolCallEvent`/`FunctionToolResultEvent` for tools, `AgentRunResultEvent` at the end)
and maps them to the SSE schema, passing the same masking and `<hidden>` rules as storage.
The stream is read-only; the backend run is the source of truth.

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
standard 5-field cron in a chosen time zone, parsed and stepped with `cronsim`
(`CronSim(expr, start)` yields the fire times; `.explain()` gives the UI a readable
description), plus the same profile, instruction,
pre-authorized set and owner. A missed fire (instance down) runs once at startup if it was
missed by less than a grace period, otherwise skipped and noted. Triggers and schedules can
share one table with a `kind` column; the builder's call.

### Approvals

When an unattended run reaches a call that needs one, it records an **Approval** (run, tool,
arguments, requested at, expires at) and the run moves to `awaiting_approval`.

**How a pause works.** Every run is started with `output_type=[str, DeferredToolRequests]`.
When the gate's `ApprovalRequiredToolset` marks a call, pydantic-ai ends the run with a
`DeferredToolRequests` whose `approvals` are the pending tool calls, each with its
`tool_call_id`. The agent supervisor writes one Approval row per call and stores the history
JSON and the `DeferredToolRequests` (`TypeAdapter(DeferredToolRequests)`) on the run, sealing
first (below). An answer, also after a restart, resumes the run with a fresh `Agent` built
from the snapshot: `agent.run(message_history=..., deferred_tool_results=
DeferredToolResults(approvals={tool_call_id: True | ToolDenied(reason)}))`. A chat
confirmation is the same pause.

Approvals show:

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
  Where each step hooks into pydantic-ai: the sealing runs in the code that turns
  `DeferredToolRequests` into Approval rows, over both the Approval's arguments and the
  matching tool-call arguments in the history before it is stored, so the paused run's JSON
  never holds the plaintext. The approval executor is the gate's `call_tool` wrapper on a
  resumed run: it calls `open_for_execution` only when pydantic-ai marks the call approved
  (`ctx.tool_call_approved`) and its `ctx.tool_call_id` matches an approved Approval row, then
  forwards the call to `MCPToolset`. Unsealed values are not passed back through
  `ToolApproved(override_args=...)`: pydantic-ai substitutes those for the call's arguments,
  which could then reach the run's events and history.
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

Who may answer: the run's user, or any admin. **Approve** (`True` in
`DeferredToolResults.approvals`) runs the call and the loop continues; **Deny**
(`ToolDenied(reason)`) returns a refusal to the model as the tool result and the loop
continues (the model can report or try something else). An approval expires after a
configurable timeout (default 24 hours) and is treated as Deny. The approver and decision
are recorded on the run.

### Settings and UI surfaces

- **Settings → Agent** (admin): global switch, providers (add from the models.dev catalog
  or Custom, edit, Test, accept catalog changes), the catalog URL and its last sync,
  profiles, concurrency cap, run retention, default approval timeout.
- **Agent page** (or a tab under an existing page): triggers and schedules the user owns
  (admins see all), each with its run history.
- **User editor**: the per-user agent flag.
- **Activity**: agent runs started by triggers/schedules and approvals requested/answered.
- **Chat drawer**: as above.

### Control plane API

New routers under `/api/agent/*` (catalog, providers, models listing, test, profiles, triggers,
schedules, runs, run events stream, approvals), registered above the SPA catch-all.
Provider/profile writes are admin-only via `policy`. Whether the agent's own configuration is
exposed as control MCP tools (so an external agent can set up triggers) is the builder's call;
if it is, the agent's runs must not be able to edit their own profile, trigger, approvals, or
the agent switches (no self-escalation), and those tools follow the "a new tool updates the
control MCP docs" convention.

### Dependency risks

- **pydantic-ai's `mcp` extra caps FastMCP.** `pydantic-ai-slim[mcp]` requires
  `fastmcp-slim[client]>=3.3.0,<4.2.6`. mcpelevator declares `fastmcp>=4.2.4,<5` and its
  `uv.lock` holds `fastmcp` and `fastmcp-slim` 4.2.4, which fits, but 4.2.7 is out: adopting
  the extra blocks FastMCP upgrades (and the bridge and control MCP ride on FastMCP) until
  pydantic-ai lifts the cap. The fallback is to skip the extra and wrap FastMCP's own `Client`
  (over the same `httpx2.ASGITransport`) as a pydantic-ai toolset, a small `AbstractToolset`
  subclass of ours.
- **models.dev is a live third-party document.** Its shape can change and its content is
  community-edited. It is read through models that ignore unknown fields and skip invalid
  items, the last good copy is kept, and it only ever suggests (see Providers). If it goes
  away, the setting points at a copy, or Custom providers carry on without it.
- **pydantic-ai releases near-daily.** It is pinned exactly, and a bump is a PR that runs the
  agent tests, including approve/deny across a restart from stored JSON.
- **The Sigstore trust root is offline.** Verification uses the trust root that ships with
  the `sigstore` package (or a pinned trusted-root file), so a Sigstore root rotation needs a
  `sigstore` bump in an mcpelevator release.

## Decided by the operator

- What reaches the model, credential handling, and whether the agent may write plain values
  are choices the admin (and, tighter only, the trigger owner) makes, not fixed rules.

- The agent connects to AI APIs. A small CPU model is an optional, separate download, run
  inside the container on request.
- The Local model's choices come from a small registry in its own repository, not the code.
- As many providers as possible, including NanoGPT and OpenCode Zen.
- Provider and model metadata come from models.dev.
- No hardcoded model lists.
- Role-based controls on what the agent can do.
- The agent can do anything the control MCP can.
- A chat panel that can be opened from any page.
- Event triggers and schedules, in addition to chat.
- Unattended runs: pre-authorized per trigger, with approval as the backstop.
- Approach 1: in-process agent with a provider registry.
- Outsource to maintained packages wherever possible.

## Calls made in this design (not yet confirmed by the operator)

- Data exposure defaults: `standard` masking, `withhold` credentials, `allow` plain values;
  provider locality defaulted from the base URL's host. (The operator chose that these are admin/user
  settings rather than fixed rules; the defaults are my call.)

- Packages: `pydantic-ai-slim[openai,anthropic,mcp]`, pinned exactly, for models,
  providers, the loop, the MCP client, streaming, usage limits and approvals; `cronsim` for
  schedules; `huggingface_hub` for model downloads; `sigstore` to verify the registry. In the
  registry repo, `pydantic-evals` drives the tool-calling check. LiteLLM, any-llm and the
  OpenAI Agents SDK were weighed and not chosen (Approaches considered).
- Three wire formats; Bedrock/Vertex deferred.
- models.dev: fetched daily into a cache, behind the `agent_model_catalog_url` setting; it
  only suggests base URLs, which are copied on add and changed only when an admin accepts; an
  override to another host needs an admin; the picker hides non-tool-calling and deprecated
  models by default; cost is a displayed estimate, not a budget.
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
- Local model: llama.cpp `llama-server` as the engine, pinned in code (release tag,
  per-architecture `.tar.gz` asset and SHA-256, attestations checked when bumping); argv built
  only by mcpelevator from typed registry fields; entries point at a Hugging Face repo, commit
  and filename, SHA-256-verified by mcpelevator; a registry signed keyless with Sigstore by
  its release workflow behind a required-reviewer Environment, with a rising `sequence` (floor
  kept in the database per signing identity, plus a release-embedded minimum for the default
  identity) and an `expires_at`, verified by its own CI; loopback with a per-process key,
  start on demand, 10-minute idle stop, thread cap and `nice`, one request at a time.

## Left to the builder

- What the run-scoped credential is. The transport is decided: the control MCP's tools read
  the caller's headers from `get_http_request()`, so they need a real (ASGI) request, and the
  run reaches them through `MCPToolset` over `httpx2.ASGITransport` with a run-scoped header
  (see RBAC). Whatever the credential is, it must resolve
  in `principal.resolve`, be unusable from outside the process, die with the run, and carry
  exactly the user's identity. It must not depend on the control MCP's own global/per-user
  switches (the agent has its own), and the outer gate must not reject it when the control
  MCP is disabled for external clients (`_Gate._authorize` 404s today when the built-in
  server is disabled or absent, e.g. `MCPE_CONTROL_MCP=false`). A run paused for approval
  across a restart gets a fresh credential when it resumes.
- Whether to adopt pydantic-ai's `mcp` extra or wrap FastMCP's `Client` as a toolset (see
  Dependency risks).
- The exact entries of the `npm` → wire format table, and which of pydantic-ai's named
  providers build with the installed extras.
- Whether provider logos (`https://models.dev/logos/<id>.svg`) are mirrored and served
  same-origin, or left out.
- SSE event schema for the chat stream.
- Table layout (one table vs. two for triggers/schedules; whether tool calls are also kept
  as rows beside the history JSON, for the run view and retention).
- Whether agent configuration is also exposed as control MCP tools (see above).
- ADR: record "agent runs act as a user through the existing `/api` + `policy` path" and
  "triggers read the lifecycle journal" as `docs/adr/0006-*.md`.
- Which models stay in the registry. It starts with Qwen3 1.7B (Q8_0) and Qwen3 4B (Q4_K_M),
  both Apache-2.0, pending their first CI check against the pinned engine.
- Whether the pinned engine's prebuilt Linux assets run on the image's base (glibc, shared
  libraries in the archive) for both amd64 and arm64, and the fallback when one doesn't.
