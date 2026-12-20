import { flushSync, mount, unmount } from 'svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';

const nav = vi.hoisted(() => ({ goto: vi.fn() }));
vi.mock('$app/navigation', () => nav);

import ParkAnnouncement, { PARK_ANNOUNCEMENT_KEY, parkAnnouncementSeen } from './ParkAnnouncement.svelte';

let dispose: (() => void) | undefined;

afterEach(() => {
	dispose?.();
	dispose = undefined;
	document.body.innerHTML = '';
	localStorage.clear();
	vi.clearAllMocks();
});

function open(onclose = vi.fn()) {
	const target = document.createElement('div');
	document.body.append(target);
	const component = mount(ParkAnnouncement, { target, props: { onclose } });
	dispose = () => unmount(component);
	flushSync();
	return { onclose, dialog: target.querySelector('dialog')! };
}

function button(name: string) {
	return [...document.querySelectorAll('button')].find((b) => b.textContent?.trim() === name)!;
}

describe('ParkAnnouncement', () => {
	it('opens as a modal and is remembered once dismissed', () => {
		expect(parkAnnouncementSeen()).toBe(false);
		const { onclose, dialog } = open();
		expect(dialog.open).toBe(true);
		expect(dialog.textContent).toContain('--cap-add=SYS_PTRACE');

		button('Got it').click();
		flushSync();

		expect(onclose).toHaveBeenCalledOnce();
		expect(localStorage.getItem(PARK_ANNOUNCEMENT_KEY)).not.toBeNull();
		expect(parkAnnouncementSeen()).toBe(true);
		expect(nav.goto).not.toHaveBeenCalled();
	});

	it('takes the operator to the idle mode setting', () => {
		open();
		button('Open Runtime settings').click();
		flushSync();

		expect(nav.goto).toHaveBeenCalledWith('/instance/runtime#idle-mode');
		expect(parkAnnouncementSeen()).toBe(true);
	});
});
