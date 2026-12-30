import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {mkdtemp, rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join, resolve} from 'node:path';
import {fileURLToPath, pathToFileURL} from 'node:url';

const sdk = resolve(process.env.TTY_MCP_CLIENT_MODULES,
  '@modelcontextprotocol/sdk/dist/esm/client');
const {Client} = await import(pathToFileURL(join(sdk, 'index.js')).href);
const {StdioClientTransport} = await import(pathToFileURL(join(sdk, 'stdio.js')).href);
const directory = await mkdtemp(join(tmpdir(), 'tty-mcp-inventory-'));
const qtty = fileURLToPath(new URL('../src/cloudflared_quick_tunnel_qtty.py', import.meta.url));
const python = process.env.TTY_TEST_PYTHON || '/usr/bin/python3';
const env = {
  PATH:'/usr/bin:/bin',
  XDG_STATE_HOME:join(directory, 'state'),
  XDG_CONFIG_HOME:join(directory, 'config'),
  QTTY_DIR:join(directory, 'holder'),
  TMUX_TMPDIR:directory
};
const client = new Client({name:'tty-inventory-fixture', version:'1.0.0'});
try {
  const transport = new StdioClientTransport({
    command:python, args:['-I', qtty, 'mcp', 'serve', '--stdio'], env
  });
  await client.connect(transport);
  assert.deepEqual((await client.listTools()).tools, []);

  execFileSync(python, ['-I', qtty, 'mcp', 'allow-inventory'], {env});
  assert.deepEqual((await client.listTools()).tools.map(tool => tool.name), ['tty_agent_list']);
  const result = await client.callTool({name:'tty_agent_list', arguments:{}});
  assert.equal(Boolean(result.isError), false);
  const inventory = result.structuredContent;
  assert.match(inventory.accountId, /^[a-f0-9]{32}$/);
  assert.ok(Array.isArray(inventory.sessions));
  await assert.rejects(client.callTool({name:'tty_agent_list', arguments:{accountId:'another-account'}}));

  execFileSync(python, ['-I', qtty, 'mcp', 'revoke-inventory'], {env});
  assert.deepEqual((await client.listTools()).tools, []);
  const refused = await client.callTool({name:'tty_agent_list', arguments:{}});
  assert.equal(refused.isError, true);
  assert.match(refused.content[0].text, /GRANT_REQUIRED/);
  console.log('PASS standard MCP stdio inventory with default deny and revocation');
} finally {
  await client.close();
  await rm(directory, {recursive:true, force:true});
}
