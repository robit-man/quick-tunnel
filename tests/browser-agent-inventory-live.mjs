import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {join} from 'node:path';
import {setTimeout as wait} from 'node:timers/promises';
import {pathToFileURL} from 'node:url';

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const fixture = JSON.parse(Buffer.concat(chunks));
const {chromium} = await import(pathToFileURL(process.env.TTY_PLAYWRIGHT).href);
const browser = await chromium.launch({executablePath:process.env.TTY_BROWSER_EXECUTABLE});
const site = process.env.TTY_SITE_URL || 'https://tty.pointblankllc.com/';
const host = 'inventory-fixture.trycloudflare.com';
const gateways = new Set();

async function testAgentPrompts(page, agents, projects) {
  const scenarios = [
    ['qtty', projects.qtty, 'tty-turn-single through the browser'],
    ['qtty', projects.qtty, 'tty-turn-multiple through the browser\nSecond line is part of the same prompt.'],
    ['tmux', projects.tmux, 'tty-turn-mirror through a live capture pane']
  ];
  let pane;
  let currentProject;
  for (const [provider, folder, text] of scenarios) {
    if (currentProject !== folder) {
      if (pane) await pane.locator('.pane-minimize').click();
      await agents.getByTitle(projects.runtime + ' · ' + folder, {exact:true}).click();
      pane = page.locator('#panes .terminal-panel[data-active="true"]');
      currentProject = folder;
    }
    const conversation = pane.getByLabel('Live agent conversation');
    await conversation.waitFor();
    const prompt = pane.getByLabel('Agent message');
    const label = text.split(' ')[0];
    const acceptedTurns = async () => (await readFile(projects.log, 'utf8')).trim().split('\n').filter(Boolean)
      .map(JSON.parse).filter(turn => turn.label === label);
    await prompt.fill(text);
    await prompt.press('Enter');
    let calls = [];
    for (let attempt = 0; attempt < 100; attempt++) {
      calls = await acceptedTurns();
      if (calls.length) break;
      await wait(80);
    }
    assert.deepEqual(calls, [{label, text}], provider + ' must submit the exact prompt on one Enter');
    const answer = 'Fixture assistant response for ' + label;
    const response = projects.runtime === 'Codex' ? '[data-role="assistant"]' : ':not([data-role="user"])';
    await conversation.locator('.agent-chat-message' + response).filter({hasText:answer}).first().waitFor();
    assert.equal(await conversation.locator('.agent-chat-message[data-role="user"]').filter({hasText:answer}).count(), 0);
    await wait(500);
    assert.deepEqual(await acceptedTurns(), [{label, text}], provider + ' must deliver each prompt once');
    console.log('PASS ' + provider + ': one browser Enter delivered one exact ' + projects.runtime +
      ' prompt and rendered the assistant reply (' + label + ')');
  }
}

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
    if (fixture.promptProjects) {
      assert(fixture.workspace, 'The prompt fixture requires TTY_LOCAL_PAGE or TTY_AGENT_WORKSPACE_SMOKE');
      await testAgentPrompts(page, agents, fixture.promptProjects);
    } else if (fixture.workspace) {
      assert.equal(await row.evaluate(element => getComputedStyle(element).userSelect), 'none');
      const source = await row.boundingBox();
      const destination = await page.locator('#panes .terminal-panel').first().boundingBox();
      await page.mouse.move(source.x + source.width / 2, source.y + source.height / 2);
      await page.mouse.down();
      await page.mouse.move(destination.x + destination.width * .75, destination.y + destination.height / 2, {steps:10});
      await page.mouse.up();
      const attached = page.locator('#panes .terminal-panel[data-active="true"]');
      await attached.getByLabel('Live agent conversation').waitFor();
      assert.equal(await attached.getAttribute('data-desktop'), null);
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
      const log = launched.getByLabel('Live agent conversation');
      await log.getByText(new RegExp('active in .*project with spaces with --model browser fixture')).waitFor();
      await launched.getByLabel('Agent message').fill('sent in the chat view');
      await launched.getByRole('button', {name:'Send', exact:true}).click();
      await log.getByText('received sent in the chat view', {exact:false}).waitFor();
      await viewToggle.click();
      await log.waitFor({state:'hidden'});

      const terminalScreen = launched.locator('.xterm-screen');
      await terminalScreen.waitFor();
      const readTerminalSize = async label => {
        await launched.locator('.xterm-helper-textarea').focus();
        await page.keyboard.type(':' + label);
        await page.keyboard.press('Enter');
        for (let attempt = 0; attempt < 50; attempt++) {
          try {
            const size = (await readFile(join(fixture.project, '.' + label), 'utf8')).trim();
            if (size) return size.split(/\s+/).map(Number);
          } catch (error) {
            if (error.code !== 'ENOENT') throw error;
          }
          await wait(80);
        }
        assert.fail('QTTY did not receive the raw terminal input ' + label);
      };
      const before = await readTerminalSize('size-before');
      const screenBefore = await terminalScreen.boundingBox();
      const launchId = await launched.getAttribute('id');
      await page.setViewportSize({width:1200, height:850});
      await page.waitForFunction(({launchId, width}) => {
        const screen = document.getElementById(launchId)?.querySelector('.xterm-screen');
        return screen?.getBoundingClientRect().width > width;
      }, {launchId, width:screenBefore.width});
      const after = await readTerminalSize('size-after');
      assert(after[1] > before[1], 'QTTY PTY columns did not grow after resizing: ' + before + ' to ' + after);
      await viewToggle.click();
      await log.getByText('received :size-after', {exact:false}).first().waitFor();
      console.log('PASS raw QTTY pane input and PTY resize (' + before.join('×') + ' to ' + after.join('×') + ')');

      if (fixture.modelProject) {
        await agents.getByTitle('Codex · ' + fixture.modelProject, {exact:true}).click();
        const codex = page.locator('#panes .terminal-panel[data-active="true"]');
        const conversation = codex.getByLabel('Live agent conversation');
        const draft = codex.getByLabel('Agent message');
        const model = codex.getByRole('button', {name:'Model', exact:true});
        const picker = codex.getByLabel('Model picker', {exact:true});
        await conversation.waitFor();
        await draft.fill('Unsent draft saved through model selection');
        await model.click();
        await picker.getByText(/Select Model and Effort/i).first().waitFor();
        await picker.getByText(/GPT-\d/i).first().waitFor();
        assert(await conversation.isVisible());
        const currentChoice = picker.locator('button[aria-current="true"]');
        const originalChoice = await currentChoice.textContent();
        await picker.getByRole('button', {name:'Next option'}).click();
        await currentChoice.filter({hasNotText:originalChoice}).waitFor();
        const chosenModel = (await currentChoice.textContent()).match(/^GPT-[\d.]+ \w+/)?.[0];
        assert(chosenModel, 'Could not read the model selected by Next option');
        await picker.getByRole('button', {name:'Select', exact:true}).click();
        await picker.getByText(/Select Reasoning Level/i).first().waitFor();
        await picker.getByRole('button', {name:'Apply to this session', exact:true}).waitFor();
        await page.keyboard.press('Escape');
        await picker.getByText(/Select Model and Effort/i).first().waitFor();
        await page.keyboard.press('Escape');
        await picker.waitFor({state:'hidden'});
        assert(await conversation.isVisible());
        assert.equal(await draft.inputValue(), 'Unsent draft saved through model selection');

        await model.click();
        const chooseModel = picker.getByRole('button', {name:new RegExp('^' + chosenModel.replaceAll('.', '\\.') + '\\b')});
        await chooseModel.waitFor();
        // Clicking a different row moves the native cursor. Clicking the active
        // row selects it, preserving the CLI’s own model confirmation flow.
        await chooseModel.click();
        await currentChoice.filter({hasText:chosenModel}).waitFor();
        await chooseModel.click();
        await picker.getByText(/Select Reasoning Level/i).first().waitFor();
        await picker.getByRole('button', {name:'Apply to this session', exact:true}).click();
        await picker.waitFor({state:'hidden'});
        await model.click();
        await chooseModel.waitFor();
        assert((await chooseModel.textContent()).includes('(current)'));
        await picker.getByRole('button', {name:'Cancel', exact:true}).click();
        await picker.waitFor({state:'hidden'});
        assert.equal(await draft.inputValue(), 'Unsent draft saved through model selection');
        await codex.locator('.pane-minimize').click();
        console.log('PASS live Codex /model menu, model and effort selection, cancellation, and draft preservation');
      }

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
        const conversation = destination.getByLabel('Live agent conversation');
        await conversation.waitFor().catch(async error => {
          const activePane = await destination.evaluate(panel => ({
            id:panel.id, status:panel.querySelector('.agent-status-view')?.textContent,
            count:document.querySelectorAll('#panes .terminal-panel').length
          }));
          throw new Error(`Could not open ${provider} in the browser: ${JSON.stringify(activePane)}`, {cause:error});
        });
        assert.equal(await destination.getByRole('button', {name:'Agent chat view'}).count(), 0);
        assert.equal(await destination.getAttribute('data-desktop'), null);
        await conversation.getByText(`reply to ${provider}`, {exact:false}).first().waitFor();
        await destination.getByLabel('Agent message').fill('from chat input');
        await destination.getByRole('button', {name:'Send', exact:true}).click();
        await conversation.getByText('received from chat input', {exact:false}).first().waitFor();
        const received = await readFile(join(directory, '.received-prompts'), 'utf8');
        assert.deepEqual(received.trimEnd().split('\n'),
          [`reply to ${provider}`, 'from chat input']);
        await destination.locator('.pane-minimize').click();
        console.log('PASS ' + provider + ' agent drag, Chat, and live prompt forwarding');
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
console.log('PASS ' + (process.env.TTY_LOCAL_PAGE ? 'candidate' : 'deployed')
  + ' TTY loaded actual QTTY inventory through the encrypted loopback gateway');
