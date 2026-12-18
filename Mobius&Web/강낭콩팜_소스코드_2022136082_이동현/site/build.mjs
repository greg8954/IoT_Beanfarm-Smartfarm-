import {
  readFileSync,
  mkdirSync,
  writeFileSync
} from 'node:fs';
const assets = {};
for (const [file, type] of Object.entries({
    'index.html': 'text/html',
    'style.css': 'text/css',
    'link.js': 'text/javascript',
    'leaf.svg': 'image/svg+xml'
  })) {
  assets['/' + file] = [type, readFileSync('web/' + file, 'utf8')];
}
const code = readFileSync('worker/index.js', 'utf8');
// 제출본에는 호스팅 식별자와 배포 키가 없다. 실제 배포 전 별도 설정이 필요하다.
const publicKey = assets['/link.js'][1].match(/const VERIFY_KEY = '([0-9a-f]{64})';/)?.[1];
if (!publicKey) throw Error('배포용 공개키를 web/link.js에 먼저 설정하세요.');
mkdirSync('dist/server', {
  recursive: true
});
writeFileSync('dist/server/index.js', 'const ASSETS=' + JSON.stringify(assets) +
  ';\nconst PUBLIC_KEY=' + JSON.stringify(publicKey) + ';\n' + code);
