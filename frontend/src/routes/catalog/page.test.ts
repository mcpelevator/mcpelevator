import { flushSync, mount, unmount } from 'svelte';
import { afterEach, expect, it, vi } from 'vitest';

import type { CatalogServer, CatalogSource } from '#lib/types.js';
import Catalog from './+page.svelte';

const sources: CatalogSource[] = [
	{ id: 'official', label: 'MCP Registry', install_support: 'auto', attribution_url: null },
	{ id: 'glama', label: 'Glama', install_support: 'manual', attribution_url: 'https://glama.ai' },
	{ id: 'mcptc', label: 'mcp.tc', install_support: 'auto', attribution_url: null, registry_filters: true }
];

function server(source: string, name: string, title: string, fields: Partial<CatalogServer> = {}): CatalogServer {
	return {
		source, id: name, name, title, description: '', version: null, status: 'active',
		registry_types: [], installable: false, repository_url: null, web_url: null, ...fields
	};
}

const listings = {
	official: [
		server('official', 'io.aaa/archive', 'Echo', { status: 'deprecated', installable: true, registry_types: ['npm'] }),
		server('official', 'io.bbb/demo', 'Alpha', { registry_types: ['mcpb'] }),
		server('official', 'io.zzz/current', 'Zulu', { installable: true, registry_types: ['npm'] })
	],
	glama: [
		server('glama', 'acme/bravo', 'Bravo'),
		server('glama', 'acme/alpha', 'Alpha'),
		{ ...server('glama', 'acme/zero', 'Zero'), quality_score: 0 },
		{ ...server('glama', 'acme/zulu', 'Zulu'), quality_score: 4.25 }
	]
};

let component: ReturnType<typeof mount> | undefined;

afterEach(() => {
	if (component) void unmount(component);
	document.body.replaceChildren();
	vi.unstubAllGlobals();
});

function render() {
	let nextSearchError = false;
	const requests: URL[] = [];
	vi.stubGlobal('fetch', async (path: string) => {
		const url = new URL(path, window.location.origin);
		switch (url.pathname) {
			case '/api/auth/status':
				return Response.json({});
			case '/api/catalog/sources':
				return Response.json(sources);
			case '/api/catalog/servers': {
				requests.push(url);
				if (nextSearchError) {
					nextSearchError = false;
					return Response.json({ detail: 'Directory unavailable' }, { status: 503 });
				}
				if (url.searchParams.get('source') === 'mcptc') {
					const pageTwo = url.searchParams.has('cursor');
					return Response.json({
						source: 'mcptc',
						servers: pageTwo
							? [server('mcptc', 'tc.mcp/next', 'Next server')]
							: [server('mcptc', 'tc.mcp/deleted', 'Former server', { status: 'deleted' })],
						next_cursor: pageTwo ? null : 'next+/='
					});
				}
				const source = url.searchParams.get('source') === 'glama' ? 'glama' : 'official';
				if (source === 'glama' && url.searchParams.get('cursor') === 'glama-page-2') {
					return Response.json({
						source,
						servers: [{ ...server('glama', 'acme/later', 'Later'), quality_score: 5 }],
						next_cursor: null
					});
				}
				return Response.json({
					source,
					servers: listings[source],
					next_cursor: source === 'glama' ? 'glama-page-2' : null
				});
			}
		}
		throw new Error(`Unexpected request ${path}`);
	});
	const target = document.createElement('div');
	document.body.append(target);
	component = mount(Catalog, { target });
	return {
		requests, target,
		failNextSearch: () => { nextSearchError = true; },
		titles: () => Array.from(target.querySelectorAll('h3'), (title) => title.textContent?.trim()),
		button: (selector: string, label: string) =>
			Array.from(target.querySelectorAll<HTMLButtonElement>(selector))
				.find((button) => button.textContent?.trim() === label)
	};
}

it('shows active, installable MCP Registry servers first and keeps type filtering available', async () => {
	const view = render();
	await vi.waitFor(() => expect(view.titles()).toHaveLength(3));
	expect(view.titles()).toEqual(['Zulu', 'Alpha', 'Echo']);

	view.button('[aria-label="Filter by type"] button', 'npm')?.click();
	flushSync();
	expect(view.titles()).toEqual(['Zulu', 'Echo']);
});

it('ranks Glama cards by score with name fallback and keeps load more working', async () => {
	const view = render();
	await vi.waitFor(() => expect(view.titles()).toHaveLength(3));
	view.button('[role=tab]', 'Glama')?.click();
	await vi.waitFor(() => expect(view.titles()).toHaveLength(4));
	expect(view.titles()).toEqual(['Zulu', 'Zero', 'Alpha', 'Bravo']);

	view.button('button', 'Load more')?.click();
	await vi.waitFor(() => expect(view.titles()).toEqual(['Later', 'Zulu', 'Zero', 'Alpha', 'Bravo']));
});

it('applies mcp.tc filters, keeps the applied filters on next page, and disables removed installs', async () => {
	const view = render();
	await vi.waitFor(() => expect(view.titles()).toHaveLength(3));
	expect(view.target.querySelector('details')).toBeNull();
	view.button('[role=tab]', 'mcp.tc')?.click();
	await vi.waitFor(() => expect(view.titles()).toEqual(['Former server']));
	expect(view.button('button', 'Unavailable')?.disabled).toBe(true);

	const edit = (selector: string, value: string) => {
		const input = view.target.querySelector<HTMLInputElement>(selector)!;
		input.value = value;
		input.dispatchEvent(new Event('input', { bubbles: true }));
	};
	view.target.querySelector('details')!.open = true;
	edit('details input[type=text]', '1.2.3');
	edit('input[type=datetime-local]', '2026-12-11T15:30:00');
	edit('details input[type=number]', '12');
	view.target.querySelector<HTMLInputElement>('details input[type=checkbox]')!.click();
	flushSync();
	view.button('button', 'Apply filters')?.click();
	const expected = {
		source: 'mcptc', version: '1.2.3', limit: '12', include_deleted: 'true',
		updated_since: new Date('2026-12-11T15:30:00').toISOString()
	};
	await vi.waitFor(() => expect(Object.fromEntries(view.requests.at(-1)!.searchParams)).toEqual(expected));
	await vi.waitFor(() => expect(view.titles()).toHaveLength(1));

	edit('details input[type=text]', 'unapplied-draft');
	view.button('button', 'Load more')?.click();
	await vi.waitFor(() => expect(view.titles()).toContain('Next server'));
	expect(Object.fromEntries(view.requests.at(-1)!.searchParams)).toEqual({ ...expected, cursor: 'next+/=' });

	// Even an invalid unsaved page size must not affect an ordinary search or retry.
	edit('details input[type=number]', '101');
	view.failNextSearch();
	edit('input[type=search]', 'DeepWiki');
	await vi.waitFor(() => expect(view.button('button', 'Retry')).toBeDefined());
	const keywordQuery = { ...expected, search: 'DeepWiki' };
	expect(Object.fromEntries(view.requests.at(-1)!.searchParams)).toEqual(keywordQuery);
	view.button('button', 'Retry')?.click();
	await vi.waitFor(() => expect(view.titles()).toEqual(['Former server']));
	expect(Object.fromEntries(view.requests.at(-1)!.searchParams)).toEqual(keywordQuery);

	view.button('button', 'Reset filters')?.click();
	await vi.waitFor(() => expect(Object.fromEntries(view.requests.at(-1)!.searchParams)).toEqual({
		source: 'mcptc', limit: '30', search: 'DeepWiki'
	}));
	view.button('[role=tab]', 'MCP Registry')?.click();
	await vi.waitFor(() => expect(Object.fromEntries(view.requests.at(-1)!.searchParams)).toEqual({
		source: 'official', search: 'DeepWiki'
	}));
});
