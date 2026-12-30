import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';
import { goto } from '$app/navigation';
import type { CatalogDetail, CatalogServer } from '#lib/types.js';
import Catalog from './+page.svelte';
import InstallReview from './install/+page.svelte';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

let components: ReturnType<typeof mount>[] = [];
afterEach(() => {
	for (const component of components) void unmount(component);
	components = [];
	document.body.replaceChildren();
	vi.unstubAllGlobals();
	vi.clearAllMocks();
});

it.each([false, true])('shows the selected deprecated version in the install review (remote only: %s)', async (remoteOnly) => {
	const name = 'io.example/status-fixture';
	const card: CatalogServer = {
		source: 'official', id: name, name, title: 'Fixture', description: '',
		version: '2.0.0', status: 'active', registry_types: [remoteOnly ? 'remote' : 'npm'],
		installable: true, repository_url: null, web_url: null
	};
	const note = 'Version 1.10.0 is deprecated in the registry. Review the version history for an active alternative before choosing to install.';
	const detail: CatalogDetail = {
		source: 'official', manual_install: false, notes: [note],
		server: { ...card, version: '1.10.0', status: 'deprecated' },
		drafts: remoteOnly ? [] : [{
			package_index: 0, registry_type: 'npm', identifier: 'inert-fixture', version: '1.10.0',
			runner: 'npx', command: 'npx', args: ['-y', 'inert-fixture@1.10.0'], env: {},
			installable: true, reason: null, warnings: [], repo_url: '', repo_ref: '', post_clone_script: ''
		}],
		remotes: remoteOnly ? [{
			type: 'streamable-http', url: 'https://example.invalid/1.10.0', headers: {}, warnings: []
		}] : []
	};
	const fetch = vi.fn(async (path: string) => {
		const url = new URL(path, window.location.origin);
		switch (url.pathname) {
			case '/api/auth/status': return Response.json({ enforced: false, user: { role: 'admin', local_runners: true } });
			case '/api/settings': return Response.json({});
			case '/api/catalog/sources': return Response.json([{ id: 'official', label: 'MCP Registry', install_support: 'auto', attribution_url: null }]);
			case '/api/catalog/servers': return Response.json({ source: 'official', servers: [card], next_cursor: null });
			case '/api/catalog/server/versions': return Response.json({ versions: ['2.0.0', '1.10.0', '1.2.0'] });
			case '/api/catalog/server':
				if (url.searchParams.get('version') !== '1.10.0') throw new Error('Unexpected version');
				return Response.json(detail);
			default: throw new Error(`Unexpected request ${path}`);
		}
	});
	vi.stubGlobal('fetch', fetch);
	const browser = document.createElement('div');
	document.body.append(browser);
	components.push(mount(Catalog, { target: browser }));
	await vi.waitFor(() => expect(browser.querySelector('select')).not.toBeNull());
	const picker = browser.querySelector('select')!;
	picker.dispatchEvent(new Event('focus'));
	await vi.waitFor(() => expect(picker.options).toHaveLength(3));
	picker.value = '1.10.0';
	picker.dispatchEvent(new Event('change', { bubbles: true }));
	flushSync();
	Array.from(browser.querySelectorAll('button')).find((b) => b.textContent?.trim() === 'Install')!.click();
	await vi.waitFor(() => expect(goto).toHaveBeenCalledWith('/catalog/install'));

	const review = document.createElement('div');
	document.body.append(review);
	components.push(mount(InstallReview, { target: review }));
	await vi.waitFor(() => expect(review.textContent).toContain(note));
	const form = review.querySelector('form')!;
	const warning = Array.from(review.querySelectorAll('p')).find((p) => p.textContent === note)!;
	expect(warning.compareDocumentPosition(form) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
	expect(review.textContent).toContain('Install server');
	expect(Array.from(form.querySelectorAll('input, textarea'), (input) => (input as HTMLInputElement).value).join(' ')).toContain(
		remoteOnly ? 'https://example.invalid/1.10.0' : 'inert-fixture@1.10.0'
	);
	// Review only: no server is created or started by this test.
	expect(fetch.mock.calls.some(([path]) => new URL(path, window.location.origin).pathname === '/api/servers')).toBe(false);
});
