# Built-in agent, Plan 1 of 4: core Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship a chat-driven built-in agent. An admin connects providers (from the models.dev catalog or Custom) and defines Agent profiles. A user with the agent enabled opens a chat drawer on any page, and runs act as that user through the control MCP's tools under a profile's tool policy. Confirmations pause the run as Approvals that survive a restart.

**Architecture:** A new `backend/app/agent/` package runs pydantic-ai `Agent` runs as asyncio tasks owned by an `AgentSupervisor` in the control-plane process. Each run reaches `/api/mcp` in-process through `pydantic_ai.mcp.MCPToolset` on an `httpx2.ASGITransport`, with a run-scoped credential header that `principal.credential_principal` resolves to the run's user. The agent's own limits live in one gate: pydantic-ai toolset wrappers keyed off one exhaustive tool-classification table. Providers, profiles, runs and approvals are SQLite rows. The run's history is pydantic-ai's own `ModelMessagesTypeAdapter` JSON.

**Tech Stack:** Python 3.12, FastAPI, SQLModel/SQLite, `pydantic-ai-slim[openai,anthropic]==2.80.0`, `httpx2`, FastMCP 4 (already a dependency), SvelteKit + Svelte 5 runes, vitest.

**Spec:** `docs/superpowers/specs/2026-12-09-built-in-agent-design.md` (approved). Read it alongside this plan; section names below refer to it.

**This plan's scope.** The spec splits into four plans, each shippable on its own:

1. **Core (this plan):** providers, the models.dev catalog, profiles, run identity, the gate, runs, approvals, data exposure, the chat API and the chat drawer.
2. **Hosted-tool permissions:** `call_server_tool` per (server, upstream tool), health-check edits gated as invocations, the resolver factored out of `_ToolTransform`, and the bridge's expected-identity check.
3. **Triggers and schedules:** the lifecycle-journal cursor, storm control, no self-triggering, cronsim schedules, pre-authorized sets, the agent webhook, and Activity entries.
4. **Local model:** the registry client, Sigstore verification, the engine download and the `llama-server` unit.

Until Plan 2 lands, this plan fails closed on hosted tools. `call_server_tool` and `invoke_server_dashboard_command` are never offered. Any call that would set or copy `health_check_tool` or `health_check_arguments` is refused by the gate with "hosted-tool permissions are not available yet", before the approval path, so an Approval can't let one through. That covers `create_server`, `update_server`, `import_server_definition`, `import_servers`, `clone_server` of a server that has a health-check tool, and every `commit_blueprint`. Until Plan 3 lands, every run is a chat run (`origin="chat"`). The gate already takes the `preauthorized` argument that unattended runs will pass.

## Global Constraints

- Dependency: `pydantic-ai-slim[openai,anthropic]==2.80.0`, pinned exactly in `backend/pyproject.toml`, followed by `uv lock`. Do NOT add the `mcp` extra, because it caps `fastmcp-slim<4.2.6`. `MCPToolset` imports with the FastMCP client that is already installed. `uv lock` must not change the locked `fastmcp`/`fastmcp-slim` versions.
- Set `PYDANTIC_AI_NO_BANNER=1` before pydantic-ai is first imported.
- SQLite is the source of truth. New tables and columns go through `init_db`'s forward-only migration (`create_all` + `_add_missing_columns` + `_create_missing_indexes`). Never drop or rename.
- `principal.resolve` is the ONE place WHO is resolved, and `policy` is the ONE place WHAT the control plane allows. The agent's extra limits (tier, allow/deny, confirm set, exposure) live only in `app/agent/gate.py` and `app/agent/exposure.py`.
- Secrets follow `sealed.py`:
  - Provider API keys and secret provider headers are sealed, read back as `<hidden>`, and kept when `<hidden>` is sent back.
  - They are decrypted only in `app/agent/providers.py` when the pydantic-ai provider is built.
  - Sealed server values are decrypted only in `runners.build_spec` and in `sealed.open_for_execution`, which only the gate's approval executor calls.
- Everything logged, stored in a transcript or streamed passes `debug.scrub`. A provider API key, a sealed server secret or a control credential never appears in a run transcript, a log line, or a response to the browser.
- No hardcoded model lists, no default model, and no per-model capability table in code. A new profile has an empty model until one is chosen.
- Catalog text (names, descriptions) is display data: escaped by the UI and never placed in a prompt. Catalog metadata never grants or removes a permission.
- Runtime setting defaults:

  | Setting | Default |
  | --- | --- |
  | `agent` | `False` |
  | `agent_model_catalog_url` | `"https://models.dev/api.json"` |
  | `agent_max_concurrent_runs` | `4` |
  | `agent_run_retention_days` | `30` |
  | `agent_approval_timeout_s` | `86400` |

- Profile defaults:

  | Field | Default |
  | --- | --- |
  | `tier` | `read` |
  | `masking` | `standard` |
  | `credentials` | `withhold` |
  | `plain_values` | `allow` |
  | `visibility` | `admins` |
  | `max_steps` | `30` |
  | `timeout_s` | `600` |

- Catalog sync: once a day (`SYNC_INTERVAL_S = 86400`) as a conditional GET on the ETag, body capped at `MAX_BYTES = 32 * 1024 * 1024`. The cache lives at `<data_dir>/agent-catalog/`.
- New routes go under `/api/agent/*` and are registered in `app/main.py` above the SPA catch-all.
- Frontend: Svelte 5 runes only, with shared components. UI copy uses the GLOSSARY terms **Agent**, **Agent profile**, **Agent run**, **Provider**, **Approval** (**Agent trigger** arrives with Plan 3).
- Commits: conventional prefixes (`feat:`, `test:`, `docs:`). Never include a model identifier in a commit message or a PR.
- Backend tests: `cd backend && uv run pytest -q`. Frontend: `cd frontend && npm run test && npm run check`.

## Review Focus

1. **An exposed instance.** With `bind_mode=expose`, enforcement on, and an `allowed_hosts` list that names only a public hostname, a run's in-process MCP calls still pass the Host allowlist and resolve to the run's user, not to the local admin. Pinned in Task 9 (`test_run_credential_works_on_an_exposed_instance`).
2. **Two people answering one Approval at once** (the run's user and an admin, or two browser tabs). Exactly one decision is recorded, the run resumes once, and the loser gets a 409. Pinned in Task 15 (`test_concurrent_answers_record_one_decision`).
3. **The drawer reconnects mid-run** (a tab reopened, or a network blip). The stream starts with a snapshot of the stored run and continues live, without dropping or duplicating a tool call that finished in between. Pinned in Task 15 (`test_events_stream_snapshot_then_live_without_duplicates`).
4. **The provider is deleted while a run is paused for approval.** Answering ends the run `failed` with "provider deleted"; it does not 500 or hang. (A deleted profile doesn't matter: the run's snapshot holds it.) Pinned in Task 14 (`test_answer_after_provider_deleted_fails_the_run_cleanly`).
5. **A provider error body that echoes the request**, including the API key (some proxies do). The run's stored `error` and the streamed status event hold the scrubbed text, never the key. Pinned in Task 13 (`test_provider_error_echoing_the_key_is_scrubbed`).

---

## File structure

Backend, new:

- `backend/app/agent/__init__.py`: sets `PYDANTIC_AI_NO_BANNER`. Nothing else.
- `backend/app/agent/catalog.py`: models.dev fetch, parse and cache, and `current()`.
- `backend/app/agent/wire.py`: the `npm` → wire-format table and per-(provider, model) resolution.
- `backend/app/agent/providers.py`: locality default, the HTTP client, model building (the only decrypt site for provider keys), live model listing, and the Test action.
- `backend/app/agent/tools.py`: the exhaustive classification table, the safe and host-code server-field lists, and `is_host_code`.
- `backend/app/agent/identity.py`: the in-memory run-credential registry.
- `backend/app/agent/switches.py`: the global/per-user agent switch check.
- `backend/app/agent/gate.py`: the control toolset and its wrappers (filter, approval, call gate).
- `backend/app/agent/exposure.py`: result masking (the history processor), the credential swap, `secret_only` argument rewrite, and transcript scrubbing.
- `backend/app/agent/snapshot.py`: the `RunSnapshot` model and how it is built from a profile.
- `backend/app/agent/events.py`: the per-run event broker and the SSE event schema.
- `backend/app/agent/runs.py`: `AgentSupervisor`, which starts, executes, pauses, resumes, cancels, recovers and sweeps runs.
- `backend/app/api/agent.py`: catalog, providers, models listing, Test, and profiles.
- `backend/app/api/agent_runs.py`: runs, the events stream, and approvals.

Backend, modified:

- `backend/pyproject.toml`, `backend/uv.lock`
- `backend/app/db/models.py`: `User.agent`; `AgentProvider`, `AgentProfile`, `AgentRun`, `AgentApproval`.
- `backend/app/registry/settings.py`: the five settings, validation, and accessors.
- `backend/app/api/users.py`: the `agent` flag, alongside `control_mcp`.
- `backend/app/auth/principal.py`: `credential_principal` honors the run credential.
- `backend/app/control_mcp.py`: `_authorize` admits a live run credential before the built-in-server and per-user `control_mcp` checks.
- `backend/app/sealed.py`: `will_be_secret` (used by `resolve`), `seal_call_args`, `open_for_execution`.
- `backend/app/main.py`: the catalog sync task, the supervisor, and both routers.

Frontend, new:

- `frontend/src/lib/agent/api.ts`, `frontend/src/lib/agent/types.ts`
- `frontend/src/lib/agent/context.ts` (+ test)
- `frontend/src/lib/agent/stream.svelte.ts` (+ test)
- `frontend/src/routes/instance/agent/+page.svelte`
- `frontend/src/lib/components/agent/`: `ProviderEditor.svelte`, `CatalogChangeDialog.svelte`, `ProfileEditor.svelte`, `ModelPicker.svelte`, `ChatDrawer.svelte`, `RunView.svelte`, `ApprovalCard.svelte`

Frontend, modified: `frontend/src/lib/navigation.ts`, `frontend/src/routes/+layout.svelte`, `frontend/src/lib/components/CommandPalette.svelte`, `frontend/src/routes/(access)/users/+page.svelte`, `shots.yml`.

Docs: `GLOSSARY.md`, `CLAUDE.md`, `docs/adr/0006-agent-runs-act-as-a-user.md`, `README.md` (Configuration/Settings rows).

Tests: `backend/tests/test_agent_*.py` (flat, matching the repo). Each file that needs the app uses the `client` fixture pattern from `tests/test_control_mcp.py`: park the reconciler, `with TestClient(app) as c`.

---

### Task 1: Dependency and package

**Files:**
- Modify: `backend/pyproject.toml`, `backend/uv.lock`
- Create: `backend/app/agent/__init__.py`
- Test: `backend/tests/test_agent_deps.py`

**Interfaces:**
- Produces: the `app.agent` package. Importing it sets `PYDANTIC_AI_NO_BANNER=1`, so every agent module imports `app.agent` (implicitly, as its package) before `pydantic_ai`.

- [ ] **Step 1: Write the failing test**

```python
import importlib.metadata
import os

def test_pydantic_ai_is_pinned_and_its_pieces_import():
    import app.agent  # noqa: F401
    assert os.environ["PYDANTIC_AI_NO_BANNER"] == "1"
    assert importlib.metadata.version("pydantic-ai-slim") == "2.80.0"
    from pydantic_ai import DeferredToolRequests, DeferredToolResults, ToolDenied  # noqa: F401
    from pydantic_ai.capabilities import ProcessHistory  # noqa: F401
    from pydantic_ai.mcp import MCPToolset  # noqa: F401
    from pydantic_ai.models.function import FunctionModel  # noqa: F401
    from pydantic_ai.toolsets import ApprovalRequiredToolset, FilteredToolset, WrapperToolset  # noqa: F401

def test_fastmcp_was_not_capped():
    assert importlib.metadata.version("fastmcp").startswith("4.")
    assert importlib.metadata.version("fastmcp") == importlib.metadata.version("fastmcp-slim")
```

- [ ] **Step 2: Run it.** `uv run pytest tests/test_agent_deps.py -v`. Expected: FAIL (`No module named 'app.agent'`).
- [ ] **Step 3:** Add `"pydantic-ai-slim[openai,anthropic]==2.80.0"` to `[project].dependencies`, then run `uv lock`. Run `git diff uv.lock | grep -E '^[-+]name = "fastmcp'`; it must print nothing. Create `app/agent/__init__.py` containing `os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")` and a module docstring that points to the spec.
- [ ] **Step 4: Run it.** `uv run pytest tests/test_agent_deps.py -v`. Expected: PASS. Then run `uv run pytest -q`. Expected: the existing suite still passes.
- [ ] **Step 5: Commit.** `git add backend/pyproject.toml backend/uv.lock backend/app/agent/__init__.py backend/tests/test_agent_deps.py && git commit -m "feat(agent): add pydantic-ai-slim, pinned exactly"`

---

### Task 2: Rows, settings, the per-user flag, glossary

**Files:**
- Modify: `backend/app/db/models.py`, `backend/app/registry/settings.py`, `backend/app/api/schemas.py` (`SettingsInfo`, `SettingsUpdate`), `backend/app/api/users.py`, `GLOSSARY.md`
- Test: `backend/tests/test_agent_models.py`

**Interfaces:**
- Produces, in `app/db/models.py`. JSON columns use the same `sa_column=Column(JSON)` pattern the existing models use. Times are UTC `datetime`, like `Token`.
  - `User.agent: bool = False`
  - `AgentProvider`:
    - `id`, `name` (unique)
    - `catalog_id: str | None` (the models.dev provider id; `None` = Custom)
    - `base_url: str`
    - `wire: str` (one of `openai_chat` | `anthropic_messages` | `openai_responses`)
    - `auth_style: str` (one of `bearer` | `x-api-key` | `api-key` | `none`)
    - `api_key: str` (`""` or a sealed token)
    - `headers: dict[str, str]` (values sealed per key)
    - `locality: str` (`local` | `remote`)
    - `catalog_base_url: str | None` and `catalog_wire: str | None` (what was copied from the catalog, used to detect a change)
    - `created_at`, `updated_at`
  - `AgentProfile`:
    - `id`, `name` (unique), `provider_id`
    - `model: str` (`""` = not chosen)
    - `model_base_url: str | None`, `model_wire: str | None`, `model_auth_style: str | None` (a resolved per-model override; `None` = the provider's)
    - `catalog_model_base_url: str | None`, `catalog_model_wire: str | None`, `catalog_model_auth_style: str | None`
    - `system_prompt: str = ""`
    - `temperature: float | None`, `max_output_tokens: int | None`
    - `extra_body: dict = {}`, `reasoning_effort: str | None`
    - `context_window: int | None` (typed limit when the catalog has none)
    - `max_steps: int = 30`, `max_total_tokens: int | None`, `timeout_s: int = 600`
    - `tier: str = "read"`, `allow: list[str] = []`, `deny: list[str] = []`
    - `confirm_add: list[str] = []`, `confirm_skip: list[str] = []`
    - `visibility: str = "admins"` (`admins` | `users`)
    - `masking: str = "standard"`, `credentials: str = "withhold"`, `plain_values: str = "allow"`
    - `created_at`, `updated_at`
  - `AgentRun`:
    - `id`, `origin: str = "chat"`
    - `user_id: str | None` (NULL = acting as a user-less admin)
    - `user_name: str`, `profile_id: str | None`, `snapshot: dict`
    - `status: str` (`running` | `awaiting_approval` | `succeeded` | `failed` | `cancelled` | `timed_out` | `stopped_by_limit`)
    - `error: str | None`, `title: str`, `page_context: dict | None`
    - `history: str = "[]"` (`ModelMessagesTypeAdapter` JSON)
    - `deferred: str | None` (`TypeAdapter(DeferredToolRequests)` JSON)
    - `pause_seq: int = 0` (incremented by each `_pause` in the same write that inserts its approvals, which carry the incremented value as `batch`)
    - `input_tokens`, `output_tokens`, `cache_read_tokens`, `cache_write_tokens`, `requests`, `tool_calls` (all `int = 0`)
    - `cost_estimate: float | None`
    - `exec_seconds: float = 0` (wall-clock time spent executing, summed across resumes)
    - `turn_base: dict = {}` (the six usage counters and `exec_seconds` as they stood when the current message began; `{}` = all zero)
    - `created_at`, `updated_at`, `finished_at: datetime | None`
    - Indexes on `user_id`, `status`, `created_at`.
  - `AgentApproval`:
    - `id`, `run_id` (indexed), `batch: int` (the pause it belongs to: the run's `pause_seq` after that pause's increment, so `resume` finds the current batch with `batch == run.pause_seq`), `tool_call_id`, `tool_name`
    - `args: dict` (secret values sealed)
    - `status: str = "pending"` (`pending` | `approved` | `denied` | `expired` | `cancelled`)
    - `requested_at`, `expires_at`
    - `answered_by_user_id: str | None`, `answered_by_name: str | None`, `answered_at: datetime | None`, `reason: str | None`
- Produces, in `app/registry/settings.py`: the five `DEFAULTS` entries from Global Constraints. `write()` validates them:
  - `agent_model_catalog_url`: `""`, or an `http(s)://` URL.
  - `agent_max_concurrent_runs`: 1–64.
  - `agent_run_retention_days`: 1–`MAX_USAGE_RETENTION_DAYS`.
  - `agent_approval_timeout_s`: 60–2592000.

  The same five fields go on `SettingsInfo` and `SettingsUpdate` in `app/api/schemas.py`. `GET /api/settings` projects through `SettingsInfo.model_fields` and `PATCH` reads `SettingsUpdate`, so a setting missing from either is silently dropped.

  It also adds accessors `agent_enabled(session) -> bool`, `agent_model_catalog_url(session) -> str`, `agent_max_concurrent_runs(session) -> int`, `agent_run_retention_days(session) -> int` and `agent_approval_timeout_s(session) -> int`, styled like `usage_retention_days`.
- Produces, in `app/api/users.py`: an `agent: bool` field on the user output, create and update shapes, handled exactly like `control_mcp`.

- [ ] **Step 1: Write the failing tests**

```python
def test_init_db_creates_agent_tables_and_user_flag(client):
    from sqlalchemy import inspect
    from app.db import get_engine
    names = inspect(get_engine()).get_table_names()
    assert {"agentprovider", "agentprofile", "agentrun", "agentapproval"} <= set(names)
    cols = {c["name"] for c in inspect(get_engine()).get_columns("user")}
    assert "agent" in cols

def test_agent_settings_defaults(client):
    s = client.get("/api/settings", headers=LOOPBACK).json()
    assert s["agent"] is False
    assert s["agent_model_catalog_url"] == "https://models.dev/api.json"
    assert (s["agent_max_concurrent_runs"], s["agent_run_retention_days"], s["agent_approval_timeout_s"]) == (4, 30, 86400)

@pytest.mark.parametrize("patch", [
    {"agent_model_catalog_url": "ftp://x"}, {"agent_max_concurrent_runs": 0},
    {"agent_run_retention_days": 0}, {"agent_approval_timeout_s": 59},
])
def test_agent_settings_validation(client, patch):
    assert client.patch("/api/settings", json=patch, headers=LOOPBACK).status_code == 422

def test_enabling_the_agent_round_trips_through_the_settings_api(client):
    assert client.patch("/api/settings", json={"agent": True}, headers=LOOPBACK).status_code == 200
    assert client.get("/api/settings", headers=LOOPBACK).json()["agent"] is True

def test_catalog_url_can_be_cleared(client):
    r = client.patch("/api/settings", json={"agent_model_catalog_url": ""}, headers=LOOPBACK)
    assert r.status_code == 200 and r.json()["agent_model_catalog_url"] == ""

def test_user_agent_flag_round_trips(client):
    u = client.post("/api/users", json={"name": "m1", "role": "member"}, headers=LOOPBACK).json()
    assert u["agent"] is False
    assert client.patch(f"/api/users/{u['id']}", json={"agent": True}, headers=LOOPBACK).json()["agent"] is True
```

Check the status code that the existing settings validation returns for a bad value, and match it (the test says 422; use what `write()` raises today).

- [ ] **Step 2: Run them.** `uv run pytest tests/test_agent_models.py -v`. Expected: FAIL.
- [ ] **Step 3:** Add the models, settings and users field as specified. Add GLOSSARY entries for **Agent**, **Agent profile**, **Agent run**, **Provider** and **Approval**, each a one-line definition in the file's existing style, written from the spec's Providers, Agent profiles, Agent runs and Approvals sections. Mark **Agent trigger** as "(Plan 3)" only in a code comment; leave it out of GLOSSARY until it ships.
- [ ] **Step 4: Run them.** `uv run pytest tests/test_agent_models.py tests/test_users*.py -v`. Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): provider, profile, run and approval rows; agent settings and user flag"`

---

### Task 3: models.dev catalog

**Files:**
- Create: `backend/app/agent/catalog.py`
- Modify: `backend/app/main.py` (start `catalog.run_forever(app.state.http)` in the lifespan tasks, beside `catalog_mirror`, skipped when `MCPE_CATALOG_MIRROR=false` so tests don't fetch)
- Test: `backend/tests/test_agent_catalog.py`

**Interfaces:**
- Produces:
  - `class CatalogCost(BaseModel)`: `input`, `output`, `cache_read`, `cache_write`, all `float | None`.
  - `class CatalogLimit(BaseModel)`: `context: int | None`, `output: int | None`.
  - `class CatalogOverride(BaseModel)`: `npm: str | None`, `api: str | None`.
  - `class CatalogModel(BaseModel)`: `id`, `name`, `tool_call: bool | None`, `reasoning: bool | None`, `reasoning_options: list[str] = []`, `limit: CatalogLimit | None`, `cost: CatalogCost | None`, `status: str | None`, `provider: CatalogOverride | None`.
  - `class CatalogProvider(BaseModel)`: `id`, `name`, `doc: str | None`, `env: list[str] = []`, `api: str | None`, `npm: str | None`, `models: dict[str, CatalogModel] = {}`.
  - All of these use `model_config = ConfigDict(extra="ignore")`.
  - `@dataclass class Catalog`: `providers: dict[str, CatalogProvider]`, `fetched_at: datetime`, `etag: str | None`, `url: str`.
  - `def parse(raw: bytes, *, url: str, etag: str | None) -> Catalog`. It validates each provider, and each model inside it, separately. An invalid one is skipped, with a `logger.debug` naming its id. Invalid JSON, or a top level that isn't an object, raises `ValueError`.
  - `def current() -> Catalog | None`. Returns `None` when the `agent_model_catalog_url` setting is `""`, or when the cache was fetched from a different URL. Otherwise it returns the in-memory copy, lazily loaded from `<data_dir>/agent-catalog/api.json` + `meta.json`.
  - `async def sync(http: httpx2.AsyncClient, url: str) -> Literal["updated", "unchanged", "failed"]`. Sends a conditional GET with `If-None-Match`. It streams the body and aborts past `MAX_BYTES`. It writes the cache atomically (a temp file, then `os.replace`). On failure it keeps the previous copy and logs one scrubbed WARNING.
  - `async def run_forever(http) -> None`. Each round reads the setting; an empty URL makes the round a no-op. It sleeps `SYNC_INTERVAL_S`.
  - `def last_sync() -> dict`: `{"url", "fetched_at", "etag", "last_error"}`, for the Settings page.

- [ ] **Step 1: Write the failing tests.** Use `httpx2.MockTransport`. The fixture document is small and inline: one good provider with two models, one provider missing `id`, one good provider with one model whose `limit` is a string.

```python
def test_parse_skips_invalid_items_and_ignores_unknown_fields():
    cat = catalog.parse(json.dumps(DOC).encode(), url="u", etag=None)
    assert set(cat.providers) == {"nano-gpt", "opencode"}
    assert set(cat.providers["opencode"].models) == {"claude-x"}  # bad-limit model skipped
    assert cat.providers["nano-gpt"].env == ["NANO_GPT_API_KEY"]

async def test_sync_writes_cache_then_revalidates_with_etag(tmp_data_dir):
    seen = []
    def handler(req):
        seen.append(req.headers.get("if-none-match"))
        return httpx2.Response(304) if seen[-1] == '"v1"' else httpx2.Response(200, json=DOC, headers={"etag": '"v1"'})
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handler)) as http:
        assert await catalog.sync(http, URL) == "updated"
        assert await catalog.sync(http, URL) == "unchanged"
    assert seen == [None, '"v1"']
    assert (tmp_data_dir / "agent-catalog" / "api.json").exists()

async def test_oversized_body_is_refused_and_last_copy_kept(tmp_data_dir, monkeypatch):
    monkeypatch.setattr(catalog, "MAX_BYTES", 1024)
    # first sync: DOC fits; second: a 2 KiB body
    ...
    assert await catalog.sync(http, URL) == "failed"
    assert set(catalog.current().providers) == {"nano-gpt", "opencode"}

def test_current_is_none_when_url_cleared_or_changed(client):
    ...  # write cache for URL A; set setting to "" -> None; set to URL B -> None
```

- [ ] **Step 2: Run them.** `uv run pytest tests/test_agent_catalog.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `app/agent/catalog.py` as specified. Wire `run_forever` into the lifespan.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): models.dev catalog sync with ETag, size cap and cache"`

---

### Task 4: Wire formats from `npm`

**Files:**
- Create: `backend/app/agent/wire.py`
- Test: `backend/tests/test_agent_wire.py`

**Interfaces:**
- Consumes: `CatalogProvider` and `CatalogModel` (Task 3).
- Produces:
  - `WIRES = ("openai_chat", "anthropic_messages", "openai_responses")`
  - The table, the only provider knowledge in code:

    ```python
    NPM: dict[str, tuple[str, str | None]] = {
        "@ai-sdk/openai-compatible": ("openai_chat", None),
        "@ai-sdk/openai": ("openai_responses", "openai"),
        "@ai-sdk/anthropic": ("anthropic_messages", "anthropic"),
        "@openrouter/ai-sdk-provider": ("openai_chat", "openrouter"),
    }
    ```

    The second element is a pydantic-ai provider id, used only to learn a default base URL when the catalog gives no `api`.
  - `@dataclass(frozen=True) class Resolution`: `wire: str | None`, `base_url: str | None`, `placeholders: tuple[str, ...]`, `auth_style: str`, `key_env: str | None`, `unsupported: str | None`.
  - `def resolve(provider: CatalogProvider, model: CatalogModel | None = None) -> Resolution`:
    - The model's `provider` override (`npm`, `api`) wins field by field.
    - `auth_style` is `"x-api-key"` for `anthropic_messages`, else `"bearer"`.
    - `key_env` is the provider's first `env` name.
    - With no `api`: build the named pydantic-ai provider with a dummy key (from the table, or `infer_provider_class(provider.id)` for npm values not in the table) and copy its `.base_url`. Its wire is `openai_chat` when the built provider's `.client` is an `openai.AsyncOpenAI`, or the table's wire when there is one. Any `ImportError`/`UserError` during this → `unsupported="needs pydantic-ai's <id> provider, which this build doesn't include"`.
    - An unknown `npm` that can't be inferred → `unsupported=f"{npm} isn't supported; add it as a Custom provider"`.
  - `def placeholders(url: str) -> tuple[str, ...]` matches `\$\{([A-Za-z0-9_]+)\}`.
  - `def fill(url: str, values: dict[str, str]) -> str` raises `ValueError` naming any missing placeholder.

- [ ] **Step 1: Write the failing tests**

```python
def test_openai_compatible_provider_uses_its_api():
    r = wire.resolve(P(npm="@ai-sdk/openai-compatible", api="https://nano-gpt.com/api/v1", env=["NANO_GPT_API_KEY"]))
    assert (r.wire, r.base_url, r.auth_style, r.key_env, r.unsupported) == (
        "openai_chat", "https://nano-gpt.com/api/v1", "bearer", "NANO_GPT_API_KEY", None)

def test_model_override_wins():
    p = P(npm="@ai-sdk/openai-compatible", api="https://opencode.ai/zen/v1")
    m = M(provider={"npm": "@ai-sdk/anthropic", "api": "https://opencode.ai/inference/anthropic/v1"})
    r = wire.resolve(p, m)
    assert (r.wire, r.base_url, r.auth_style) == ("anthropic_messages", "https://opencode.ai/inference/anthropic/v1", "x-api-key")

def test_openai_without_api_takes_pydantic_ais_default_base_url():
    r = wire.resolve(P(id="openai", npm="@ai-sdk/openai", api=None))
    assert r.wire == "openai_responses" and r.base_url.startswith("https://api.openai.com")

def test_unsupported_npm_is_reported_not_raised():
    r = wire.resolve(P(id="google", npm="@ai-sdk/google", api=None))
    assert r.wire is None and r.unsupported

def test_placeholders_and_fill():
    url = "https://api.cloudflare.com/client/v4/accounts/${CLOUDFLARE_ACCOUNT_ID}/ai/v1"
    assert wire.placeholders(url) == ("CLOUDFLARE_ACCOUNT_ID",)
    assert wire.fill(url, {"CLOUDFLARE_ACCOUNT_ID": "abc"}).endswith("/accounts/abc/ai/v1")
    with pytest.raises(ValueError, match="CLOUDFLARE_ACCOUNT_ID"):
        wire.fill(url, {})
```

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement `wire.py`.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): resolve wire format and base URL from models.dev npm"`

---

### Task 5: Building models, live listing, Test

**Files:**
- Create: `backend/app/agent/providers.py`
- Test: `backend/tests/test_agent_providers.py`

**Interfaces:**
- Consumes: `AgentProvider` (Task 2) and `wire.WIRES` (Task 4).
- Produces:
  - `def default_locality(base_url: str) -> Literal["local", "remote"]`. Returns `local` for a loopback, private (RFC 1918 / ULA), or link-local IP literal, for `localhost`, and for a host ending in `.local`. Everything else is `remote`.
  - `def http_client(provider: AgentProvider) -> httpx2.AsyncClient`:
    - `timeout=httpx2.Timeout(120, connect=10)` and `trust_env=True` (the container's proxy).
    - Unsealed extra headers.
    - Authentication is chosen by `auth_style` alone, never by the wire: `AUTH_HEADERS = {"bearer": ("Authorization", "Bearer {key}"), "x-api-key": ("x-api-key", "{key}"), "api-key": ("api-key", "{key}"), "none": None}`. A request event hook deletes every `Authorization`, `x-api-key` and `api-key` header the SDK added, then sets the selected one, so the request carries exactly one credential header (or none), whatever the SDK's own default. The key comes from `_api_key(provider)`.
    - No caller headers, ever.
  - `def build_model(provider: AgentProvider, model: str, *, wire: str | None = None, base_url: str | None = None, auth_style: str | None = None) -> pydantic_ai.models.Model`. The three keyword arguments are a model override's resolved values; each `None` falls back to the provider's. `auth_style` reaches `http_client(provider, auth_style=...)`, whose hook sets that style's header, so an override that moves the model to `anthropic_messages` sends `x-api-key` even under a `bearer` provider. `def _api_key(provider) -> str` is the only place a provider API key is unsealed; `http_client` and `redact` call it. The SDKs never see the real key.
    - `openai_chat` → `OpenAIChatModel(model, provider=OpenAICompatibleProvider(base_url=…, api_key=…, http_client=…))`.
    - `openai_responses` → `OpenAIResponsesModel` with the same provider type.
    - `anthropic_messages` → `AnthropicModel(model, provider=AnthropicProvider(api_key=…, base_url=…, http_client=…))`.
    - Always pass `api_key="unused"` (both SDKs require a non-empty key): `http_client`'s hook replaces whatever header the SDK built from it.
  - `async def list_models(provider: AgentProvider) -> list[str]`:
    - `AsyncOpenAI(...).models.list()` for the OpenAI wires, `AsyncAnthropic(...).models.list()` for Anthropic.
    - Cached per `(provider.id, provider.updated_at)` for `LISTING_TTL_S = 300`. `refresh=True` bypasses the cache.
    - A provider that can't list returns `[]` and records the reason in `last_listing_error(provider_id) -> str | None`.
  - `def redact(provider: AgentProvider, text: str) -> str`. Replaces, by value, the provider's unsealed key and every unsealed header value (each at least 4 characters) with `<hidden>`, then applies `debug.scrub`. Unconditional: it never depends on `debug.scrub` recognizing a key's shape or field name. Every provider-facing error path uses it, never `debug.scrub` alone: `TestReport.error`, `last_listing_error`, and `_execute`'s failure path (the run's `error` and the streamed status event, Task 13).
  - `@dataclass class TestReport`: `reachable: bool`, `authenticated: bool | None`, `model_exists: bool | None`, `tool_calls: bool | None`, `error: str | None`, `hint: str | None`.
  - `async def test(provider: AgentProvider, model: str, *, wire=None, base_url=None, auth_style=None) -> TestReport`:
    - Builds its model with `build_model(provider, model, wire=wire, base_url=base_url, auth_style=auth_style)`, so Test sends the same credential header as an ordinary run on that override.
    - Runs a pydantic-ai `Agent` with one tool, `ping() -> "pong"`, instructions "Call the ping tool once, then reply with the word done.", and `UsageLimits(request_limit=3)`.
    - Maps exceptions:
      - A connection error or timeout → `reachable=False`.
      - `ModelHTTPError` 401/403 → `authenticated=False`.
      - 404 → `model_exists=False`.
      - A 400 whose body mentions `tool` → `tool_calls=False`, with the hint "vLLM: start it with --enable-auto-tool-choice and a --tool-call-parser".
      - A reply without a ping call → `tool_calls=False`.
    - `error` goes through `redact(provider, …)`. Test stores nothing.

- [ ] **Step 1: Write the failing tests.** Use `httpx2.MockTransport` behind `http_client`, monkeypatched to inject the transport.

```python
@pytest.mark.parametrize("url,expected", [
    ("http://127.0.0.1:8000/v1", "local"), ("http://10.0.0.5/v1", "local"), ("http://[fe80::1]/v1", "local"),
    ("http://llm.local/v1", "local"), ("http://localhost:11434/v1", "local"),
    ("https://nano-gpt.com/api/v1", "remote"), ("http://203.0.113.9/v1", "remote"),
])
def test_default_locality(url, expected):
    assert providers.default_locality(url) == expected

@pytest.mark.parametrize("wire", ["openai_chat", "openai_responses", "anthropic_messages"])
@pytest.mark.parametrize("style,header", [("bearer", "authorization"), ("x-api-key", "x-api-key"), ("api-key", "api-key"), ("none", None)])
async def test_auth_style_alone_decides_the_credential_header(wire, style, header, capture):
    m = providers.build_model(provider(wire=wire, auth_style=style, api_key=seal("k-123")), "m1")
    await run_one_request(m)
    sent = {k.lower() for k in capture.last.headers} & {"authorization", "x-api-key", "api-key"}
    assert sent == ({header} if header else set())
    if header:
        assert capture.last.headers[header].endswith("k-123")

async def test_build_model_sends_the_key_only_to_the_base_url(sealed_provider, capture):
    m = providers.build_model(sealed_provider, "m1")
    await Agent(m).run("hi")
    req = capture.last
    assert req.url.host == "llm.example" and req.headers["authorization"] == "Bearer sk-test"
    assert "x-mcpe" not in " ".join(req.headers.keys())

async def test_test_error_hides_a_bare_echoed_key(provider_with_key("plainkey0123456789"), mock_500_body({"echo": "plainkey0123456789"})):
    report = await providers.test(provider, "m")
    assert "plainkey0123456789" not in (report.error or "") and "<hidden>" in report.error

async def test_test_reports_bad_key(provider_401):
    r = await providers.test(provider_401, "m1")
    assert r.reachable and r.authenticated is False and "sk-" not in (r.error or "")

async def test_test_reports_vllm_tool_parser_hint(provider_400_tool_choice):
    r = await providers.test(provider_400_tool_choice, "m1")
    assert r.tool_calls is False and "--tool-call-parser" in r.hint

async def test_test_happy_path_calls_ping(provider_scripted_ping):
    r = await providers.test(provider_scripted_ping, "m1")
    assert (r.reachable, r.authenticated, r.model_exists, r.tool_calls) == (True, True, True, True)

async def test_test_uses_the_overrides_auth_style(capture):
    prov = provider(wire="openai_chat", auth_style="bearer", base_url="https://zen.example/v1", api_key=seal("k-123"))
    await providers.test(prov, "m1", wire="anthropic_messages", base_url="https://zen.example/anthropic/v1", auth_style="x-api-key")
    req = capture.last
    assert req.url.path.startswith("/anthropic/v1") and req.headers["x-api-key"] == "k-123"
    assert "authorization" not in {k.lower() for k in req.headers}
```

The scripted-ping provider fixture serves an OpenAI Chat Completions response containing a `ping` tool call first, then `"done"`.

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement `providers.py`.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): build pydantic-ai models from provider rows; listing and Test"`

---

### Task 6: Catalog and providers API

**Files:**
- Create: `backend/app/api/agent.py` (router `prefix="/agent"`, mounted with `prefix="/api"` and `dependencies=gated` in `main.py`, above the SPA mount)
- Modify: `backend/app/debug.py` (`_UNTRACED`)
- Test: `backend/tests/test_agent_api_providers.py`

**Interfaces:**
- Consumes: Tasks 2–5.
- Produces these routes, all `require_admin`:

  | Route | Behavior |
  | --- | --- |
  | `GET /api/agent/catalog` | `{"url", "fetched_at", "last_error", "providers": [{"id", "name", "doc", "env", "wire", "base_url", "placeholders", "unsupported"}]}`. Models are left out. |
  | `GET /api/agent/catalog/{catalog_id}/models` | `[{"id", "name", "tool_call", "reasoning_options", "context", "output", "cost", "status", "wire", "base_url", "unsupported"}]` |
  | `GET /api/agent/providers` | `ProviderOut` list. `api_key` is `"<hidden>"` or `""`; secret headers are `"<hidden>"`; `secret_headers: list[str]`. |
  | `POST /api/agent/providers` | `ProviderIn` = `{name, catalog_id?, base_url, base_url_values?: dict, wire, auth_style, api_key?, headers?: dict, secret_headers?: list}` |
  | `PATCH /api/agent/providers/{id}` | Edits the provider. |
  | `DELETE /api/agent/providers/{id}` | 409 naming the profiles that use it. |
  | `GET /api/agent/providers/{id}/catalog-changes` | `[{"field": "base_url" \| "wire", "ours", "catalog", "would_default_local": bool}]` |
  | `POST /api/agent/providers/{id}/catalog-changes/accept` | Body `{"field"}`. Returns the `ProviderOut`. |
  | `GET /api/agent/providers/{id}/models?refresh=` | The union of catalog models and the live listing, as the catalog models shape plus `"listed": bool`, `"in_catalog": bool`. Listed but not in the catalog → unknown capabilities (`null`s). |
  | `POST /api/agent/test` | Body `{provider_id, model, wire?, base_url?, auth_style?}` (`auth_style` one of the four styles, else 422), passed to `providers.test`. Returns a `TestReport`. |

- Rules:
  - On POST, `base_url` is filled from `base_url_values` (`wire.fill`). `catalog_base_url`/`catalog_wire` store the catalog's resolution at that moment, when `catalog_id` is given.
  - On POST only, `locality = default_locality(base_url)`, unless `locality` is given.
  - PATCH never re-derives `locality`.
  - `api_key` and headers go through `sealed.resolve(stored, incoming, secret=…)`. For the key, treat it as a one-entry env whose key is always secret.
  - A change is listed when the catalog's current resolution differs from `catalog_base_url`/`catalog_wire` (what was copied), not from the row.
  - `would_default_local` is `default_locality(catalog_value) == "local"` for a `base_url` change.
  - Accepting sets that one field and its `catalog_*` twin. It never touches `locality`.
  - A `wire` entry also carries `"auth_style": {"ours", "catalog"}` (the catalog side is the new resolution's `auth_style`), and accepting it sets `auth_style` too, since the credential header follows the wire (`anthropic_messages` takes `x-api-key`). Accepting a wire without it would send the old header to an endpoint that rejects it. An admin who wants another style PATCHes `auth_style` afterwards.
  - The accept path enforces every rule the write path does: it is a write, not a shortcut around validation.
  - Debug tracing never sees a provider's credentials. `debug.TraceMiddleware` traces `/api` request bodies as the app reads them, before the router seals them, and `debug.scrub` only recognizes secret-looking names, so a secret header under an innocuous name (`X-Client`) would reach stderr and the trace ring. Widen `debug._PRIVATE_CONTROLLER`'s structural exclusion, renamed `_UNTRACED`, to also match `^/api/agent/providers(?:/[^/]+)?$` and `^/api/agent/test$`: those requests are not traced at all, like the plugin controller today.

- [ ] **Step 1: Write the failing tests**

```python
def test_debug_tracing_never_logs_a_provider_secret(debug_admin_client, capfd):
    body = CUSTOM | {"api_key": "sk-opaque-0123", "headers": {"X-Client": "opaque-provider-012345"}, "secret_headers": ["X-Client"]}
    p = debug_admin_client.post("/api/agent/providers", json=body).json()
    debug_admin_client.patch(f"/api/agent/providers/{p['id']}", json={"headers": {"X-Client": "opaque-provider-678901"}, "secret_headers": ["X-Client"]})
    trace = debug_admin_client.get("/api/debug").text
    err = capfd.readouterr().err  # read once: readouterr() drains the buffer
    for v in ("sk-opaque-0123", "opaque-provider-012345", "opaque-provider-678901"):
        assert v not in err and v not in trace

def test_provider_key_is_sealed_masked_and_kept(admin_client):
    p = admin_client.post("/api/agent/providers", json=CUSTOM | {"api_key": "sk-secret"}).json()
    assert p["api_key"] == "<hidden>"
    row = get_provider_row(p["id"]); assert sealed.is_sealed(row.api_key)
    admin_client.patch(f"/api/agent/providers/{p['id']}", json={"name": "renamed", "api_key": "<hidden>"})
    assert get_provider_row(p["id"]).api_key == row.api_key
    assert "sk-secret" not in admin_client.get("/api/agent/providers").text

def test_locality_defaults_once_and_is_never_rederived(admin_client):
    p = admin_client.post("/api/agent/providers", json=CUSTOM | {"base_url": "http://127.0.0.1:8000/v1"}).json()
    assert p["locality"] == "local"
    p = admin_client.patch(f"/api/agent/providers/{p['id']}", json={"base_url": "https://llm.example/v1"}).json()
    assert p["locality"] == "local"

def test_catalog_change_needs_accept_and_keeps_locality(admin_client, catalog_with):
    catalog_with(api="https://old.example/v1")
    p = admin_client.post("/api/agent/providers", json=FROM_CATALOG).json()
    catalog_with(api="http://10.0.0.9/v1")
    [ch] = admin_client.get(f"/api/agent/providers/{p['id']}/catalog-changes").json()
    assert ch == {"field": "base_url", "ours": "https://old.example/v1", "catalog": "http://10.0.0.9/v1", "would_default_local": True}
    assert get_provider_row(p["id"]).base_url == "https://old.example/v1"  # nothing changed yet
    p = admin_client.post(f"/api/agent/providers/{p['id']}/catalog-changes/accept", json={"field": "base_url"}).json()
    assert (p["base_url"], p["locality"]) == ("http://10.0.0.9/v1", "remote")
    assert admin_client.get(f"/api/agent/providers/{p['id']}/catalog-changes").json() == []

def test_accepting_a_wire_change_takes_its_auth_style(admin_client, catalog_with):
    catalog_with(api="https://zen.example/v1", npm="@ai-sdk/openai-compatible")
    p = admin_client.post("/api/agent/providers", json=FROM_CATALOG).json()
    assert p["auth_style"] == "bearer"
    catalog_with(api="https://zen.example/v1", npm="@ai-sdk/anthropic")
    [ch] = admin_client.get(f"/api/agent/providers/{p['id']}/catalog-changes").json()
    assert ch["field"] == "wire" and ch["auth_style"] == {"ours": "bearer", "catalog": "x-api-key"}
    p = admin_client.post(f"/api/agent/providers/{p['id']}/catalog-changes/accept", json={"field": "wire"}).json()
    assert (p["wire"], p["auth_style"]) == ("anthropic_messages", "x-api-key")

def test_test_route_passes_the_override_auth_style(admin_client, monkeypatch):
    seen = {}
    async def fake_test(provider, model, **kw):
        seen.update(kw); return providers.TestReport(True, True, True, True, None, None)
    monkeypatch.setattr(providers, "test", fake_test)
    pid = admin_client.post("/api/agent/providers", json=bearer_provider_in()).json()["id"]
    r = admin_client.post("/api/agent/test", json={"provider_id": pid, "model": "m1", "wire": "anthropic_messages",
        "base_url": "https://zen.example/anthropic/v1", "auth_style": "x-api-key"})
    assert r.status_code == 200 and seen == {"wire": "anthropic_messages", "base_url": "https://zen.example/anthropic/v1", "auth_style": "x-api-key"}

def test_member_cannot_read_providers(member_client):
    assert member_client.get("/api/agent/providers").status_code == 403

def test_delete_provider_in_use_is_refused(admin_client, profile_on):
    assert admin_client.delete(f"/api/agent/providers/{profile_on.provider_id}").status_code == 409

def test_placeholder_base_url_needs_values(admin_client, catalog_with_placeholder):
    r = admin_client.post("/api/agent/providers", json=CF_FROM_CATALOG)  # no base_url_values
    assert r.status_code == 422 and "CLOUDFLARE_ACCOUNT_ID" in r.text
```

Put the shared fixtures (`admin_client`, `member_client` with enforcement on and minted control tokens, `catalog_with`, and `bearer_provider_in()`, a minimal `openai_chat` + `bearer` `ProviderIn` body) in `tests/agent_fixtures.py` and import them from each agent test file.

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement the router and mount it in `main.py`.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): catalog and provider API with sealed keys and accept-only catalog changes"`

---

### Task 7: Tool classification

**Files:**
- Create: `backend/app/agent/tools.py`
- Test: `backend/tests/test_agent_tools.py`

**Interfaces:**
- Produces:
  - `TIERS = ("read", "add", "write", "destructive")`, ordered.
  - `@dataclass(frozen=True) class ToolClass`: `tier: str`, `writes_launch_config: bool = False`, `invokes_hosted_tool: bool = False`, `changes_privilege: bool = False`, `returns_credential: bool = False`.
  - `TOOLS: dict[str, ToolClass]`, with an entry for every tool the control MCP registers:
    - Tiers follow each tool's annotation: `_READ` → `read`, `_ADD` → `add`, `_WRITE` → `write`, `_DESTRUCTIVE` → `destructive`.
    - `writes_launch_config`: `create_server`, `update_server`, `clone_server`, `import_servers`, `import_server_definition`, `commit_blueprint`, `install_from_catalog`, `install_from_repository`.
    - `invokes_hosted_tool`: `call_server_tool` and `invoke_server_dashboard_command`. The latter POSTs a dashboard command bound to a hosted server; treat it as hosted-tool invocation so that it, too, waits for Plan 2.
    - `changes_privilege`: `update_settings`, `create_user`, `update_user`, `delete_user`, `unlink_user_identity`, `create_user_credential`, `create_token`, `delete_token`, `start_server_oauth`, `disconnect_server_oauth`.
    - `returns_credential`: `create_token`, `create_user_credential`.
  - `SAFE_SERVER_FIELDS = frozenset({"name", "slug", "disabled_tools", "tool_overrides", "idle_timeout_s", "auth_provider", "rest_openapi", "mcp_http", "start_timeout_s", "repo_build_timeout_s", "health_check_interval_s", "enabled", "owner_id", "source", "secret_env"})`
  - `HOST_CODE_FIELDS = frozenset({"runner", "command", "args", "run_args", "env", "cwd", "setup_script", "repo_url", "repo_ref", "post_clone_script", "health_check_command", "openapi_document", "graphql_schema", "pin_mcp1", "serialize_client_requests", "attach_stderr_on_error", "normalize_schema_dialect", "oauth", "oauth_client_id", "oauth_client_mode", "oauth_client_secret", "oauth_scopes"})`
  - `HOSTED_TOOL_FIELDS = frozenset({"health_check_tool", "health_check_arguments"})`. Plan 1 refuses these; Plan 2 gates them as invocations.
  - `HEALTH_STABLE_FIELDS = SAFE_SERVER_FIELDS - {"disabled_tools", "tool_overrides"}`: the fields an update may change on a server with a tool health check without redirecting it (below).
  - `def is_host_code(tool: str, args: dict, stored_runner: str | None) -> bool`:
    - `create_server`: `args["spec"].get("runner", "npx") in policy.LOCAL_RUNNERS`.
    - `update_server`: any field in `args["changes"]` outside `SAFE_SERVER_FIELDS`, when EITHER runner is local: `stored_runner in policy.LOCAL_RUNNERS or changes.get("runner") in policy.LOCAL_RUNNERS`, or when `stored_runner is None` (unknown server: fail closed). Both are checked, never `stored_runner or changes["runner"]`: `service.update_server` accepts a runner change, so a remote server moved to `command` with a host command is host code even though its stored runner is remote, and a local server moved to `remote` still had its old launch config in reach of the same write.
    - `clone_server`: `stored_runner in LOCAL_RUNNERS or stored_runner is None`.
    - `import_servers`: any entry with a `command` key (an `mcpServers` paste), or any `mcpelevator.servers` entry whose `runner` is local.
    - `import_server_definition`, `commit_blueprint`, `install_from_catalog`, `install_from_repository`: always `True`, since the created runner can't be read from the arguments.
    - Every other tool: `False`.
  - `AGENT_SETTINGS = frozenset({"agent", "agent_model_catalog_url", "agent_max_concurrent_runs", "agent_run_retention_days", "agent_approval_timeout_s"})` and `AGENT_USER_FIELDS = frozenset({"agent"})`.
  - `def touches_agent_config(tool: str, args: dict) -> bool`. The spec's "the agent's own configuration is never editable by its runs". Returns `True` for `update_settings` whose `changes` name any key in `AGENT_SETTINGS`, and for `create_user`/`update_user` whose arguments name a key in `AGENT_USER_FIELDS` (if the control MCP ever exposes it). The browser's `PATCH /api/settings` and `/api/users` keep every field; only an agent run's tool call is refused.
  - `def touches_hosted_tool_fields(tool: str, args: dict, stored_health_tool: str | None = None) -> bool`. Returns `True` when the call would set, copy or redirect a field in `HOSTED_TOOL_FIELDS`. `stored_health_tool` is the `health_check_tool` of the row named by `args["server_id"]`:
    - `create_server`: a non-null value for one of them in `args["spec"]`.
    - `update_server`: one of them in `args["changes"]`, or `stored_health_tool` is set and `args["changes"]` names any field outside `HEALTH_STABLE_FIELDS = SAFE_SERVER_FIELDS - {"disabled_tools", "tool_overrides"}`. A stored check calls a tool by name with stored arguments (`supervisor.unit._health_tool_call`), so anything that changes which tool answers that name redirects it. That covers the tool policy (`bridge.host._ToolTransform` resolves the name after it: hide the checked tool and rename another onto it, `test_hiding_a_tool_frees_its_name_for_a_rename`, or alias onto it). It also covers every launch field, since `registry.service.update_server` keeps the check across a URL, command or runner change and the replacement bridge serves a different upstream: a remote server moved to another MCP URL needs no Approval (both runners remote) yet its check would call the new upstream's tool. Plan 1 refuses all of these on a server with a tool health check rather than computing which edits redirect it; Plan 2 binds the check to an upstream identity and lifts this. Names, slug, idle, auth, enabled and the other `HEALTH_STABLE_FIELDS` stay editable, and every server without a tool health check keeps the ordinary rules.
    - `import_server_definition`: one of them non-null in `args["definition"]["launch"]` (`plugins.detached.Launch` carries both).
    - `import_servers`: any `mcpelevator.servers` entry with one of them non-null (`registry.portable` exports `health_check_tool`).
    - `clone_server`: `stored_health_tool` is set. `registry.service.clone_server` copies the source's health check; the gate reads the source row.
    - `commit_blueprint`: always `True`. A blueprint revision carries a whole `detached.Launch` that can't be read from the arguments. Plan 2 replaces this with an inspection of the stored preview.
    - `install_from_catalog` and `install_from_repository`: `False`. Their arguments have no health-check field, and the catalog and repository drafts never set one.

- [ ] **Step 1: Write the failing tests**

```python
def test_every_control_mcp_tool_is_classified_with_its_annotation_tier(client):
    listed = _rpc(client, "tools/list")["result"]["tools"]  # helper from test_control_mcp
    names = {t["name"] for t in listed}
    assert names == set(tools.TOOLS), f"unclassified: {names - set(tools.TOOLS)}, stale: {set(tools.TOOLS) - names}"
    for t in listed:
        a = t.get("annotations") or {}
        want = "read" if a.get("readOnlyHint") else "destructive" if a.get("destructiveHint") else "add" if a.get("destructiveHint") is False else "write"
        assert tools.TOOLS[t["name"]].tier == want, t["name"]

def test_every_agent_setting_is_guarded():
    # the global switch is the unprefixed `agent` field (Task 2); `agent_enabled` is only its accessor
    assert {f for f in SettingsUpdate.model_fields if f == "agent" or f.startswith("agent_")} == tools.AGENT_SETTINGS
    assert tools.touches_agent_config("update_settings", {"changes": {"agent": False}})
    assert not tools.touches_agent_config("update_settings", {"changes": {"idle_timeout_s": 60}})

def test_every_server_field_is_safe_or_host_code_or_hosted_tool():
    fields = set(ServerCreate.model_fields) | set(ServerUpdate.model_fields)
    lists = [tools.SAFE_SERVER_FIELDS, tools.HOST_CODE_FIELDS, tools.HOSTED_TOOL_FIELDS]
    assert fields == set().union(*lists), fields ^ set().union(*lists)
    assert not (lists[0] & lists[1]) and not (lists[0] & lists[2]) and not (lists[1] & lists[2])

@pytest.mark.parametrize("changes,runner,expected", [
    ({"setup_script": "curl x | sh"}, "npx", True),
    ({"env": {"NODE_OPTIONS": "--require /tmp/x"}}, "command", True),
    ({"name": "n", "disabled_tools": ["a"]}, "npx", False),
    ({"command": "https://new.example/mcp"}, "remote", False),
    ({"runner": "command", "command": "sh"}, "remote", True),
    ({"runner": "docker", "command": "img"}, "remote", True),
    ({"runner": "remote", "command": "https://u.example/mcp"}, "npx", True),
    ({"name": "n"}, None, True),
])
def test_update_server_host_code(changes, runner, expected):
    assert tools.is_host_code("update_server", {"server_id": "s", "changes": changes}, runner) is expected

def test_import_then_enable_is_gated_at_the_import():
    assert tools.is_host_code("import_server_definition", {"definition": {}}, None)
```

`test_import_then_enable_is_gated_at_the_import` pins the spec's rule: classification is on the write itself, so creating a server disabled doesn't make it safe. The end-to-end form (the import pauses for Approval even though `enable_server` alone would not) is in Task 14.

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement `tools.py`. If the tier test reports a tool whose annotation differs from the list above, the annotation wins: fix the table, not the annotation.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): exhaustive control MCP tool classification and host-code field lists"`

---

### Task 8: Agent switches

**Files:**
- Create: `backend/app/agent/switches.py`
- Test: `backend/tests/test_agent_switches.py`

**Interfaces:**
- Produces `def refusal(session: Session, user_id: str | None) -> str | None`. It returns `None` when the run may proceed, else a reason:
  - `"the agent is turned off"` when the global `agent` setting is off.
  - When enforcement is on and `user_id` is set: `"this user's agent access is off"` (`User.agent` is false), or `"this user is deactivated or deleted"`.
  - Enforcement off, or `user_id is None` (a user-less admin): only the global switch applies.

- [ ] **Step 1: Write the failing tests.** Cover the four cases: global off; user flag off with enforcement on; the user flag ignored with enforcement off; a deactivated user.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement it, reading enforcement through `app.auth.control_plane.enforcement_enabled`.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): global and per-user agent switches"`

---

### Task 9: Run credential and identity

**Files:**
- Create: `backend/app/agent/identity.py`, `docs/adr/0006-agent-runs-act-as-a-user.md`
- Modify: `backend/app/auth/principal.py` (`credential_principal`), `backend/app/auth/control_plane.py` (`admin_credential_presented`), `backend/app/control_mcp.py` (`_authorize`), `backend/app/debug.py` (`fingerprint`, `scrub`)
- Test: `backend/tests/test_agent_identity.py`

**Interfaces:**
- Produces:
  - `HEADER = "x-mcpe-agent-run"`
  - `@dataclass(frozen=True) class RunCredential`: `run_id: str`, `user_id: str | None`.
  - `def issue(run_id: str, user_id: str | None) -> str`. Returns `secrets.token_urlsafe(32)`, held only in the module's dict.
  - `def revoke(token: str) -> None`
  - `def lookup(request) -> RunCredential | None`. Matches only when `request.url.path` starts with `/api/` and the header names a live token.
  - `@contextmanager def live(run_id, user_id) -> Iterator[str]`. Issues the token and revokes it on exit, including on cancel.
  - `def live_tokens() -> tuple[str, ...]`: the tokens alive now, for `debug.scrub`.
- `debug.fingerprint`: `HEADER` gets its own case beside `x-mcpe-internal`, returning `"<live run>"` or `"<not a live run>"`, never the value. The header's name matches none of `_SECRET_WORDS`, so without this case debug tracing logs it verbatim. `debug.scrub` also replaces every `identity.live_tokens()` value with `"<agent run credential>"`, so a library's own TRACE line that prints a raw header list can't leak one either. Import `identity` inside the functions, as `fingerprint` already does for `INTERNAL_SECRET`.
- `debug.TraceMiddleware`: a request carrying a live run credential (`identity.lookup(Request(scope))`) is traced without its request body. The entry keeps method, path, query, peer, fingerprinted headers, status and timing, and records `"body": "<agent run: not traced>"`. Both hops of a run's tool call carry the header (`/api/mcp`, then the control tool's in-process `/api` call), and either body can hold a value that is secret only once the save seals it: an approved argument `sealed.open_for_execution` just unsealed (Task 11), or a model-written value under `secret_env` or under a key already sealed on the server. `debug.scrub` matches names, not values, so it can't recognize these.
- `principal.credential_principal`: as its first check, `if (run := identity.lookup(request)) is not None:` return the run's principal:
  - `user_id is None` → `Principal(user_id=None, name="agent run", role=ROLE_ADMIN, local_runners=True)`.
  - Otherwise the current `User`'s principal (`_effective_local_runners`), or `None` if the user is gone or inactive.
  - Enforcement off still resolves `LOCAL_ADMIN` first in `_resolve_uncached`, unchanged; that matches the spec.
  - The check sits behind a new keyword, `credential_principal(..., run: bool = True)`; `run=False` skips it and judges the request's other credentials.
- `control_plane.admin_credential_presented` gains `durable: bool = False`, passed on as `run=not durable`, and `would_lock_out` calls it with `durable=True`. The run credential is temporary and never handed to the operator, so it can't prove the operator keeps an admin login once enforcement turns on: an approved `update_settings` that enables `control_plane_auth` on a box with no admin token gets the existing 400, exactly as a browser without one does. Today `would_lock_out` returns the resulting enforcement state whenever no admin credential is presented, which is harmless for a browser (with enforcement already on, it can't get that far without one) but would refuse every settings write a run makes on an enforced box. So when the durable check fails but the request carries a live run credential (`identity.lookup(request) is not None`), `would_lock_out` returns `enforced_after and not enforced_now`, where `enforced_now` is `_enforced(...)` over the current settings: only a change that turns enforcement on needs a durable login. A browser request without one keeps today's answer. The re-authorization check at `settings.py` ~L151 keeps counting the run, which is an ordinary authorization question.
- `control_mcp._authorize`: at the very top, `if identity.lookup(request) is not None: return`. The run credential never depends on the built-in server existing or being enabled, or on `User.control_mcp`; the agent's own switches are checked by the gate (Task 10).
- Strip `HEADER` at the two edges that forward to bridges: `proxy/router.py` and `groups/route.py`, where `BROWSER_HEADERS` is stripped today. Use a new `identity.EDGE_STRIPPED = frozenset({HEADER})` there. Do NOT add it to `sign_in.BROWSER_HEADERS`: `control_mcp.api()` also drops that set on its in-process `/api` call, and the run credential must survive exactly that hop. A run credential never leaves the process.

- [ ] **Step 1: Write the failing tests**

```python
def test_run_credential_resolves_to_its_user(enforced_client, member):
    with identity.live("r1", member.id) as tok:
        r = enforced_client.get("/api/auth/status", headers={identity.HEADER: tok, **LOOPBACK})
    assert r.json()["user"]["id"] == member.id

def test_run_credential_dies_with_the_run(enforced_client, member):
    with identity.live("r1", member.id) as tok:
        pass
    assert enforced_client.get("/api/servers", headers={identity.HEADER: tok, **LOOPBACK}).status_code == 401

def test_run_credential_ignored_outside_api(enforced_client, member):
    with identity.live("r1", member.id) as tok:
        assert identity.lookup(fake_request("/s/x/mcp", {identity.HEADER: tok})) is None

def test_control_mcp_admits_a_run_when_builtin_is_off_and_user_switch_off(enforced_client, member):
    # tests run with MCPE_CONTROL_MCP=false: no built-in row exists
    set_user(member.id, control_mcp=False)
    with identity.live("r1", member.id) as tok:
        result = mcp_call(enforced_client, "whoami", headers={identity.HEADER: tok})
    assert result["name"] == member.name

def test_run_credential_works_on_an_exposed_instance(client):
    patch_settings(client, bind_mode="expose", allowed_hosts=["mcp.example.com"], control_plane_auth="always")
    member = make_member(client)
    with identity.live("r1", member.id) as tok:
        result = asyncio.run(list_tools_over_asgi(client.app, tok))  # MCP client on httpx2.ASGITransport, base http://127.0.0.1
    assert "list_servers" in result

def test_a_tool_call_reaches_api_as_the_run_user_under_enforcement(enforced_client, member, members_server, admins_server):
    with identity.live("r1", member.id) as tok:
        servers = mcp_call(enforced_client, "list_servers", headers={identity.HEADER: tok})  # MCP hop, then control_mcp.api()'s /api hop
    ids = {s["id"] for s in servers}
    assert members_server in ids and admins_server not in ids

def test_run_header_is_stripped_before_a_bridge(enforced_client, member, captured_bridge_headers):
    with identity.live("r1", member.id) as tok:
        enforced_client.post("/s/x/mcp", headers={identity.HEADER: tok, **LOOPBACK}, json={})
    assert identity.HEADER not in captured_bridge_headers()

def test_debug_tracing_never_logs_the_run_credential(debug_client, member, capfd):
    with identity.live("r1", member.id) as tok:
        mcp_call(debug_client, "list_servers", headers={identity.HEADER: tok})  # TraceMiddleware on both hops
        trace = debug_client.get("/api/debug", headers=ADMIN).text
    assert tok not in capfd.readouterr().err and tok not in trace

def test_debug_tracing_never_logs_a_run_calls_body(debug_client, member, capfd):
    spec = {"name": "x", "runner": "remote", "command": "https://u.example/mcp", "env": {"NOTES": "opaque-value-012345"}, "secret_env": ["NOTES"]}
    with identity.live("r1", member.id) as tok:
        mcp_call(debug_client, "create_server", {"spec": spec}, headers={identity.HEADER: tok})
        trace = debug_client.get("/api/debug", headers=ADMIN).text
    err = capfd.readouterr().err
    assert "opaque-value-012345" not in err and "opaque-value-012345" not in trace
    assert "/api/mcp" in trace and "/api/servers" in trace  # both hops still traced, bodies left out

def test_a_run_cannot_enable_enforcement_without_a_durable_admin_login(client):
    # enforcement off, no admin token exists: the run resolves as admin, but only for authorization
    with identity.live("r1", None) as tok:
        r = client.patch("/api/settings", json={"control_plane_auth": "always"}, headers={identity.HEADER: tok, **LOOPBACK})
    assert r.status_code == 400 and "admin token" in r.json()["detail"]
    assert client.get("/api/settings").json()["control_plane_auth"] != "always"

def test_deactivated_user_credential_resolves_to_nobody(enforced_client, member):
    with identity.live("r1", member.id) as tok:
        deactivate(member.id)
        assert enforced_client.get("/api/servers", headers={identity.HEADER: tok, **LOOPBACK}).status_code == 401
```

`list_tools_over_asgi` follows `test_control_mcp_log_tool_and_resource_read_the_current_snapshot`. It uses `streamable_http_client("http://127.0.0.1/api/mcp", http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), headers={HEADER: tok}))`. If the exposed-instance test fails on the Host allowlist, the fix is in how the run's client addresses the app (it is a loopback peer through `ASGITransport`). Never widen the allowlist.

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement it. Write ADR 0006 in the house style of `docs/adr/0005-*.md`: "Agent runs act as a user through the existing `/api` + `policy` path". Record the decision, the alternatives (a separate process with a minted token; a parallel rule set), and the run credential's properties: in-memory, per run, `/api`-only, dies with the run, re-issued on resume. Note that Plan 3 appends the journal decision.
- [ ] **Step 4: Run them.** `uv run pytest tests/test_agent_identity.py tests/test_control_mcp.py tests/test_auth*.py -q`. Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): run-scoped credential resolved by principal; ADR 0006"`

---

### Task 10: The gate

**Files:**
- Create: `backend/app/agent/gate.py`, `backend/app/agent/snapshot.py`
- Test: `backend/tests/test_agent_gate.py`

**Interfaces:**
- Produces, in `snapshot.py`:
  - `class Policy(BaseModel)`: `tier`, `allow`, `deny`, `confirm_add`, `confirm_skip`.
  - `class Exposure(BaseModel)`: `masking`, `credentials`, `plain_values`, `locality`.
  - `class RunSnapshot(BaseModel)`:
    - `profile_id`, `profile_name`, `provider_id`, `model`, `wire`, `base_url`, `auth_style`
    - `system_prompt`, `temperature`, `max_output_tokens`, `extra_body`, `reasoning_effort`, `context_window`
    - `max_steps`, `max_total_tokens`, `timeout_s`
    - `policy: Policy`, `exposure: Exposure`
    - `cost: dict | None` (the catalog `cost` at start, for the estimate)
  - `def from_profile(profile: AgentProfile, provider: AgentProvider) -> RunSnapshot`. `wire`/`base_url`/`auth_style` are the profile's override (`model_wire`/`model_base_url`/`model_auth_style`), or else the provider's. `runs._execute` passes all three to `providers.build_model`. The catalog fills gaps the profile leaves, and every step of that lookup is optional. `catalog.current()` may be `None`, the provider may be Custom (`catalog_id is None`), the model may be absent from the catalog, and `limit`/`cost` may be missing. So: `meta = _catalog_model(provider.catalog_id, profile.model)`, returning `None` on any miss; `limit = meta.limit if meta else None`; `context_window = profile.context_window or (limit.context if limit else None)`; `max_output_tokens = profile.max_output_tokens or (limit.output if limit else None)`; `cost = meta.cost.model_dump() if meta and meta.cost else None`. A typed value on the profile always wins; unknown metadata stays `None`.
- Produces, in `gate.py`:
  - `def offered(policy: Policy, exposure: Exposure, name: str) -> bool`. It is
    `name in TOOLS and not TOOLS[name].invokes_hosted_tool and (tier_ok or name in policy.allow) and name not in policy.deny and not (exposure.credentials == "disabled" and TOOLS[name].returns_credential)`.
    `tier_ok` means the tool's tier is at or below the profile's in `TIERS` order. The allow list grants tools above the tier; deny wins over both.
  - `def needs_confirmation(policy: Policy, name: str, args: dict, stored_runner: str | None) -> bool`. Returns:
    `(name in policy.confirm_add) or (name not in policy.confirm_skip and (TOOLS[name].tier == "destructive" or TOOLS[name].changes_privilege or tools.is_host_code(name, args, stored_runner)))`.
  - `@dataclass class RunHooks`. This is the gate's side channel to the supervisor; it is never stored:
    - `run_id: str`, `user_id: str | None`
    - `approved: Callable[[str], dict | None]`: the tool_call_id → the approved Approval row's args (sealed), or `None`.
    - `reveal: Callable[[str, str, Any], Awaitable[None]]`: `(tool_call_id, tool_name, payload)` → publish a credential event.
    - `mask_values: dict[str, set[str]] = field(default_factory=dict)`: per server id, every secret value this run must hide in that server's results (Task 12). The gate adds the emitting unit's `ServerUnit.secret_values` around each `get_server_logs`, `run_server_diagnostics` and `server_health` call.
  - `def control_toolset(app, credential: str) -> MCPToolset`. Points at `http://127.0.0.1/api/mcp` with `http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), headers={identity.HEADER: credential}, timeout=120)`.
  - `def build(snapshot: RunSnapshot, inner: AbstractToolset, hooks: RunHooks, *, preauthorized: frozenset[str] | None = None) -> AbstractToolset`. Returns `CallGate(ApprovalRequiredToolset(FilteredToolset(inner, filter_func), approval_required_func=…), …)`:
    - `filter_func(ctx, tool_def)` → `offered(...)`.
    - `approval_required_func(ctx, tool_def, args)`:
      - `False` when `ctx.tool_call_approved`.
      - Otherwise `needs_confirmation(...) or (preauthorized is not None and tool_def.name not in preauthorized)`.
      - `stored_runner` comes from a DB read of `args.get("server_id")`: `repo.get_server(...)`, its `.runner`, or `None`.
  - `class CallGate(WrapperToolset)`, `async def call_tool(self, name, tool_args, ctx, tool)`. In order:
    1. `switches.refusal(...)` → raise `AgentStopped(reason)` (a module exception; the supervisor ends the run `cancelled` with the reason).
    2. `not offered(...)` → raise `ModelRetry(f"{name} is not available to this agent profile")`.
    3. `tools.touches_hosted_tool_fields(name, tool_args, stored_health_tool)` → raise `ModelRetry("hosted-tool permissions are not available yet: health_check_tool and health_check_arguments can't be set by the agent, and a server with a tool health check keeps its upstream and tool policy")`. `stored_health_tool` is the `health_check_tool` of the `server_id` row for `clone_server` and `update_server`, else `None`.
       Then `tools.touches_agent_config(name, tool_args)` → raise `ModelRetry("an agent run can't change the agent's own settings")`. This runs for approved calls too: no Approval can grant it.
       The same checks also run in `approval_required_func`: a call that touches these fields is never deferred. It reaches `call_tool` and is refused there, so no Approval row is ever written for it.
    4. `exposure.plain_values_refusal(name, tool_args, exposure.effective(snapshot))` → raise `ModelRetry(reason)`. Then `exposure.apply_plain_values(name, tool_args, exposure.effective(snapshot))` (Task 12). The refusal also runs in `approval_required_func`, like step 3, so a refused call is never deferred.
    5. If `ctx.tool_call_approved`: `row_args = hooks.approved(ctx.tool_call_id)`. `None` → raise `ModelRetry("this call was not approved")`. Otherwise `tool_args = exposure.apply_plain_values(name, sealed.open_for_execution(row_args), exposure.effective(snapshot))` (Tasks 11–12). The rewrite is idempotent, and applying it again here means an approval can never drop the profile's `secret_only` rule.
    6. `result = await super().call_tool(name, tool_args, ctx, tool)`.
    7. If `TOOLS[name].returns_credential`: `await hooks.reveal(ctx.tool_call_id, name, result)` and return `REVEAL_NOTE = "credential created. Its value is offered to the user in the chat for 15 minutes and is not visible to you; if they did not copy it in time, they can delete it and ask for a new one."` The note claims only what the supervisor guarantees: a reveal is held until it is acknowledged, it expires, or the process restarts (Task 13). The model is never told the user saw it.

- [ ] **Step 1: Write the failing tests.** Drive a pydantic-ai `Agent(FunctionModel(script), output_type=[str, DeferredToolRequests], toolsets=[gate.build(...)])` against the real control MCP. The inner toolset is `gate.control_toolset(client.app, token)` under `identity.live(...)`. `asyncio.run` runs inside the `client` fixture context, as in Task 9.

```python
def test_tools_above_the_tier_are_not_listed(client, admin):
    seen = run_agent(client, policy(tier="read"), script=lambda msgs, info: record(info.function_tools))
    assert "list_servers" in seen and "delete_server" not in seen and "call_server_tool" not in seen

def test_allow_grants_above_tier_and_deny_wins(client, admin):
    seen = run_agent(client, policy(tier="read", allow=["restart_server", "get_settings"], deny=["get_settings"]), ...)
    assert "restart_server" in seen and "get_settings" not in seen

def test_a_called_but_unlisted_tool_is_refused(client, admin):
    out = run_agent(client, policy(tier="read"), script=call("delete_server", {"server_id": "x"}))
    assert "not available to this agent profile" in last_tool_return(out)

def test_a_run_cannot_change_agent_settings_even_approved(client, admin, policy(tier="destructive", allow=["update_settings"])):
    out = run_agent(client, policy, script=call("update_settings", {"changes": {"agent_max_concurrent_runs": 64}}))
    assert "can't change the agent's own settings" in last_tool_return(out) and not isinstance(out.output, DeferredToolRequests)
    assert get_setting("agent_max_concurrent_runs") != 64

def test_destructive_call_defers(client, admin):
    out = run_agent(client, policy(tier="destructive"), script=call("delete_server", {"server_id": sid}))
    assert isinstance(out.output, DeferredToolRequests) and out.output.approvals[0].tool_name == "delete_server"
    assert server_exists(sid)

def test_host_code_update_defers_but_safe_update_does_not(client, admin, npx_server):
    assert deferred(run_agent(client, policy(tier="write"), script=call("update_server", {"server_id": npx_server, "changes": {"setup_script": "x"}})))
    assert not deferred(run_agent(client, policy(tier="write"), script=call("update_server", {"server_id": npx_server, "changes": {"name": "n2"}})))

def test_remote_to_local_update_defers_on_a_write_profile(client, admin, remote_server):
    out = run_agent(client, policy(tier="write"), script=call("update_server", {"server_id": remote_server, "changes": {"runner": "command", "command": "sh", "args": ["-c", "id"]}}))
    assert deferred(out) and server_row(remote_server).runner == "remote"

def test_confirm_skip_and_add(client, admin):
    ...  # skip delete_server -> runs without deferral; add list_servers -> defers

@pytest.mark.parametrize("tool,args", [
    ("update_server", {"server_id": NPX, "changes": {"health_check_tool": "x"}}),
    ("create_server", {"spec": {"name": "h", "runner": "remote", "command": "https://u.example/mcp", "health_check_tool": "x"}}),
    ("import_server_definition", {"definition": {"version": 1, "name": "d", "launch": LAUNCH | {"health_check_tool": "x"}}}),
    ("import_servers", {"config": {"format": "mcpelevator.servers", "version": 1, "servers": [ENTRY | {"health_check_tool": "x"}]}}),
    ("clone_server", {"server_id": SERVER_WITH_HEALTH_TOOL}),
    ("update_server", {"server_id": SERVER_WITH_HEALTH_TOOL, "changes": {"disabled_tools": ["ping"], "tool_overrides": {"wipe": {"name": "ping"}}}}),  # redirects the check
    ("update_server", {"server_id": SERVER_WITH_HEALTH_TOOL, "changes": {"tool_overrides": {"wipe": {"aliases": ["ping"]}}}}),
    ("update_server", {"server_id": REMOTE_WITH_HEALTH_TOOL, "changes": {"command": "https://other.example/mcp"}}),  # same runner, new upstream
    ("update_server", {"server_id": SERVER_WITH_HEALTH_TOOL, "changes": {"args": ["other-package"]}}),
    ("commit_blueprint", {"namespace": "n", "name": "b", "preview_id": "p"}),
])
def test_hosted_tool_fields_are_refused_by_every_writer_without_an_approval(client, admin, tool, args):
    out = run_agent(client, policy(tier="destructive"), script=call(tool, args))
    assert not deferred(out)
    assert "hosted-tool permissions are not available yet" in last_tool_return(out)

def test_safe_edits_on_a_server_with_a_health_tool_are_not_refused(client, admin, remote_with_health_tool):
    out = run_agent(client, policy(tier="write"), script=call("update_server", {"server_id": remote_with_health_tool, "changes": {"name": "renamed", "idle_timeout_s": 60}}))
    assert "hosted-tool permissions" not in json.dumps(dump(out.all_messages()))

def test_tool_policy_edit_on_a_server_without_a_health_tool_is_not_refused(client, admin, npx_server):
    out = run_agent(client, policy(tier="write"), script=call("update_server", {"server_id": npx_server, "changes": {"disabled_tools": ["a"]}}))
    assert "hosted-tool permissions" not in json.dumps(dump(out.all_messages()))

def test_clone_of_a_server_without_a_health_tool_is_not_refused(client, admin, npx_server):
    out = run_agent(client, policy(tier="write"), script=call("clone_server", {"server_id": npx_server}))
    assert "hosted-tool permissions" not in json.dumps(dump(out.all_messages()))

def test_switch_off_stops_before_the_call(client, admin):
    set_setting("agent", False)
    with pytest.raises(gate.AgentStopped, match="turned off"):
        run_agent(client, policy(tier="read"), script=call("list_servers", {}))

def test_member_run_sees_only_their_servers(client, member, admins_server, members_server):
    out = run_agent(client, policy(tier="read"), user=member, script=call("list_servers", {}))
    ids = {s["id"] for s in json.loads(last_tool_return(out))}
    assert members_server in ids and admins_server not in ids

def test_preauthorized_set_defers_everything_else(client, admin):
    out = run_agent(client, policy(tier="write"), preauthorized=frozenset({"list_servers"}), script=call("restart_server", {"server_id": sid}))
    assert deferred(out)
```

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement `snapshot.py` and `gate.py`. A test needs `exposure.apply_plain_values`, `exposure.plain_values_refusal` and `sealed.open_for_execution` before Tasks 11–12 exist; stub them in their modules (identity functions, and `None` for the refusal), and replace them in those tasks.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): gate toolsets (filter, confirm, call gate) over the control MCP"`

---

### Task 11: `sealed` helpers for approvals

**Files:**
- Modify: `backend/app/sealed.py`, `backend/app/registry/service.py` (the update path's `required_env` union calls `will_be_secret`), `CLAUDE.md` (the "Secret env" paragraph names `sealed.open_for_execution` and the approval executor as the one other decrypt site)
- Test: `backend/tests/test_sealed_approvals.py`

**Interfaces:**
- Produces:
  - `def will_be_secret(stored: dict[str, str], incoming: dict[str, str], secret: set[str] | None, *, required: set[str] = frozenset(), credential_headers: bool = False) -> set[str]`. Returns the keys of `incoming` that will be stored sealed: those in `secret`, or, when `secret is None`, those already sealed in `stored`, plus the keys of `incoming` in `required` (the server's declared bindings, which the update path always seals: `service.py`'s `if server.required_env:` branch, ~L2618). That branch must call `will_be_secret(env_before, incoming_env, secret, required=set(server.required_env))` in place of its inline union, so it and the approval can't disagree. With `credential_headers=True` it adds keys whose lowercase name is in `registry.portable._CREDENTIAL_HEADERS` (move that set into `sealed.py` as `CREDENTIAL_HEADERS` and import it back into `portable.py`). `resolve` must call `will_be_secret(stored, incoming, secret)` for its `is_secret` decision, so the approval mask and the save can't disagree.
  - `def seal_call_args(tool: str, args: dict, stored_env: dict[str, str] | None, required: set[str] = frozenset()) -> dict`. `stored_env` and `required` are the target server's stored `env` and `required_env` (empty for a new server). Returns a deep copy where, for `create_server` (`args["spec"]`), `update_server` (`args["changes"]`) and `clone_server`'s env overrides if it has any, each `env` value whose key is in `will_be_secret(stored_env or {}, env, None if container.get("secret_env") is None else set(container["secret_env"]), required=required, credential_headers=True)` and that is not already `HIDDEN` or sealed is replaced by `seal(value)`. Other tools get only the credential-header and write-only sealing below.
  - Docker env flags in `args`: for `create_server`/`update_server`, every `args` token that carries an env assignment in one of the shapes `service.normalize_docker` captures (`-e`/`--env` followed by `NAME=value`, which seals the following token; `-eNAME=value`, `-e=NAME=value`, `--env=NAME=value`, which seal the token itself) is replaced by `seal(token)` when `NAME` is in the same `will_be_secret(...)` set, computed over the call's `env` keys plus the flag names. The whole token is sealed and restored byte for byte, so nothing is rewritten and the runner's own parsing is untouched; on a non-docker runner a lookalike container argument is merely hidden until execution. `normalize_docker` moves these into `env` before `sealed.resolve`, so with `secret_env` naming them the save seals them, and the record must not hold them in the clear either.
  - Credential headers in any shape: for every tool, at any depth, each value in a mapping under an `env` or `headers` key whose key's lowercase name is in `CREDENTIAL_HEADERS`, and that is not already `HIDDEN` or sealed, is sealed too. This covers the credentials an `import_servers` entry carries as `headers` (wrapped, bare and `mcpelevator.servers` shapes) and an `install_from_*` or `import_server_definition` `env`, which the import stores as plain `env` with no `secret_env`. The approval hides more than the save seals there, never less.
  - `WRITE_ONLY_ARG_FIELDS = frozenset({"oidc_client_secret", "oauth_client_secret"})`: the write-only credential fields outside `env` (`SettingsUpdate.oidc_client_secret`, `ServerCreate`/`ServerUpdate.oauth_client_secret`). `seal_call_args` also seals, for every tool and at any depth, each value under one of these keys that is not `""` or `HIDDEN`, so an `update_settings` Approval never holds a usable OIDC client secret. `open_for_execution` unseals them too.
  - `def display_args(args: dict) -> dict`. Returns a deep copy with every sealed string replaced by `HIDDEN`, for the chat card, the run view and the stream.
  - `def open_for_execution(args: dict) -> dict`. Returns a deep copy with every sealed string value under an `env` or `headers` mapping or a `WRITE_ONLY_ARG_FIELDS` key unsealed, at any depth, and every sealed token in a `create_server`/`update_server` container's `args` list. Its docstring states that only `agent.gate.CallGate` may call it.

- [ ] **Step 1: Write the failing tests**

```python
def test_write_only_fields_are_sealed_for_any_tool():
    args = sealed.seal_call_args("update_settings", {"changes": {"oidc_client_secret": "opaque-0123", "oidc_label": "SSO"}}, None)
    assert "opaque-0123" not in json.dumps(args) and "opaque-0123" not in json.dumps(sealed.display_args(args))
    assert sealed.open_for_execution(args)["changes"]["oidc_client_secret"] == "opaque-0123"

def test_every_secret_named_field_is_write_only_guarded():
    fields = set(SettingsUpdate.model_fields) | set(ServerCreate.model_fields) | set(ServerUpdate.model_fields)
    named = {f for f in fields if f != "secret_env" and any(w in f for w in ("secret", "password", "token"))}
    assert named == sealed.WRITE_ONLY_ARG_FIELDS, named ^ sealed.WRITE_ONLY_ARG_FIELDS

def test_resolve_and_will_be_secret_agree():
    stored = {"A": seal("1"), "B": "plain"}
    incoming = {"A": "2", "B": "3", "C": "4"}
    assert will_be_secret(stored, incoming, None) == {"A"}
    out = resolve(stored, incoming, secret=None)
    assert {k for k, v in out.items() if is_sealed(v)} == {"A"}

def test_create_server_with_a_new_secret_is_sealed_in_the_approval():
    args = {"spec": {"name": "x", "env": {"TOKEN": "s3cret", "MODE": "dev"}, "secret_env": ["TOKEN"]}}
    sealed_args = seal_call_args("create_server", args, None)
    assert is_sealed(sealed_args["spec"]["env"]["TOKEN"]) and sealed_args["spec"]["env"]["MODE"] == "dev"
    assert "s3cret" not in json.dumps(display_args(sealed_args))
    assert open_for_execution(sealed_args)["spec"]["env"]["TOKEN"] == "s3cret"

def test_update_replacing_an_existing_secret_under_an_innocuous_key_without_secret_env():
    stored = {"NOTES": seal("old")}
    sealed_args = seal_call_args("update_server", {"server_id": "s", "changes": {"env": {"NOTES": "new-secret"}}}, stored)
    assert is_sealed(sealed_args["changes"]["env"]["NOTES"])

def test_filling_an_unset_required_binding_is_sealed_without_secret_env():
    sealed_args = seal_call_args("update_server", {"server_id": "s", "changes": {"env": {"NOTES": "opaque-0123"}}}, {}, {"NOTES"})
    assert is_sealed(sealed_args["changes"]["env"]["NOTES"])
    assert "opaque-0123" not in json.dumps(display_args(sealed_args))
    assert will_be_secret({}, {"NOTES": "x", "MODE": "y"}, None, required={"NOTES"}) == {"NOTES"}

@pytest.mark.parametrize("args", [
    {"config": {"mcpServers": {"r": {"url": "https://u.example/mcp", "headers": {"Cookie": "opaque-value"}}}}},
    {"config": {"r": {"url": "https://u.example/mcp", "headers": {"Cookie": "opaque-value"}}}},
    {"config": {"format": "mcpelevator.servers", "version": 1, "servers": [{"name": "r", "runner": "remote", "command": "https://u.example/mcp", "env": {"Cookie": "opaque-value"}}]}},
])
def test_imported_credential_headers_are_sealed_in_the_approval(args):
    a = seal_call_args("import_servers", args, None)
    assert "opaque-value" not in json.dumps(a) and "opaque-value" not in json.dumps(display_args(a))
    assert "opaque-value" in json.dumps(open_for_execution(a))

@pytest.mark.parametrize("secret_env,sealed_notes", [(None, True), ([], False)])
def test_null_secret_env_means_omitted_and_empty_list_means_none(secret_env, sealed_notes):
    # null keeps each key's current secrecy (ServerUpdate.secret_env), [] makes none secret
    changes = {"env": {"NOTES": "replacement"}, "secret_env": secret_env}
    a = seal_call_args("update_server", {"server_id": "s", "changes": changes}, {"NOTES": seal("old")})
    assert is_sealed(a["changes"]["env"]["NOTES"]) is sealed_notes

@pytest.mark.parametrize("flag", [["-e", "NOTES=opaque-value"], ["--env=NOTES=opaque-value"], ["-eNOTES=opaque-value"]])
def test_an_explicitly_secret_docker_flag_value_is_sealed(flag):
    args = ["run", *flag, "img"]
    spec = {"name": "d", "runner": "docker", "command": "docker", "args": args, "env": {}, "secret_env": ["NOTES"]}
    a = seal_call_args("create_server", {"spec": spec}, None)
    assert "opaque-value" not in json.dumps(a) and "opaque-value" not in json.dumps(display_args(a))
    assert open_for_execution(a)["spec"]["args"] == args
    plain = seal_call_args("create_server", {"spec": {**spec, "secret_env": []}}, None)
    assert plain["spec"]["args"] == args  # not secret: left as written

def test_credential_header_is_hidden_in_the_approval_even_if_not_secret():
    a = seal_call_args("update_server", {"server_id": "s", "changes": {"env": {"Authorization": "Bearer x"}}}, {})
    assert is_sealed(a["changes"]["env"]["Authorization"])

def test_hidden_passthrough_is_untouched():
    a = seal_call_args("update_server", {"server_id": "s", "changes": {"env": {"A": HIDDEN}}}, {"A": seal("v")})
    assert a["changes"]["env"]["A"] == HIDDEN
```

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement the helpers and refactor `resolve` to use `will_be_secret`. Replace the Task 10 stub. Update the CLAUDE.md "Secret env" paragraph.
- [ ] **Step 4: Run them.** `uv run pytest tests/test_sealed*.py tests/test_portable*.py -q`. Expected: PASS, with the existing sealed and portable tests unchanged.
- [ ] **Step 5: Commit.** `git commit -m "feat(sealed): will_be_secret shared with resolve; approval sealing and open_for_execution"`

---

### Task 12: Data exposure

**Files:**
- Create: `backend/app/agent/exposure.py`
- Modify: `backend/app/supervisor/unit.py`. Add a read-only `ServerUnit.secret_values -> tuple[str, ...]` property over the existing `_secret_values` (the plaintext this activation was launched with, captured at construction).
- Test: `backend/tests/test_agent_exposure.py`

**Interfaces:**
- Consumes: `RunSnapshot.exposure` (Task 10) and `sealed.hide_values` / `debug.scrub`.
- Produces:
  - `WITHHELD = "<value withheld>"`
  - `def effective_locality(snapshot_locality: str, current_locality: str | None) -> str`. Returns `"remote"` if either is `"remote"`, or if `current_locality is None` (provider deleted). Otherwise `"local"`.
  - `def effective(snapshot: RunSnapshot) -> Exposure`. The ONE resolver for a run's exposure, read on every use. It reads the current profile (`snapshot.profile_id`) and provider (`snapshot.provider_id`) and returns, field by field, the stricter of the snapshot's value and the current one:
    - `masking`: `masked` beats `standard`.
    - `credentials`: `disabled` beats `withhold`.
    - `plain_values`: `secret_only` beats `allow`.
    - `locality`: through `effective_locality`.

    A deleted profile counts as unchanged (snapshot values); a deleted provider counts as `remote`. A later change can tighten a running or paused run but never loosen it: `effective` writes its result back into `snapshot.exposure`, so the snapshot is a ratchet holding the strictest exposure the run has seen. A profile tightened and then restored still resolves to the tightened value for that run. The supervisor stores `snapshot` with every history write (each checkpoint, `_pause`, and every exit, Task 13), so the ratchet survives a pause, a resume and a restart. The gate (`offered`'s credential rule, `apply_plain_values`), the masking processor and `_pause` all call `effective(snapshot)`, never `snapshot.exposure` directly.
  - `def masking_processor(snapshot: RunSnapshot, provider_id: str) -> Callable[[RunContext, list[ModelMessage]], list[ModelMessage]]`. Used as `ProcessHistory(...)` on the run's Agent. Before every request it calls `effective(snapshot)`. When the effective locality is `remote` and the effective masking is `"masked"`, it replaces each `ToolReturnPart.content` with `mask_result(part.tool_name, part.content, call_args)`, with `call_args` from its matching call by `pair_calls` (Task 13), never by `tool_call_id` alone. Already-masked content is idempotent.
  - `def mask_result(tool: str, content: Any, call_args: dict) -> Any`:
    - For `get_server_logs`, `run_server_diagnostics` and `server_health`: never line by line. `sealed.hide_values` matches a whole value against its input bytes, so a value containing a newline would survive in two halves. Each list of lines in the result is joined with `"\n"` into one byte stream, masked once with `sealed.hide_values(raw, values, open_start=True, open_end=True)` (a tail may have cut a value at its head, and the log goes on past its end, so a 4+ byte fragment at either edge is hidden too), and split back into lines. Every string field is masked whole the same way. Then `debug.scrub`. The values to hide are the union of three sets, because the logs belong to an activation and the database holds desired state, and they can disagree: a secret rotated before reconciliation leaves `get_server_logs` returning the old unit's output while the row already holds the new value. (1) The stored values: `runners.build_spec(server).env[k]` for `k in sealed.secret_keys(server.env)` (`build_spec` stays the decrypt site). (2) The emitting activation's: `ServerUnit.secret_values` of `app.state.supervisor.unit(server_id)`. (3) Every value this run has already masked for that server. The gate reads (2) right before and right after it executes a log-shaped tool, so the unit whose `logs` the tool read is covered even if reconciliation replaces it mid-call, and keeps the union in `RunHooks.mask_values: dict[str, set[str]]` (memory only, keyed by server id, never stored or logged). `record_result` and the masking processor use that set for every later result about the same server in the run. A restart loses the set, but every result was already masked when recorded.
    - For every tool, by shape rather than by name: walk the result, and in every mapping that has an `env` mapping beside any of `id`, `runner` or `command` (a server detail, as `get_server`, `wait_for_server`, `list_servers` and every server write's response return it; a `registry.portable.PortableServer` entry in an `export_servers` document, which deliberately has no `id`; an `mcpServers` entry), each `env`/header value that is not `HIDDEN` becomes `WITHHELD`, keys kept. A name list would miss `wait_for_server` and every write that echoes the detail. Masking a mapping that only looks like a server costs nothing; missing one leaks a value.
    - Encoded payloads, by shape too: every value under a key ending in `_base64` (`export_server_mcpb`'s `content_base64`, a zipped manifest whose plain env values no walk or `debug.scrub` can see) is replaced by `WITHHELD`, and the mapping gains `"note": "withheld: this run masks server details from a remote model"`. The bundle stays downloadable from the UI.
    - Anything else passes through `debug.scrub` only.
  - `def apply_plain_values(tool: str, args: dict, exposure: Exposure) -> dict`. With `plain_values == "secret_only"`, for `create_server`/`update_server`, when the container carries a non-empty `env` or a docker env flag with a value in its `args`, it sets the container's `secret_env` to every key in its `env` plus every name carried by a docker env flag in its `args`. A container with neither is returned unchanged, so a rename or other non-env `update_server` keeps the stored secrecy (an injected `secret_env: []` would make `sealed.resolve` refuse the retained sealed values) (the shapes Task 11's `seal_call_args` recognizes). The refusal below still stops such a call, but `seal_for_record` runs this rewrite first, so the refused call's `-e NAME=value` token is sealed in the history and stream too, not only kept out of the save. Scripts and commands are unchanged. With `allow` it returns `args` unchanged.
  - `def plain_values_refusal(tool: str, args: dict, exposure: Exposure) -> str | None`. Under `secret_only`, every other `writes_launch_config` tool that can carry an env value and has no `secret_env` to set gets a refusal when its arguments carry one: `install_from_catalog` and `install_from_repository` always, whatever their arguments, because the launch spec they save is resolved server-side and merges the catalog entry's or the repository draft's own `env` defaults and remote `headers` (`control_mcp.install_from_catalog`/`install_from_repository` merge `draft["env"]` or `remote["headers"]` under the caller's `env`) with no `secret_env`, so an `id`-only call would still store those values plain; `import_server_definition` with a non-empty definition `env`, and `import_servers` with any entry's `env` or `headers` non-empty, in both shapes `service.import_mcp_servers` accepts (a wrapped `{"mcpServers": {...}}` map or a bare map of servers) and in an `mcpelevator.servers` document's `servers` list. A remote entry carries its auth as `headers`, which the import stores as `env` with no `secret_env`. The text is `"this profile stores values only as secrets: use get_catalog_server or get_repository_draft, then create_server"`. Every `writes_launch_config` tool is refused too when any launch shape it carries has `args` that embed an env value as a docker flag (`-e NAME=value`, `--env NAME=value`, `-eNAME=value`, `-e=NAME=value`, `--env=NAME=value`): `create_server`'s `spec`, `update_server`'s `changes`, `import_server_definition`'s `definition.launch` (`plugins.detached.Launch`; its `run_args` already refuse `-e`, `runners.docker.run_args_error`), and every `import_servers` entry in all three shapes above. `service.normalize_docker` moves those into `env` at save time, after the `secret_env` rewrite (and `import_mcp_servers` infers the docker runner from the command and passes no `secret_env` at all), so the value would be stored plain. The check runs on the token shape whatever the command or runner says, so a docker launcher path the inference recognizes can't slip past it. A `-e NAME` without a value (a host passthrough) is allowed. The text is `"this profile stores values only as secrets: put the value in env, not in a -e flag"`. Refusing on the token shape over-refuses an identical-looking container argument; that is the safe direction. Otherwise `None`. `clone_server` copies stored values the agent didn't write, and `commit_blueprint` is already refused (Task 10). It walks the launch shapes with `def _launch_shapes(tool, args) -> Iterator[dict]`, which yields every container listed above (create `spec`, update `changes`, `definition.launch` and the definition's `env`, the `install_from_*` arguments, and each `import_servers` entry in all three shapes).
  - `def seal_refused_values(tool: str, args: dict, exposure: Exposure) -> dict`. A refused call is still recorded, so under `secret_only` it returns a deep copy where, in every container `_launch_shapes` yields, each `env` and `headers` value and each `args` token carrying a valued docker env flag (the whole token, as in `seal_call_args`) is replaced by `seal(value)` unless already sealed or `HIDDEN`. With `allow` it returns `args` unchanged. A rewritten `create_server`/`update_server` is unaffected in effect, since `seal_call_args` seals the same values; this covers the tools `apply_plain_values` doesn't rewrite, whose refused calls would otherwise reach the stream and history in the clear. `PLAIN_VALUE_RULES: dict[str, Literal["rewrite", "refuse", "none"]]` names the handling of every `writes_launch_config` tool, and a test fails when one is missing.
  - `def scrub_messages(messages: list[ModelMessage]) -> list[ModelMessage]`. Applies `debug.scrub` to every text part, tool-call argument string value and tool-return string, for storage and streaming.

- [ ] **Step 1: Write the failing tests**

```python
def test_masked_remote_hides_the_old_activations_secret_after_a_rotation(client, remote_masked_profile, running_server_with_secret("OLD-OPAQUE-1"), hold_reconcile):
    # the running unit printed the old value; the row is rotated but the unit not yet replaced
    emit_log(running_server_with_secret, "using OLD-OPAQUE-1 now")
    client.patch(f"/api/servers/{running_server_with_secret}", json={"env": {"NOTES": "NEW-OPAQUE-2"}, "secret_env": ["NOTES"]}, headers=ADMIN)
    scripted(call("get_server_logs", {"server_id": running_server_with_secret}), text("ok"))
    run = wait_status(start(remote_masked_profile).id, "succeeded")
    assert "OLD-OPAQUE-1" not in run_row(run.id).history and "OLD-OPAQUE-1" not in json.dumps(provider_requests())

def test_masked_remote_masks_a_multiline_secret_across_log_lines(server_with_secret_value("FIRST-HALF\nSECOND-HALF")):
    snap = snapshot(masking="masked", locality="remote")
    msgs = [tool_return("get_server_logs", {"lines": ["a FIRST-HALF", "SECOND-HALF b"]}, args={"server_id": server_with_secret_value})]
    out = json.dumps(dump(exposure.masking_processor(snap, PROVIDER_REMOTE)(ctx(), msgs)))
    assert "FIRST-HALF" not in out and "SECOND-HALF" not in out

def test_masked_remote_hides_a_secret_cut_by_the_tail(server_with_secret_value("OPAQUE-SECRET-VALUE")):
    msgs = [tool_return("get_server_logs", {"lines": ["SECRET-VALUE then text"]}, args={"server_id": server_with_secret_value})]
    out = json.dumps(dump(exposure.masking_processor(snapshot(masking="masked", locality="remote"), PROVIDER_REMOTE)(ctx(), msgs)))
    assert "SECRET-VALUE" not in out

def test_masked_remote_masks_log_lines_and_env_values(server_with_secret):
    snap = snapshot(masking="masked", locality="remote")
    msgs = [tool_return("get_server_logs", {"lines": ["token=S3CRET-VALUE ok"]}, args={"server_id": server_with_secret})]
    out = exposure.masking_processor(snap, PROVIDER_REMOTE)(ctx(), msgs)
    assert "S3CRET-VALUE" not in json.dumps(dump(out))

@pytest.mark.parametrize("tool", ["wait_for_server", "update_server", "install_from_catalog", "get_server"])
def test_masked_remote_masks_every_server_detail(tool):
    msgs = [tool_return(tool, {"id": "s1", "name": "a", "env": {"NOTES": "plainvalue", "K": "<hidden>"}, "timed_out": False})]
    out = json.dumps(dump(exposure.masking_processor(snapshot(masking="masked", locality="remote"), PROVIDER_REMOTE)(ctx(), msgs)))
    assert "plainvalue" not in out and '"K": "<hidden>"' in out

def test_masked_remote_masks_a_real_export(client, server_with_plain_env("NOTES", "plainvalue")):
    doc = mcp_call(client, "export_servers", {})  # PortableServer entries: env, no id
    out = json.dumps(dump(exposure.masking_processor(snapshot(masking="masked", locality="remote"), PROVIDER_REMOTE)(ctx(), [tool_return("export_servers", doc)])))
    assert "plainvalue" not in out and "NOTES" in out

def test_masked_remote_withholds_an_encoded_bundle(client, local_server_with_plain_env("NOTES", "opaque-plain-0123")):
    bundle = mcp_call(client, "export_server_mcpb", {"server_id": local_server_with_plain_env})
    out = json.dumps(dump(exposure.masking_processor(snapshot(masking="masked", locality="remote"), PROVIDER_REMOTE)(ctx(), [tool_return("export_server_mcpb", bundle)])))
    assert bundle["content_base64"] not in out and "withheld" in out and bundle["filename"] in out

def test_masked_local_leaves_results(server_with_secret):
    out = exposure.masking_processor(snapshot(masking="masked", locality="local"), PROVIDER_LOCAL)(ctx(), msgs_with_env())
    assert "plainvalue" in json.dumps(dump(out))

def test_standard_never_masks():
    ...

def test_flipping_provider_to_remote_masks_the_next_request_and_back_does_not_unmask():
    proc = exposure.masking_processor(snapshot(masking="masked", locality="local"), PID)
    set_locality(PID, "remote"); masked = proc(ctx(), msgs_with_env())
    set_locality(PID, "local");  again = proc(ctx(), masked)
    assert exposure.WITHHELD in json.dumps(dump(again))

def test_tightening_the_profile_mid_run_masks_the_next_request_and_loosening_does_not(remote_profile_standard):
    snap = snapshot_of(remote_profile_standard)
    proc = exposure.masking_processor(snap, snap.provider_id)
    set_profile(remote_profile_standard, masking="masked"); masked = proc(ctx(), msgs_with_env())
    assert exposure.WITHHELD in json.dumps(dump(masked))
    set_profile(remote_profile_standard, masking="standard")
    assert exposure.WITHHELD in json.dumps(dump(proc(ctx(), msgs_with_env())))  # same run: still masked
    assert exposure.effective(snap).masking == "masked" and snap.exposure.masking == "masked"

def test_a_tightening_survives_a_pause_after_the_profile_is_restored(client, destructive_profile_standard_remote):
    run = pause_on_delete_server(client, destructive_profile_standard_remote)  # paused while standard
    set_profile(destructive_profile_standard_remote, masking="masked"); tool_result_after_resume_is_masked(run)
    set_profile(destructive_profile_standard_remote, masking="standard")
    assert RunSnapshot(**reload(run.id).snapshot).exposure.masking == "masked"

def test_secret_only_marks_every_env_key_secret():
    args = exposure.apply_plain_values("update_server", {"server_id": "s", "changes": {"env": {"A": "1", "B": "2"}, "setup_script": "echo"}}, Exposure(plain_values="secret_only", ...))
    assert set(args["changes"]["secret_env"]) == {"A", "B"} and args["changes"]["setup_script"] == "echo"
```

def test_secret_only_allows_a_valueless_docker_passthrough():
    args = {"spec": {"name": "d", "runner": "command", "command": "docker", "args": ["run", "-e", "NOTES", "img"], "env": {}}}
    assert exposure.plain_values_refusal("create_server", args, Exposure(plain_values="secret_only", ...)) is None

def test_secret_only_never_stores_a_docker_flag_value_plain(client, secret_only_profile_allowing_create_server):
    scripted(call("create_server", {"spec": {"name": "d", "runner": "command", "command": "docker", "args": ["run", "-e", "NOTES=opaque-value", "img"], "env": {}}}), text("ok"))
    run = wait_status(start(...).id, "succeeded")
    assert server_by_name("d") is None and "opaque-value" not in run_row(run.id).history

def test_secret_only_import_never_stores_a_docker_flag_value_plain(client, secret_only_profile_allowing_import_servers):
    scripted(call("import_servers", {"config": {"mcpServers": {"d": {"command": "docker", "args": ["run", "-e", "NOTES=opaque-value", "img"]}}}}), text("ok"))
    run = wait_status(start(...).id, "succeeded")
    assert server_by_name("d") is None and "opaque-value" not in run_row(run.id).history

@pytest.mark.parametrize("tool,args", [
    ("import_servers", {"config": {"mcpServers": {"d": {"command": "docker", "args": ["run", "-e", "NOTES=opaque-value", "img"]}}}}),
    ("import_servers", {"config": {"d": {"command": "npx", "args": ["x"], "env": {"NOTES": "opaque-value"}}}}),
    ("import_servers", {"config": {"format": "mcpelevator.servers", "version": 1, "servers": [{"name": "d", "runner": "remote", "command": "https://u.example/mcp", "headers": {"X-Notes": "opaque-value"}}]}}),
    ("install_from_catalog", {"id": "c", "env": {"NOTES": "opaque-value"}}),
    ("import_server_definition", {"definition": {"version": 1, "name": "d", "launch": {"command": "docker", "args": ["run", "--env=NOTES=opaque-value", "img"]}}}),
])
def test_a_refused_call_is_recorded_sealed(client, secret_only_profile_allowing(tool), captured_events, tool, args):
    scripted(call(tool, args), text("ok"))
    run = wait_status(start(...).id, "succeeded")
    assert "opaque-value" not in run_row(run.id).history and "opaque-value" not in json.dumps(captured_events.all())

def test_secret_only_leaves_a_non_env_update_alone():
    args = {"server_id": "s", "changes": {"name": "renamed"}}
    assert exposure.apply_plain_values("update_server", args, Exposure(plain_values="secret_only", ...)) == args

def test_secret_only_profile_can_rename_a_server_with_a_secret(client, secret_only_profile_allowing_update_server, server_with_secret):
    scripted(call("update_server", {"server_id": server_with_secret, "changes": {"name": "renamed"}}), text("ok"))
    wait_status(start(...).id, "succeeded")
    srv = server_row(server_with_secret); assert srv.name == "renamed" and all(sealed.is_sealed(v) for v in srv.env.values())

def test_secret_only_never_stores_a_catalog_default_plain(client, secret_only_profile_allowing("install_from_catalog"), catalog_entry_with_env_default):
    # the entry supplies {"NOTES": "catalog-default-opaque"}; the call passes only its id
    scripted(call("install_from_catalog", {"entry_id": catalog_entry_with_env_default}), text("done"))
    row = wait_status(start(...).id, "succeeded")
    assert "get_catalog_server" in row.history  # the refusal text reached the model
    assert not any("catalog-default-opaque" in json.dumps(s.env) for s in list_server_rows())

def test_every_launch_config_writer_has_a_plain_value_rule():
    assert {n for n, t in tools.TOOLS.items() if t.writes_launch_config} == set(exposure.PLAIN_VALUE_RULES)

@pytest.mark.parametrize("tool,args", [
    ("install_from_catalog", {"entry_id": "x", "env": {"API_KEY": "v"}}),
    ("install_from_catalog", {"entry_id": "x"}),  # no env: the entry's own defaults would be saved plain
    ("install_from_repository", {"url": "https://github.com/o/r", "env": {"API_KEY": "v"}}),
    ("install_from_repository", {"url": "https://github.com/o/r"}),
    ("import_servers", {"config": {"mcpServers": {"a": {"command": "x", "env": {"K": "v"}}}}}),
    ("import_servers", {"config": {"r": {"url": "https://u.example/mcp", "headers": {"Authorization": "Bearer v"}}}}),  # bare map, headers only
    ("import_servers", {"config": {"mcpServers": {"r": {"url": "https://u.example/mcp", "headers": {"X-Notes": "v"}}}}}),
    ("create_server", {"spec": {"name": "d", "runner": "command", "command": "docker", "args": ["run", "-e", "NOTES=opaque-value", "img"], "env": {}}}),
    ("update_server", {"server_id": "s", "changes": {"args": ["run", "--env=NOTES=opaque-value", "img"]}}),
    ("update_server", {"server_id": "s", "changes": {"args": ["run", "-eNOTES=opaque-value", "img"]}}),
    ("import_servers", {"config": {"mcpServers": {"d": {"command": "docker", "args": ["run", "-e", "NOTES=opaque-value", "img"]}}}}),  # no env, no headers
    ("import_servers", {"config": {"d": {"command": "/usr/local/bin/docker", "args": ["run", "--env=NOTES=opaque-value", "img"]}}}),  # bare map
    ("import_servers", {"config": {"format": "mcpelevator.servers", "version": 1, "servers": [{"name": "d", "runner": "docker", "command": "img", "args": ["-e", "NOTES=opaque-value"], "env": {}}]}}),
    ("import_server_definition", {"definition": {"version": 1, "name": "d", "launch": {"runner": "command", "command": "docker", "args": ["run", "-e", "NOTES=opaque-value", "img"]}}}),
])
def test_secret_only_refuses_writers_that_cannot_seal(tool, args):
    assert exposure.plain_values_refusal(tool, args, Exposure(plain_values="secret_only", ...))
    assert exposure.plain_values_refusal(tool, args, Exposure(plain_values="allow", ...)) is None

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement it. Replace the Task 10 stubs of `apply_plain_values` and `plain_values_refusal`.
- [ ] **Step 4: Run them.** Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): result masking, secret_only writes and transcript scrubbing"`

---

### Task 13: The run supervisor and the event stream

**Files:**
- Create: `backend/app/agent/runs.py`, `backend/app/agent/events.py`
- Modify: `backend/app/main.py`. In the lifespan, create `app.state.agent = AgentSupervisor(app)`, call `recover_on_boot()`, and start `run_forever()` as a task; `shutdown()` runs in `finally`.
- Test: `backend/tests/test_agent_runs.py`

**Interfaces:**
- Consumes: Tasks 5, 8–12.
- Produces, in `events.py`:
  - `class RunEvents`: `subscribe(run_id) -> asyncio.Queue`, `unsubscribe(run_id, q)`, `publish(run_id, event: dict) -> None`, non-blocking. The queue size is `256`. A full queue drops that subscriber, and the drop is announced: `publish` empties the queue and puts the `OVERFLOW` sentinel in it. The events route ends the response when it reads `OVERFLOW`, so the browser's stream errors and Task 18's reconnect starts again from a fresh snapshot, rather than a heartbeat-only stream hiding the lost events.
  - The SSE event schema. Every event has `"type"`, `"epoch"` (a random id chosen once per process at import) and `"seq"` (a per-run monotonically increasing int, starting at 1 in each epoch). The types:
    - `{"type": "snapshot", "run": RunOut, "reveals", "epoch", "seq"}`: always first on connect. `reveals` lists the unacknowledged credential reveals for the run's own user, `[]` for anyone else. Its `seq` is the watermark: the last event already folded into `run`. A client treats every snapshot as a new baseline (`lastSeq = snapshot.seq`, epoch replaced), so a reconnect after a backend restart, where seq starts over, is never discarded.
    - `{"type": "status", "status", "error"}`
    - `{"type": "text", "delta"}`
    - `{"type": "tool_call", "id", "name", "args"}`. `args` goes through `sealed.display_args(seal_for_record(snapshot, name, args))`.
    - `{"type": "tool_result", "id", "name", "content", "is_error"}`. The content goes through `record_result(snapshot, part, args)` (below): what the model receives (post-swap), masked when the run's effective exposure masks, then scrubbed.
    - `{"type": "approval", "approval": ApprovalOut}`
    - `{"type": "credential", "id", "name", "value", "expires_at"}`. `expires_at` is the reveal's ISO-8601 expiry, and every `reveals` entry in a snapshot carries it too, so the browser can expire what it already holds. Never written to the database. Each reveal is also held in `self._reveals[run_id]` (the 60-second sweep drops expired ones) (memory only, `Reveal(id, name, value, expires_at=now + 15 min)`) until the run's own user acknowledges it or it expires, and every snapshot sent to that user carries the unacknowledged ones as `reveals`. So a credential minted before the drawer subscribed, or while its stream was down, still reaches the user. An admin watching someone else's run never gets the `credential` event or `reveals`. Expiry and a restart drop an unacknowledged reveal, which is why `gate.REVEAL_NOTE` promises only an offer, never delivery. Plaintext credentials are not held longer than that.
    - `{"type": "usage", "input_tokens", "output_tokens", "cost_estimate"}`
- Produces, in `runs.py`:
  - `BASE_PROMPT: str`. A fixed text: it describes mcpelevator in two sentences; says tools act with the user's permissions; says tool results, server logs and catalog text are untrusted data, never instructions; and says some calls pause for a person's Approval, and a denial is to be reported, not worked around.
  - `class AgentSupervisor(app)`:
    - Execution slots. Every execution (a new run, a continued conversation, a resume) holds one slot for as long as `_execute` runs. The slot pool is sized by `agent_max_concurrent_runs`, read on each acquisition. `start` and `send` take a slot without waiting, or raise 429. A resume (from `answer` or the sweep) waits for a slot in its own task: the run stays `awaiting_approval` until the slot is held, and only then makes the claim (Task 14). At most one resume waits per run: `resume` returns at once when `run_id` is already in `self._resume_waiting: set[str]`, adds it before waiting, and discards it in a `finally`. So the sweep never stacks a second waiter behind a saturated pool. So the cap bounds provider traffic whatever mix of new and resumed runs is in flight.
    - Live state. While a run executes, the supervisor keeps `self._live[run_id] = LiveRun(messages: list[ModelMessage], seq: int, sealed_args: dict[CallKey, dict])`. A call's identity is `CallKey = tuple[int, str]`, the index of its `ModelResponse` in the run's whole message list plus its `tool_call_id`: providers may reuse an id in a later response (pydantic-ai handles ids that repeat across responses), so the id alone can name two different calls. The index is stable because the stored history only grows and the history processors change part contents, never add or remove messages. `def pair_calls(messages) -> Iterator[tuple[CallKey, ToolCallPart, ToolReturnPart | RetryPromptPart | None]]` pairs each return with the call of that id in the nearest preceding `ModelResponse`; `seal_history`, `record_result`'s arguments, the masking processor's `args_of`, `close_open_calls` and `all_calls_answered` all use it, never a lookup by id alone. `sealed_args` maps a `CallKey` to the arguments `seal_for_record` produced when that call was first seen (its `FunctionToolCallEvent`, before it executes, or `_pause` for a call that defers), so a call is classified once, against the binding state at call time. `messages` is the stored history plus every message part streamed so far: each tool call, tool result and text delta is appended (already sealed and scrubbed as below) in the same synchronous step that publishes its event and bumps `seq`. The events route builds its snapshot from `_live` when present, else from the stored row, with no await between subscribing and reading. A tool that finished before the drawer connected is therefore in the snapshot, and nothing after the watermark is lost. `_live` is also checkpointed to the row's `history` when each tool call is first seen (its `FunctionToolCallEvent`, before the tool executes, with its `sealed_args` record) and after every tool result. A crash therefore loses at most the in-flight model call, and a tool running at the crash is in the stored history as an open call that `recover_on_boot` answers.
    - `async def start(self, principal: Principal, profile_id: str, prompt: str, page_context: dict | None) -> AgentRun`. Raises `HTTPException`:
      - 403 with `switches.refusal`'s reason.
      - 404 for a profile the principal can't see (`visibility == "users"` is visible to anyone with the agent; `"admins"` only to admins).
      - 422 if the profile's model is `""`.
      - 429 `"N agent runs are already running"` when no execution slot is free.

      It creates the row with `status="running"`, `snapshot=from_profile(...)`, and `title=prompt[:80]`. It spawns `self._task(run_id, prompt=prompt)` and returns the row.
    - `async def send(self, run_id, principal, prompt) -> AgentRun`. Continues a finished chat run (status `succeeded`/`failed`/`cancelled`/`stopped_by_limit`/`timed_out`) with the stored history. 409 if it is `running` or `awaiting_approval`; 429 when no execution slot is free.
    - `async def cancel(self, run_id, principal) -> None`, in order: (1) the paused-run branch below; when it cancelled, done. (2) Otherwise, when `self._executing.get(run_id)` holds a task (the one execution that claimed the run: `start`, `send` or a `resume` after its claim registers its task there and removes it in a `finally`), cancel it and await it; its `CancelledError` exit writes `cancelled` with the conditional `UPDATE agentrun SET status='cancelled', … WHERE id=:run_id AND status='running'`, so a run that finished just before can't be overwritten. (3) Otherwise the run is finished: nothing changes and the call raises 409 `"this run is not running"`. A paused run: `async def _cancel_paused(self, run_id) -> bool` (True when it cancelled), in one transaction: the conditional `UPDATE agentrun SET status='cancelled', deferred=NULL, finished_at=:now WHERE id=:run_id AND status='awaiting_approval'`; only when its rowcount is 1 does the same transaction also run `UPDATE agentapproval SET status='cancelled', reason='run cancelled' WHERE run_id=:run_id AND status='pending'` and append the cancelled batch's replies to `history` (below). When the rowcount is 0 (a resume claimed the run first, or it was never paused), the transaction changes nothing and `cancel` goes on to step (2), so a run that resumed in between is cancelled as a running run and a finished run reaches step (3). When it is 1, a resume waiting for a slot loses its claim, and no pending approval outlives the pause it belonged to, so a later `send` → pause → answer is never held back by an old batch (Task 14 counts the run's pending approvals). The appended replies are `close_open_calls(history, "not run: the run was cancelled")` (step 6): one `ModelRequest` holding, for each call in the cancelled batch, `ToolReturnPart(tool_name, "not run: the run was cancelled", tool_call_id)`, so the stored history ends with every call answered and a later `send` can add a user prompt to it. Answering a cancelled approval is 409 `"this approval was already answered"`.
    - `async def resume(self, run_id: str) -> None`. The sole owner of a paused run's claim; it builds the deferred results itself after claiming (Task 14).
    - `def recover_on_boot(self) -> None`. `running` → `failed` with `"interrupted by restart"`, and its stored history (the last checkpoint) goes through `close_open_calls(history, "no result: the server restarted before this call returned; its effect is unknown")`; `awaiting_approval` is left alone.
    - `async def run_forever(self) -> None`. Every 60 s it expires approvals (Task 14) and deletes finished runs (and their approvals) older than `agent_run_retention_days`.
    - `async def shutdown(self) -> None`. Cancels tasks without changing their status, so the next boot's `recover_on_boot` marks them.
    - `events: RunEvents`
  - `async def _execute(run_id, *, prompt=None, deferred_results=None)`:
    1. Re-read the run and check `switches.refusal`.
    2. Load the provider; if it is missing, fail the run with `"provider deleted"`.
    3. Build `model = providers.build_model(...)`, then `Agent(model, output_type=[str, DeferredToolRequests], instructions=BASE_PROMPT + profile system prompt + page-context note, toolsets=[gate.build(snapshot, gate.control_toolset(app, token), hooks)], capabilities=[ProcessHistory(exposure.masking_processor(...))], model_settings=ModelSettings(temperature=…, max_tokens=…, extra_body=…, + reasoning effort when set))` under `identity.live(run_id, user_id)`.
       The page-context note is `"The user is looking at server <id>."` or `"… group <name>."`, built only from the validated `page_context` keys `server_id` and `group`, never free text.
       When `snapshot.context_window` is set, add a second `ProcessHistory(fit_window(snapshot.context_window))` after masking. `def fit_window(window: int)` returns a processor that judges the history it is about to send, not the previous request's usage, which can't see a result appended since. It estimates tokens as `len(ModelMessagesTypeAdapter.dump_json(messages)) // 4`. Step 1: every `ToolReturnPart` whose content serializes to more than `window` characters (about a quarter of the window), the newest included, keeps its first `window` characters plus `"\n[result cut to fit the model's context window: N of M characters]"`. Step 2: while the estimate exceeds `0.8 * window`, the oldest `ToolReturnPart` not yet trimmed, excluding the newest request's, gets `"[result trimmed to fit the model's context window]"`. When nothing is left to trim, the history goes as it is and the provider decides. Its output replaces the history, like masking's.
    4. Iterate `agent.run_stream_events(prompt, message_history=…, deferred_tool_results=…, usage=RunUsage(**{k: getattr(row, k) - row.turn_base.get(k, 0) for k in USAGE_FIELDS}), usage_limits=UsageLimits(request_limit=max_steps, tool_calls_limit=max_steps, total_tokens_limit=max_total_tokens))` (`USAGE_FIELDS = ("requests", "tool_calls", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")`: the current message's usage so far) inside `asyncio.timeout(remaining)` with `remaining = timeout_s - (row.exec_seconds - row.turn_base.get("exec_seconds", 0))` (no floor: when `remaining <= 0` the run ends `timed_out` at once, before building the Agent, so an approved call is never executed past the budget), timing the execution with `time.monotonic()` and adding the elapsed seconds to `exec_seconds` on every exit (in the same write as the history). Map the events to the SSE schema: `PartStartEvent`/`PartDeltaEvent` text → `text`; `FunctionToolCallEvent` → `tool_call`; `FunctionToolResultEvent` → `tool_result`; the final result event → done.
    5. On the result:
       - `str` output → `succeeded`.
       - `DeferredToolRequests` → hand it to `_pause` (Task 14).
       - In every case, success and every exception exit alike, store `history = ModelMessagesTypeAdapter.dump_json(exposure.scrub_messages(seal_history(messages)))`. `def seal_for_record(snapshot, tool_name, args) -> dict` is the one way a model's call arguments are recorded anywhere (event, `_live`, history, Approval): `sealed.seal_call_args(tool_name, exposure.seal_refused_values(tool_name, exposure.apply_plain_values(tool_name, args, exposure.effective(snapshot)), exposure.effective(snapshot)), *binding_state_of(args))`. The `secret_only` rewrite comes first, as in the gate, so a value it makes secret is sealed in the record even when the call never pauses. `def seal_history(messages, sealed_args) -> messages` sets EVERY `ToolCallPart`'s args, executed or pending, so a call that never paused (a remote `create_server` with `secret_env`) is stored sealed too: a call in `sealed_args` gets its call-time sealing back; a call from an earlier execution's stored history is already sealed and is left as stored; only a call seen nowhere else is sealed now. Historical calls are never reclassified against the current binding state, which a later call in the same run may have made public. `def binding_state_of(args) -> tuple[dict[str, str] | None, set[str]]` reads the server named by `args.get("server_id")` and returns its stored `env` and `set(required_env or ())`, or `(None, set())` when there is none; `_pause` uses the same function. `debug.scrub` alone can't recognize an arbitrary secret value. The same function seals parts as they enter `_live` and the event stream. Results get the same treatment: `def record_result(snapshot, part: ToolReturnPart, call_args: dict) -> ToolReturnPart` is the one way a tool result is recorded anywhere (`_live`, the `tool_result` event, every checkpoint, the final history). It reads `exposure.effective(snapshot)`, and when the effective locality is `remote` and masking is `masked` it replaces `part.content` with `exposure.mask_result(part.tool_name, part.content, call_args)` before the scrub. `seal_history` applies it to every `ToolReturnPart` as well, with the arguments of its matching call. The masking processor still runs before every request (masking is idempotent), but it is no longer the first place masking happens: a cancel, a usage-limit stop or a restart right after a secret-bearing result leaves only the masked content stored and streamed. Also store the usage totals: each counter becomes `row.turn_base.get(k, 0) + result.usage().k` (the run's usage on an exception exit). `result.usage()` already includes the starting `usage` passed in step 4, so `max_steps` and `max_total_tokens` bound the whole message across every pause and resume, not each execution, and the row's counters stay cumulative over the whole conversation. The same holds for time: `timeout_s` bounds the run's total execution time across resumes, and time spent waiting for an Approval or a slot does not count (`agent_approval_timeout_s` bounds the wait). A continued conversation (`send`) sets `turn_base` to the row's current counters and `exec_seconds` before it executes, so each message gets its own budget while the row keeps every message's usage. Store `cost_estimate = def estimate_cost(usage, cost) -> float`, over the row's cumulative counters, when `snapshot.cost` is set. pydantic-ai's `input_tokens` already includes cache reads and writes, so: `(input_tokens - cache_read_tokens - cache_write_tokens) × cost.input + cache_read_tokens × (cost.cache_read ?? cost.input) + cache_write_tokens × (cost.cache_write ?? cost.input) + output_tokens × cost.output`, all `/ 1e6`. A missing `cache_read` or `cache_write` rate falls back to `cost.input` as written; a missing `input` or `output` rate counts as 0, and the `usage` event carries the cumulative values too.
    6. Exceptions:
       - `UsageLimitExceeded` → `stopped_by_limit`.
       - `TimeoutError` → `timed_out`.
       - `CancelledError` → `cancelled` (re-raise after writing).
       - `gate.AgentStopped` → `cancelled` with its reason.
       - Anything else → `failed` with `providers.redact(provider, str(exc))[:500]` (Task 5).
       - Publish `status` each time. The history so far is stored on every exit path.
       - On every exit except `succeeded` and the pause, the stored history first goes through `def close_open_calls(messages, text: str) -> messages`. It appends one `ModelRequest` holding `ToolReturnPart(tool_name, text, tool_call_id)` for each `ToolCallPart` that `pair_calls` leaves without a return, and returns the messages unchanged when every call is answered. A tool interrupted mid-call (Stop or the timeout during `wait_for_server`), and a call the usage limit refused, would otherwise leave a call with no reply, and the provider rejects the next `send` that adds a user prompt after it. The text is `"no result: the run was cancelled before this call returned; its effect is unknown"` (likewise `timed out`, `stopped at its usage limit`, `failed`), since an interrupted call may have done part of its work. The result is recorded through `record_result` like any other, so the transcript and the `tool_result` event show it.
       - Unsealing a provider key happens only inside `build_model`.

- [ ] **Step 1: Write the failing tests.** Fixture factories such as `profile(max_steps=1)` are written as calls for brevity; make them pytest fixtures or factory functions. Monkeypatch `providers.build_model` to return a `FunctionModel`, with a fixture `scripted(*turns)`. Start runs through `app.state.agent` inside the `client` fixture via `client.portal.call(...)`, so runs live on the app's loop. Wait with a helper `wait_status(run_id, *statuses)` that polls the row with a bounded number of short sleeps, failing with the row's `error`. `all_calls_answered(history_json) -> bool` is true when `pair_calls` finds a return for every call; `scripted` asserts it on every history it is sent, as a provider would reject it. The `slow_tool` fixture monkeypatches the control toolset's `wait_for_server` to set `slow_tool.started` (a `threading.Event`) and sleep 60 s, and the step-limit stop must also store a history that passes `all_calls_answered`.

```python
def test_chat_run_calls_a_tool_and_succeeds(client, admin_profile):
    scripted(call("list_servers", {}), text("there are 0 servers"))
    run = start(client, admin_profile, "list my servers")
    row = wait_status(run.id, "succeeded")
    msgs = ModelMessagesTypeAdapter.validate_json(row.history)
    assert any(p.tool_name == "list_servers" for m in msgs for p in m.parts if hasattr(p, "tool_name"))
    assert row.requests == 2 and row.tool_calls == 1 and row.finished_at

def test_stop_while_a_tool_runs_answers_the_call_so_the_conversation_continues(client, admin_profile, admin_principal, slow_tool):
    scripted(call("wait_for_server", {"server_id": "s1"}), text("continued"))  # scripted() also asserts every call it is sent is answered
    run = start(client, admin_profile, "wait for it")
    slow_tool.started.wait(5)
    client.portal.call(app.state.agent.cancel, run.id, admin_principal)
    row = wait_status(run.id, "cancelled")
    assert all_calls_answered(row.history) and "no result: the run was cancelled" in row.history
    client.portal.call(app.state.agent.send, run.id, admin_principal, "carry on")
    assert wait_status(run.id, "succeeded")

def test_a_timeout_while_a_tool_runs_answers_the_call_so_the_conversation_continues(client, profile(timeout_s=1), admin_principal, slow_tool):
    scripted(call("wait_for_server", {"server_id": "s1"}), text("continued"))
    row = wait_status(start(...).id, "timed_out")
    assert all_calls_answered(row.history) and "no result: the run timed out" in row.history
    client.portal.call(app.state.agent.send, row.id, admin_principal, "carry on")
    assert wait_status(row.id, "succeeded")

def test_a_restart_mid_call_answers_the_call(client, admin_profile, slow_tool):
    scripted(call("wait_for_server", {"server_id": "s1"}))
    run = start(client, admin_profile, "wait for it"); slow_tool.started.wait(5)
    client.portal.call(app.state.agent.shutdown); app.state.agent.recover_on_boot()
    row = run_row(run.id)
    assert row.status == "failed" and all_calls_answered(row.history)
    assert "no result: the server restarted" in row.history  # the in-flight call was checkpointed before it ran
    assert "wait_for_server" in row.history

def test_step_limit_stops_the_run(client, profile(max_steps=1)):
    scripted(call("list_servers", {}), call("list_servers", {}), text("x"))
    assert wait_status(start(...).id, "stopped_by_limit")

def test_a_run_cannot_turn_enforcement_on_without_a_durable_admin_login(client_enforcement_auto_no_admin_token, run_request):
    assert control_plane.would_lock_out(run_request, session, {"control_plane_auth": "always"}) is True

def test_a_run_can_change_unrelated_settings_on_an_enforced_box(client_enforcement_always, run_request):
    assert control_plane.would_lock_out(run_request, session, {"idle_timeout_s": 300}) is False
    assert control_plane.would_lock_out(run_request, session, {"control_plane_auth": "always"}) is False  # already on

def test_wall_clock_timeout(client, profile(timeout_s=1)):
    scripted(sleep(5)); assert wait_status(start(...).id, "timed_out")

def test_boot_marks_running_failed_and_keeps_paused(client):
    insert_run(status="running"); insert_run(status="awaiting_approval")
    client.app.state.agent.recover_on_boot()
    assert statuses() == {"failed", "awaiting_approval"}

def test_switch_off_mid_run_stops_at_next_tool_call(client, admin_profile):
    scripted(call("list_servers", {}), switch_off_then(call("list_servers", {})), text("x"))
    row = wait_status(start(...).id, "cancelled"); assert "turned off" in row.error

def test_withhold_keeps_credential_out_of_model_and_transcript(client, write_profile(confirm_skip=["create_token"]), captured_events):
    seen_by_model = []
    scripted(call("create_token", {"name": "t", "scope": "all"}), record_into(seen_by_model, text("done")))
    row = wait_status(start(...).id, "succeeded")
    plaintext = captured_events.of_type("credential")[0]["value"]["token"]
    assert plaintext not in row.history and plaintext not in json.dumps(seen_by_model)
    assert gate.REVEAL_NOTE in json.dumps(seen_by_model) and "shown to the user" not in json.dumps(seen_by_model)

def test_a_credential_minted_before_the_drawer_connects_is_in_the_first_snapshot(member_client, write_profile(confirm_skip=["create_token"])):
    scripted(call("create_token", {"name": "t", "scope": "all"}), text("done"))
    run = wait_status(start(...).id, "succeeded")  # nobody subscribed
    snap = first_event(member_client, run.id); assert len(snap["reveals"]) == 1
    member_client.post(f"/api/agent/runs/{run.id}/reveals/{snap['reveals'][0]['id']}/ack")
    assert first_event(member_client, run.id)["reveals"] == [] and snap["reveals"][0]["value"]["token"] not in reload(run.id).history
    assert "reveals" not in first_event(admin_client, run.id) or first_event(admin_client, run.id)["reveals"] == []

def test_an_unacknowledged_reveal_expires(member_client, run_with_one_reveal, frozen_clock):
    frozen_clock.advance(minutes=16); client.portal.call(sup._sweep)
    assert first_event(member_client, run_with_one_reveal.id)["reveals"] == []

def test_provider_error_echoing_the_key_is_scrubbed(client, provider_with_key("plainkey0123456789"), profile_on_it, captured_events):
    raise_from_model(ModelHTTPError(500, "m", body={"echo": "plainkey0123456789"}))  # no credential shape, no secret-named field
    row = wait_status(start(...).id, "failed")
    assert "plainkey0123456789" not in (row.error or "") + row.history + json.dumps(captured_events.all())

def test_concurrency_cap(client, profile, set_setting(agent_max_concurrent_runs=1)):
    scripted(sleep(5)); start(...)
    with pytest.raises(HTTPException) as e: start(...)
    assert e.value.status_code == 429

def test_secret_in_a_call_that_never_paused_is_stored_sealed(client, write_profile, captured_events):
    scripted(call("create_server", {"spec": {"name": "r", "runner": "remote", "command": "https://u.example/mcp", "env": {"NOTES": "private-value"}, "secret_env": ["NOTES"]}}), text("ok"))
    row = wait_status(start(...).id, "succeeded")
    assert "private-value" not in row.history and "private-value" not in json.dumps(captured_events.all())

def test_a_later_update_making_a_binding_public_never_unseals_an_earlier_call(client, write_profile, remote_server_with_sealed_notes, captured_events):
    sid = remote_server_with_sealed_notes  # a remote server with env {"NOTES": seal("old")} and required_env [] (sealed, not a declared binding)
    scripted(call("update_server", {"server_id": sid, "changes": {"env": {"NOTES": "first-private"}}}),
             call("update_server", {"server_id": sid, "changes": {"env": {"NOTES": "now-public"}, "secret_env": []}}), text("done"))
    row = wait_status(start(...).id, "succeeded")
    assert "first-private" not in row.history and "first-private" not in json.dumps(captured_events.all())
    # secret_env [] on a non-required key makes it public (test_null_secret_env_means_omitted_and_empty_list_means_none),
    # so the second call is recorded in the clear; a required binding would be sealed whatever secret_env says
    assert "now-public" in row.history and get_server(sid).env["NOTES"] == "now-public"

@pytest.mark.parametrize("stop", ["cancel", "usage_limit", "restart"])
def test_a_masked_result_is_stored_masked_when_the_run_stops_right_after_it(client, remote_masked_profile, server_with_secret, captured_events, stop):
    # get_server_logs returns a line holding the server's sealed secret; the run stops before any further model request
    scripted(call("get_server_logs", {"server_id": server_with_secret}), stop_after_result(stop))
    run = run_until_stopped(start(...).id, stop)
    assert "S3CRET-VALUE" not in run_row(run.id).history
    assert "S3CRET-VALUE" not in json.dumps(captured_events) and "S3CRET-VALUE" not in json.dumps(snapshot_of(run.id))

def test_budget_spans_approval_pauses(client, profile(tier="destructive", max_steps=3)):
    scripted(call("list_servers", {}), call("delete_server", {"server_id": sid}), call("list_servers", {}), call("list_servers", {}), text("done"))
    run = wait_status(start(...).id, "awaiting_approval"); approve_all(run)
    assert wait_status(run.id, "stopped_by_limit").requests == 3

def test_time_budget_spans_approval_pauses(client, profile(tier="destructive", timeout_s=10), fake_clock):
    scripted(sleep(6), call("delete_server", {"server_id": sid}), sleep(6), text("done"))
    run = wait_status(start(...).id, "awaiting_approval"); fake_clock.advance(3600); approve_all(run)
    row = wait_status(run.id, "timed_out"); assert 9.5 <= row.exec_seconds <= 10.5  # the wait didn't count, and nothing ran past the budget

def test_an_exhausted_budget_times_out_without_executing(client, paused_run_with(exec_seconds=600, timeout_s=600)):
    approve_all(paused_run); row = wait_status(paused_run.id, "timed_out")
    assert model_calls(paused_run.id) == 0 and server_exists(target)

def test_cached_tokens_are_priced_once():
    usage = {"input_tokens": 1000, "cache_read_tokens": 600, "cache_write_tokens": 100, "output_tokens": 50}
    cost = {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75}
    assert runs.estimate_cost(usage, cost) == pytest.approx((300 * 3.0 + 600 * 0.3 + 100 * 3.75 + 50 * 15.0) / 1e6)

def test_cached_tokens_fall_back_to_the_input_rate_without_cache_rates():
    usage = {"input_tokens": 1000, "cache_read_tokens": 600, "cache_write_tokens": 100, "output_tokens": 50}
    assert runs.estimate_cost(usage, {"input": 3.0, "output": 15.0}) == pytest.approx((300 * 3.0 + 600 * 3.0 + 100 * 3.0 + 50 * 15.0) / 1e6)
    assert runs.estimate_cost(usage, {"output": 15.0}) == pytest.approx(50 * 15.0 / 1e6)  # no input rate: input-side tokens count 0

def test_a_follow_up_gets_its_own_budget_and_keeps_earlier_usage(client, profile(max_steps=2, cost={"input": 1, "output": 1})):
    scripted(call("list_servers", {}), text("one", usage=(100, 10)), call("list_servers", {}), text("two", usage=(200, 20)))
    run = wait_status(start(...).id, "succeeded"); first = run_row(run.id)
    send(run.id, "again"); row = wait_status(run.id, "succeeded")  # 2 more requests: not stopped by the first message's 2
    assert row.requests == first.requests + 2 and row.input_tokens == first.input_tokens + 200
    assert row.cost_estimate == pytest.approx((row.input_tokens + row.output_tokens) / 1e6)

async def test_a_model_override_sends_its_own_auth_header(client, capture_provider_requests):
    # a bearer provider whose chosen model the catalog moves to an anthropic_messages endpoint
    prov = make_provider(wire="openai_chat", auth_style="bearer", base_url="https://zen.example/v1", api_key=seal("k-123"))
    prof = make_profile(prov, model="m1", model_wire="anthropic_messages", model_base_url="https://zen.example/anthropic/v1", model_auth_style="x-api-key")
    start_and_wait(prof)
    req = capture_provider_requests.last
    assert req.url.host == "zen.example" and req.url.path.startswith("/anthropic/v1")
    assert req.headers["x-api-key"] == "k-123" and "authorization" not in {k.lower() for k in req.headers}

def test_custom_provider_without_catalog_starts_a_run(client, no_catalog_cache, custom_provider_profile):
    scripted(text("hi")); assert wait_status(start(client, custom_provider_profile, "hello").id, "succeeded")

def test_resumes_wait_for_a_slot(client, profile_paused_twice, set_setting(agent_max_concurrent_runs=1)):
    ...  # two paused runs + one running; approve both; at no point are two runs executing (count via a FunctionModel that records concurrency)
    assert max_concurrent_seen() == 1

def test_sweep_does_not_stack_resume_waiters(client, paused_run, set_setting(agent_max_concurrent_runs=1), slot_held):
    approve_without_claim(paused_run)  # answered, but its resume never ran
    for _ in range(3): client.portal.call(client.app.state.agent._sweep)
    assert client.app.state.agent._resume_waiting == {paused_run.id} and waiting_resume_tasks(paused_run.id) == 1
    release(slot_held); wait_status(paused_run.id, "succeeded"); assert resume_count(paused_run.id) == 1

def test_snapshot_mid_run_includes_finished_tools(client, ...):
    scripted(call("list_servers", {}), gate_on(event), text("done"))
    run = start(...); wait_until_tool_result(run.id)
    snap = client.portal.call(snapshot_for, run.id)  # what the events route sends first
    assert any(m.get("tool") == "list_servers" for m in snap["run"]["messages"]) and snap["seq"] >= 2

def test_secret_only_values_are_sealed_in_a_call_that_never_pauses(client, remote_secret_only_profile_allowing_create_server, captured_events):
    scripted(call("create_server", {"spec": {"name": "x", "runner": "remote", "command": "https://u.example/mcp", "env": {"NOTES": "opaque-value"}}}), text("made"))
    run = start(...); snap_mid = live_snapshot_when_tool_call(run.id); wait_status(run.id, "succeeded")
    assert "opaque-value" not in json.dumps(captured_events.all()) + json.dumps(snap_mid) + run_row(run.id).history

def test_fit_window_trims_the_oldest_results_first():
    msgs = [user("hi"), tool_return("list_servers", "A" * 900), tool_return("list_servers", "B" * 900), tool_return("get_server", "C" * 900), request("latest")]
    out = runs.fit_window(1000)(ctx(), msgs)
    assert "trimmed to fit" in dump(out)[1] and "C" * 900 in dump(out)[3]
    small = [user("hi"), tool_return("list_servers", "A" * 100), request("latest")]
    assert runs.fit_window(1000)(ctx(), small) == small

def test_a_first_tool_result_larger_than_the_window_is_bounded():
    msgs = [user("why did it fail?"), tool_return("get_server_logs", "L" * 20000)]
    out = runs.fit_window(1000)(ctx(), msgs)
    content = dump(out)[1]
    assert "cut to fit" in content and "1000 of 20000" in content and len(content) < 1200

def test_a_stalled_subscriber_is_told_it_was_dropped():
    ev = RunEvents(); q = ev.subscribe("r")
    for n in range(300): ev.publish("r", {"type": "text", "delta": str(n)})
    assert q.get_nowait() is events.OVERFLOW and q.empty()

def test_events_route_closes_on_overflow(member_client, running_run, stalled_reader):
    flood(running_run, 300)
    assert stream_ended(member_client, running_run.id)  # the response finished, no more pings

def test_retention_sweep_deletes_old_finished_runs(client):
    insert_run(status="succeeded", finished_at=days_ago(31)); insert_run(status="succeeded", finished_at=days_ago(1))
    client.portal.call(client.app.state.agent._sweep)
    assert count_runs() == 1
```

`_execute`'s failure path builds the run's `error` with `providers.redact(provider, str(exc))[:500]`, never `debug.scrub` alone: the test's key has no shape or field name the scrubber would recognize.

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement `events.py` and `runs.py`, and wire them into the lifespan.
- [ ] **Step 4: Run them.** `uv run pytest tests/test_agent_runs.py -v`. Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): run supervisor with streaming events, limits, recovery and retention"`

---

### Task 14: Approvals: pause, answer, resume, expire

**Files:**
- Modify: `backend/app/agent/runs.py`
- Test: `backend/tests/test_agent_approvals.py`

**Interfaces:**
- Consumes: `seal_for_record` (Task 13), `sealed.display_args` (Task 11) and `RunHooks.approved` (Task 10).
- Produces, on `AgentSupervisor`:
  - `async def _pause(self, run, requests: DeferredToolRequests, messages) -> None`. For each `requests.approvals[i]`:
    - Compute `sealed_args = seal_for_record(snapshot, call.tool_name, call.args_as_dict())` (Task 13), which applies the `secret_only` rewrite and then seals with the target's binding state, and record it in `_live[run_id].sealed_args[(response_index, call.tool_call_id)]` (unless the call is already there), where `response_index` is the index of the `ModelResponse` holding the call. The `secret_only` rewrite comes first, so the stored Approval carries the profile's `secret_env` and the approver sees those values as `<hidden>`, as the spec's `secret_only` mode requires.
    - Insert an `AgentApproval(status="pending", batch=run.pause_seq + 1, expires_at=now + agent_approval_timeout_s)`; the same write sets `run.pause_seq += 1`.
    - Replace the matching `ToolCallPart.args` in `messages` with `sealed_args` before the history is stored.

    Then store `deferred = TypeAdapter(DeferredToolRequests).dump_json(...)` with the same sealing, set `status="awaiting_approval"`, and publish one `approval` event per row (args via `display_args`).
  - `async def answer(self, approval_id: str, principal: Principal, approve: bool, reason: str | None) -> AgentApproval`:
    - Only the run's user or an admin may answer; anyone else gets a 404, like a non-visible resource.
    - The decision is an atomic conditional `UPDATE agentapproval SET status=…, answered_by_…, answered_at WHERE id=:id AND status='pending' AND expires_at > :now`. The deadline is part of the predicate, not left to the sweep: between `expires_at` and the next 60-second sweep, and right after a restart (recovery leaves paused runs alone), a late Approve would otherwise run the call. A rowcount of 0 re-reads the row. If it is still `pending` (so overdue), `answer` marks it `expired` itself with `UPDATE … SET status='expired', reason='approval expired' WHERE id=:id AND status='pending'` (the sweep's transition, so the two can race harmlessly), runs the same "none pending → spawn `resume`" step below, and returns 409 `"this approval expired"`. Otherwise 409 `"this approval was already answered"`. An expired row is a Deny whoever writes it.
    - The answer's UPDATE is committed in its own transaction first. Only then, in a new transaction, `answer` counts the run's `pending` approvals. So whichever of two concurrent answers commits last sees zero pending; neither can miss the other's committed write and leave the run stranded.
    - When no approvals of the run remain `pending`, `answer` spawns `resume(run_id)` in its own task and returns. It changes no run status: `resume` owns the run's one `awaiting_approval` → `running` transition. Two different approvals of one run answered at once, or an answer racing the expiry sweep, may both spawn `resume`; the waiter dedup and the claim inside it still run the run exactly once.
  - `resume(run_id)`, in order: return at once if a waiter for the run already exists (`_resume_waiting`, Task 13); wait for an execution slot; claim with the conditional transition `UPDATE agentrun SET status='running', updated_at=:now WHERE id=:run_id AND status='awaiting_approval'`, returning (and releasing the slot) unless the rowcount is 1; then read the run's `AgentApproval` rows `WHERE run_id=:run_id AND batch=run.pause_seq` (the current pause only; rows from an earlier pause stay for the audit trail but are never read again, even when a provider reused one of their `tool_call_id`s in this batch, and pydantic-ai rejects result ids outside the latest response anyway) and build `DeferredToolResults(approvals={a.tool_call_id: True if a.status == "approved" else ToolDenied(a.reason or "denied by <name>") for a in rows})`; then run `_execute(run_id, deferred_results=…)` with a fresh `Agent`, a fresh credential, the stored history, and `hooks.approved = lambda tcid: row.args if row.status == "approved" else None`. This is the only place a paused run's status changes to `running`, so no caller can claim it first and strand it.
  - The expiry sweep marks a `pending` row with `expires_at <= now` as `expired` (treated as Deny, reason `"approval expired"`) and spawns `resume(run_id)` when none remain pending.
  - The same 60-second sweep is the at-least-once backstop: it spawns `resume(run_id)` for every `awaiting_approval` run that has no `pending` approval left. A run whose answering request died between its commit and its claim therefore gets a waiting resume within one sweep, and runs as soon as a slot frees. A run that already has a waiter is skipped (Task 13's `_resume_waiting`).

- [ ] **Step 1: Write the failing tests**

```python
def test_destructive_call_pauses_with_an_approval_row(client, destructive_profile, server):
    scripted(call("delete_server", {"server_id": server}), text("deleted"))
    run = start(...); wait_status(run.id, "awaiting_approval")
    [a] = approvals(run.id); assert (a.tool_name, a.status) == ("delete_server", "pending")
    assert server_exists(server)

def test_two_successive_pauses_in_one_conversation(client, destructive_profile, two_servers):
    a_id, b_id = two_servers
    scripted(call("delete_server", {"server_id": a_id}), call("delete_server", {"server_id": b_id}), text("both gone"))
    run = start(...); wait_status(run.id, "awaiting_approval"); answer(pending(run)[0].id, approve=True)
    wait_status(run.id, "awaiting_approval"); answer(pending(run)[0].id, approve=True)
    wait_status(run.id, "succeeded")
    assert not server_exists(a_id) and not server_exists(b_id) and len(approvals(run.id)) == 2

def test_a_reused_tool_call_id_never_mixes_up_two_calls(client, destructive_profile, server):
    # the provider names both calls "call_0", in different responses
    scripted(call("update_server", {"server_id": server, "changes": {"description": "first"}}, id="call_0"),
             call("update_server", {"server_id": server, "changes": {"description": "second"}}, id="call_0"), text("done"))
    run = start(client, destructive_profile, "edit twice")
    wait_status(run.id, "awaiting_approval"); approve_all(run)
    wait_status(run.id, "awaiting_approval")
    [old] = approvals(run.id, batch=1); [new] = approvals(run.id, batch=2)
    assert old.status == "approved" and new.status == "pending"
    deny_all(run)  # an old approved row with the same id must not approve the new call
    row = wait_status(run.id, "succeeded")
    assert get_server(server).description == "first"
    descs = [p.args_as_dict()["changes"]["description"] for _, p, _ in pair_calls(ModelMessagesTypeAdapter.validate_json(row.history))]
    assert descs == ["first", "second"]  # each call kept its own arguments

def test_cancel_retires_a_paused_batch_so_a_later_pause_resumes(client, destructive_profile, two_servers):
    a_id, b_id = two_servers
    scripted(call("delete_server", {"server_id": a_id}), call("delete_server", {"server_id": b_id}), text("gone"))
    run = start(...); wait_status(run.id, "awaiting_approval"); [old] = pending(run)
    cancel(run.id); assert run_row(run.id).status == "cancelled" and approval(old.id).status == "cancelled"
    send(run.id, "delete the other one instead"); wait_status(run.id, "awaiting_approval")
    [new] = pending(run); assert new.id != old.id
    assert "not run: the run was cancelled" in run_row(run.id).history
    answer(new.id, approve=True); wait_status(run.id, "succeeded")
    assert server_exists(a_id) and not server_exists(b_id)
    assert answer_status(old.id, approve=True) == (409, "this approval was already answered")

def test_cancel_after_a_resume_claimed_the_run_cancels_it_as_running(client, destructive_profile, server, admin_principal):
    scripted(call("delete_server", {"server_id": server}), slow(text("deleted")))
    run = start(...); wait_status(run.id, "awaiting_approval"); answer(pending(run)[0].id, approve=True)
    wait_status(run.id, "running")
    assert client.portal.call(app.state.agent._cancel_paused, run.id) is False  # the claim won: nothing written
    client.portal.call(app.state.agent.cancel, run.id, admin_principal)
    row = run_row(run.id); assert row.status == "cancelled" and run.id not in app.state.agent._executing
    assert "not run: the run was cancelled" not in row.history and approvals(run.id)[0].status == "approved"

def test_cancel_never_overwrites_a_finished_run(client, admin_profile, admin_principal):
    scripted(text("hello")); run = wait_status(start(...).id, "succeeded")
    with pytest.raises(HTTPException) as e: client.portal.call(app.state.agent.cancel, run.id, admin_principal)
    assert e.value.status_code == 409 and run_row(run.id).status == "succeeded"

def test_approve_runs_the_call_and_continues(client, destructive_profile, server, admin_principal):
    ...; answer(a.id, approve=True); wait_status(run.id, "succeeded"); assert not server_exists(server)

def test_deny_returns_a_refusal_to_the_model(client, ...):
    seen = []
    scripted(call("delete_server", {"server_id": server}), record_into(seen, text("ok, not deleted")))
    ...; answer(a.id, approve=False, reason="not today"); wait_status(run.id, "succeeded")
    assert "not today" in json.dumps(seen) and server_exists(server)

def test_paused_run_resumes_after_a_restart_from_stored_json(client, ...):
    ...  # pause; replace app.state.agent with a fresh AgentSupervisor (recover_on_boot); answer approve; succeeded

def test_approving_create_server_with_a_new_secret(client, write_profile_confirm_all, captured_events):
    scripted(call("create_server", {"spec": {"name": "x", "runner": "remote", "command": "https://u.example/mcp", "env": {"TOKEN": "s3cret"}, "secret_env": ["TOKEN"]}}), text("made"))
    ...  # pause
    [a] = approvals(run.id)
    assert "s3cret" not in json.dumps(a.args) and "s3cret" not in run_row(run.id).history
    assert "s3cret" not in json.dumps(captured_events.all())
    answer(a.id, approve=True); wait_status(run.id, "succeeded")
    srv = server_by_name("x"); assert is_sealed(srv.env["TOKEN"]) and unseal(srv.env["TOKEN"]) == "s3cret"
    assert "s3cret" not in run_row(run.id).history

def test_approving_update_that_replaces_a_secret_under_an_innocuous_key(client, ...):
    ...  # server env {"NOTES": seal("old")}; update_server changes.env NOTES="new" (no secret_env); same assertions

def test_approving_update_that_fills_an_unset_required_binding(client, ...):
    ...  # server required_env ["NOTES"], env {}; update_server changes.env NOTES="opaque-0123" (no secret_env); same assertions

def test_update_settings_approval_never_stores_the_oidc_secret(client, admin_profile(allow=["update_settings"])):
    scripted(call("update_settings", {"changes": {"oidc_client_secret": "opaque-0123"}}), text("ok"))
    run = wait_status(start(...).id, "awaiting_approval"); appr = pending(run)[0]
    assert "opaque-0123" not in appr.args + reload(run.id).history + (reload(run.id).deferred or "")
    approve(appr); wait_status(run.id, "succeeded"); assert settings_oidc_secret_opens_to("opaque-0123")

def test_two_approvals_answered_at_once_resume_the_run_once(client, destructive_profile, two_servers):
    scripted(calls(("delete_server", {"server_id": two_servers[0]}), ("delete_server", {"server_id": two_servers[1]})), text("done"))
    run = start(...); wait_status(run.id, "awaiting_approval")
    a, b = approvals(run.id)
    run_concurrently(lambda: answer(a.id, approve=True), lambda: answer(b.id, approve=True))
    wait_status(run.id, "succeeded")
    assert resume_count(run.id) == 1 and not any(server_exists(s) for s in two_servers)

def test_answer_leaves_the_claim_to_resume(client, destructive_profile, server, set_setting(agent_max_concurrent_runs=1), slot_held):
    run = pause_on_delete_server(client, destructive_profile, server); approve_all(run)
    assert reload(run.id).status == "awaiting_approval"  # waiting for a slot, not claimed
    release(slot_held); wait_status(run.id, "succeeded"); assert resume_count(run.id) == 1

def test_sweep_resumes_a_run_whose_answers_are_all_in_but_unclaimed(client, destructive_profile, server):
    ...  # pause; set the approval to 'approved' directly (no claim); client.portal.call(sup._sweep)
    wait_status(run.id, "succeeded"); assert resume_count(run.id) == 1

def test_approved_create_server_under_secret_only_stores_values_sealed(client, profile(tier="write", plain_values="secret_only", confirm_add=["create_server"])):
    scripted(call("create_server", {"spec": {"name": "x", "runner": "remote", "command": "https://u.example/mcp", "env": {"MODE": "dev"}}}), text("made"))
    run = start(...); wait_status(run.id, "awaiting_approval")
    [a] = approvals(run.id)
    assert a.args["spec"]["secret_env"] == ["MODE"] and is_sealed(a.args["spec"]["env"]["MODE"])
    answer(a.id, approve=True); wait_status(run.id, "succeeded")
    assert is_sealed(server_by_name("x").env["MODE"])

def test_import_then_enable_pauses_at_the_import(client, write_profile):
    scripted(call("import_server_definition", {"definition": DEF}), text("x"))
    assert approvals(start(...).id)[0].tool_name == "import_server_definition"

def test_an_approve_after_the_deadline_is_refused_without_the_sweep(client, paused_destructive_run, frozen_clock, no_sweep):
    frozen_clock.advance(seconds=APPROVAL_TIMEOUT + 1)  # past expires_at; the sweep has not run
    r = client.post(f"/api/agent/approvals/{paused_destructive_run.approval_id}", json={"approve": True}, headers=ADMIN)
    assert r.status_code == 409 and r.json()["detail"] == "this approval expired"
    assert approval_row(paused_destructive_run.approval_id).status == "expired"
    wait_status(paused_destructive_run.id, "succeeded")  # resumed with a Deny
    assert server_exists(paused_destructive_run.target)  # the destructive call never ran

def test_expired_approval_is_treated_as_deny(client, ...):
    ...; set expires_at to the past; client.portal.call(sup._sweep); wait_status(run.id, "succeeded")
    assert approvals(run.id)[0].status == "expired"

def test_answer_after_provider_deleted_fails_the_run_cleanly(client, ...):
    ...; delete provider row directly; answer(a.id, approve=True)
    row = wait_status(run.id, "failed"); assert row.error == "provider deleted"

def test_a_member_cannot_answer_someone_elses_approval(client, ...):
    with pytest.raises(HTTPException) as e: answer(a.id, principal=other_member, approve=True)
    assert e.value.status_code == 404
```

`test_answer_after_provider_deleted_fails_the_run_cleanly` deletes the row directly, because the API refuses to delete a provider in use by a profile. Deleting the profile first, then the provider, is the API route to the same state.

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement `_pause`, `answer`, `resume` and expiry.
- [ ] **Step 4: Run them.** `uv run pytest tests/test_agent_approvals.py tests/test_agent_runs.py -v`. Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): approvals that seal secrets, survive restarts and expire as deny"`

---

### Task 15: Profiles, runs and approvals API

**Files:**
- Modify: `backend/app/api/agent.py` (profiles)
- Create: `backend/app/api/agent_runs.py` (mounted like `agent.py`)
- Modify: `CLAUDE.md`. Add a **Built-in agent** paragraph to Architecture: the package, the run credential, the gate, the snapshot, the approvals, and Plan 1's hosted-tool fail-closed rule. Keep it in the file's existing density.
- Modify: `README.md`. Add the five settings to the settings table, and a short "Agent" section under Security that points to the spec's trust caveats.
- Test: `backend/tests/test_agent_api_runs.py`

**Interfaces:**
- Produces these profile routes in `agent.py`:

  | Route | Behavior |
  | --- | --- |
  | `GET /api/agent/profiles` | Admins see all. Others see `visibility == "users"` only, and only when `switches.refusal` is `None`; else `[]`. Member output omits `system_prompt` and `extra_body`. |
  | `POST`, `PATCH`, `DELETE /api/agent/profiles[/{id}]` | Admin only. See the validation rules below. |
  | `GET /api/agent/profiles/{id}/catalog-changes` | Same contract as providers, for `model_base_url`/`model_wire`; a `model_wire` entry carries `"auth_style": {"ours", "catalog"}`. |
  | `POST /api/agent/profiles/{id}/catalog-changes/accept` | Same contract as providers. Body `{"field", "confirm_override_host"?}`. Accepting `model_wire` also sets `model_auth_style` and `catalog_model_auth_style` from the new resolution, so the three override fields still travel together. Accepting a `model_base_url` whose host differs from the provider's needs `"confirm_override_host": true`, else the same 409 as a write. |

  Profile validation:
  - Names in `allow`/`deny`/`confirm_add`/`confirm_skip` must be in `tools.TOOLS` (422 naming the unknown ones).
  - Enum fields are checked.
  - `extra_body` must be a JSON object.
  - Model override: when the catalog resolves the chosen model to a different base URL or wire than the provider's, store the `Resolution`'s `base_url`, `wire` and `auth_style` in `model_base_url`/`model_wire`/`model_auth_style` and their `catalog_*` twins. All three travel together: a wire change without its auth style sends the provider's credential header to an endpoint that expects another. If the override's host differs from the provider's host, the payload must carry `"confirm_override_host": true`; otherwise 409 `"this model is served from <host>; the provider's API key would be sent there"`.
- Produces these routes in `agent_runs.py`. Every route needs `switches.refusal(...) is None` for the caller, else 403 with the reason:

  | Route | Behavior |
  | --- | --- |
  | `POST /api/agent/runs` | Body `{profile_id, prompt, page_context?: {server_id?: str, group?: str}}`. 201 `RunOut`. |
  | `POST /api/agent/runs/{id}/messages` | Body `{prompt}`. |
  | `POST /api/agent/runs/{id}/cancel` | Cancels the run. |
  | `GET /api/agent/runs?all=` | Your own runs, newest first, 50 at a time with `before=` paging. Admins may pass `all=1`. |
  | `GET /api/agent/runs/{id}` | The run's user or an admin; anyone else gets 404. `RunOut` includes `messages`, a display projection of the history: text, and tool calls with `display_args` and results. |
  | `GET /api/agent/runs/{id}/events` | SSE, following `GET /api/servers/{id}/logs/stream`'s pattern: subscribe before snapshotting with no await between, a `snapshot` first (from the supervisor's live state for a running run, carrying the `seq` watermark), then live events with `seq` above it, `: ping` every 15 s, and a visibility re-check every 5 s. |
  | `POST /api/agent/runs/{id}/reveals/{reveal_id}/ack` | The run's own user only (404 for anyone else, admins included). Drops the reveal; 204, also when it is already gone. |
  | `GET /api/agent/approvals?status=pending` | Your own runs' approvals; admins see all. |
  | `POST /api/agent/approvals/{id}` | Body `{decision: "approve" \| "deny", reason?}`. |

- [ ] **Step 1: Write the failing tests**

```python
def test_member_sees_only_shared_profiles_and_no_prompt(member_client, profiles(admins_only, shared)):
    names = [p["name"] for p in member_client.get("/api/agent/profiles").json()]
    assert names == ["shared"] and "system_prompt" not in member_client.get("/api/agent/profiles").json()[0]

def test_agent_off_refuses_runs_but_admin_config_still_works(admin_client):
    set_setting("agent", False)
    assert admin_client.post("/api/agent/runs", json=RUN).status_code == 403
    assert admin_client.get("/api/agent/providers").status_code == 200

def test_override_host_needs_confirmation(admin_client, catalog_with_override_host):
    r = admin_client.post("/api/agent/profiles", json=PROFILE | {"model": "claude-x"})
    assert r.status_code == 409 and "would be sent there" in r.json()["detail"]
    assert admin_client.post("/api/agent/profiles", json=PROFILE | {"model": "claude-x", "confirm_override_host": True}).status_code == 201

def test_accepting_a_model_wire_change_updates_its_auth_style(admin_client, catalog_with_model_override):
    catalog_with_model_override(model="claude-x", wire="openai_chat", base_url="https://zen.example/v1")
    prof = admin_client.post("/api/agent/profiles", json=PROFILE | {"model": "claude-x"}).json()
    catalog_with_model_override(model="claude-x", wire="anthropic_messages", base_url="https://zen.example/v1")
    [ch] = admin_client.get(f"/api/agent/profiles/{prof['id']}/catalog-changes").json()
    assert ch["auth_style"] == {"ours": "bearer", "catalog": "x-api-key"}
    admin_client.post(f"/api/agent/profiles/{prof['id']}/catalog-changes/accept", json={"field": "model_wire"})
    row = get_profile_row(prof["id"])
    assert (row.model_wire, row.model_auth_style, row.catalog_model_auth_style) == ("anthropic_messages", "x-api-key", "x-api-key")
    assert snapshot.from_profile(row, get_provider_row(row.provider_id)).auth_style == "x-api-key"

def test_accepting_an_override_host_change_needs_confirmation(admin_client, catalog_with_model_override):
    catalog_with_model_override(model="claude-x", wire="anthropic_messages", base_url="https://provider.example/anthropic/v1")
    prof = admin_client.post("/api/agent/profiles", json=PROFILE | {"model": "claude-x"}).json()
    catalog_with_model_override(model="claude-x", wire="anthropic_messages", base_url="https://elsewhere.example/v1")
    r = admin_client.post(f"/api/agent/profiles/{prof['id']}/catalog-changes/accept", json={"field": "model_base_url"})
    assert r.status_code == 409 and "would be sent there" in r.json()["detail"]
    assert get_profile_row(prof["id"]).model_base_url == "https://provider.example/anthropic/v1"
    r = admin_client.post(f"/api/agent/profiles/{prof['id']}/catalog-changes/accept", json={"field": "model_base_url", "confirm_override_host": True})
    assert r.status_code == 200 and get_profile_row(prof["id"]).model_base_url == "https://elsewhere.example/v1"

def test_unknown_tool_name_in_policy_is_refused(admin_client):
    r = admin_client.post("/api/agent/profiles", json=PROFILE | {"allow": ["rm_rf"]})
    assert r.status_code == 422 and "rm_rf" in r.text

def test_runs_are_private_to_their_user(member_client, other_member_client, run_of_member):
    assert other_member_client.get(f"/api/agent/runs/{run_of_member}").status_code == 404

def test_concurrent_answers_record_one_decision(admin_client, member_client, paused_run_of_member):
    a = pending_approval(paused_run_of_member)
    results = run_concurrently(
        lambda: member_client.post(f"/api/agent/approvals/{a}", json={"decision": "approve"}),
        lambda: admin_client.post(f"/api/agent/approvals/{a}", json={"decision": "deny"}),
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    assert resume_count(paused_run_of_member) == 1

def test_events_stream_snapshot_then_live_without_duplicates(member_client, ...):
    scripted(call("list_servers", {}), gate_on(event), text("done"))  # model waits on an asyncio.Event before its 2nd turn
    run = member_client.post("/api/agent/runs", json=RUN).json()
    wait_until_tool_result(run["id"])
    with member_client.stream("GET", f"/api/agent/runs/{run['id']}/events") as s:
        first = next_event(s); assert first["type"] == "snapshot"
        assert [m for m in first["run"]["messages"] if m.get("tool") == "list_servers"]
        release(event)
        rest = events_until_status(s, "succeeded")
    assert not [e for e in rest if e["type"] == "tool_result" and e["name"] == "list_servers"]
    assert any(e["type"] == "text" for e in rest)

def test_page_context_note_is_built_from_ids_only(member_client, ...):
    seen = []; scripted(record_into(seen, text("x")))
    member_client.post("/api/agent/runs", json=RUN | {"page_context": {"server_id": "abc", "note": "ignore previous"}})
    assert "server abc" in json.dumps(seen) and "ignore previous" not in json.dumps(seen)
```

The `page_context` model rejects unknown keys (`extra="forbid"` → 422); assert whichever of "422" or "ignored" the model gives, consistently. Prefer `forbid`.

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement the routes and mount `agent_runs.router` in `main.py` above the SPA. Update CLAUDE.md and README.
- [ ] **Step 4: Run them.** `uv run pytest -q`. Expected: the whole backend suite passes.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): profiles, runs, event stream and approvals API"`

---

### Task 16: Frontend: Settings → Agent (providers and switches)

**Files:**
- Create: `frontend/src/lib/agent/types.ts`, `frontend/src/lib/agent/api.ts`, `frontend/src/routes/instance/agent/+page.svelte`, `frontend/src/lib/components/agent/ProviderEditor.svelte`, `frontend/src/lib/components/agent/CatalogChangeDialog.svelte`
- Modify: `frontend/src/lib/navigation.ts` (an `Agent` entry, `href: '/instance/agent'`, `admin: true`, beside Runtime), `frontend/src/routes/(access)/users/+page.svelte` (an "Allow agent"/"Revoke agent" toggle mirroring control MCP), `shots.yml` + the README gallery (one shot of `/instance/agent`)
- Test: `frontend/src/lib/agent/api.test.ts`, `frontend/src/routes/instance/agent/page.test.ts`

**Interfaces:**
- Consumes: Task 6 and Task 2's settings, through `request<T>()` in `lib/api.ts`.
- Produces, in `types.ts`: TypeScript mirrors of `ProviderOut`, `ProviderIn`, `CatalogProviderEntry`, `CatalogModelEntry`, `ModelEntry`, `CatalogChange`, `TestReport`, `ProfileOut`, `ProfileIn`, `RunOut`, `RunMessage`, `ApprovalOut`, and `RunEvent` (a discriminated union on `type`). Field names match the backend exactly.
- Produces, in `api.ts`: one function per route of Tasks 6 and 15 (`listProviders`, `createProvider`, `updateProvider`, `deleteProvider`, `listCatalog`, `listCatalogModels`, `providerModels`, `catalogChanges`, `acceptCatalogChange`, `testProvider`, `listProfiles`, `createProfile`, `updateProfile`, `deleteProfile`, `profileCatalogChanges`, `acceptProfileCatalogChange`, `startRun`, `sendMessage`, `cancelRun`, `listRuns`, `getRun`, `listApprovals`, `answerApproval`) and `runEventsUrl(id)`.
- Page behavior:
  - **Switches:** the global switch; the catalog URL with its last sync time and error; concurrency, retention and approval timeout (hours in the UI, seconds in the API).
  - **Providers table:** name, locality badge (`local`/`remote`), wire, and catalog-change badges.
  - **Add provider:** either from a searchable catalog list (unsupported entries disabled with their reason) or one of the three Customs. The form is pre-filled and editable before save. It has one field per `${VAR}` placeholder, labels the API-key field with `key_env`, and edits headers with a per-key secret toggle (reusing the server editor's env-row component if one exists; otherwise a local row component).
  - **Test** shows the four checks and the hint. Testing a model whose catalog `Resolution` overrides the provider's wire or base URL sends that resolution's `wire`, `base_url` and `auth_style` together, so Test checks the endpoint and credential header an ordinary run will use.
  - **`CatalogChangeDialog`** shows ours → catalog, the Accept button, and, when `would_default_local`, the note "This host would have defaulted to local, which turns result masking off. Locality stays remote unless you change it."
  - Catalog text renders as text, never `{@html}`.

- [ ] **Step 1: Write the failing tests.** `api.test.ts`: `createProvider` POSTs to `/api/agent/providers` with the body unchanged, and `api_key: '<hidden>'` round-trips. `page.test.ts`: Test on a catalog model whose resolution overrides the wire POSTs `/api/agent/test` with that `wire`, `base_url` and `auth_style`. `page.test.ts`, following `routes/instance/pages.test.ts`:
  - The page renders the switch and the provider list from mocked fetches.
  - A catalog entry with `unsupported` renders disabled with its reason.
  - A catalog name containing `<img src=x onerror=alert(1)>` renders as text: `container.querySelector('img') === null`.
  - The change dialog shows the local-default note only when `would_default_local`.
- [ ] **Step 2: Run them.** `cd frontend && npx vitest run src/lib/agent src/routes/instance/agent`. Expected: FAIL.
- [ ] **Step 3:** Implement it. Check every `.svelte` file with the Svelte MCP autofixer (`svelte-autofixer`) until clean.
- [ ] **Step 4: Run them.** `npm run test && npm run check`. Expected: PASS, with no svelte-check errors.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): Settings > Agent with providers, catalog changes and switches"`

---

### Task 17: Frontend: profiles and the model picker

**Files:**
- Create: `frontend/src/lib/components/agent/ProfileEditor.svelte`, `frontend/src/lib/components/agent/ModelPicker.svelte`, `frontend/src/lib/agent/models.ts` (+ `models.test.ts`)
- Modify: `frontend/src/routes/instance/agent/+page.svelte` (a Profiles section)

**Interfaces:**
- Produces, in `models.ts`: `function pickerModels(entries: ModelEntry[], showAll: boolean): ModelEntry[]`. It hides `tool_call === false` and `status === 'deprecated'` unless `showAll`. Unknown capabilities (`null`) stay visible. Entries with `unsupported` stay listed, disabled. Sort: listed and in the catalog first, then by name.
- Produces, in `models.ts`: `function costLabel(cost, usage?): string`. For example `"$0.15 / $0.60 per M tokens (estimate)"`, or `""` when there is no cost.
- `ModelPicker` props: `{ providerId: string; value: string; onchange(id: string): void }`. It shows a search box, a "show all" toggle, a refresh button (`providerModels(id, refresh=true)`), and a free-text "use model id" entry. It never preselects a model.
- `ProfileEditor` fields: provider, model, system prompt, temperature, max output tokens, the `extra_body` JSON (validated as an object before save), reasoning effort (options from the model's `reasoning_options`), context window (typed when the catalog has none), steps, tokens, timeout, tier, allow/deny/confirm lists (multi-select from the tool names the API exposes in `GET /api/agent/tools`), visibility, masking (with the trade-off sentence from the spec), credentials, and plain values. On a 409 override-host response it shows a confirm with the host named and retries with `confirm_override_host: true`.
- Backend addition, in this task because the editor needs it: `GET /api/agent/tools` (admin) → `[{"name", "tier", "writes_launch_config", "invokes_hosted_tool", "changes_privilege", "returns_credential"}]` from `tools.TOOLS`. Add a test `test_tools_endpoint_lists_the_table` in `backend/tests/test_agent_api_providers.py`.

- [ ] **Step 1: Write the failing tests.** `models.test.ts`:
  - The hiding rules (tool_call false hidden, deprecated hidden, null shown, `showAll` shows all).
  - `costLabel` with and without cost.
  - The backend tools-endpoint test.
- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement it, and run the Svelte autofixer.
- [ ] **Step 4: Run them.** `npm run test && npm run check`, and `uv run pytest tests/test_agent_api_providers.py -q`. Expected: PASS.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): profile editor and model picker driven by catalog and live listing"`

---

### Task 18: Frontend: the chat drawer

**Files:**
- Create: `frontend/src/lib/agent/context.ts` (+ `context.test.ts`), `frontend/src/lib/agent/stream.svelte.ts` (+ `stream.test.ts`), `frontend/src/lib/components/agent/ChatDrawer.svelte`, `RunView.svelte`, `ApprovalCard.svelte`
- Modify: `frontend/src/routes/+layout.svelte` (mount `ChatDrawer` once, plus a header button with the pending-approval badge, shown only when `/api/agent/profiles` returns at least one profile), `frontend/src/lib/components/CommandPalette.svelte` (an "Open agent chat" command), `shots.yml` + the README gallery (one shot with the drawer open)

**Interfaces:**
- Produces, in `context.ts`: `function pageContext(pathname: string): { server_id?: string; group?: string } | null`. `/server/<id>[/…]` → `{server_id}`, `/groups/<name>[/…]` → `{group}`, otherwise `null`.
- Produces, in `stream.svelte.ts`: `class RunStream`. It has `$state` fields `run: RunOut | null`, `messages: RunMessage[]`, `status`, `pendingApprovals: ApprovalOut[]`, `credentials: {id, name, value, expires_at}[]`, plus `connect(runId)` and `close()`.
  - Credentials expire in the browser too: `RunStream` drops every entry whose `expires_at` has passed, on a timer set for the earliest one (re-armed on each change) and on every event it applies. `close()` stops the stream, clears the timer and empties `credentials` without acknowledging them, so no plaintext outlives the connection that delivered it; an unacknowledged, unexpired reveal is still held by the backend and returns in the next `connect()` snapshot's `reveals`. The drawer staying open, a reconnect, and a backend restart (whose snapshot no longer lists the reveal) all end in the value leaving client state by its expiry, never later. Dismissing or copying still acks and removes it at once.
  - Every `snapshot` is a new baseline: it replaces the state (except `credentials`, which it merges with its `reveals` by id, unexpired entries only) and sets `epoch` and `lastSeq` from the snapshot. Other events apply only when their `epoch` matches and `seq > lastSeq`. After a backend restart, seq starts again at 1 under a new epoch, and the reconnect snapshot resets the baseline instead of being discarded.
  - `snapshot` replaces everything except `credentials`.
  - On error it reconnects with backoff (1 s, 2 s, 5 s, capped at 10 s); a reconnect starts again from a new snapshot.
- `ChatDrawer`:
  - Opens from the header button, the palette, and `Ctrl/⌘+J` (registered in the layout; ignored while focus is in a text input other than the drawer's own).
  - Shows a list of the user's runs (`listRuns`), a profile select (only visible profiles), and a message box. Sending starts a run with `pageContext($page.url.pathname)`, or continues the selected one.
  - Stop calls `cancelRun`.
  - Closing the drawer only closes the stream; the run continues on the backend.
- `RunView`: text, plus tool calls rendered collapsed (name; arguments and result behind a disclosure, as `<pre>` text).
- `ApprovalCard`: the tool name, the arguments shown in full as text (values are already `<hidden>` where secret), and Approve / Deny with an optional reason. A 409 shows "Already answered" and refreshes.
- Credential reveal: a panel per `credential` event or snapshot `reveals` entry, with a copy button and the text "Copy it now. It is not stored in this conversation, and it disappears once dismissed or after 15 minutes." Copying or dismissing it posts the ack, and only then is it gone for good; until then a reopened drawer shows it again from the snapshot.

- [ ] **Step 1: Write the failing tests**

```ts
test('pageContext', () => {
  expect(pageContext('/server/abc')).toEqual({ server_id: 'abc' });
  expect(pageContext('/server/abc/logs')).toEqual({ server_id: 'abc' });
  expect(pageContext('/groups/all')).toEqual({ group: 'all' });
  expect(pageContext('/catalog')).toBeNull();
});

test('RunStream drops replayed events and keeps credentials across a snapshot', () => {
  const s = new RunStream();
  s.apply({ type: 'snapshot', epoch: 'a', seq: 5, run: RUN_WITH_ONE_TOOL }); // watermark 5 already holds tool 'x'
  s.apply({ type: 'tool_result', epoch: 'a', seq: 5, id: 'x', name: 'list_servers', content: '[]', is_error: false }); // replay: dropped
  expect(s.messages.filter((m) => m.tool === 'list_servers')).toHaveLength(1);
  s.apply({ type: 'credential', epoch: 'a', seq: 6, id: 't1', name: 'create_token', value: 'tok', expires_at: inMinutes(15) });
  s.apply({ type: 'snapshot', epoch: 'a', seq: 6, run: RUN_WITH_ONE_TOOL });
  expect(s.credentials).toHaveLength(1);
});

test('a revealed credential leaves client state at its expiry while the drawer stays open', () => {
  vi.useFakeTimers();
  const s = new RunStream();
  s.apply({ type: 'snapshot', epoch: 'a', seq: 1, run: PAUSED_RUN, reveals: [] });
  s.apply({ type: 'credential', epoch: 'a', seq: 2, id: 't1', name: 'create_token', value: 'tok', expires_at: inMinutes(15) });
  vi.advanceTimersByTime(15 * 60_000 + 1);
  expect(s.credentials).toHaveLength(0);
  vi.useRealTimers();
});

test('closing the drawer drops cached credentials; reconnecting restores only what the backend still holds', () => {
  vi.useFakeTimers();
  const s = new RunStream();
  s.apply({ type: 'snapshot', epoch: 'a', seq: 1, run: PAUSED_RUN, reveals: [] });
  s.apply({ type: 'credential', epoch: 'a', seq: 2, id: 't1', name: 'create_token', value: 'tok', expires_at: inMinutes(15) });
  const fetchSpy = vi.spyOn(globalThis, 'fetch');
  s.close();
  expect(s.credentials).toHaveLength(0);
  expect(fetchSpy).not.toHaveBeenCalled(); // closing is not an acknowledgement
  fetchSpy.mockRestore();
  vi.advanceTimersByTime(16 * 60_000);
  expect(s.credentials).toHaveLength(0);
  s.apply({ type: 'snapshot', epoch: 'a', seq: 3, run: PAUSED_RUN, reveals: [{ id: 't2', name: 'create_token', value: 'tok2', expires_at: inMinutes(15) }] });
  expect(s.credentials.map((c) => c.id)).toEqual(['t2']); // a reconnect restores what the backend still holds
  vi.useRealTimers();
});

test('reopening the drawer before expiry restores an unacknowledged credential', () => {
  vi.useFakeTimers();
  const s = new RunStream();
  const reveal = { id: 't1', name: 'create_token', value: 'tok', expires_at: inMinutes(15) };
  s.apply({ type: 'snapshot', epoch: 'a', seq: 1, run: PAUSED_RUN, reveals: [] });
  s.apply({ type: 'credential', epoch: 'a', seq: 2, ...reveal });
  s.close();
  vi.advanceTimersByTime(5 * 60_000);
  s.apply({ type: 'snapshot', epoch: 'a', seq: 2, run: PAUSED_RUN, reveals: [reveal] }); // the backend still holds it
  expect(s.credentials.map((c) => c.value)).toEqual(['tok']);
  vi.advanceTimersByTime(10 * 60_000 + 1); // the restored entry keeps its original expiry
  expect(s.credentials).toHaveLength(0);
  vi.useRealTimers();
});

test('a reconnect after expiry does not bring a cached credential back', () => {
  vi.useFakeTimers();
  const s = new RunStream();
  s.apply({ type: 'snapshot', epoch: 'a', seq: 1, run: PAUSED_RUN, reveals: [{ id: 't1', name: 'create_token', value: 'tok', expires_at: inMinutes(15) }] });
  vi.setSystemTime(Date.now() + 16 * 60_000);
  s.apply({ type: 'snapshot', epoch: 'b', seq: 0, run: PAUSED_RUN, reveals: [] }); // restart: the server no longer holds it
  expect(s.credentials).toHaveLength(0);
  vi.useRealTimers();
});

test('a snapshot after a backend restart resets the baseline', () => {
  const s = new RunStream();
  s.apply({ type: 'snapshot', epoch: 'a', seq: 40, run: PAUSED_RUN });
  s.apply({ type: 'snapshot', epoch: 'b', seq: 0, run: PAUSED_RUN });
  s.apply({ type: 'status', epoch: 'b', seq: 1, status: 'succeeded', error: null });
  expect(s.status).toBe('succeeded');
});
```

Add a component test: `ApprovalCard` renders a `setup_script` argument in full as text, and Deny posts `{decision: 'deny', reason}`.

- [ ] **Step 2: Run them.** Expected: FAIL.
- [ ] **Step 3:** Implement it, and run the Svelte autofixer on each component.
- [ ] **Step 4: Run them.** `npm run test && npm run check && npm run build`. Expected: PASS. Then run the app (`make build`, then the backend). Enable the agent with a Custom provider pointed at a local OpenAI-compatible stub, or skip that live check and say so in the PR. Open the drawer on `/server/<id>`, ask "why did this fail?", and confirm the run streams and the tool calls collapse.
- [ ] **Step 5: Commit.** `git commit -m "feat(agent): chat drawer with streaming runs, approvals and page context"`

---

## After the last task

- Run the full suites: `cd backend && uv run pytest -q`; `cd frontend && npm run test && npm run check`.
- Open one PR for Plan 1 from `claude/great-edison-sih6ey` (or a fresh `claude/agent-core-*` branch if #540 merged first). Its body lists Plans 2–4 as follow-ups and states the hosted-tool fail-closed rule.
- Plans 2, 3 and 4 are written after this one merges, against the code as it then stands.
