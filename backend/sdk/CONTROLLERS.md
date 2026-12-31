# Exposure controllers

An independently installed controller reconciles an external HTTP ingress with the gateway registry. The extension point is `exposure.controller@1`. Install and approve the standard worker bundle under **Instance → Plugins** from a verified GitHub release, a registry entry, or an operator mount. The controller uses the selected revision and its approved digest. **Manage integration** opens the same configuration for all three installation methods. The gateway requires one contribution, one worker, no package dependencies, and the following explicit grants.

| Grant | Contract |
| --- | --- |
| `registry.read` | Read the current server and group names, canonical MCP paths and generations. Group snapshots include a membership fingerprint. |
| `external.reconcile` | Run a trusted worker for discovery, preview and reconciliation. Persist its opaque JSON checkpoint and synchronization status. |
| `credentials.bind` (optional) | Read the administrator's named, write-only bindings over private stdio. Return named credentials through the single-retrieval output channel. |
| `credentials.oauth` (optional, requires `credentials.bind`) | Authorize a versioned account OAuth binding. The host exchanges authorization codes, retains and refreshes the grant, and supplies its access token in the declared credential slot. |
| `endpoints.declare` | Publish exact aliases on one reserved hostname for administrator-selected targets. Each alias requires scoped native bearer or a host-verified signed assertion. |
| `principals.match` (optional) | Map one verified, explicitly allowed string claim to a single active local user on the built-in control plane. The user's current role and control-MCP entitlement apply. A group containing the control plane requires an admin. |

The plugin author controls the form title, fields, help, connection/policy steps, target choices and client recipes. The host renders these as data. Omission of a target selects Private. The host rejects attempts to open an API path, a different target's path, or an undeclared authentication scheme. A group deleted and recreated under the same name gets a new identity. A transferred server requires fresh configuration approval.

## Author a second provider

For an ingress whose upstream administrator already provisions TLS and DNS, this complete controller declares a scoped native endpoint. The external controller can extend `reconcile` with reads and approved changes to its own API. The grant review covers trusted executable code running as the gateway OS user. The empty environment and temporary directory are process hygiene, not a filesystem or network sandbox.

```json
{
  "manifestVersion": 1, "hostApi": "^1.0.0", "id": "org.example", "name": "ingress",
  "version": "1.0.0", "requires": {},
  "requests": ["registry.read", "external.reconcile", "endpoints.declare"],
  "contributes": [{
    "point": "exposure.controller@1", "id": "ingress", "title": "Managed ingress",
    "fields": [], "modes": {"publish": "Native token"}, "interval": 60
  }]
}
```

```python
def reconcile(action, hostname, config, targets, registry, state, approval, credentials):
    endpoints = [
        {"target": key, "path": registry[key]["path"], "auth": "bearer"}
        for key in targets
    ]
    return {"status": "ready", "state": state, "message": "Native endpoints verified",
            "endpoints": endpoints}
```

Publish from a top-level plugin folder. Its YAML declares the controller form and grants under `manifest` and names its worker with `worker: plugin.py` or `worker: plugin.mts`. Give administrators the repository URL. The gateway reads both files and inspects the resulting package before local approval. The SDK can also build this package for a read-only offline mount. [Official Cloudflare example](https://github.com/mcpelevator/official-plugins/tree/main/cloudflare)


## Wire and lifecycle

The existing JSON-RPC initializer offers `blueprint/1` and feature `exposure.controller@1`. The worker must echo both before receiving credentials. Dispatch method `exposure.reconcile@1` takes named JSON parameters. Prior workers retain their existing handshake. Older hosts ignore the unknown contribution. Breaking changes require a new point or feature version.

| Input | Meaning |
| --- | --- |
| `action` | `discover` lists candidates. `preview` inspects without mutation. `sync` advances approved desired state. `published` follows a ready result that asked for it. `teardown` removes what the controller created, for plugins that declare it. |
| `hostname`, `config` | Validated, reserved public FQDN and plugin-defined form strings. Fields declare `key`, `label`, `kind` (text, lines or secret), optional `stage` and `hint`. |
| `registry`, `targets` | Full level-triggered registry snapshot keyed by opaque target ID, and operator-selected modes. Compare snapshots to detect missed changes. |
| `state`, `credentials` | Previous private checkpoint and this package's opened secret bindings. Treat input credentials and private state as sensitive. |
| `approval` | Empty for automatic work. The explicit approval operation echoes the 64-character SHA-256 fingerprint of a reviewed external action. Recompute it from fresh actual state and exact intent before applying. |

The single gateway process serializes each installation's worker, configuration edits and approval changes. Its scheduler checks registry changes every two seconds and runs drift inspection at the declared interval (15–3600 seconds). Stdio frames are bounded at 1 MiB and a call has a 90-second deadline. Model external work as restartable operations. Persist stable remote IDs and discover before creating. An external write and a local checkpoint cannot form one transaction.

Return `status`, a short public `message`, and JSON object `state`. Optional fields are `preview` (public lines describing proposed changes), `review` (fingerprint), `choices` (field → ID → label), `recipes` (label → client JSON), `endpoints` and `outputs` (write-only strings). Return unchanged state and no outputs during discovery and preview. Keep credentials out of messages, names, recipes and choices. The host encrypts private checkpoints, bindings and pending outputs using its data-directory key. Public status excludes all three. Retrieval consumes an output and sends a no-store response.

| Status | Scheduling and serving |
| --- | --- |
| `ready` | Atomically activate the validated route set after verified sync. Read-only drift checks retain the previous lease until expiry. |
| `progress` | Checkpoint one operation and schedule another pass. Close routes before an external mutation. |
| `review` | Close routes during synchronization. Show the fingerprint and specific proposed change for administrator approval. |
| `blocked` | Close routes and show an actionable conflict. Recheck on a registry change, timer or manual sync. |
| `retry` | Close routes and increase delay from 2 seconds up to a bounded maximum. |
| `discovered` | Display candidate IDs and labels returned by read-only discovery. |

A ready endpoint has `target`, `path`, and `auth` equal to `bearer` or `assertion`. An assertion profile supplies a header name, HTTPS issuer, same-origin HTTPS JWKS, one literal audience, optional `requiredClaims`, and `identities` mapping claim names to accepted exact string values. At least one identity must match. The host checks RS256, issuer, audience, issued-at, expiry, any not-before and the required claims. An optional `userClaim` requires the separate principal-matching grant. A short-lived host-signed identity proof can cross the built-in bridge. Only the trusted hop can redeem it and the host rechecks the route, user, role and generation. Ordinary servers receive a session binding in place of the external assertion.

The normal admin API under `/api/settings/plugins/<namespace>/<name>/controller` supports GET inspection and PUT configuration with a revision for optimistic concurrency. POST `discover`, `preview`, `sync` or `approve` with JSON (`{"approval":"<fingerprint>"}` for approval). POST `outputs/<key>` to consume an issued credential. Control-plane and admin authorization apply throughout. Save through a separate management hostname or loopback, since the public hostname admits only declared MCP routes.

Disabling, replacement bytes, recovery mode, removal and expired verification close managed routes. Startup invalidates previous leases before serving. A reserved hostname persists after uninstall so stale ingress cannot reach the management UI. Normal local routes continue to use the existing host settings. Reinstall the approved artifact and reverify to resume. External cleanup belongs to the controller's documented ownership rules.

An administrator may DELETE its `controller` resource to erase saved credentials, pending outputs, configuration and ownership checkpoints. The host retains a deny-only hostname reservation. Erasing ownership discards the ability to automatically recognize previously created objects. Future reconciliation requires adoption review.

## Teardown on disconnect

A controller that can remove what it created declares `"teardownVersion": 1` on its contribution. The dashboard's **Disconnect** then POSTs `teardown`. The gateway closes the controller's routes, saves the disconnect, and calls the worker with action `teardown` until it returns `ready`. Every scheduled pass and manual sync becomes a `teardown` call in the meantime, so nothing gets published again halfway. POST `resume` (**Keep connected**) goes back to publishing.

Return `review` first, with one fingerprint over the exact list and that list in `preview`. After approval, delete one resource per pass and return `progress`. Keep the approved fingerprints in `state`, because later passes arrive without an approval, and ask again if something on the list changed since. Delete only what your own checkpoint says you created. Name what stays. Return `ready` without endpoints when nothing is left. The gateway then erases the saved credentials, configuration and checkpoint, and keeps the deny-only hostname reservation.

A saved setup blocks uninstalling, so the ownership records can't be lost by accident. An administrator who can't reach the provider can DELETE the `controller` resource instead, which cleans up nothing outside the gateway. Controllers without the declaration only offer that.

## Single-use continuations for external writes

A controller that needs a durable checkpoint before a non-idempotent create declares `"continuationVersion": 1` on its contribution. Older hosts decline this declaration. Opted-in workers negotiate `exposure.continuation@1` during initialization and receive a separate `continuation` string on each call. Other controllers retain their existing handshake and parameter list.

1. Discover the external object. When a create is necessary, return `progress`, a private checkpoint identifying the operation and expected configuration, and a fresh 64-character lowercase hexadecimal `continuation`. Return from this pass before issuing the create. Only a sync progress response may prepare a continuation.
2. The gateway atomically saves the sealed continuation and checkpoint. Read-only actions receive an empty string and leave the continuation available. The next sync for the same installation, package digest, configuration revision and registry snapshot receives the continuation. The gateway commits its consumption immediately before sending the worker request.
3. Rediscover the resource and compare the checkpoint against the actual intended change. Dispatch a create only on a matching continuation. A continuation represents a prior worker decision. Any required administrator approval must precede preparing that decision.
4. After an interruption, an unconsumed continuation can still be delivered. If a dispatch may have taken place, the next worker receives the checkpoint with an empty continuation. Look up the external resource. If discovery is inconclusive, request a fresh decision before preparing another create. Protect one-time credentials using the existing sealed outputs.

## Exposure reviews, version 1

Some changes leave a public endpoint without the provider's own sign-in, for example an exemption from an identity-aware proxy so that a client sending a fixed bearer token can reach the path. A controller that proposes such a change declares `"exposureReviewVersion": 1` on its contribution. Older hosts decline this declaration.

Return the affected paths in `exposure` on the `review` outcome that proposes the change. Each entry must be the canonical path of a selected target, such as `/s/<slug>/mcp`. The host serves those paths only behind its own scoped bearer or assertion check, so the origin stays authenticated whatever the provider does. The host rejects `exposure` on any other status, from an undeclared contribution, or for a path outside the selected targets.

The dashboard lists the full public URLs and asks the administrator to confirm that the provider's sign-in no longer applies. The approval request must carry `"acknowledge": true`, or the host refuses it with 409. Workers need no new adapter, because `exposure` is an ordinary outcome field.

## Follow-up after publishing, version 1

Some providers have to reach the published endpoint before setup is complete, for example to read a server's tool list. Routes open only after a ready result is saved, so a `sync` pass can't do that. A controller that needs it declares `"followUpVersion": 1` on its contribution. Older hosts decline this declaration.

Return `"followUp": true` on a `ready` outcome, from a sync or from a later drift check. The gateway saves the result, then calls the worker once more with action `published` while the routes are open. Use that call to ask the provider to refresh what it caches about the endpoint. Changes to the provider's configuration still belong in `sync`.

- The gateway keeps only the returned `state`. Status, message, routes and everything else in the outcome are ignored, so a failed or slow follow-up can't close a route.
- The deadline is 30 seconds or half the declared interval, whichever is shorter. A follow-up that runs out of time loses its state, so stop early and ask again on the next drift check.
- `continuation` is always empty here, because the sync pass already used it.
- Record failures in `state` and back off. A request to an idle server wakes it.
- Each `registry` entry gains `tools`, a fingerprint of the target's last known tools. Compare it with the one you saved to see that the tools changed. It's empty while they aren't known, such as when a server is disabled or starting. A server that reports no tools still has one. A group's covers only the members whose tools the group lists. A new fingerprint doesn't close routes or start a pass by itself. The next drift check carries it.

Workers need no new adapter, because the action and `followUp` are ordinary fields.

## Menu entries

A controller package can add entries to the dashboard's menus with `ui.menu@1` contributions placed after the controller. A package can declare up to 12, each with a unique `id`. The host renders every entry and owns every action, so a plugin never ships dashboard code.

| Field | Meaning |
| --- | --- |
| `menu` | `navigation` adds a link to the sidebar's Instance section, with a badge while the controller needs review, is blocked or is retrying. `server.actions` adds an item to each server's **More** menu. `palette` adds a command palette entry. |
| `label` | Up to 60 characters. Sorted by `order` (default 0). |
| `open` | Opens the package's integration panel at `connection`, `policy`, `targets` or `status`. From a server's menu, `targets` also focuses that server's row. |
| `run` | Runs `sync` or `preview`. Allowed only in `palette`. Approving a review still happens in the panel. |
| `href` | Opens an `https://` page in a new tab, such as the provider's own console. |

Each entry takes exactly one of `open`, `run` or `href`. Menus are listed only to administrators, only while the package is approved and enabled, and never in plugin recovery mode. Hosts without this point reject the package, so raise the plugin's minimum host when you add menus.

## OAuth credential bindings, version 1

An independent package can add `oauth` to its controller declaration, add a matching secret form field, and request both credential grants. This example connects an inventory API. Its existing worker reads `credentials["inventoryToken"]` for either connection method.

```json
{
  "version": 1,
  "binding": "inventoryToken",
  "label": "Connect inventory account",
  "issuer": "https://id.example.org",
  "authorize": "https://id.example.org/authorize",
  "token": "https://id.example.org/token",
  "scopes": ["inventory.read", "offline_access"],
  "optionalScopes": ["inventory.write"]
}
```

Version 1 supports a registered public client with authorization code, S256 PKCE, fragment response mode and a renewable bearer token. Issuer and HTTPS endpoints come from the approved manifest. An administrator provides the client ID and chooses optional scopes from the declaration. Browser-initiated `POST oauth/start` takes `clientId`, `optionalScopes` and the saved configuration `revision`. Register the management origin plus `/settings/plugin-oauth` as the exact redirect URI. The callback submits `state`, `code` and optional `issuer` to the authenticated `POST oauth/finish`. A state is single-use, bound to the initiating administrator, installation, digest and revision, and expires after ten minutes. Starting again replaces an outstanding attempt.

### Ship your own client

Add an optional `client` so administrators connect with one button and never register anything:

```json
"client": {"id": "your-public-client-id", "redirect": "https://publisher.example/connect/"}
```

Use a public PKCE client. Its ID isn't a secret. `redirect` is one fixed HTTPS page that you host and register with the provider, because every gateway has a different address. The dashboard shows `label` as the main button, requests every optional scope so the person can decline them at the provider, and folds the secret field and own-client form under **Other ways to connect**. `POST oauth/start` without a `clientId` uses this client.

The provider returns to your page with the answer in the URL fragment. `state` is `<random>.<address>`, where the address is the gateway's origin in unpadded base64url. The page must do four things:

1. Accept only a bare HTTPS origin, or HTTP on loopback or a private network address.
2. Show that address and wait for a click. Without that step, anyone could send a link that connects the victim's account to their own gateway.
3. Go to `<address>/settings/plugin-oauth#` with `code`, `iss`, `error` and `state` cut back to the random part.
4. Never send the fragment to a server.

The PKCE verifier stays on the gateway, so the page can't redeem a code. `site/connect/cloudflare/` in the mcpelevator repository is a working page. Gateways that predate `client` reject the package.

The host keeps the verifier server-side and the refresh grant encrypted at rest. Refresh runs under the installation lock before every worker action when the access token is near expiry. The host commits rotation before dispatch. The worker and administration API receive no refresh token. A rejected refresh blocks reconciliation until a fresh grant or explicit static credential is saved. A gateway restart preserves completed grants and drops pending consent. Disabling suspends refresh. On upgrade, review the new digest, save, and authorize a fresh grant. Forgetting a disabled installation erases the local grant. Provider-side revocation follows the provider's authorization management process.

Controllers omitting this capability keep their previous worker payload and static bindings. Hosts that do not implement this declaration reject the package during installation. New authorization flows or changes to credential delivery require another binding version.

## Credential-first setup and draft discovery

A controller can declare an optional `dependsOn` on a text field. Its value is the key of another text field in the same form. Dependencies must be acyclic. For example, an inventory plugin can declare the following fields.

```json
[{"key":"workspace","label":"Workspace","kind":"text"},
 {"key":"project","label":"Project","kind":"text","dependsOn":"workspace"}]
```

The dashboard offers credential-first setup for dependent forms with a secret or OAuth binding. Without a credential binding, opening the integration creates a hostname-free draft and loads choices. A revision-checked PUT with `hostname: null` and empty targets creates a draft for an approved controller. Protected bindings and OAuth use their existing grants. The draft reserves no hostname and does not schedule reconciliation. Saving a hostname activates normal scheduling. An existing hostname reservation cannot be cleared this way.

An administrator can POST `discovery/options` with `{"revision":"<saved revision>","config":{"workspace":"w1"}}`. The host dispatches the existing `discover` action with the draft field values, saved credentials and an empty hostname during initial setup. The worker can return `{"workspace":{"w1":"Research"},"project":{"p3":"Reports"}}` in its existing `choices` mapping. The response contains status, message and choices for this request. Discovery leaves exposure, form edits, approvals and ownership checkpoints unchanged. The host persists a rotated OAuth grant. Changing a parent clears descendant selections before loading new options. Operators can enter IDs manually with restricted credentials.

A controller may also set `hostnameOptionsFrom` to a text field key. Changing that field refreshes discovery and clears an unsaved hostname. Return suggested public hostnames in the reserved `choices.publicHostname` map. Administrators can also enter a new hostname. An existing reservation remains fixed.

The dashboard keeps setup short without extra declarations:

- Pasting a credential connects and loads choices. Discovery runs again whenever a parent changes, so there is no separate discovery button.
- A field with exactly one discovered choice is selected for the administrator, and its own children load next. An account with one zone and one tunnel needs no selections at all.
- With `hostnameOptionsFrom`, choosing that field suggests `mcp.` followed by the choice's label as the hostname, or `mcp-gw.` when the gateway itself uses the first one. A hostname already typed or saved is kept. The host refuses to reserve the gateway's own address, because every undeclared route on a reserved hostname closes.
- A field's optional `default` (up to 2,000 characters) fills the form on first setup. It's never applied over a saved value.
- A field with `"advanced": true` is folded under **More options** in its section, so the fields most people need come first.

Existing controllers without dependencies retain their setup flow and worker signature. Packages declaring dependent fields require a host with this additive capability. Earlier strict manifest parsers reject the new field at review.
