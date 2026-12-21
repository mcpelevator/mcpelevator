import { describe, expect, it } from 'vitest';

import {
	formatMemory,
	formatProcesses,
	noResourcesReason,
	resourcesNote,
	serverResources
} from './resources';

describe('formatMemory', () => {
	it.each([
		[0, '0 B'],
		[512, '512 B'],
		[1536, '1.5 KiB'],
		[150_212_608, '143 MiB'],
		[450_330_624, '429 MiB'],
		[50 * 1024 * 1024 + 300_000, '50.3 MiB'],
		[1.25 * 1024 ** 3, '1.3 GiB']
	])('%i bytes reads %s', (bytes, text) => {
		expect(formatMemory(bytes)).toBe(text);
	});

	it('carries a value that rounds up to 1024 into the next unit', () => {
		expect(formatMemory(1024 * 1024 * 1024 - 100_000)).toBe('1.0 GiB');
	});
});

describe('formatProcesses', () => {
	it('counts one process in the singular', () => {
		expect(formatProcesses(1)).toBe('1 process');
		expect(formatProcesses(4)).toBe('4 processes');
	});
});

describe('serverResources', () => {
	it('formats both figures when the bridge was measured', () => {
		expect(serverResources({ rss_bytes: 450_330_624, processes: 4 })).toEqual({
			memory: '429 MiB',
			processes: '4 processes',
			parked: false
		});
	});

	it('shows nothing when either figure is missing', () => {
		expect(serverResources({ rss_bytes: null, processes: null })).toBeNull();
		// Parked: the dump on disk stands in for the frozen processes' ~0 B.
		expect(
			serverResources({ rss_bytes: 0, processes: 1, parked: true, parked_bytes: 1_288_490_189 })
		).toEqual({ memory: '1.2 GiB on disk', processes: '1 process', parked: true });
		expect(serverResources({})).toBeNull();
		expect(serverResources({ rss_bytes: 1024, processes: null })).toBeNull();
	});
});

describe('noResourcesReason', () => {
	it('says a server without a live bridge is not running', () => {
		for (const state of ['stopped', 'idle', 'failed', 'starting', 'stopping'] as const) {
			expect(noResourcesReason({ state })).toBe('Not running');
		}
	});

	it('says a live server was not measured, as on a host without /proc', () => {
		expect(noResourcesReason({ state: 'running' })).toBe('Not measured on this host');
	});
});

describe('resourcesNote', () => {
	it('explains that only the docker client is counted for a docker server', () => {
		expect(resourcesNote('docker')).toContain('docker run client');
		expect(resourcesNote('npx')).not.toContain('docker');
	});
});
