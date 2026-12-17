import type { Runner, ServerState, ServerSummary } from './types';

const UNITS = ['B', 'KiB', 'MiB', 'GiB', 'TiB'] as const;

/** Resident memory in binary units, as `docker stats` counts it: whole numbers from
 * 100 up, one decimal below (`429 MiB`, `1.2 GiB`). */
export function formatMemory(bytes: number): string {
	let value = Math.max(0, bytes);
	let unit = 0;
	while (value >= 1024 && unit < UNITS.length - 1) {
		value /= 1024;
		unit += 1;
	}
	let text = value.toFixed(unit === 0 || value >= 100 ? 0 : 1);
	// Rounding can carry up to the next unit: 1023.7 MiB would read "1024 MiB".
	if (Number(text) >= 1024 && unit < UNITS.length - 1) {
		unit += 1;
		text = (value / 1024).toFixed(1);
	}
	return `${text} ${UNITS[unit]}`;
}

export function formatProcesses(count: number): string {
	return `${count} process${count === 1 ? '' : 'es'}`;
}

/** A server's measured footprint, or null when nothing was measured: no live bridge,
 * a host without /proc, or a summary from a route that doesn't measure. */
export function serverResources(
	server: Pick<ServerSummary, 'rss_bytes' | 'processes'>
): { memory: string; processes: string } | null {
	if (typeof server.rss_bytes !== 'number' || typeof server.processes !== 'number') return null;
	return { memory: formatMemory(server.rss_bytes), processes: formatProcesses(server.processes) };
}

/** The states in which a server has no live bridge to measure. */
const NOT_RUNNING: ReadonlySet<ServerState> = new Set([
	'stopped',
	'stopping',
	'starting',
	'idle',
	'failed'
]);

/** Why a server shows no figures, for the dash's accessible name and tooltip. */
export function noResourcesReason(server: Pick<ServerSummary, 'state'>): string {
	return NOT_RUNNING.has(server.state) ? 'Not running' : 'Not measured on this host';
}

/** What the figures count, for their tooltip. */
export function resourcesNote(runner: Runner): string {
	const base =
		'Resident memory of the bridge and every process under it. Pages shared between processes count once per process, so this can be more than stopping the server frees.';
	return runner === 'docker'
		? `${base} The container runs under the Docker daemon, so only its docker run client is counted.`
		: base;
}
