<script lang="ts" module>
	// One-time "what's new" for the park idle mode (2.2.0). Seen once per browser: any way
	// out of the dialog (a button, Escape, the backdrop) records it, so it never returns.
	export const PARK_ANNOUNCEMENT_KEY = 'mcpelevator.announcement.park-idle-mode';

	export function parkAnnouncementSeen(): boolean {
		try { return localStorage.getItem(PARK_ANNOUNCEMENT_KEY) !== null; } catch { return true; }
	}
</script>

<script lang="ts">
	import { goto } from '$app/navigation';

	let { onclose }: { onclose?: () => void } = $props();

	let dialogEl = $state<HTMLDialogElement>();
	let openSettings = false;

	function remember() {
		try { localStorage.setItem(PARK_ANNOUNCEMENT_KEY, new Date().toISOString()); } catch { /* Session only. */ }
	}

	function dismiss(toSettings = false) {
		openSettings = toSettings;
		if (dialogEl?.open) dialogEl.close();
		else closed();
	}

	function closed() {
		remember();
		onclose?.();
		if (openSettings) void goto('/instance/runtime#idle-mode');
	}

	$effect(() => {
		if (dialogEl && !dialogEl.open) dialogEl.showModal();
	});
</script>

<dialog
	bind:this={dialogEl}
	aria-labelledby="park-announcement-title"
	onclose={closed}
	onclick={(e) => { if (e.target === dialogEl) dismiss(); }}
	class="m-auto w-full max-w-lg bg-transparent p-0 text-[var(--color-ink)] backdrop:bg-scrim"
>
	<div class="flex w-full flex-col gap-4 rounded-[var(--radius-card)] border border-[var(--color-line-strong)] bg-[var(--color-elevated)] p-5 text-sm leading-relaxed">
		<div>
			<p class="text-[11px] font-semibold uppercase tracking-wide text-[var(--color-accent)]">New in 2.2</p>
			<h2 id="park-announcement-title" class="mt-1 text-base font-semibold">Park idle servers instead of stopping them</h2>
		</div>
		<p class="text-[var(--color-ink-muted)]">
			Until now an idle server was stopped, and its next request started it from scratch. With
			<strong class="text-[var(--color-ink)]">Park in memory</strong>, mcpelevator freezes the idle server
			in place, writes its memory to disk and frees the RAM. The next request brings the same
			processes back, usually in well under a second, with everything they kept in memory.
		</p>
		<div>
			<h3 class="font-semibold">Turn it on</h3>
			<ol class="mt-1 list-decimal space-y-1 pl-5 text-[var(--color-ink-muted)]">
				<li>Give servers an idle timeout in <strong class="text-[var(--color-ink)]">Instance → Runtime → Idle shutdown</strong> (or per server in its form). At 0, nothing goes idle, so nothing parks.</li>
				<li>Set <strong class="text-[var(--color-ink)]">Idle mode</strong> to <strong class="text-[var(--color-ink)]">Park in memory</strong> and save. A server can also pick its own mode in its form.</li>
				<li>If servers run as another user (<code class="font-mono text-xs">MCPE_CHILD_UID</code>), add <code class="font-mono text-xs">--cap-add=SYS_PTRACE</code> to the container (on Unraid: Extra Parameters) and recreate it.</li>
			</ol>
		</div>
		<div>
			<h3 class="font-semibold">Good to know</h3>
			<ul class="mt-1 list-disc space-y-1 pl-5 text-[var(--color-ink-muted)]">
				<li>Parking needs an x86-64 host. Wherever it can't run, servers stop as before, and the container log says why once.</li>
				<li>A parked server's memory lives in <code class="font-mono text-xs">&lt;data&gt;/parked/</code> until it wakes, so keep the data folder on fast storage.</li>
				<li>Parked servers don't survive a container restart or update; they start fresh.</li>
			</ul>
		</div>
		<div class="flex items-center justify-end gap-2">
			<button
				type="button"
				onclick={() => dismiss()}
				class="rounded-md border border-[var(--color-line)] px-3 py-1.5 text-xs font-medium text-[var(--color-ink-muted)] transition hover:text-[var(--color-ink)]"
			>
				Got it
			</button>
			<button
				type="button"
				onclick={() => dismiss(true)}
				class="rounded-md bg-[var(--color-accent)] px-3 py-1.5 text-xs font-semibold text-[var(--color-accent-ink)] transition hover:opacity-90"
			>
				Open Runtime settings
			</button>
		</div>
	</div>
</dialog>
