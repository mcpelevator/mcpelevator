import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import { page } from '../routes/login/fakePage.svelte';
import ShellNavigation from './components/ShellNavigation.svelte';
import PluginController from './components/PluginController.svelte';
import { menuHref, pluginMenus, type PluginMenu } from './pluginMenus.svelte.js';

vi.mock('$app/state', async () => ({ page: (await import('../routes/login/fakePage.svelte')).page }));
const api = vi.hoisted(() => ({ request: vi.fn(), errorMessage: String }));
vi.mock('#lib/api.js', () => api);

const entry = (fields: Partial<PluginMenu>): PluginMenu => ({
	plugin: 'org.example/cloudflare', title: 'Cloudflare', status: 'ready', id: 'nav',
	menu: 'navigation', label: 'Cloudflare', order: 0, open: 'status', ...fields
});
let target: HTMLElement;
let instance: ReturnType<typeof mount> | undefined;
afterEach(async () => {
	if (instance) await unmount(instance);
	instance = undefined;
	target?.remove();
	pluginMenus.items = [];
});

it('links menu entries to the integration panel and flags work for the administrator', () => {
	expect(menuHref(entry({ open: 'targets' }), 'srv 1'))
		.toBe('/instance/plugins?integration=org.example%2Fcloudflare&stage=targets&target=srv+1');
	expect(menuHref(entry({ open: undefined, href: 'https://one.dash.cloudflare.com/' }))).toBe('https://one.dash.cloudflare.com/');
	pluginMenus.items = [entry({ status: 'review' }), entry({ id: 'docs', label: 'Zero Trust', open: undefined, href: 'https://one.dash.cloudflare.com/' })];
	page.url = new URL('http://localhost/');
	target = document.createElement('div');
	instance = mount(ShellNavigation, { target, props: { admin: true, sso: false } });
	const links = [...target.querySelectorAll('a')];
	const panel = links.find(a => a.textContent?.includes('Cloudflare'))!;
	expect(panel.getAttribute('href')).toBe('/instance/plugins?integration=org.example%2Fcloudflare&stage=status');
	expect(panel.textContent).toContain('Needs review');
	const external = links.find(a => a.textContent?.includes('Zero Trust'))!;
	expect(external.target).toBe('_blank');
	expect(external.rel).toBe('noopener noreferrer');
});

it('opens at the requested tab and focuses the requested server', async () => {
	api.request.mockReset().mockResolvedValue({
		form: { title: 'Cloudflare', fields: [], modes: { bypass: 'Native bearer outside Access' } },
		registry: { a: { name: 'Alpha', path: '/s/alpha/mcp' }, b: { name: 'Beta', path: '/s/beta/mcp' } },
		hostname: 'mcp.example.test', revision: 'r1', status: 'blocked', message: 'Blocked'
	});
	pluginMenus.items = [entry({})];
	page.url = new URL('http://localhost/instance/plugins');
	target = document.createElement('div');
	document.body.append(target);
	instance = mount(PluginController, { target, props: { id: 'org.example/cloudflare' } });
	expect(target.textContent).toContain('Manage integration');
	page.url = new URL('http://localhost/instance/plugins?integration=org.example%2Fcloudflare&stage=targets&target=b');
	flushSync();
	await vi.waitFor(() => expect(document.activeElement?.id).toBe('mode-org.example/cloudflare-b'));
	expect(target.querySelector('[aria-current=step]')?.textContent).toBe('Endpoints');
	expect(pluginMenus.items[0].status).toBe('blocked');
});
