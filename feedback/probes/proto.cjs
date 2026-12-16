global.window = global;
const src = require('fs').readFileSync(require('path').join(__dirname, '..', '..', 'runtime', 'py.js'), 'utf8').replace(/^\/\*[\s\S]*?\*\/\s*/, '');
const factory = eval(src.trim().replace(/;$/, ''));
const py = factory({ php: {}, global });
const prefs = JSON.parse('{"theme":{}}');
py.setitem(py.getitem(prefs, '__proto__'), 'isAdmin', true);   // prefs[section][key] = True, section/key from data
console.log(({}).isAdmin === true ? '[VULNERABLE] py-proto-pollution: ({}).isAdmin === true' : '[ok] py-proto-pollution');
