import { mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import Detail from './+page.svelte';

vi.mock('$app/state', () => ({
	page: { params: { id: 'alpha' }, url: new URL('http://localhost/server/alpha') }
}));
vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

afterEach(() => vi.unstubAllGlobals());

async function renderDetail(server: Record<string, unknown>) {
	vi.stubGlobal('fetch', async (path: string) => {
		if (path === '/api/servers/alpha') return Response.json({
			id: 'alpha', name: 'Library', slug: 'library', runner: 'npx', args: [], env: {},
			urls: {}, transports: {}, tools: [], ...server
		});
		if (path === '/api/auth/status') return Response.json({});
		return new Response(null, { status: 404 });
	});
	const target = document.createElement('div');
	const detail = mount(Detail, { target });
	await vi.waitFor(() => expect(target.querySelector('h1')?.textContent).toContain('Library'));
	return { target, dispose: () => unmount(detail) };
}

it('shows the memory and process count of a running server beside its slug', async () => {
	const { target, dispose } = await renderDetail({
		state: 'running', enabled: true, pid: 49, port: 20015, rss_bytes: 450_330_624, processes: 4
	});
	try {
		const figures = [...target.querySelectorAll('span[title]')].find((el) =>
			el.textContent?.includes('MiB')
		);
		expect(figures?.textContent).toContain('429 MiB · 4 processes');
		expect(figures?.getAttribute('title')).toContain('Resident memory');
	} finally {
		await dispose();
	}
});

it('shows no figures while the server is stopped', async () => {
	const { target, dispose } = await renderDetail({
		state: 'stopped', enabled: false, rss_bytes: null, processes: null
	});
	try {
		expect(target.textContent).not.toContain('MiB');
		expect(target.querySelector('span[title^="Resident memory"]')).toBeNull();
	} finally {
		await dispose();
	}
});
