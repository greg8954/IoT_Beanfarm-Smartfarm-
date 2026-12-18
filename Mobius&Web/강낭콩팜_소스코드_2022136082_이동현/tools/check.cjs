const fs = require('fs'),
  path = require('path'),
  http = require('http');
const base = process.argv[2],
  out = __dirname;
const config = JSON.parse(fs.readFileSync(path.join(base, 'conf.json'), 'utf8').replace(/^\uFEFF/, ''));
const mysql = require(path.join(base, 'node_modules/mysql'));
const mqtt = require(path.join(base, 'node_modules/mqtt'));
const results = [];

function record(name, result) {
  results.push({
    name,
    ...result
  });
  console.log(name + ': ' + JSON.stringify(result));
}
async function dbCheck() {
  const db = mysql.createConnection({
    host: 'localhost',
    port: 3306,
    user: 'root',
    password: config.dbpass,
    database: 'mobiusdb',
    connectTimeout: 5000
  });
  const q = s => new Promise((ok, no) => db.query(s, (e, r) => e ? no(e) : ok(r)));
  try {
    const version = await q('SELECT VERSION() AS version');
    const tables = await q('SHOW TABLES');
    const actual = tables.map(r => Object.values(r)[0]);
    const sql = fs.readFileSync(path.join(base, 'mobius/mobiusdb.sql'), 'utf8');
    const expected = [...sql.matchAll(/CREATE TABLE(?: IF NOT EXISTS)? `([^`]+)`/g)].map(m => m[1]);
    record('MySQL', {
      version: version[0].version,
      tables: actual.length,
      missing: expected.filter(t => !actual.includes(t))
    });
  } finally {
    db.end();
  }
}
async function mqttCheck() {
  await new Promise((resolve, reject) => {
    const client = mqtt.connect('mqtt://127.0.0.1:1883', {
      reconnectPeriod: 0,
      connectTimeout: 4000
    });
    const topic = 'mobius-basic-check/' + Date.now(),
      message = 'Hello MQTT test';
    const timer = setTimeout(() => done(new Error('timeout')), 7000);

    function done(e) {
      clearTimeout(timer);
      client.end(true);
      e ? reject(e) : resolve();
    }
    client.on('error', done);
    client.on('connect', () => client.subscribe(topic, e => {
      if (e) return done(e);
      client.publish(topic, message);
    }));
    client.on('message', (t, m) => {
      if (t === topic && m.toString() === message) {
        record('MQTT publish/subscribe', {
          passed: true,
          message
        });
        done();
      }
    });
  });
}

function request(method, route, body, ty) {
  return new Promise((resolve, reject) => {
    const data = body ? JSON.stringify(body) : null;
    const headers = {
      Accept: 'application/json',
      'X-M2M-Origin': 'SOrigin',
      'X-M2M-RI': 'basic-' + Date.now()
    };
    if (data) {
      headers['Content-Type'] = 'application/json' + (ty ? ';ty=' + ty : '');
      headers['Content-Length'] = Buffer.byteLength(data);
    }
    const req = http.request({
      hostname: '127.0.0.1',
      port: Number(config.csebaseport),
      path: route,
      method,
      headers,
      timeout: 5000
    }, res => {
      let text = '';
      res.on('data', d => text += d);
      res.on('end', () => {
        let body;
        try {
          body = JSON.parse(text)
        } catch {
          body = text
        }
        const r = {
          method,
          path: route,
          http: res.statusCode,
          rsc: res.headers['x-m2m-rsc'],
          body
        };
        results.push(r);
        console.log(method + ' ' + route + ': ' + r.http + ' / ' + r.rsc);
        resolve(r);
      });
    });
    req.on('timeout', () => req.destroy(new Error('timeout')));
    req.on('error', reject);
    if (data) req.write(data);
    req.end();
  });
}
async function main() {
  await dbCheck();
  await mqttCheck();
  const cb = await request('GET', '/Mobius');
  if (cb.http !== 200) throw new Error('CSE retrieval failed');
  const rn = 'setup_check_' + Date.now();
  const ae = '/Mobius/' + rn;
  let created = false;
  try {
    const r = await request('POST', '/Mobius', {
      'm2m:ae': {
        rn,
        api: 'basic.check',
        rr: true
      }
    }, 2);
    if (r.http !== 201) throw new Error('AE create failed');
    created = true;
    const c = await request('POST', ae, {
      'm2m:cnt': {
        rn: 'test_data'
      }
    }, 3);
    if (c.http !== 201) throw new Error('CNT create failed');
    const v = await request('POST', ae + '/test_data', {
      'm2m:cin': {
        con: 'Hello Mobius test'
      }
    }, 4);
    if (v.http !== 201) throw new Error('CIN create failed');
    const got = await request('GET', ae + '/test_data/la');
    if (got.http !== 200 || got.body['m2m:cin'].con !== 'Hello Mobius test') throw new Error(
      'Readback mismatch');
    const upd = await request('PUT', ae + '/test_data', {
      'm2m:cnt': {
        lbl: ['basic-test-passed']
      }
    });
    if (upd.http !== 200) throw new Error('Update failed');
  } finally {
    if (created) {
      const del = await request('DELETE', ae);
      if (del.http !== 200) throw new Error('Cleanup failed: ' + ae);
    }
  }
  const env = {
    id: 'mobius-local-basic',
    name: 'Mobius Local',
    values: [{
      key: 'mp_url',
      value: 'http://127.0.0.1:' + config.csebaseport,
      type: 'default',
      enabled: true
    }, {
      key: 'cb',
      value: 'Mobius',
      type: 'default',
      enabled: true
    }],
    _postman_variable_scope: 'environment'
  };
  fs.writeFileSync(path.join(out, 'Mobius_Local.postman_environment.json'), JSON.stringify(env, null,
    2));
}
main().catch(e => {
  record('FAIL', {
    code: e.code || e.message
  });
  process.exitCode = 1;
}).finally(() => fs.writeFileSync(path.join(out, 'check-results.json'), JSON.stringify({
  checkedAt: new Date().toISOString(),
  results
}, null, 2)));
