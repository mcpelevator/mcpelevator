// @ts-nocheck: published as is, so it stays plain JavaScript.
// Cloudflare returns every "Connect with Cloudflare" sign-in here, because it only
// accepts callbacks registered in advance and each gateway has its own address.
// The answer arrives in the URL fragment, which browsers never send to a server.
// The code is useless without the PKCE verifier, which stays on the gateway.

// Keep in step with PRIVATE in backend/app/plugins/controller_oauth.py.
const LOCAL = /^(localhost|127(\.\d+){3}|10(\.\d+){3}|192\.168(\.\d+){2}|172\.(1[6-9]|2\d|3[01])(\.\d+){2}|\[::1\]|\[f[cd][0-9a-f]{2}:[0-9a-f:]*\])$/;

export function destination(fragment) {
	const answer = new URLSearchParams(fragment.replace(/^#/, ''));
	const [state, target, extra] = (answer.get('state') ?? '').split('.');
	if (!/^[A-Za-z0-9_-]{32,128}$/.test(state) || !target || extra !== undefined) return null;
	let url, origin;
	try {
		origin = atob(target.replace(/-/g, '+').replace(/_/g, '/'));
		url = new URL(origin);
	} catch {
		return null;
	}
	// Only a bare origin, so nothing in the state can pick a path or hide the host.
	if (url.origin !== origin) return null;
	if (url.protocol !== 'https:' && !(url.protocol === 'http:' && LOCAL.test(url.hostname))) return null;
	const result = new URLSearchParams({ state });
	for (const key of ['code', 'iss', 'error']) if (answer.has(key)) result.set(key, answer.get(key));
	return { origin, declined: !answer.has('code'), href: origin + '/settings/plugin-oauth#' + result };
}

const go = globalThis.document?.getElementById('go');
if (go) {
	const found = window.top === window.self ? destination(window.location.hash) : null;
	// Keep the code out of history and out of anything copied from the address bar.
	window.history.replaceState(null, '', window.location.pathname);
	const show = id => { document.getElementById(id).hidden = false; };
	document.getElementById('loading').hidden = true;
	if (!found) show('invalid');
	else {
		document.getElementById('gateway').textContent = found.origin;
		if (found.declined) document.getElementById('question').textContent = 'Cloudflare access was not granted. Return to your gateway?';
		show('confirm');
		go.addEventListener('click', () => window.location.replace(found.href));
	}
}
