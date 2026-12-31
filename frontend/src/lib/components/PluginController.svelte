<script lang="ts">
	import { connectAccount, callbackPath } from '#lib/pluginOAuth.js';
	import { onDestroy, tick, untrack } from 'svelte';
	import { page } from '$app/state';
	import { CONTROLLER_STATUS, noteStatus } from '#lib/pluginMenus.svelte.js';
	import { request, errorMessage } from '#lib/api.js';

	// `changed` runs when the saved setup appears or goes, so the package's own buttons can follow.
	let { id, changed }: { id: string; changed?: () => void } = $props();
	type Field = { key: string; kind: 'text' | 'lines' | 'secret'; stage: string; label: string; hint: string; dependsOn?: string; default?: string; advanced?: boolean };
	type Panel = {
		form: { title: string; teardownVersion?: 1 | null; fields: Field[]; hostnameOptionsFrom?: string; modes: Record<string, string>; oauth?: {label: string; scopes: string[]; optionalScopes: string[]; client?: {id: string; redirect: string} | null} };
		oauthConnected?: boolean;
		registry: Record<string, { name: string; path: string }>;
		hostname?: string; gatewayHost?: string; config?: Record<string,string>; targets?: Record<string,string>;
		teardown?: boolean; status?: string; message?: string; review?: string; exposure?: string[]; revision?: string;
		verified?: number; preview?: string[]; next?: number; attempts?: number; outputs?: string[]; bound?: string[];
		choices?: Record<string, Record<string,string>>; recipes?: Record<string,unknown>;
	};
	let panel = $state<Panel>();
	type Options = NonNullable<Panel['choices']>;
	let options = $state<Options>({});
	let manual = $state<Record<string, boolean>>({});
	let discoveryMessage = $state('');
	let progressive = $derived(panel?.form.hostnameOptionsFrom || panel?.form.fields.some(f => f.dependsOn));
	let hasSecret = $derived(panel?.form.fields.some(f => f.kind === 'secret'));
	let canDiscover = $derived(panel?.oauthConnected || panel?.bound?.length || (!panel?.form.oauth && !hasSecret));
	// The publisher's own OAuth client: connecting then needs no token or registration.
	let builtIn = $derived(panel?.form.oauth?.client);
	// Sets only the starting state. An `open` attribute would fold the section again on every poll.
	const unfold = (open: () => unknown) => (el: HTMLDetailsElement) => { el.open = !!untrack(open); };
	let hostname = $state('');
	let config = $state<Record<string,string>>({});
	let targets = $state<Record<string,string>>({});
	let credentials = $state<Record<string,string>>({});
	let busy = $state(false);
	let stage = $state('setup');
	let error = $state('');
	let issued = $state('');
	let revision = $state('');
	let conflict = $state(false);
	let clientId = $state('');
	let optionalScopes = $state<string[]>([]);
	let copied = $state('');
	let confirming = $state(false);
	let leaving = $state(false);
	let understood = $state(false);
	let dialogEl = $state<HTMLDialogElement>();
	let timer: ReturnType<typeof setInterval> | undefined;
	const base = $derived('/settings/plugins/' + id + '/controller');
	const stages = [['setup', 'Setup'], ['status', 'Status']];
	const status = $derived(CONTROLLER_STATUS[panel?.status ?? ''] ?? [panel?.status ?? '', 'var(--color-ink-dim)']);
	const exposed = $derived((panel?.exposure ?? []).map(path => 'https://' + (panel?.hostname ?? '') + path));
	const when = (seconds?: number) => seconds ? new Date(seconds * 1000).toLocaleString() : '';

	function go(value: string) {
		stage = value === 'status' ? 'status' : 'setup';
		if (progressive && canDiscover && revision && !busy && stage === 'setup' && !discoveryMessage) void operate('options');
	}
	// The acknowledgement belongs to the review shown in the dialog. A newer review
	// clears it, and approval always sends the fingerprint the administrator saw.
	let acknowledged = $state('');
	function approve() {
		if (!panel?.exposure?.length) return void operate('approve');
		understood = false;
		acknowledged = panel.review ?? '';
		confirming = true;
	}
	$effect(() => {
		if (confirming && panel?.review !== acknowledged) { understood = false; acknowledged = panel?.review ?? ''; }
	});
	$effect(() => {
		if (confirming && dialogEl && !dialogEl.open) dialogEl.showModal();
	});

	let latest = 0;
	function formConfig(form: Panel['form'], values: Record<string,string> = {}) {
		return Object.fromEntries(form.fields.filter(f => f.kind !== 'secret' && Object.hasOwn(values, f.key))
			.map(f => [f.key, values[f.key]]));
	}
	function currentTargets(panel: Panel, values: Record<string,string> = {}) {
		return Object.fromEntries(Object.entries(values).filter(([key, mode]) =>
			Object.hasOwn(panel.registry, key) && Object.hasOwn(panel.form.modes, mode)));
	}
	async function refresh(reset = false) {
		const ticket = ++latest;
		let current: Panel;
		try {
			current = await request<Panel>(base);
		} catch (e) {
			if (ticket === latest) throw e;
			return;
		}
		if (ticket !== latest) return;
		// A finished disconnect erases the setup, so the form starts over too.
		if (!panel || reset || (panel.revision && !current.revision)) {
			hostname = current.hostname ?? '';
			stage = current.hostname ? 'status' : 'setup';
			options = {};
			manual = {};
			discoveryMessage = '';
			revision = current.revision ?? '';
			config = formConfig(current.form, current.config);
			for (const field of current.form.fields)
				if (field.default && field.kind !== 'secret' && !Object.hasOwn(current.config ?? {}, field.key)) config[field.key] = field.default;
			targets = currentTargets(current, current.targets);
			credentials = {};
			conflict = false;
		}
		panel = current;
	}

	// Loads choices, selects any field with exactly one, and loads again while that
	// selection is a parent, so a single-account setup needs no picking at all.
	async function discover() {
		for (let round = 0; panel && round < 6; round++) {
			const form: Panel['form'] = panel.form;
			options = {};
			discoveryMessage = '';
			const result = await request<{choices: Options; message: string}>(
				base+'/discovery/options', {method:'POST', headers:{'Content-Type':'application/json'},
				body:JSON.stringify({revision, config:formConfig(form, config)})});
			options = result.choices;
			discoveryMessage = result.message;
			let parent = false;
			for (const field of form.fields) {
				const only = Object.keys(options[field.key] ?? {});
				if (field.kind !== 'text' || config[field.key] || (field.dependsOn && !config[field.dependsOn]) || only.length !== 1) continue;
				config[field.key] = only[0];
				parent ||= form.hostnameOptionsFrom === field.key || form.fields.some(f => f.dependsOn === field.key);
			}
			const zone = form.hostnameOptionsFrom && options[form.hostnameOptionsFrom]?.[config[form.hostnameOptionsFrom]];
			if (!panel.hostname && !hostname && zone && /^[a-z0-9.-]+\.[a-z]{2,}$/i.test(zone)) {
				// The gateway refuses its own address, because reserving it would close the dashboard there.
				const taken = [panel.gatewayHost, location.hostname].includes('mcp.' + zone.toLowerCase());
				hostname = (taken ? 'mcp-gw.' : 'mcp.') + zone.toLowerCase();
			}
			if (!parent) return;
		}
	}

	function choose(field: Field, value: string) {
		if (!panel || config[field.key] === value) return;
		config[field.key] = value;
		const cleared = new Set([field.key]);
		for (const key of cleared) {
			for (const child of panel.form.fields.filter(f => f.dependsOn === key)) {
				delete config[child.key];
				delete manual[child.key];
				cleared.add(child.key);
			}
		}
		const resetHost = !!panel.form.hostnameOptionsFrom && cleared.has(panel.form.hostnameOptionsFrom);
		if (resetHost && !panel.hostname) hostname = '';
		if ((cleared.size > 1 || resetHost) && (revision || canDiscover)) void operate('options');
	}

	async function operate(action: string) {
		if (busy) return;
		busy = true;
		latest++;
		error = '';
		try {
			if (action === 'open') {
				await refresh();
				timer ??= setInterval(() => { if (!busy) void refresh().catch(e => error = errorMessage(e)); }, 5000);
				// Load choices straight away; a first setup without a draft creates one first.
				const auto = progressive && canDiscover && (stage === 'setup' || new URLSearchParams(window.location.search).get('integration') === id);
				if (auto) stage = 'setup';
				// Forms without dependent fields load their choices with a plain discover.
				action = auto ? 'options' : !progressive && revision && stage === 'setup' ? 'discover' : '';
			}
			if (!action) {
				// Nothing more to do.
			} else if (action === 'reload') {
				await refresh(true);
			} else if (action === 'forget') {
				await request<void>(base, {method:'DELETE'});
				await refresh(true);
			} else if (action === 'options' && revision) {
				await discover();
			} else if (['save','connect','connect-builtin','credential','options'].includes(action) && panel) {
				const selected = currentTargets(panel, targets);
				// Discovery on a fresh installation needs a hostname-free draft revision.
				const setup = progressive && action !== 'save'
					? {hostname:panel.hostname || null, config:formConfig(panel.form, panel.config),
						credentials:action === 'credential' ? credentials : {}, targets:currentTargets(panel, panel.targets), revision}
					: {hostname, config:formConfig(panel.form, config), credentials, targets:selected, revision};
				panel = await request<Panel>(base, {method:'PUT', headers:{'Content-Type':'application/json'},
					body:JSON.stringify(setup)});
				credentials = {};
				revision = panel.revision ?? '';
				if (action === 'connect-builtin' && panel.form.oauth?.client) {
					// The provider's consent screen lists each permission and lets the person decline the optional ones.
					await connectAccount(id, revision, '', panel.form.oauth.optionalScopes, panel.form.oauth.client);
				} else if (action === 'connect') {
					await connectAccount(id, revision, clientId.trim(), optionalScopes);
				} else if (action === 'credential' || action === 'options') {
					await discover();
				} else stage = 'status';
			} else if (action.startsWith('outputs/')) {
				const result = await request<{value:string}>(base+'/'+action, {method:'POST'});
				issued = result.value;
				await refresh();
			} else {
				panel = await request<Panel>(base+'/'+action, {method:'POST', headers:{'Content-Type':'application/json'},
					body:JSON.stringify(action !== 'approve' ? {} : panel?.exposure?.length
						? {approval:acknowledged, acknowledge:understood} : {approval:panel?.review})});
				// Both of these save the setup under a new revision.
				if (action === 'teardown' || action === 'resume') revision = panel.revision ?? '';
				// Disconnecting can finish in this one call.
				if (!panel.revision) await refresh(true);
			}
		} catch (e) {
			error = errorMessage(e);
			if (['save','connect','connect-builtin','credential','options'].includes(action) && (e as {status?: number})?.status === 409) conflict = true;
		}
		finally { busy = false; }
	}
	async function copy(name: string, value: unknown) {
		try { await navigator.clipboard.writeText(JSON.stringify(value, null, 2)); copied = name; }
		catch { error = 'Select and copy the configuration shown below.'; }
	}
	// A menu link (?integration=<id>&stage=<tab>&target=<server>) opens this panel, also on
	// a same-page navigation, at that tab with that server's row focused.
	let focusTarget = $state('');
	let root = $state<HTMLElement>();
	$effect(() => {
		const params = page.url.searchParams;
		if (params.get('integration') !== id) return;
		const wanted = params.get('stage') ?? '', target = params.get('target') ?? '';
		untrack(async () => {
			if (!panel) await operate('open');
			if (!panel) return;
			if (wanted) go(wanted);
			focusTarget = target;
			await tick();
			const row = target && document.getElementById('mode-' + id + '-' + target);
			if (row) row.focus();
			else root?.scrollIntoView?.({block: 'start'});
		});
	});
	$effect(() => { if (panel) noteStatus(id, panel.status); });
	const saved = $derived(panel && !!panel.revision);
	let known: boolean | undefined;
	$effect(() => {
		const now = saved;
		if (known !== undefined && now !== known) untrack(() => { leaving = false; changed?.(); });
		known = now;
	});
	onDestroy(() => { latest++; clearInterval(timer); });
</script>

{#snippet connected()}<span class="pill ml-1" style="--tone: var(--color-state-running)"><span class="dot"></span>Connected</span>{/snippet}

{#snippet form_field(field: Field)}
						<div class="field" class:sm:col-span-2={field.kind === 'lines'}>
		<label class="field">{@render field_label(field.label, field.hint)}
			{#if field.kind === 'lines'}
				<textarea class="control" bind:value={config[field.key]} rows="3"></textarea>
			{:else if field.kind === 'secret'}
				<input class="control" type="password" autocomplete="new-password"
					bind:value={credentials[field.key]} placeholder={panel?.bound?.includes(field.key) ? 'Saved. Paste a new one to replace it.' : 'Paste to connect'}
					onchange={() => { if (progressive && credentials[field.key]) void operate('credential'); }}
					onkeydown={e => { if (e.key === 'Enter') e.currentTarget.blur(); }} />
			{:else if progressive && Object.keys(options[field.key] ?? {}).length && !manual[field.key]}
				<select class="control" value={config[field.key] ?? ''} onchange={e => choose(field, e.currentTarget.value)}>
					<option value="">Select {field.label}</option>
					{#if config[field.key] && !Object.hasOwn(options[field.key], config[field.key])}
						<option value={config[field.key]}>{config[field.key]} (current value)</option>
					{/if}
					{#each Object.entries(options[field.key]) as [value,label]}<option {value}>{label === value ? label : label + ' · ' + value}</option>{/each}
				</select>
			{:else if progressive}
				<input class="control" value={config[field.key] ?? ''} disabled={!!field.dependsOn && !config[field.dependsOn]}
					onchange={e => choose(field, e.currentTarget.value.trim())} />
			{:else}
				<input class="control" list={'options-'+field.key} bind:value={config[field.key]} />
				<datalist id={'options-'+field.key}>{#each Object.entries(panel?.choices?.[field.key] ?? {}) as [value,label]}<option {value}>{label}</option>{/each}</datalist>
			{/if}
		</label>
		{#if progressive && Object.keys(options[field.key] ?? {}).length}
			<button type="button" class="link self-start" aria-label={(manual[field.key] ? 'Choose from list' : 'Enter manually') + ' · ' + field.label}
				onclick={() => manual[field.key] = !manual[field.key]}>{manual[field.key] ? 'Choose from list' : 'Enter manually'}</button>
		{/if}
	</div>
{/snippet}

{#snippet field_label(text: string, hint?: string)}
	<span class="text-xs font-medium text-[var(--color-ink-muted)]">{text}</span>
	{#if hint}<span class="order-last text-xs text-[var(--color-ink-dim)]">{hint}</span>{/if}
{/snippet}

{#if !panel}
	<button class="btn-quiet" disabled={busy} onclick={() => operate('open')}>Manage integration</button>
{:else}
	<section bind:this={root} class="mt-3 overflow-hidden rounded-[var(--radius-card)] border border-[var(--color-line)] bg-[var(--color-surface)]" aria-label={panel.form.title}>
		<header class="flex flex-wrap items-start justify-between gap-x-3 gap-y-2 border-b border-[var(--color-line)] px-4 py-3">
			<div class="min-w-0 flex-[1_1_16rem] space-y-1 break-words">
				<h4 class="text-sm font-semibold">{panel.form.title}</h4>
				{#if panel.message}<p role="status" class="text-sm text-[var(--color-ink-muted)]">{panel.message}</p>{/if}
				<p class="text-xs text-[var(--color-ink-dim)]">
					{#if panel.hostname}<span class="font-mono">{panel.hostname}</span>{:else}No public hostname yet{/if}
					{#if panel.verified} · Verified {when(panel.verified)}{/if}
					{#if panel.attempts} · Attempt {panel.attempts}, next retry {when(panel.next)}{/if}
				</p>
			</div>
			{#if panel.status}
				<span class="pill shrink-0" style="--tone: {status[1]}"><span class="dot" class:animate-pulse-dot={panel.status === 'progress'}></span>{status[0]}</span>
			{/if}
		</header>

		{#if panel.review}
			<div class="space-y-3 border-b border-[var(--color-line)] px-4 py-3 tone-box" style="--tone: {panel.exposure?.length ? 'var(--color-state-unhealthy)' : 'var(--color-state-idle)'}">
				<p class="text-sm font-semibold" style="color: var(--tone)">
					{panel.exposure?.length ? `This change removes provider sign-in from ${exposed.length === 1 ? 'one endpoint' : exposed.length + ' endpoints'}` : 'A change is waiting for your approval'}
				</p>
				{#if panel.exposure?.length}
					<ul class="space-y-0.5 font-mono text-xs">{#each exposed as url}<li class="break-all">{url}</li>{/each}</ul>
				{/if}
				<div class="flex flex-wrap gap-2">
					<button class="btn-primary" disabled={busy} onclick={approve}>Approve reviewed change</button>
					{#if stage !== 'status' && panel.preview?.length}<button class="btn-quiet" onclick={() => go('status')}>See proposed changes</button>{/if}
				</div>
			</div>
		{/if}

		<nav aria-label="Integration setup" class="flex gap-1 overflow-x-auto border-b border-[var(--color-line)] px-2">
			{#each stages as [value, label]}
				<button class="tab" aria-current={stage === value ? 'step' : undefined} onclick={() => go(value)}>{label}</button>
			{/each}
		</nav>

		<div class="space-y-4 px-4 py-4">
		{#if stage === 'setup'}
			{@const ready = !progressive || canDiscover || !!panel.hostname}
			{#each [['connection', ''], ['policy', 'Who can sign in']] as [part, heading]}
				{@const connection = part === 'connection'}
				{@const fields = panel.form.fields.filter(f => f.stage === part && !(builtIn && connection && f.kind === 'secret')
					&& (ready || (connection && f.kind === 'secret')))}
				{#if connection && builtIn && panel.form.oauth}
					<div class="flex flex-wrap items-center gap-3">
						<button class={panel.oauthConnected ? 'btn-quiet' : 'btn-primary'} disabled={busy || (!progressive && !hostname)}
							onclick={() => operate('connect-builtin')}>{panel.oauthConnected ? 'Reconnect account' : panel.form.oauth.label}</button>
						{#if panel.oauthConnected}{@render connected()}
						{:else}<p class="text-sm text-[var(--color-ink-muted)]">Sign in and choose the account to use. You'll review the permissions there.</p>{/if}
					</div>
				{/if}
				{#if fields.length || (part === 'connection' && ready)}
				<fieldset class="grid gap-x-4 gap-y-3 sm:grid-cols-2" disabled={busy}>
					<legend class={heading ? 'mb-1 text-xs font-medium text-[var(--color-ink-muted)]' : 'sr-only'}>{heading || 'Connection'}</legend>
					{#each fields.filter(f => !f.advanced) as field (field.key)}{@render form_field(field)}{/each}
					{#if fields.some(f => f.advanced)}
						<details class="sm:col-span-2" {@attach unfold(() => fields.some(f => f.advanced && config[f.key]))}>
							<summary class="cursor-pointer text-xs font-medium text-[var(--color-ink-muted)]">More options</summary>
							<div class="mt-3 grid gap-x-4 gap-y-3 sm:grid-cols-2">
								{#each fields.filter(f => f.advanced) as field (field.key)}{@render form_field(field)}{/each}
							</div>
						</details>
					{/if}
					{#if part === 'connection' && ready}
						<label class="field">{@render field_label('Public hostname', panel.hostname ? 'Saved. The hostname cannot change after the first save.' : '')}
							<input class="control font-mono" bind:value={hostname} disabled={!!panel.hostname} placeholder="mcp.example.com" list={'hosts-'+id} />
							<datalist id={'hosts-'+id}>{#each Object.entries(options.publicHostname ?? {}) as [value,label]}<option {value}>{label}</option>{/each}</datalist>
						</label>
					{/if}
				</fieldset>
				{/if}
				{#if part === 'connection'}
					{#if discoveryMessage}
						<p role="status" class="text-sm text-[var(--color-ink-muted)]">{discoveryMessage}
							<button class="link ml-1" disabled={busy} onclick={() => operate('options')}>Refresh lists</button></p>
					{/if}
					{#if !progressive && panel.revision && panel.form.fields.some(f => f.kind === 'text')}
						<button class="link self-start" disabled={busy} onclick={() => operate('discover')}>Refresh lists</button>
					{/if}
					{#if panel.form.oauth}
						<details class="rounded-[var(--radius-lg)] border border-[var(--color-line)]" {@attach unfold(() => panel?.oauthConnected && !builtIn)}>
							<summary class="cursor-pointer px-3 py-2 text-sm font-medium">{builtIn ? 'Other ways to connect' : 'Or sign in with an OAuth client'} {#if panel.oauthConnected && !builtIn}{@render connected()}{/if}</summary>
							<fieldset class="space-y-3 border-t border-[var(--color-line)] p-3" disabled={busy}>
								<legend class="sr-only">Account sign-in</legend>
								{#if builtIn}
									{#each panel.form.fields.filter(f => f.stage === 'connection' && f.kind === 'secret') as field (field.key)}{@render form_field(field)}{/each}
									<p class="text-xs font-medium text-[var(--color-ink-muted)]">Or use your own OAuth client</p>
								{/if}
								<div class="field">
									<span class="text-xs font-medium text-[var(--color-ink-muted)]">Register a PKCE client with this callback URL</span>
									<code class="break-all rounded-md bg-[var(--color-surface-2)] px-2 py-1.5 font-mono text-xs">{window.location.origin + callbackPath}</code>
								</div>
								<label class="field">{@render field_label('OAuth client ID')}<input class="control font-mono" bind:value={clientId} /></label>
								<p class="text-xs text-[var(--color-ink-dim)]">Required permissions: {panel.form.oauth.scopes.join(', ')}</p>
								{#each panel.form.oauth.optionalScopes as scope}
									<label class="flex items-center gap-2 text-sm"><input type="checkbox" class="accent-[var(--color-accent)]" value={scope} bind:group={optionalScopes} /> {scope}</label>
								{/each}
								<button class="btn-quiet" disabled={(!progressive && !hostname) || !clientId.trim()} onclick={() => operate('connect')}>{builtIn ? 'Connect with your client' : panel.form.oauth.label}</button>
							</fieldset>
						</details>
					{/if}
				{/if}
			{/each}
			{#if ready}
			<fieldset disabled={busy}>
				<legend class="mb-1 text-xs font-medium text-[var(--color-ink-muted)]">What to publish</legend>
				<ul class="divide-y divide-[var(--color-line)] rounded-[var(--radius-lg)] border border-[var(--color-line)]">
					{#each Object.entries(panel.registry) as [key,target]}
						<li class="flex flex-wrap items-center justify-between gap-2 px-3 py-2" class:focused={key === focusTarget}>
							<label for={'mode-'+id+'-'+key} class="min-w-0">
								<span class="block text-sm font-medium">{target.name}</span>
								<span class="block truncate font-mono text-xs text-[var(--color-ink-dim)]">{target.path}</span>
							</label>
							<select id={'mode-'+id+'-'+key} class="control compact" bind:value={targets[key]}>
								<option value="">Private</option>
								{#each Object.entries(panel.form.modes) as [value,label]}<option {value}>{label}</option>{/each}
							</select>
						</li>
					{:else}
						<li class="px-3 py-2 text-sm text-[var(--color-ink-dim)]">No servers or groups yet.</li>
					{/each}
				</ul>
			</fieldset>
			{/if}
		{:else}
			{#if panel.preview?.length}
				<div class="space-y-1.5">
					<h5 class="text-xs font-medium text-[var(--color-ink-muted)]">{panel.review ? 'Proposed changes' : 'Next changes and public endpoints'}</h5>
					<ul class="space-y-1 rounded-[var(--radius-lg)] bg-[var(--color-surface-2)] px-3 py-2 font-mono text-xs leading-relaxed">
						{#each panel.preview as line}<li class="break-words">{line}</li>{/each}
					</ul>
				</div>
			{:else if !panel.hostname}
				<p class="text-sm text-[var(--color-ink-muted)]">Save a connection to see what this integration will change.</p>
			{/if}
			{#each panel.outputs ?? [] as key}
				<button class="btn-quiet" disabled={busy} onclick={() => operate('outputs/'+key)}>Retrieve {key} once</button>
			{/each}
			{#if issued}
				<div class="space-y-2">
					<label class="field">{@render field_label('Save this issued credential now. It will not be shown again.')}
						<textarea class="control font-mono" readonly rows="3" value={issued}></textarea></label>
					<button class="link" onclick={() => issued = ''}>Hide credential</button>
				</div>
			{/if}
			{#if Object.keys(panel.recipes ?? {}).length}
				<div class="space-y-1.5">
					<h5 class="text-xs font-medium text-[var(--color-ink-muted)]">Client configuration</h5>
					{#each Object.entries(panel.recipes ?? {}) as [name,value]}
						<details class="rounded-[var(--radius-lg)] border border-[var(--color-line)]">
							<summary class="cursor-pointer px-3 py-2 text-sm">{name}</summary>
							<pre class="overflow-auto border-t border-[var(--color-line)] bg-[var(--color-surface-2)] px-3 py-2 font-mono text-xs">{JSON.stringify(value,null,2)}</pre>
							<button class="link m-3" onclick={() => copy(name,value)}>{copied === name ? 'Copied' : 'Copy configuration'}</button>
						</details>
					{/each}
				</div>
			{/if}
		{/if}
		</div>

		{#if panel.teardown || (leaving && panel.revision)}
			{@const clean = panel.form.teardownVersion && panel.hostname}
			<div class="tone-box space-y-3 border-t border-[var(--color-line)] px-4 py-3 text-sm" style="--tone: var(--color-state-unhealthy)">
				{#if panel.teardown}
					<p>Disconnecting. The public addresses are closed, and what this plugin created gets removed once you approve the list.</p>
				{:else if clean}
					<p>The public addresses close right away. You'll get the list of everything this plugin created and approve it before anything is deleted. The saved sign-in is erased at the end.</p>
				{:else if panel.hostname}
					<p>The public addresses close right away and the saved sign-in is erased. This plugin can't remove what it published, so delete that at the provider yourself.</p>
				{:else}
					<p>This erases the saved sign-in. Nothing has been published yet.</p>
				{/if}
				<div class="flex flex-wrap gap-2">
					{#if panel.teardown}
						<button class="btn-quiet" disabled={busy} onclick={() => operate('resume')}>Keep connected</button>
					{:else}
						<button class="btn-primary" disabled={busy} onclick={() => operate(clean ? 'teardown' : 'forget')}>Disconnect</button>
						<button class="btn-quiet" onclick={() => leaving = false}>Cancel</button>
					{/if}
				</div>
				{#if clean}
					<details {@attach unfold(() => false)}>
						<summary class="cursor-pointer text-xs text-[var(--color-ink-muted)]">Can't reach the provider?</summary>
						<p class="mt-2 text-xs text-[var(--color-ink-muted)]">You can erase the saved setup here and leave everything at the provider. You'd have to delete it there by hand, because the plugin forgets what it created.</p>
						<button class="btn-quiet mt-2" disabled={busy} onclick={() => operate('forget')}>Disconnect without cleanup</button>
					</details>
				{/if}
			</div>
		{/if}
		{#if stage === 'status' || !progressive || canDiscover || panel.hostname}
		<footer class="flex flex-wrap items-center gap-2 border-t border-[var(--color-line)] bg-[var(--color-surface-2)] px-4 py-3">
			{#if stage === 'setup'}
				<button class="btn-primary" disabled={busy || !hostname} onclick={() => operate('save')}>{panel.hostname ? 'Save and publish' : 'Publish'}</button>
				{#if !hostname && (canDiscover || !progressive)}<span class="text-xs text-[var(--color-ink-dim)]">Choose a public hostname to publish.</span>{/if}
			{:else}
				<button class="btn-quiet" onclick={() => go('setup')}>Edit setup</button>
				<button class="btn-ghost ml-auto" disabled={busy || !panel.hostname} onclick={() => operate('sync')}>Resynchronize</button>
			{/if}
			{#if panel.revision && !panel.teardown && !leaving}
				<button class="btn-ghost" class:ml-auto={stage === 'setup'} disabled={busy} onclick={() => leaving = true}>Disconnect</button>
			{/if}
		</footer>
		{/if}
	</section>

	{#if confirming}
		<dialog bind:this={dialogEl} aria-labelledby={'exposure-'+id} onclose={() => confirming = false}
			class="m-auto w-full max-w-lg bg-transparent p-0 text-[var(--color-ink)] backdrop:bg-scrim">
			<form method="dialog" class="flex flex-col gap-4 rounded-[var(--radius-card)] border border-[var(--color-line-strong)] bg-[var(--color-elevated)] p-5">
				<h2 id={'exposure-'+id} class="text-base font-semibold">Remove provider sign-in?</h2>
				<p class="text-sm text-[var(--color-ink-muted)]">After you approve, these public endpoints no longer ask for the provider's own sign-in. mcpelevator still requires a scoped bearer token on each one, so anyone holding a valid token can connect.</p>
				<ul class="space-y-1 rounded-[var(--radius-lg)] bg-[var(--color-surface-2)] px-3 py-2 font-mono text-xs">
					{#each exposed as url}<li class="break-all">{url}</li>{/each}
				</ul>
				{#if panel.message}<p class="text-xs text-[var(--color-ink-dim)]">{panel.message}</p>{/if}
				<label class="flex items-start gap-2 text-sm">
					<input type="checkbox" class="mt-0.5 accent-[var(--color-accent)]" bind:checked={understood} />
					I understand that a scoped mcpelevator token is now the only check on these endpoints.
				</label>
				<div class="flex justify-end gap-2">
					<button class="btn-quiet" value="cancel">Cancel</button>
					<button class="btn-primary" type="button" disabled={!understood || busy}
						onclick={async () => { await operate('approve'); dialogEl?.close(); }}>Approve and remove sign-in</button>
				</div>
			</form>
		</dialog>
	{/if}
{/if}
{#if error}<p role="alert" class="mt-2 text-sm text-[var(--color-state-failed)]">{error}</p>{/if}
{#if conflict}<button class="link mt-1" disabled={busy} onclick={() => operate('reload')}>Discard edits and reload saved configuration</button>{/if}

<style>
	.field { display: flex; flex-direction: column; gap: 0.25rem; }
	.control {
		width: 100%; border-radius: 0.375rem; border: 1px solid var(--color-line);
		background: var(--color-surface); padding: 0.5rem 0.625rem; font-size: 0.875rem; color: var(--color-ink);
		outline: none; transition: border-color 120ms;
	}
	.control:focus { border-color: var(--color-accent); }
	.control.compact { width: auto; max-width: 100%; padding-block: 0.375rem; }
	.control:disabled { opacity: 0.6; }
	.btn-primary, .btn-quiet, .btn-ghost {
		display: inline-flex; align-items: center; gap: 0.5rem; border-radius: var(--radius-lg);
		padding: 0.4375rem 0.875rem; font-size: 0.8125rem; font-weight: 600; transition: background-color 120ms, color 120ms;
	}
	.btn-primary { background: var(--color-accent); color: var(--color-accent-ink); }
	.btn-primary:hover:not(:disabled) { background: var(--color-accent-strong); }
	.btn-quiet { border: 1px solid var(--color-line-strong); color: var(--color-ink); background: var(--color-surface); }
	.btn-quiet:hover:not(:disabled) { background: var(--color-surface-2); }
	.btn-ghost { font-weight: 500; color: var(--color-ink-muted); padding-inline: 0.625rem; }
	.btn-ghost:hover:not(:disabled) { background: var(--color-surface); color: var(--color-ink); }
	:is(.btn-primary, .btn-quiet, .btn-ghost):active:not(:disabled) { transform: translateY(1px); }
	:is(.btn-primary, .btn-quiet, .btn-ghost, .link):disabled { cursor: not-allowed; opacity: 0.5; }
	.link { font-size: 0.8125rem; color: var(--color-accent); text-decoration: underline; text-underline-offset: 3px; }
	.tab {
		border-bottom: 2px solid transparent; padding: 0.625rem 0.625rem;
		font-size: 0.8125rem; font-weight: 500; white-space: nowrap; color: var(--color-ink-muted);
	}
	.tab:hover { color: var(--color-ink); }
	.tab[aria-current] { border-color: var(--color-accent); color: var(--color-ink); }
	.pill {
		display: inline-flex; align-items: center; gap: 0.375rem; border-radius: 9999px; padding: 0.25rem 0.625rem;
		font-size: 0.75rem; font-weight: 500; white-space: nowrap; color: var(--tone);
		border: 1px solid color-mix(in oklab, var(--tone) 35%, transparent);
		background: color-mix(in oklab, var(--tone) 12%, transparent);
	}
	.dot { width: 0.375rem; height: 0.375rem; border-radius: 9999px; background: var(--tone); }
	.focused { background: color-mix(in oklab, var(--color-accent) 9%, var(--color-surface)); }
	.tone-box { background: color-mix(in oklab, var(--tone) 8%, var(--color-surface)); }
</style>
