// Offline Worker contract. Use Node's built-in Request and WebCrypto, never a live endpoint.
import assert from 'node:assert/strict';
import {
  webcrypto
} from 'node:crypto';
import {
  readFile
} from 'node:fs/promises';
const url = 'https://bean-farm.example.invalid/api/lan';
const first = '192.168.45.23',
  second = '10.11.12.13';
let step = 'load Worker';
let passed = 0;
let outbound = 0;
globalThis.fetch = async () => {
  outbound++;
  throw new Error('External requests are disabled');
};
async function main() {
  const {
    subtle
  } = webcrypto;
  const pair = await subtle.generateKey({
    name: 'Ed25519'
  }, true, ['sign', 'verify']);
  const publicHex = Buffer.from(await subtle.exportKey('raw', pair.publicKey)).toString('hex');
  // 배포 합본 없이 원본 Worker에 시험용 일회성 공개키를 주입한다.
  const source = await readFile(new URL('./worker/index.js', import.meta.url), 'utf8');
  const module = 'const ASSETS={}; const PUBLIC_KEY=' + JSON.stringify(publicHex) + ';\n' + source;
  const worker = (await import('data:text/javascript;base64,' + Buffer.from(module).toString(
    'base64'))).default;
  assert.equal(typeof worker?.fetch, 'function');
  const storage = new Map();
  let revision = 0;
  const env = {
    BUCKET: {
      async get(key) {
        if (!storage.has(key)) return null;
        const {
          etag,
          json
        } = storage.get(key);
        return {
          etag,
          async json() {
            return JSON.parse(json);
          }
        };
      },
      async put(key, value, {
        onlyIf
      } = {}) {
        assert.equal(typeof value, 'string');
        JSON.parse(value);
        if (onlyIf?.etagDoesNotMatch === '*' && storage.has(key)) return null;
        if (onlyIf?.etagMatches && storage.get(key)?.etag !== onlyIf.etagMatches) return null;
        const etag = String(++revision);
        storage.set(key, {
          etag,
          json: value
        });
        return {
          etag
        };
      },
    }
  };
  async function signed(ip, timestamp) {
    const payload = 'bean-lan-v1|' + ip + '|' + timestamp;
    const bytes = await subtle.sign('Ed25519', pair.privateKey, Buffer.from(payload, 'ascii'));
    return {
      payload,
      signature: Buffer.from(bytes).toString('base64')
    };
  }
  async function call(body, network) {
    const req = new Request(url, body === undefined ? {
      method: 'GET'
    } : {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json'
      },
      body: JSON.stringify(body),
    });
    if (typeof network === 'number') {
      Object.defineProperty(req, 'cf', {
        value: {
          asn: network
        }
      });
    } else if (network?.ip) {
      req.headers.set('CF-Connecting-IP', network.ip);
    }
    const pending = [];
    const response = await worker.fetch(req, env, {
      waitUntil(p) {
        pending.push(p);
      }
    });
    await Promise.all(pending);
    assert.ok(response instanceof Response, 'No Worker Response');
    assert.equal(outbound, 0);
    return response;
  }
  async function check(label, body, network, expected) {
    step = label;
    const snapshot = new Map(storage);
    const beforeRevision = revision;
    const response = await call(body, network);
    if (expected === null) {
      assert.notEqual(response.status, 200, 'Unexpected acceptance');
      assert.ok(response.status < 500, 'Unexpected Worker failure');
      assert.deepEqual(storage, snapshot, 'Rejected request changed storage');
      assert.equal(revision, beforeRevision, 'Rejected request wrote to storage');
      if (body === undefined) {
        const text = await response.text();
        assert.ok(!text.includes(first) && !text.includes(second), 'LAN IP leaked');
      }
    } else {
      assert.equal(response.status, 200);
      assert.deepEqual(await response.json(), expected);
    }
    console.log('PASS', label, response.status);
    passed++;
  }
  const now = Math.floor(Date.now() / 1000);
  // Use fresh storage for clock checks so an earlier timestamp cannot merely fail as a replay.
  await check('expired six minutes', await signed(first, now - 360), 111, null);
  await check('future timestamp', await signed(first, now + 360), 111, null);
  await check('outside RFC1918', await signed('203.0.113.7', now - 5), 111, null);
  const old = await signed(first, now - 4);
  await check('tampered payload', {
    ...old,
    payload: old.payload.replace(first, second)
  }, 111, null);
  await check('valid registration', old, 111, {
    ok: true
  });
  assert.ok(storage.size > 0, 'Expected persisted address');
  await check('same ASN lookup', undefined, 111, {
    ip: first
  });
  await check('other ASN lookup', undefined, 222, null);
  await check('identical replay', old, 111, null);
  await check('new address', await signed(second, now - 1), 111, {
    ok: true
  });
  await check('older signed replay', old, 111, null);
  await check('latest address lookup', undefined, 111, {
    ip: second
  });
  const savedNow = Date.now;
  try {
    Date.now = () => (now + 360) * 1000;
    await check('expired saved address, same ASN', undefined, 111, null);
  } finally {
    Date.now = savedNow;
  }
  // Separate deployment without request.cf.asn. Use only TEST-NET addresses.
  storage.clear();
  const sourceA = {
      ip: '192.0.2.17'
    },
    peerA = {
      ip: '192.0.2.219'
    };
  const sourceB = {
      ip: '198.51.100.41'
    },
    peerB = {
      ip: '198.51.100.77'
    };
  const initial = await signed(first, now - 10);
  const moved = await signed(second, now - 2);
  await check('no ASN or IP, reject registration', initial, {}, null);
  await check('IP fallback registration', initial, sourceA, {
    ok: true
  });
  await check('same /24, different host', undefined, peerA, {
    ip: first
  });
  await check('other /24 denied', undefined, peerB, null);
  await check('absent IP denied', undefined, {}, null);
  await check('invalid signature cannot move scope', {
    ...moved,
    signature: initial.signature
  }, sourceB, null);
  await check('absent IP cannot move scope', moved, {}, null);
  await check('original scope intact', undefined, peerA, {
    ip: first
  });
  await check('move to new /24', moved, sourceB, {
    ok: true
  });
  await check('previous /24 denied', undefined, peerA, null);
  await check('replay cannot restore previous scope', initial, sourceA, null);
  await check('new /24, different host', undefined, peerB, {
    ip: second
  });
  console.log('OK', passed, 'offline Worker checks,', outbound, 'external requests');
}
main().catch(error => {
  // A data URL stack trace would include the whole Worker. Print only the failed step and type.
  console.error('FAIL', step, error.name, error.code || '', 'after', passed, 'checks');
  process.exitCode = 1;
});
