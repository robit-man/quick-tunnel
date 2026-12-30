import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {createHash} from 'node:crypto';
import {copyFile, mkdir, mkdtemp, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';

const installer = 'quick-tunnel-windows-amd64.exe';
const official = 'fixture-verified-installer';

async function invokeWrapper(t, bytes) {
  const directory = await mkdtemp(join(tmpdir(), 'quick-tunnel-wrapper-test-'));
  t.after(() => rm(directory, {recursive:true, force:true}));
  const npm = join(directory, 'npm');
  await mkdir(npm);
  await copyFile(new URL('../npm/quick-tunnel.mjs', import.meta.url), join(npm, 'quick-tunnel.mjs'));
  await writeFile(join(directory, 'package.json'), JSON.stringify({
    name:'@robit/quick-tunnel', version:'9.0.1', installerVersion:'9.0.0'
  }));
  await writeFile(join(npm, 'installers.json'), JSON.stringify({
    [installer]:{size:Buffer.byteLength(official), sha256:createHash('sha256').update(official).digest('hex')}
  }));
  const fixture = join(directory, 'fixture.mjs');
  await writeFile(fixture, `
    import childProcess from 'node:child_process';
    import os from 'node:os';
    import {syncBuiltinESMExports} from 'node:module';
    Object.defineProperty(process, 'platform', {value:'win32'});
    Object.defineProperty(process, 'arch', {value:'x64'});
    childProcess.spawnSync = () => {
      console.log('Fixture reached native installer');
      return {status:0};
    };
    os.tmpdir = () => ${JSON.stringify(directory)};
    syncBuiltinESMExports();
    globalThis.fetch = async url => {
      if (!url.endsWith('/download/v9.0.0/${installer}')) throw new Error('Unexpected installer URL');
      return new Response(${JSON.stringify(bytes)});
    };
  `);
  return spawnSync(process.execPath, ['--import', fixture, join(npm, 'quick-tunnel.mjs'), 'install'], {
    encoding:'utf8', timeout:5000
  });
}

test('the npm wrapper invokes its installer after the pinned native bytes verify', async t => {
  const result = await invokeWrapper(t, official);
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /Fixture reached native installer/);
});

test('the npm wrapper rejects wrong-size bytes before invoking the system installer', async t => {
  const result = await invokeWrapper(t, official + ' extra');
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /exceeds the expected size/);
  assert.doesNotMatch(result.stdout, /Fixture reached native installer/);
});

test('the npm wrapper rejects wrong SHA-256 bytes of the expected size', async t => {
  const result = await invokeWrapper(t, 'x' + official.slice(1));
  assert.equal(result.status, 1, result.stderr);
  assert.match(result.stderr, /failed SHA-256 verification/);
  assert.doesNotMatch(result.stdout, /Fixture reached native installer/);
});
