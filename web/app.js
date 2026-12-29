const byId = id => document.getElementById(id);
const run = byId('run'), stop = byId('stop'), status = byId('status');
const results = byId('results'), source = byId('source');
let modules, worker, timeout;
const urls = [];

function show(tag, text, parent = results) {
  const node = document.createElement(tag);
  node.textContent = text;
  parent.append(node);
  return node;
}
function download(name, data) {
  const link = show('a', name);
  link.download = name;
  link.href = URL.createObjectURL(new Blob([data]));
  urls.push(link.href);
}
function report(result, files) {
  const error = result.error || result.unsupported;
  if (error) {
    status.textContent = 'Declined';
    const where = [error.file, error.line && 'Line ' + error.line].filter(Boolean).join(' ');
    show('p', [where, error.message].filter(Boolean).join(' — '));
    return;
  }
  status.textContent = 'Done';
  download('results.json', JSON.stringify(result, null, 2));
  for (const [name, data] of files) download(name, data);
  for (const s of result.solves) {
    show('h2', s.model + (s.model_status === 2 ? ' · Locally optimal' : s.type === 'cns' || s.type === 'mcp' ? ' · Solved' : ' · Optimal'));
    show('p', (s.objective == null ? '' : 'Objective ' + s.objective + ' · ') + 'Solve status ' + s.solve_status + ' · Model status ' + s.model_status);
    const table = show('table', '');
    const head = show('tr', '', table);
    for (const label of ['Variable','Level','Reduced cost']) show('th', label, head);
    s.columns.slice(0,500).forEach(([name, keys],i) => {
      const row = show('tr','',table);
      show('td', keys.length ? name+'('+keys.join(', ')+')' : name, row);
      show('td', s.primal[i], row);
      show('td', s.reduced_costs[i] ?? '', row);
    });
    if (s.columns.length > 500) show('p','First 500 rows shown. Download for all rows.');
  }
  if (result.state.symbols_omitted || result.before?.symbols_omitted)
    show('p','Large symbol tables omitted from the download.');
  for (const d of result.state.displays) {
    if (d.total_rows) show('p', 'Showing ' + d.data.length + ' of ' + d.total_rows + ' rows. The download has the same limit.');
    show('h2', d.label || 'Display');
    show('pre', JSON.stringify(d.data, null, 2));
  }
}
byId('add').onclick = () => {
  const block = show('div', '', byId('pasted'));
  const name = show('input', '', show('label', 'File name', block));
  name.placeholder = 'data.inc';
  const text = show('textarea', '', show('label', 'Contents', block));
  text.spellcheck = false;
  show('button', 'Remove', block).onclick = () => block.remove();
  name.focus();
};
function finish(message) {
  clearTimeout(timeout);
  worker?.terminate();
  worker = null;
  run.disabled = !modules;
  stop.disabled = true;
  for (const field of document.querySelectorAll('input,select,textarea')) field.disabled = false;
  status.textContent = message;
}
stop.onclick = () => finish('Stopped');
const main = byId('main');
const folder = byId('folder');
const relative = f => f.webkitRelativePath.split('/').slice(1).join('/');
folder.onchange = () => {
  main.replaceChildren(new Option('Use editor', ''));
  for (const file of folder.files) {
    if (/\.gms$/i.test(file.name)) main.add(new Option(relative(file),relative(file)));
  }
};
main.onchange = () => loadProgram([...folder.files].find(f => relative(f) === main.value));
byId('program').onchange = event => {
  main.value = '';
  loadProgram(event.target.files[0]);
};
let generation = 0;
async function loadProgram(file) {
  if (!file) return;
  run.disabled = true;
  const request = ++generation;
  try {
    const text = await file.text();
    if (request !== generation) return;
    source.value = text;
  }
  catch { finish('Cannot read program'); return; }
  finish('Ready');
};
run.onclick = async () => {
  results.replaceChildren();
  urls.splice(0).forEach(url => URL.revokeObjectURL(url));
  run.disabled = true;
  stop.disabled = false;
  for (const field of document.querySelectorAll('input,select,textarea')) field.disabled = true;
  status.textContent = 'Running…';
  let current;
  try {
    current = worker = new Worker('./worker.js', {type:'module'});
    const seconds = Number(byId('seconds').value);
    timeout = setTimeout(() => finish('Stopped after ' + seconds + ' seconds'), seconds * 1000);
    current.onerror = () => finish('Worker failed');
    current.onmessage = ({data}) => {
      if (current !== worker) return;
      finish('');
      report(data.result, data.files);
    };
    const program = source.value, entry = main.value;
    const selected = [...byId('includes').files];
    for (const block of byId('pasted').children) {
      const name = block.querySelector('input').value.trim();
      if (!name || ['.', '..'].includes(name) || /[\\/]/.test(name)) throw Error('Enter a file name without folders');
      selected.push(new File([block.querySelector('textarea').value], name));
    }
    if (new Set(selected.map(f => f.name)).size !== selected.length) throw Error('Duplicate file name');
    const files = await Promise.all(selected.map(async f => [f.name, await f.arrayBuffer()]));
    for (const f of [...folder.files]) {
      if (current !== worker) return;
      files.push([relative(f),await f.arrayBuffer()]);
    }
    if (current === worker) current.postMessage({source:program, files, modules, seconds, main:entry},
      files.map(([,buffer]) => buffer));
  } catch (e) { if (!current || current === worker) finish(e.message); }
};

async function prepare() {
  const offline = byId('offline');
  try {
    const registration = await navigator.serviceWorker.register('./sw.js');
    if (!registration.active) {
      const installing = registration.installing || registration.waiting;
      await new Promise((resolve, reject) => {
        function check() {
          if (installing.state === 'activated') resolve();
          if (installing.state === 'redundant') reject();
        }
        installing.addEventListener('statechange', check);
        check();
      });
    }
    offline.textContent = 'Available offline';
  } catch { offline.textContent = 'Offline storage unavailable'; }
}
await prepare();
try {
  modules = [await WebAssembly.compileStreaming(fetch('engine.wasm'))];
  finish('Ready');
} catch { finish('Cannot load engine'); }
