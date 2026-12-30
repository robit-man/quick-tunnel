import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {join} from 'node:path';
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
  page.setDefaultTimeout(12000);
  if (process.env.TTY_LOCAL_PAGE) {
    await page.route(site, route => route.fulfill({path:process.env.TTY_LOCAL_PAGE, contentType:'text/html'}));
  }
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
    if (fixture.workspace) {
      assert.equal(await row.evaluate(element => getComputedStyle(element).userSelect), 'none');
      const source = await row.boundingBox();
      const destination = await page.locator('#panes .terminal-panel').first().boundingBox();
      await page.mouse.move(source.x + source.width / 2, source.y + source.height / 2);
      await page.mouse.down();
      await page.mouse.move(destination.x + destination.width * .75, destination.y + destination.height / 2, {steps:10});
      await page.mouse.up();
      await page.getByRole('button', {name:'Agent chat view'}).waitFor();
      assert.equal(await page.locator('#panes .terminal-panel').count(), 2);
      await page.getByRole('button', {name:'Launch agent', exact:true}).click();
      await page.getByLabel('Framework').selectOption('claude-code');
      await page.getByText('Flags', {exact:true}).click();
      await page.getByRole('button', {name:'--model'}).click();
      await page.getByLabel('--model value').fill('browser fixture');
      await page.getByRole('button', {name:'Choose folder'}).click();
      await page.getByRole('dialog', {name:'Choose a folder for Claude Code'}).waitFor();
      await page.getByRole('button', {name:'project with spaces', exact:true}).dblclick();
      await page.getByRole('navigation', {name:'Folder path'}).getByText('project with spaces').waitFor();
      await page.getByRole('button', {name:'Launch here'}).click();
      const launched = page.locator('#panes .terminal-panel').filter({has:page.locator('.pane-label', {hasText:/agent-[a-f0-9]+/})});
      const viewToggle = launched.getByRole('button', {name:'Agent chat view'});
      await viewToggle.click();
      const log = launched.getByLabel('Live agent conversation');
      await log.getByText(new RegExp('active in .*project with spaces with --model browser fixture')).waitFor();
      await launched.getByLabel('Agent message').fill('sent in the chat view');
      await launched.getByRole('button', {name:'Send', exact:true}).click();
      await log.getByText('received sent in the chat view', {exact:false}).waitFor();
      await viewToggle.click();
      await log.waitFor({state:'hidden'});

      await page.setViewportSize({width:1200, height:850});
      for (const [provider, directory] of Object.entries(fixture.capture || {})) {
        const item = agents.getByTitle('Claude Code · ' + directory, {exact:true});
        const destination = page.locator('#panes .terminal-panel[data-active="true"]');
        const source = await item.boundingBox();
        const target = await destination.boundingBox();
        await page.mouse.move(source.x + source.width / 2, source.y + source.height / 2);
        await page.mouse.down();
        await page.mouse.move(target.x + target.width / 2, target.y + target.height * .88, {steps:10});
        await page.locator('.dock-target[data-highlight="true"]').waitFor();
        await page.mouse.up();
        const chat = destination.getByRole('button', {name:'Agent chat view'});
        await chat.waitFor().catch(async error => {
          const activePane = await destination.evaluate(panel => ({
            id:panel.id, status:panel.querySelector('.agent-status-view')?.textContent,
            count:document.querySelectorAll('#panes .terminal-panel').length
          }));
          throw new Error(`Could not open ${provider} in the browser: ${JSON.stringify(activePane)}`, {cause:error});
        });
        assert.equal(await chat.getAttribute('aria-pressed'), 'false');
        assert.equal(await destination.getAttribute('data-desktop'), null);
        const terminalInput = destination.locator('.xterm-helper-textarea');
        await destination.locator('.xterm-screen').click();
        await terminalInput.focus();
        await page.keyboard.type('from terminal input');
        await page.keyboard.press('Enter');
        await chat.click();
        const conversation = destination.getByLabel('Live agent conversation');
        await conversation.getByText(`reply to ${provider}`, {exact:false}).first().waitFor();
        await conversation.getByText('received from terminal input', {exact:false}).first().waitFor();
        await destination.getByLabel('Agent message').fill('from chat input');
        await destination.getByRole('button', {name:'Send', exact:true}).click();
        await conversation.getByText('received from chat input', {exact:false}).first().waitFor();
        const received = await readFile(join(directory, '.received-prompts'), 'utf8');
        assert.deepEqual(received.trimEnd().split('\n'),
          [`reply to ${provider}`, 'from terminal input', 'from chat input']);
        await chat.click();
        await conversation.waitFor({state:'hidden'});
        await destination.locator('.pane-minimize').click();
      }
    }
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
