import { flushSync, mount, unmount } from 'svelte';
import { expect, it, vi } from 'vitest';
import PluginController from './PluginController.svelte';

const api = vi.hoisted(() => ({request: vi.fn(), errorMessage: String}));
vi.mock('#lib/api.js', () => api);

function click(target: HTMLElement, label: string) {
	const button = Array.from(target.querySelectorAll('button')).find(b => b.textContent?.trim() === label);
	expect(button).toBeDefined();
	button!.click();
	flushSync();
}

it('renders package-defined setup and approves the exact reviewed change', async () => {
	const panel = {
		form: {title: 'Inventory manager', fields: [{key:'credential',kind:'secret',label:'Account key',stage:'connection'}], modes:{token:'Scoped token'}},
		registry: {alpha:{name:'Alpha',path:'/s/alpha/mcp'}}, hostname: 'test.example', revision: 'r1',
		status:'review', message:'Adopt record 82', review:'a'.repeat(64)
	};
	api.request.mockResolvedValue(panel);
	const target = document.createElement('div');
	document.body.append(target);
	const instance = mount(PluginController,{target,props:{id:'org.example/inventory'}});
	try {
		click(target, 'Manage integration');
		await vi.waitFor(() => expect(target.textContent).toContain('Adopt record 82'));
		click(target, 'Setup');
		expect(target.querySelector('input[type=password]')).toBeTruthy();
		expect(target.textContent).toContain('Scoped token');
		click(target, 'Status');
		click(target, 'Approve reviewed change');
		await vi.waitFor(() => expect(api.request).toHaveBeenCalledWith('/settings/plugins/org.example/inventory/controller/approve',
			expect.objectContaining({method:'POST',body:JSON.stringify({approval:panel.review})})));
	} finally { await unmount(instance); target.remove(); }
});

it('ignores a late poll and reloads a conflicting save using the current form schema', async () => {
	const panel = {
		form: {title:'Sample', fields:[{key:'name', kind:'text', stage:'connection', label:'Name'}], modes:{token:'Scoped token'}},
		hostname:'test.example', registry:{alpha:{name:'Alpha',path:'/s/alpha/mcp'}, beta:{name:'Beta',path:'/s/beta/mcp'}},
		revision:'r1', status:'ready', message:'Original', targets:{alpha:'removed',beta:'token',retired:'token'},
		config:{name:'Alice', obsolete:'retired'}
	};
	const saved = {...panel, revision:'r2', message:'Current', config:{name:'Bob', obsolete:'old'}};
	const late = Promise.withResolvers<typeof panel>();
	api.request.mockReset().mockResolvedValueOnce(panel).mockReturnValueOnce(late.promise)
		.mockResolvedValueOnce({...panel, message:'Synced'}).mockRejectedValueOnce({status:409})
		.mockResolvedValueOnce(saved).mockResolvedValueOnce(saved);
	const target = document.createElement('div');
	vi.useFakeTimers();
	const instance = mount(PluginController, {target, props:{id:'org.example/test'}});
	try {
		click(target, 'Manage integration');
		await vi.advanceTimersByTimeAsync(5000);
		click(target, 'Resynchronize');
		await vi.advanceTimersByTimeAsync(0);
		late.resolve(panel);
		await vi.advanceTimersByTimeAsync(0);
		expect(target.textContent).toContain('Synced');
		click(target, 'Edit setup');
		click(target, 'Save and publish');
		await vi.advanceTimersByTimeAsync(0);
		click(target, 'Discard edits and reload saved configuration');
		await vi.advanceTimersByTimeAsync(0);
		click(target, 'Edit setup');
		click(target, 'Save and publish');
		const options = api.request.mock.lastCall?.[1];
		const submission = JSON.parse(options.body);
		expect(submission.revision).toBe('r2');
		expect(submission.config).toEqual({name:'Bob'});
		expect(submission.targets).toEqual({beta:'token'});
	} finally { await unmount(instance); vi.useRealTimers(); }
});

it('connects before a hostname and scopes the unsaved choices to the selected parent', async () => {
	const draft = {
		form: {title:'Inventory', modes:{}, hostnameOptionsFrom:'workspace', fields:[
			{key:'token', kind:'secret', label:'API token', stage:'connection'},
			{key:'workspace', kind:'text', label:'Workspace', stage:'connection'},
			{key:'project', kind:'text', label:'Project', stage:'connection', dependsOn:'workspace'}]},
		registry:{}, revision:'', bound:[], config:{}
	};
	const accountOptions = {a:'Alpha', b:'Beta'};
	api.request.mockReset().mockResolvedValueOnce(draft)
		.mockResolvedValueOnce({...draft, revision:'r1', bound:['token']})
		.mockResolvedValueOnce({choices:{workspace:accountOptions}, message:'Choose a workspace'})
		.mockResolvedValueOnce({choices:{workspace:accountOptions,project:{p:'Alpha project'}}, message:'Choose project'})
		.mockResolvedValueOnce({choices:{workspace:accountOptions,project:{q:'Beta project'}}, message:'Choose project'});
	const target = document.createElement('div');
	const instance = mount(PluginController, {target, props:{id:'org.example/inventory'}});
	try {
		click(target, 'Manage integration');
		await vi.waitFor(() => expect(target.querySelector('input[type=password]')).toBeTruthy());
		expect(target.textContent).not.toContain('Public hostname');
		const token = target.querySelector<HTMLInputElement>('input[type=password]')!;
		token.value = 'local-credential';
		token.dispatchEvent(new Event('input', {bubbles:true}));
		token.dispatchEvent(new Event('change', {bubbles:true}));
		flushSync();
		await vi.waitFor(() => expect(target.textContent).toContain('Alpha'));
		const setup = JSON.parse(api.request.mock.calls[1][1].body);
		expect(setup).toMatchObject({hostname:null,credentials:{token:'local-credential'},targets:{}});
		function select(index: number, value: string) {
			const element = target.querySelectorAll('select')[index];
			element.value = value;
			element.dispatchEvent(new Event('change', {bubbles:true}));
			flushSync();
		}
		select(0,'a');
		await vi.waitFor(() => expect(target.textContent).toContain('Alpha project'));
		// The only project is selected for the administrator.
		expect(target.querySelectorAll('select')[1].value).toBe('p');
		const host = target.querySelector<HTMLInputElement>('input[placeholder="mcp.example.com"]')!;
		host.value = 'alpha.example.test';
		host.dispatchEvent(new Event('input', {bubbles:true}));
		flushSync();
		select(0,'b');
		await vi.waitFor(() => expect(target.textContent).toContain('Beta project'));
		expect(target.textContent).not.toContain('Alpha project');
		expect(host.value).toBe('');
		expect(JSON.parse(api.request.mock.lastCall?.[1].body)).toEqual({revision:'r1',config:{workspace:'b'}});
	} finally { await unmount(instance); }
});

it('selects single choices on first setup without credentials, so publishing needs only a hostname', async () => {
	const panel = {
		form: {title:'Inventory', modes:{}, fields:[
			{key:'workspace', kind:'text', label:'Workspace', stage:'connection'},
			{key:'project', kind:'text', label:'Project', stage:'connection', dependsOn:'workspace'}]},
		registry:{}
	};
	const base = '/settings/plugins/org.example/inventory/controller';
	const submissions: Record<string,unknown>[] = [];
	api.request.mockReset().mockImplementation(async (url, init) => {
		if (!init) return panel;
		const body = JSON.parse(init.body);
		if (url === base && init.method === 'PUT') {
			submissions.push(body);
			return {...panel, ...body, revision:'r1'};
		}
		if (url === base + '/discovery/options' && body.revision === 'r1') {
			return {choices:{workspace:{w1:'Research'}, project:body.config.workspace === 'w1' ? {p3:'Reports'} : {}},
				message:'Choose a resource'};
		}
		throw new Error('Unexpected administration request');
	});
	const target = document.createElement('div');
	const instance = mount(PluginController, {target, props:{id:'org.example/inventory'}});
	try {
		click(target, 'Manage integration');
		await vi.waitFor(() => expect(target.textContent).toContain('Public hostname'));
		await vi.waitFor(() => expect(target.textContent).toContain('Reports'));
		expect(submissions).toEqual([{hostname:null, config:{}, targets:{}, credentials:{}, revision:''}]);
		expect([...target.querySelectorAll('select')].slice(0, 2).map(s => s.value)).toEqual(['w1', 'p3']);
		const hostname = target.querySelector<HTMLInputElement>('input[placeholder="mcp.example.com"]')!;
		hostname.value = 'inventory.example.test';
		hostname.dispatchEvent(new Event('input', {bubbles:true}));
		flushSync();
		click(target, 'Publish');
		await vi.waitFor(() => expect(submissions.at(-1)).toEqual({hostname:'inventory.example.test',
			config:{workspace:'w1',project:'p3'}, targets:{}, credentials:{}, revision:'r1'}));
	} finally { await unmount(instance); }
});

it('requires an explicit acknowledgement before removing provider sign-in', async () => {
	const panel = {
		form: {title:'Cloudflare', fields:[], modes:{bypass:'Native bearer outside Access'}},
		registry:{alpha:{name:'Alpha',path:'/s/alpha/mcp'}}, hostname:'mcp.example.test', revision:'r1',
		status:'review', message:'Exempt from Access application 42', review:'b'.repeat(64), exposure:['/s/alpha/mcp']
	};
	api.request.mockReset().mockResolvedValue(panel);
	const target = document.createElement('div');
	document.body.append(target);
	const instance = mount(PluginController, {target, props:{id:'org.example/cloudflare'}});
	try {
		click(target, 'Manage integration');
		await vi.waitFor(() => expect(target.textContent).toContain('https://mcp.example.test/s/alpha/mcp'));
		click(target, 'Approve reviewed change');
		const confirm = Array.from(target.querySelectorAll('button')).find(b => b.textContent?.trim() === 'Approve and remove sign-in')!;
		expect(target.querySelector('dialog')?.open).toBe(true);
		expect(confirm.disabled).toBe(true);
		expect(api.request).not.toHaveBeenCalledWith(expect.stringMatching(/approve$/), expect.anything());
		target.querySelector<HTMLInputElement>('dialog input[type=checkbox]')!.click();
		flushSync();
		confirm.click();
		await vi.waitFor(() => expect(api.request).toHaveBeenCalledWith('/settings/plugins/org.example/cloudflare/controller/approve',
			expect.objectContaining({body:JSON.stringify({approval:panel.review, acknowledge:true})})));
	} finally { await unmount(instance); target.remove(); }
});

it('clears the acknowledgement when a newer review arrives while confirming', async () => {
	vi.useFakeTimers({toFake:['setInterval']});
	const panel = {
		form: {title:'Cloudflare', fields:[], modes:{bypass:'Native bearer outside Access'}},
		registry:{alpha:{name:'Alpha',path:'/s/alpha/mcp'}}, hostname:'mcp.example.test', revision:'r1',
		status:'review', message:'Exempt', review:'b'.repeat(64), exposure:['/s/alpha/mcp']
	};
	api.request.mockReset().mockResolvedValue(panel);
	const target = document.createElement('div');
	document.body.append(target);
	const instance = mount(PluginController, {target, props:{id:'org.example/cloudflare'}});
	try {
		click(target, 'Manage integration');
		await vi.waitFor(() => expect(target.textContent).toContain('Exempt'));
		click(target, 'Approve reviewed change');
		const box = target.querySelector<HTMLInputElement>('dialog input[type=checkbox]')!;
		box.click();
		flushSync();
		api.request.mockResolvedValue({...panel, review:'c'.repeat(64), exposure:['/s/alpha/mcp', '/s/beta/mcp']});
		vi.advanceTimersByTime(5000);
		await vi.waitFor(() => expect(box.checked).toBe(false));
		box.click();
		flushSync();
		click(target, 'Approve and remove sign-in');
		await vi.waitFor(() => expect(api.request).toHaveBeenCalledWith('/settings/plugins/org.example/cloudflare/controller/approve',
			expect.objectContaining({body:JSON.stringify({approval:'c'.repeat(64), acknowledge:true})})));
	} finally { vi.useRealTimers(); await unmount(instance); target.remove(); }
});

it('loads choices on open for forms without dependent fields', async () => {
	const panel = {
		form: {title:'Plain', fields:[{key:'site', kind:'text', stage:'connection', label:'Site'}], modes:{token:'Token'}},
		registry:{}, hostname:'', revision:'r1', status:'pending', message:''
	};
	api.request.mockReset().mockResolvedValue(panel);
	const target = document.createElement('div');
	const instance = mount(PluginController, {target, props:{id:'org.example/plain'}});
	try {
		click(target, 'Manage integration');
		await vi.waitFor(() => expect(api.request).toHaveBeenCalledWith('/settings/plugins/org.example/plain/controller/discover',
			expect.objectContaining({method:'POST'})));
		expect(target.textContent).toContain('Refresh lists');
	} finally { await unmount(instance); }
});

it.each([['', 'mcp.example.com'], ['mcp.example.com', 'mcp-gw.example.com']])('prefills declared defaults and suggests a hostname the gateway (%s) does not use', async (gatewayHost, suggested) => {
	const panel = {
		form: {title:'Cloudflare', modes:{bearer:'Native bearer'}, hostnameOptionsFrom:'zone', fields:[
			{key:'zone', kind:'text', label:'DNS zone', stage:'connection'},
			{key:'redirects', kind:'lines', label:'Redirect URIs', stage:'policy', default:'https://claude.ai/api/mcp/auth_callback'}]},
		registry:{}, revision:'r1', config:{}, gatewayHost
	};
	api.request.mockReset().mockImplementation(async (url: string) => url.endsWith('/discovery/options')
		? {choices:{zone:{z1:'Example.com'}}, message:'Ready'} : panel);
	const target = document.createElement('div');
	const instance = mount(PluginController, {target, props:{id:'org.example/cloudflare'}});
	try {
		click(target, 'Manage integration');
		await vi.waitFor(() => expect(target.querySelector<HTMLInputElement>('input[placeholder="mcp.example.com"]')!.value).toBe(suggested));
		expect(target.querySelector('textarea')!.value).toBe('https://claude.ai/api/mcp/auth_callback');
		expect(target.querySelector('select')!.value).toBe('z1');
	} finally { await unmount(instance); }
});

it('connects through the built-in client without a token or client ID', async () => {
	const panel = {
		form: {title:'Edge', fields:[
			{key:'apiToken', kind:'secret', stage:'connection', label:'API credential'},
			{key:'account', kind:'text', stage:'connection', label:'Account'},
			{key:'zone', kind:'text', stage:'connection', label:'Zone', dependsOn:'account'},
			{key:'portalToken', kind:'secret', stage:'policy', advanced:true, label:'Portal token'}
		], modes:{token:'Scoped token'}, oauth:{label:'Connect with Edge', scopes:['a.read'], optionalScopes:['b.write'],
			client:{id:'publisher', redirect:'https://publisher.example/connect/'}}},
		registry:{}, targets:{}, config:{}, revision:'r1'
	};
	api.request.mockReset().mockImplementation(async (path: string) => {
		if (path.endsWith('/oauth/start')) throw new Error('stop before leaving the page');
		return panel;
	});
	const target = document.createElement('div');
	document.body.append(target);
	const instance = mount(PluginController,{target,props:{id:'org.example/edge'}});
	try {
		click(target, 'Manage integration');
		await vi.waitFor(() => expect(target.textContent).toContain('Connect with Edge'));
		// Everything else waits behind the button or the folded alternatives.
		expect(target.textContent).not.toContain('Portal token');
		expect(target.querySelector('input[type=password]')?.closest('details')?.open).toBe(false);
		click(target, 'Connect with Edge');
		await vi.waitFor(() => expect(api.request).toHaveBeenCalledWith('/settings/plugins/org.example/edge/controller/oauth/start',
			expect.objectContaining({body:JSON.stringify({revision:'r1', optionalScopes:['b.write']})})));
	} finally { await unmount(instance); target.remove(); }
});

it('keeps an opened section open when the panel polls', async () => {
	vi.useFakeTimers();
	const panel = () => ({
		form: {title:'Edge', fields:[{key:'extra', kind:'text', stage:'policy', advanced:true, label:'Extra'}], modes:{token:'Scoped token'},
			oauth:{label:'Connect', scopes:['a'], optionalScopes:[]}}, registry:{}, config:{}
	});
	api.request.mockReset().mockImplementation(async () => panel());
	const target = document.createElement('div');
	document.body.append(target);
	const instance = mount(PluginController,{target,props:{id:'org.example/edge'}});
	try {
		click(target, 'Manage integration');
		await vi.waitFor(() => expect(target.querySelectorAll('details')).toHaveLength(2));
		target.querySelectorAll('details').forEach(d => { expect(d.open).toBe(false); d.open = true; });
		const calls = api.request.mock.calls.length;
		await vi.advanceTimersByTimeAsync(5100);
		flushSync();
		expect(api.request.mock.calls.length).toBeGreaterThan(calls);
		expect(Array.from(target.querySelectorAll('details'), d => d.open)).toEqual([true, true]);
	} finally { await unmount(instance); target.remove(); vi.useRealTimers(); }
});

it('disconnects after a confirmation, can keep going, and starts over when it is done', async () => {
	const panel = {
		form: {title:'Sample', teardownVersion:1, fields:[], modes:{token:'Scoped token'}}, registry:{},
		hostname:'test.example', revision:'r1', status:'ready', message:'Original'
	};
	const removing = {...panel, revision:'r2', teardown:true, status:'review', message:'Delete 2 things', review:'a'.repeat(64), preview:['Delete · DNS record']};
	const gone = {form:panel.form, registry:{}};
	api.request.mockReset().mockResolvedValueOnce(panel).mockResolvedValueOnce(removing).mockResolvedValueOnce(removing).mockResolvedValue(gone);
	const target = document.createElement('div');
	const changed = vi.fn();
	const instance = mount(PluginController, {target, props:{id:'org.example/test', changed}});
	const base = '/settings/plugins/org.example/test/controller';
	try {
		click(target, 'Manage integration');
		await vi.waitFor(() => expect(target.textContent).toContain('Original'));
		click(target, 'Disconnect');
		expect(api.request).toHaveBeenCalledTimes(1);
		expect(target.textContent).toContain('approve it before anything is deleted');
		click(target, 'Disconnect');
		await vi.waitFor(() => expect(target.textContent).toContain('Delete · DNS record'));
		expect(api.request).toHaveBeenLastCalledWith(base+'/teardown', expect.objectContaining({method:'POST'}));
		expect(target.textContent).toContain('Keep connected');
		expect(changed).not.toHaveBeenCalled();
		// A save after that uses the new revision, for example to replace an expired credential.
		click(target, 'Edit setup');
		click(target, 'Save and publish');
		await vi.waitFor(() => expect(api.request).toHaveBeenCalledTimes(3));
		expect(JSON.parse(api.request.mock.lastCall![1].body).revision).toBe('r2');
		await vi.waitFor(() => expect(Array.from(target.querySelectorAll('button')).find(b => b.textContent?.trim() === 'Approve reviewed change')?.disabled).toBe(false));
		click(target, 'Approve reviewed change');
		await vi.waitFor(() => expect(target.textContent).toContain('No public hostname yet'));
		await vi.waitFor(() => expect(changed).toHaveBeenCalledOnce());
		expect(target.textContent).not.toContain('Keep connected');
	} finally { await unmount(instance); target.remove(); }
});
