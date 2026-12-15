// Minifies the browser runtime into runtime/dist for lyn-python (prebuilt in the package; Node is dev-only).
import { createHash } from 'node:crypto';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { minify } from 'terser';

const here = dirname(fileURLToPath(import.meta.url));
const dist = join(here, 'dist');
const FILES = ['lyn', 'nav', 'hmr', 'blocks', 'components', 'context', 'live', 'call', 'server'];
const SERVED = new Set(['lyn', 'nav', 'hmr']);
const OPTIONS = { ecma: 2020, compress: { passes: 2 }, mangle: true, format: { comments: false } };

const banner = (name) => `/*! lyn-python runtime${name === 'lyn' ? '' : ': ' + name} | MIT | (source: runtime/${name}.js) */\n`;

async function min(code, what) {
  try {
    return (await minify(code, OPTIONS)).code;
  } catch (err) {
    throw new Error(`${what}: ${err.message} (line ${err.line}, col ${err.col})`);
  }
}

function parsePy(source) {
  const params = /^\(\((\{[^}]*\})\) => \{$/m.exec(source);
  if (!params) throw new Error('py.js: unexpected factory signature');
  const helpers = {};
  const functions = {};
  let current = null;
  let kind = null;
  for (const line of source.split(/\r?\n/)) {
    let m;
    if ((m = /^  function ([A-Za-z_]\w*)\(/.exec(line))) {
      [kind, current] = ['helper', m[1]];
      helpers[current] = line;
      continue;
    }
    if (kind === 'helper') {
      helpers[current] += '\n' + line;
      if (line === '  }') [kind, current] = [null, null];
      continue;
    }
    if ((m = /^    ([A-Za-z_]\w*)(?:\(|,$|: )/.exec(line))) {
      [kind, current] = ['function', m[1]];
      functions[current] = line;
      continue;
    }
    if (kind === 'function') {
      if (line === '  };' || line.startsWith('    // ')) {
        [kind, current] = [null, null];
        continue;
      }
      functions[current] += '\n' + line;
    }
  }
  return { params: params[1], helpers, functions };
}

function needsOf(helpers, functions) {
  const needs = {};
  const all = { ...helpers, ...functions };
  for (const [name, code] of Object.entries(all)) {
    const deps = new Set();
    for (const m of code.matchAll(/\bpy\.([A-Za-z_]\w*)/g)) {
      if (m[1] !== name && m[1] in functions) deps.add(m[1]);
    }
    for (const helper of Object.keys(helpers)) {
      if (helper !== name && new RegExp('(?<![\\w$.])' + helper + '\\b').test(code)) deps.add(helper);
    }
    needs[name] = [...deps];
  }
  return needs;
}

async function buildPy(source) {
  const { params, helpers, functions } = parsePy(source);
  const out = { params: params.replace(/\s+/g, ''), helpers: {}, functions: {}, needs: needsOf(helpers, functions) };
  for (const [name, code] of Object.entries(helpers)) {
    out.helpers[name] = (await min(code, 'py.js ' + name)).replace(/;$/, '');
  }
  for (const [name, code] of Object.entries(functions)) {
    const wrapped = await min('var o = {\n' + code.replace(/,\s*$/, '') + '\n};', 'py.js ' + name);
    const m = /^var o=\{([\s\S]*)\};?$/.exec(wrapped);
    if (!m) throw new Error(`py.js ${name}: unexpected minified shape: ${wrapped.slice(0, 80)}`);
    out.functions[name] = m[1];
  }
  return out;
}

mkdirSync(dist, { recursive: true });
const manifest = { sources: {} };
const report = [];
for (const name of [...FILES, 'py']) {
  const source = readFileSync(join(here, name + '.js'), 'utf8');
  manifest.sources[name + '.js'] = createHash('sha256').update(source).digest('hex');
  if (name === 'py') {
    writeFileSync(join(dist, 'py.json'), JSON.stringify(await buildPy(source), null, 1) + '\n');
    continue;
  }
  const code = (SERVED.has(name) ? banner(name) : '') + (await min(source, name + '.js')) + '\n';
  writeFileSync(join(dist, name + '.js'), code);
  report.push(`${name}.js ${source.length} -> ${code.length} bytes`);
}
writeFileSync(join(dist, 'manifest.json'), JSON.stringify(manifest, null, 2) + '\n');
console.log(report.join('\n') + '\npy.json written');
