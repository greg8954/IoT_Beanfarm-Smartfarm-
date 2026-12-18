const fs = require('fs');
const path = require('path');
const vm = require('vm');
const base = process.argv[2];
const target = path.join(base, 'mobius.js');
const source = fs.readFileSync(target, 'utf8');
const start = source.indexOf('var conf = {};');
const end = source.indexOf('global.defaultbodytype', start);
if (start < 0 || end < 0) throw new Error('Unexpected source; no changes made');
const replacement = `var conf = {};
try {
    var configPath = require('path').join(__dirname, 'conf.json');
    var configText = fs.readFileSync(configPath, 'utf8').replace(/^\\uFEFF/, '');
    conf = JSON.parse(configText);
    if (typeof conf.dbpass !== 'string' || !conf.dbpass.length) {
        throw new Error('Missing database password');
    }
}
catch (e) {
    console.error('[config] Cannot read conf.json. Check JSON syntax and dbpass. File was NOT overwritten.');
    process.exit(1);
}

`;
for (const [name, text, expected] of [
    ['plain', '{"dbpass":"test"}', false],
    ['BOM', '\uFEFF{"dbpass":"test"}', false],
    ['invalid', '{', true]
  ]) {
  let exited = false;
  try {
    vm.runInNewContext(replacement, {
      fs: {
        readFileSync: () => text
      },
      require,
      __dirname: base,
      console: {
        error: () => {}
      },
      process: {
        exit: () => {
          exited = true;
          throw new Error('EXIT');
        }
      }
    });
  } catch (e) {
    if (e.message !== 'EXIT') throw e;
  }
  if (exited !== expected) throw new Error('Test failed: ' + name);
  console.log('Loader test ' + name + ': PASS');
}
const raw = fs.readFileSync(path.join(base, 'conf.json'), 'utf8');
console.log('Current config BOM: ' + raw.startsWith('\uFEFF'));
try {
  JSON.parse(raw.replace(/^\uFEFF/, ''));
  console.log('Current JSON without BOM: VALID');
} catch (e) {
  console.log('Current JSON without BOM: INVALID');
}
if (process.argv.includes('--apply')) {
  const backup = target + '.before-config-fix-' + Date.now() + '.bak';
  fs.copyFileSync(target, backup, fs.constants.COPYFILE_EXCL);
  fs.writeFileSync(target, source.slice(0, start) + replacement + source.slice(end), 'utf8');
  console.log('Applied loader fix. Backup: ' + path.basename(backup));
} else console.log('Inspection only; no files changed.');
