'use strict';
// The query invitation opens a sealed copy of the original code. No hardcoded join ID.
// 제출본에서는 배포용 초대 암호문과 검증용 공개키를 비워 두었다.
const BOX = '';
const VERIFY_KEY = '';
const TTL = 1500;
const encoder = new TextEncoder();
const bytes = s => encoder.encode(s);
const decoder = new TextDecoder('utf-8', {
  fatal: true
});
const hex = buf => Array.from(new Uint8Array(buf), b => b.toString(16).padStart(2, '0')).join('');
const hash = s => crypto.subtle.digest('SHA-256', bytes(s));
const el = id => document.getElementById(id);
const retry = el('retry');
const go = el('open');
const form = el('recovery');
const entry = el('entry');
const field = el('join');
const hint = el('hint');
const legacy = /^[A-Za-z0-9_-]{22}$/;
const modern = /^[a-fA-F0-9]{32}$/;
let current = '';
let run = 0;

function parseLink(value) {
  value = value.trim().replace(/[\u200B-\u200D\uFEFF]/g, '');
  if (legacy.test(value) || modern.test(value)) return value;
  try {
    const url = new URL(value);
    if (url.origin !== location.origin || url.username || url.password ||
      !['/', '/index.html'].includes(url.pathname)) return '';
    const joins = url.searchParams.getAll('join');
    if (joins.length) return joins.length === 1 && modern.test(joins[0]) ? joins[0] : '';
    const fragment = decodeURIComponent(url.hash.slice(1)).trim();
    return legacy.test(fragment) ? fragment : '';
  } catch {
    return '';
  }
}
async function openCode(input) {
  if (legacy.test(input)) return input;
  const key = await crypto.subtle.importKey('raw',
    Uint8Array.from(input.match(/../g), h => parseInt(h, 16)), 'AES-GCM', false, ['decrypt']);
  const box = Uint8Array.from(atob(BOX), c => c.charCodeAt(0));
  return decoder.decode(await crypto.subtle.decrypt({
    name: 'AES-GCM',
    iv: box.slice(0, 12),
    additionalData: bytes('bean-invite-v2')
  }, key, box.slice(12)));
}

function privateAddress(ip) {
  if (typeof ip !== 'string' || !/^(?:0|[1-9]\d{0,2})(?:\.(?:0|[1-9]\d{0,2})){3}$/.test(ip))
  return false;
  const octets = ip.split('.').map(Number);
  const [a, b] = octets;
  return octets.every(n => n < 256) &&
    (a === 10 || (a === 172 && b >= 16 && b < 32) || (a === 192 && b === 168));
}
async function latest(text, path, publicKey, readKey) {
  const aad = bytes(path);
  let best;
  const now = Math.floor(Date.now() / 1000);
  for (const line of text.split('\n').slice(-128)) {
    if (!line || line.length > 2048) continue;
    try {
      const event = JSON.parse(line);
      if (event.event !== 'message' || event.topic !== path.slice(1) ||
        typeof event.message !== 'string' || event.message.length > 512) continue;
      const data = Uint8Array.from(atob(event.message), c => c.charCodeAt(0));
      if (data.length <= 92) continue;
      const signed = new Uint8Array([...aad, ...data.subarray(64)]);
      if (!await crypto.subtle.verify('Ed25519', publicKey, data.subarray(0, 64), signed)) continue;
      const clear = await crypto.subtle.decrypt({
        name: 'AES-GCM',
        iv: data.subarray(64, 76),
        additionalData: aad
      }, readKey, data.subarray(76));
      const record = JSON.parse(decoder.decode(clear));
      if (record.v !== 1 || !Number.isSafeInteger(record.issued) || !privateAddress(record.ip))
        continue;
      const age = now - record.issued;
      if (age < -30 || age >= TTL) continue;
      if (!best || record.issued >= best.issued) best = record;
    } catch {
      // A malformed or unverified record never supersedes a valid response.
    }
  }
  return best;
}

function status(title, detail, failed = false) {
  el('title').textContent = title;
  el('detail').textContent = detail;
  el('progress').hidden = failed;
  retry.hidden = !failed;
  retry.disabled = !failed;
  form.hidden = !failed;
  entry.hidden = true;
  el('alternative').hidden = true;
  retry.textContent = '다시 확인';
}

function recover(invalid = false) {
  status('기존 링크로 연결하기', '이전에 받은 공유 링크 또는 접속 코드를 입력해 주세요.', true);
  entry.hidden = false;
  retry.textContent = '대시보드 연결';
  hint.textContent = invalid ? '링크가 맞는지 확인해 주세요. 새 코드 32자 또는 기존 코드 22자를 사용할 수 있어요.' : '';
  field.setAttribute('aria-invalid', String(invalid));
  if (invalid) field.focus();
}

function navigate(ip) {
  status('서버 주소를 찾았습니다', '곧 대시보드가 열립니다. 자동으로 이동하지 않으면 아래 버튼을 눌러 주세요.');
  el('progress').hidden = true;
  go.href = 'http://' + ip + ':7580/';
  go.hidden = false;
  location.replace(go.href);
}
async function connect(input, manual = false) {
  const serial = ++run;
  go.hidden = true;
  go.removeAttribute('href');
  current = parseLink(input);
  if (!current && manual && input.trim() !== location.origin + '/') return recover(true);
  status('대시보드에 연결 중입니다', '서버의 현재 Wi-Fi 주소를 확인하고 있어요.');
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 8500);
  try {
    if (!current) {
      const response = await fetch('/api/lan', {
        cache: 'no-store',
        credentials: 'omit',
        referrerPolicy: 'no-referrer',
        signal: controller.signal,
        redirect: 'error'
      });
      const data = response.ok ? await response.json() : null;
      if (serial !== run) return;
      if (privateAddress(data?.ip)) return navigate(data.ip);
      status('서버 연결을 기다리고 있어요', '서버 PC와 같은 Wi-Fi에 연결하고 PC에서 Wi-Fi 공유를 켠 뒤 다시 시도해 주세요.', true);
      el('alternative').hidden = false;
      return;
    }
    let code;
    try {
      code = await openCode(current);
    } catch (err) {
      if (err.name !== 'OperationError') throw err;
      if (serial === run) recover(true);
      return;
    }
    if (serial !== run) return;
    if (!legacy.test(code)) return recover(true);
    const publicKey = await crypto.subtle.importKey('raw',
      Uint8Array.from(VERIFY_KEY.match(/../g), h => parseInt(h, 16)), 'Ed25519', false, ['verify']);
    const path = '/bf-' + hex(await hash('bean-web-topic:' + code)).slice(0, 48);
    const key = await crypto.subtle.importKey('raw', await hash('bean-web-read:' + code),
      'AES-GCM', false, ['decrypt']);
    const response = await fetch('https://ntfy.sh' + path + '/json?poll=1&since=30m', {
      cache: 'no-store',
      credentials: 'omit',
      redirect: 'error',
      referrerPolicy: 'no-referrer',
      signal: controller.signal
    });
    if (!response.ok) throw new Error('lookup');
    const text = await response.text();
    if (text.length > 65536) throw new Error('size');
    const record = await latest(text, path, publicKey, key);
    if (serial !== run) return;
    if (!record) {
      status('새 주소를 기다리고 있어요', '서버 PC에서 Wi-Fi 공유를 켰는지 확인해 주세요. 네트워크를 방금 바꿨다면 잠시 뒤 다시 시도해 주세요.', true);
      return;
    }
    navigate(record.ip);
  } catch (error) {
    if (serial !== run) return;
    if (!window.crypto?.subtle || error.name === 'NotSupportedError') {
      status('주소 서명을 확인할 수 없어요', '최신 Chrome 또는 Safari에서 공유 링크를 열어 주세요.', true);
    } else {
      status('주소를 조회하지 못했어요', '인터넷 연결을 확인해 주세요. 인터넷이 없다면 서버 PC에 표시된 현재 Wi-Fi 주소로 접속해 주세요.', true);
    }
  } finally {
    clearTimeout(timer);
  }
}
form.addEventListener('submit', event => {
  event.preventDefault();
  connect(entry.hidden ? current : field.value, !entry.hidden);
});
el('alternative').addEventListener('click', () => {
  recover();
  field.focus();
});
field.addEventListener('input', () => {
  field.removeAttribute('aria-invalid');
  hint.textContent = '';
});
window.addEventListener('hashchange', () => connect(location.href));
window.addEventListener('pageshow', event => {
  if (event.persisted) connect(location.href);
});
connect(location.href);
