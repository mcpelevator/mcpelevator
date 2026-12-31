<script lang="ts">
	import { forgetSetup, type PluginReview } from '#lib/plugins.js';

	let { row, busy, update }: { row: PluginReview; busy: boolean; update: (action: () => Promise<void>) => Promise<void> } = $props();
	let erasing = $state(false);
	const button = 'rounded border border-[var(--color-line)] px-3 py-1.5 disabled:opacity-50';
</script>

{#if row.enabled}
	<p class="text-[var(--color-ink-muted)]">To uninstall, disconnect the integration first. That removes what it published. Disabling only closes its public addresses.</p>
{:else}
	<p class="text-[var(--color-ink-muted)]">Its setup is still saved, and what it published is still at the provider. Enable it and disconnect to clean that up, or erase the setup and leave it there.</p>
	{#if erasing}
		<p>Erase the saved sign-in and setup? The plugin forgets what it created, so you'd have to delete it at the provider by hand.</p>
		<button class={button} disabled={busy} onclick={() => update(() => forgetSetup(row))}>Confirm erase</button>
		<button class={button} onclick={() => erasing = false}>Cancel</button>
	{:else}
		<button class={button} disabled={busy} onclick={() => erasing = true}>Erase saved setup</button>
	{/if}
{/if}
