import { expect, it } from 'vitest';
import { destination } from '../../../site/connect/cloudflare/relay.js';

const nonce = 'n'.repeat(43);
const wrap = (origin: string) => '#code=c&iss=https%3A%2F%2Fdash.cloudflare.com&state=' + nonce + '.' +
	btoa(origin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');

it.each(['https://admin.example', 'http://localhost:8080', 'http://192.168.1.5:9090', 'http://172.16.0.2', 'http://[fd00::5]:9090'])
('returns the answer to %s without the address', origin => {
	const found = destination(wrap(origin));
	expect(found!.origin).toBe(origin);
	const url = new URL(found!.href);
	expect(url.origin + url.pathname).toBe(origin + '/settings/plugin-oauth');
	expect(Object.fromEntries(new URLSearchParams(url.hash.slice(1)))).toEqual({state: nonce, code: 'c', iss: 'https://dash.cloudflare.com'});
});

it.each(['http://admin.example', 'http://172.32.0.1', 'http://10.0.0.1.evil.example', 'https://good.example@evil.example',
	'https://admin.example/path', 'https://admin.example/', 'javascript:alert(1)', 'not a url'])
('refuses %s', origin => expect(destination(wrap(origin))).toBeNull());

it('refuses a missing or malformed state', () => {
	for (const fragment of ['', '#code=c', '#code=c&state=' + nonce, '#code=c&state=short.aHR0cHM6Ly9h', wrap('https://a.example') + '.x']) {
		expect(destination(fragment)).toBeNull();
	}
});

it('passes a refusal back without a code', () => {
	const found = destination(wrap('https://admin.example').replace('code=c', 'error=access_denied'));
	expect(found!.declined).toBe(true);
	expect(found!.href).toContain('error=access_denied');
});
