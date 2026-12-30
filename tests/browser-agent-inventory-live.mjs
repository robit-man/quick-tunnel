import assert from 'node:assert/strict';
import {pathToFileURL} from 'node:url';

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const fixture = JSON.parse(Buffer.concat(chunks));
const {chromium} = await import(pathToFileURL(process.env.TTY_PLAYWRIGHT).href);
const browser = await chromium.launch({executablePath:process.env.TTY_BROWSER_EXECUTABLE});
const site = process.env.TTY_SITE_URL || 'https://tty.pointblankllc.com/';
const host = 'inventory-fixture.trycloudflare.com';
const gateways = new Set();

try {
  const page = await browser.newPage({viewport:{width:390, height:844}});
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  await page.routeWebSocket('wss://' + host + '/ws/v2', route => {
    const gateway = new WebSocket(fixture.url);
    gateway.binaryType = 'arraybuffer';
    gateways.add(gateway);
    const awaiting = [];
    route.onMessage(message => {
      if (gateway.readyState === WebSocket.OPEN) gateway.send(message);
      else awaiting.push(message);
    });
    gateway.addEventListener('open', () => {
      for (const message of awaiting.splice(0)) gateway.send(message);
    });
    gateway.addEventListener('message', ({data}) => {
      route.send(typeof data === 'string' ? data : Buffer.from(data));
    });
    gateway.addEventListener('error', () => void route.close().catch(() => {}));
    gateway.addEventListener('close', () => {
      gateways.delete(gateway);
      void route.close().catch(() => {});
    });
    route.onClose(() => gateway.close());
  });

  await page.goto(site);
  await page.locator('#endpoint').fill('https://' + host + '/#tty=v2.' + fixture.token);
  await page.locator('#username').fill(fixture.user);
  await page.locator('#connect').click();
  await page.locator('#connect-dialog').waitFor({state:'hidden'});
  const toggle = page.locator('#toggle-sessions');
  if (await toggle.getAttribute('aria-expanded') === 'false') await toggle.click();
  const agents = page.locator('.sidebar-content > #sidebar-agents');
  if (await agents.count()) {
    const row = agents.getByTitle('Codex · ' + fixture.cwd, {exact:true});
    await row.waitFor();
    assert.equal(await row.locator('use').getAttribute('href'), '#agent-mark-codex');
  } else {
    await page.getByRole('button', {name:'Agents', exact:true}).click();
    const panel = page.getByRole('dialog', {name:'Agents'});
    await panel.getByText(/Codex · QTTY inventory-fixture/).waitFor();
  }
  assert.deepEqual(errors, []);
} finally {
  for (const gateway of gateways) gateway.close();
  await browser.close();
}
console.log('PASS deployed TTY loaded actual QTTY inventory through the encrypted loopback gateway');
