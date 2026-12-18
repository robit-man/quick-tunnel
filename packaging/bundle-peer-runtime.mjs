import {readdir, readFile, writeFile} from 'node:fs/promises';
import {createRequire} from 'node:module';
import {join} from 'node:path';

const [source, output] = process.argv.slice(2);
const {build} = createRequire(join(source, 'package.json'))('esbuild');

const common = {
  absWorkingDir: source,
  bundle: true,
  platform: 'node',
  target: 'node24',
  minify: true,
  legalComments: 'linked',
  metafile: true
};
// Trystero retires Nostr relays that reject with blocked/restricted/auth-required/pow
// reasons, but Nostr relays report IP blocks as "rejected: your IP has been temporarily
// blocked". Treat that prefix as terminal as well so a blocked relay is dropped for the
// session rather than being retried into a longer block. This mirrors the patch applied
// by the TTY site build in scripts/embed-share.mjs.
const terminalRejections = '/^(blocked|restricted|auth-required|pow):/';
const patchedRejections = '/^(blocked|restricted|auth-required|pow|rejected):/';
const patchTrysteroNostr = {name: 'tty-trystero-nostr-patch', setup(builder) {
  builder.onLoad({filter: /@trystero-p2p[\\/]nostr[\\/]/}, async args => {
    const contents = await readFile(args.path, 'utf8');
    if (!contents.includes(terminalRejections)) return;
    return {contents: contents.replace(terminalRejections, patchedRejections), loader: 'js'};
  });
}};
const {metafile: peer} = await build({
  ...common,
  entryPoints: ['scripts/tty-peer-host.mjs', 'scripts/tty-peer-client.mjs'],
  outdir: output,
  outExtension: {'.js': '.mjs'},
  splitting: true,
  format: 'esm',
  plugins: [{name:'nkn-commonjs', setup(builder) {
    builder.onResolve({filter:/^\.\/nkn-stream\.mjs$/}, () => ({path:'./nkn-stream.cjs', external:true}));
  }}, patchTrysteroNostr],
  // Some CommonJS dependencies load Node built-ins at run time.
  banner: {js: 'import {createRequire} from "node:module"; const require = createRequire(import.meta.url);'}
});
// The NKN SDK's Sodium fallback uses CommonJS wrapper variables.
const {metafile: nkn} = await build({
  ...common,
  entryPoints: ['scripts/nkn-stream.mjs'],
  outfile: join(output, 'nkn-stream.cjs'),
  format: 'cjs'
});

const packages = new Set();
for (const path of [...Object.keys(peer.inputs), ...Object.keys(nkn.inputs)]) {
  const parts = path.split('/');
  const modules = parts.lastIndexOf('node_modules');
  if (modules === -1) continue;
  const nameParts = parts[modules + 1].startsWith('@') ? 2 : 1;
  packages.add(parts.slice(0, modules + 1 + nameParts).join('/'));
}
const notices = [];
for (const path of [...packages].sort()) {
  const directory = join(source, path);
  const {name, version, license} = JSON.parse(await readFile(join(directory, 'package.json'), 'utf8'));
  notices.push(`\n${name}@${version} (${typeof license === 'string' ? license : 'see package notices'})\n`);
  const files = await readdir(directory, {withFileTypes:true});
  for (const file of files.sort((a, b) => a.name.localeCompare(b.name))) {
    if (file.isFile() && /^(licen[cs]e|copying|notice|copyright|patents|authors)(\b|_)/i.test(file.name)) {
      notices.push(`\n${file.name}\n${await readFile(join(directory, file.name), 'utf8')}`);
    }
  }
}
await writeFile(join(output, 'DEPENDENCY-NOTICES.txt'), notices.join('\n'));
