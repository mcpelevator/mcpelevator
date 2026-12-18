// Menu entries that enabled controller plugins contribute (ui.menu@1). The host owns every
// action: a plugin can only open its own integration panel, run sync or preview, or link out
// over https. Loaded for admins alongside the shell summary.
import { request } from '#lib/api.js';

export type PluginMenu = {
	plugin: string; title: string; status: string; id: string;
	menu: 'navigation' | 'server.actions' | 'palette'; label: string; order: number;
	open?: string; run?: 'sync' | 'preview'; href?: string;
};

/** A controller status as a label and a state color, shared by the panel and the menus. */
export const CONTROLLER_STATUS: Record<string, [string, string]> = {
	ready: ['Ready', 'var(--color-state-running)'],
	progress: ['Working', 'var(--color-state-starting)'],
	discovered: ['Discovered', 'var(--color-state-starting)'],
	pending: ['Pending', 'var(--color-state-starting)'],
	review: ['Needs review', 'var(--color-state-idle)'],
	retry: ['Retrying', 'var(--color-state-unhealthy)'],
	blocked: ['Blocked', 'var(--color-state-failed)']
};
/** Statuses worth a badge in a menu: the administrator has something to do. */
export const ATTENTION = new Set(['review', 'blocked', 'retry']);

export const pluginMenus = $state({ items: [] as PluginMenu[] });

export async function loadPluginMenus() {
	try {
		const items = await request<PluginMenu[]>('/settings/plugins/menus');
		pluginMenus.items = Array.isArray(items) ? items : [];
	} catch {
		pluginMenus.items = [];
	}
}

export function clearPluginMenus() {
	pluginMenus.items = [];
}

/** Keep badges current while a panel is open, without another request. */
export function noteStatus(plugin: string, status = '') {
	for (const item of pluginMenus.items) if (item.plugin === plugin) item.status = status;
}

export const menusFor = (menu: PluginMenu['menu']) => pluginMenus.items.filter(item => item.menu === menu);

/** Where an entry leads; `server` focuses that server's row on the Endpoints tab. */
export function menuHref(item: PluginMenu, server?: string) {
	if (item.href) return item.href;
	const query = new URLSearchParams({ integration: item.plugin });
	if (item.open) query.set('stage', item.open);
	if (server) query.set('target', server);
	return '/instance/plugins?' + query;
}

export async function runMenu(item: PluginMenu) {
	const result = await request<{ status?: string; message?: string }>(
		'/settings/plugins/' + item.plugin + '/controller/' + item.run,
		{ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
	noteStatus(item.plugin, result?.status);
	return result;
}
