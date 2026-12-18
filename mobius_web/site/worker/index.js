// ASSETS and PUBLIC_KEY are injected by build.mjs. One expiring address only.
const file = 'dashboard-current-v1.json';
const enc = new TextEncoder();
const headers = {
  'Cache-Control': 'private, no-store, max-age=0',
  'Referrer-Policy': 'no-referrer',
  'X-Content-Type-Options': 'nosniff',
  'X-Robots-Tag': 'noindex, nofollow'
};

function reply(value, status = 200) {
  return Response.json(value, {
    status,
    headers
  });
}
const unavailable = () => reply({
  ok: false
}, 404);
async function fingerprint(value) {
  const digest = await crypto.subtle.digest('SHA-256', enc.encode(value));
  return Array.from(new Uint8Array(digest), n => n.toString(16).padStart(2, '0')).join('');
}
async function network(req) {
  // Scope by *public egress*, never the private server IP. A campus can route
  // different Wi-Fi subnets through different gateways in its egress pool.
  // Only use edge metadata; never use a visitor-supplied forwarded address.
  const asn = Number(req.cf?.asn);
  const provider = Number.isSafeInteger(asn) && asn > 0 ? 'as:' + asn : null;
  const ip = req.headers.get('CF-Connecting-IP') || '';
  const octets = ip.split('.');
  const v4 = octets.length === 4 && octets.every(s => /^(0|[1-9]\d{0,2})$/.test(s) && Number(s) <=
    255);
  const v6 = ip.includes(':') && /^[\da-f:]{2,39}$/i.test(ip);
  if (!provider && !v4 && !v6) return null;
  const scope = provider || await fingerprint('lan-scope-v1|' + ip);
  const pool = v4 ? await fingerprint('lan-egress-v4-24|' + octets.slice(0, 3).join('.')) : null;
  return {
    scope,
    pool
  };
}
async function verify(record, now, maxAge) {
  if (!record || typeof record.payload !== 'string' || typeof record.signature !== 'string' ||
    record.payload.length > 64 || !/^[a-zA-Z0-9+/]{86}==$/.test(record.signature)) return null;
  const match = /^bean-lan-v1\|((?:\d{1,3}\.){3}\d{1,3})\|([0-9]{10})$/.exec(record.payload);
  if (!match) return null;
  const ip = match[1],
    stamp = Number(match[2]);
  const octets = ip.split('.').map(Number);
  const [a, b] = octets;
  if (octets.join('.') !== ip || octets.some(n => n > 255) ||
    !(a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168)) ||
    now - stamp >= maxAge || stamp - now > 30) return null;
  const pub = await crypto.subtle.importKey('raw',
    Uint8Array.from(PUBLIC_KEY.match(/../g), h => parseInt(h, 16)), 'Ed25519', false, ['verify']);
  const sig = Uint8Array.from(atob(record.signature), c => c.charCodeAt(0));
  if (!await crypto.subtle.verify('Ed25519', pub, sig, enc.encode(record.payload))) return null;
  return {
    ip,
    stamp
  };
}
// POST는 서명한 주소 한 건을 저장하고, GET은 접근 대역과 5분 유효기간을 확인한다.
async function address(req, env) {
  const now = Math.floor(Date.now() / 1000);
  if (!env.BUCKET) return reply({
    ok: false
  }, 503);
  const visitor = await network(req);
  if (!visitor) return reply({
    ok: false
  }, 412);
  if (req.method === 'POST') {
    if (!/^application\/json(?:;|$)/i.test(req.headers.get('content-type') || '') ||
      Number(req.headers.get('content-length')) > 512) return reply({
      ok: false
    }, 400);
    const raw = await req.text();
    if (raw.length > 512) return reply({
      ok: false
    }, 400);
    let input;
    try {
      input = JSON.parse(raw);
    } catch {
      return reply({
        ok: false
      }, 400);
    }
    const parsed = await verify(input, now, 60);
    if (!parsed) return reply({
      ok: false
    }, 403);
    const previous = await env.BUCKET.get(file);
    if (previous && (await previous.json()).stamp >= parsed.stamp) return reply({
      ok: false
    }, 409);
    const saved = await env.BUCKET.put(file, JSON.stringify({
      ...visitor,
      stamp: parsed.stamp,
      payload: input.payload,
      signature: input.signature
    }), {
      onlyIf: previous ? {
        etagMatches: previous.etag
      } : {
        etagDoesNotMatch: '*'
      }
    });
    return saved === null ? reply({
      ok: false
    }, 409) : reply({
      ok: true
    });
  }
  if (req.method !== 'GET') return reply({
    ok: false
  }, 405);
  const object = await env.BUCKET.get(file);
  if (!object) return unavailable();
  const record = await object.json();
  const sameScope = record.scope === visitor.scope;
  const samePool = !!visitor.pool && record.pool === visitor.pool;
  if (!sameScope && !samePool) return unavailable();
  const fresh = await verify(record, now, 300);
  if (fresh && !sameScope && samePool) console.info('dashboard.lookup.shared-egress');
  return fresh ? reply({
    ip: fresh.ip
  }) : unavailable();
}
export default {
  async fetch(req, env) {
    const path = new URL(req.url).pathname;
    if (path === '/api/lan') {
      try {
        return await address(req, env);
      } catch {
        return reply({
          ok: false
        }, 503);
      }
    }
    const asset = ASSETS[path === '/' ? '/index.html' : path];
    if (!Array.isArray(asset) || !['GET', 'HEAD'].includes(req.method)) return unavailable();
    return new Response(req.method === 'HEAD' ? null : asset[1], {
      headers: {
        ...headers,
        'Content-Type': asset[0] + '; charset=utf-8'
      }
    });
  }
};
