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
  link.href = URL.createObjectURL(data instanceof Blob ? data : new Blob([data]));
  urls.push(link.href);
}
function report({result, files, json, gdx}) {
  const error = result.error || result.unsupported;
  if (error) {
    status.textContent = 'Declined';
    const where = [error.file, error.line && 'Line ' + error.line].filter(Boolean).join(' ');
    const diagnostic = show('p', [where, error.message].filter(Boolean).join(' — '));
    diagnostic.tabIndex = -1;
    diagnostic.focus();
    return;
  }
  status.textContent = 'Done';
  download('results.json', json);
  if (gdx) download('results.gdx', gdx);
  if (result.gdx_error) show('p','GDX export failed. ' + result.gdx_error);
  for (const [name, data] of files) download(name, data);
  for (const [i,s] of result.solves.entries()) {
    show('h2', s.model + (s.model_status === 2 ? ' · Locally optimal' : s.type === 'cns' || s.type === 'mcp' ? ' · Solved' : ' · Optimal'));
    show('p', (s.objective == null ? '' : 'Objective ' + s.objective + ' · ') + 'Solve status ' + s.solve_status + ' · Model status ' + s.model_status);
    const region = show('div','');
    region.className = 'table-scroll';
    region.tabIndex = 0;
    region.setAttribute('role','region');
    const label = s.model + ' · Solve ' + (i+1);
    region.setAttribute('aria-label',label);
    const table = show('table', '', region);
    table.setAttribute('aria-label',label);
    const head = show('tr', '', table);
    for (const label of ['Variable','Level','Reduced cost']) show('th', label, head).scope = 'col';
    s.columns.slice(0,500).forEach(([name, keys],i) => {
      const row = show('tr','',table);
      show('td', keys.length ? name+'('+keys.join(', ')+')' : name, row);
      show('td', s.primal[i], row);
      show('td', s.reduced_costs[i] ?? '', row);
    });
    if (s.total > 500) show('p','First 500 rows shown. Download for all rows.');
  }
  if (result.state.symbols_omitted || result.before?.symbols_omitted)
    show('p','Large symbol tables omitted from JSON.');
  for (const d of result.state.displays) {
    if (d.total_rows) show('p', 'Showing ' + d.data.length + ' of ' + d.total_rows + ' rows. JSON has the same limit.');
    show('h2', d.label || 'Display');
    show('pre', JSON.stringify(d.data, null, 2)).tabIndex = 0;
  }
}
let includeNumber = 0;
byId('add').onclick = () => {
  const block = show('div', '', byId('pasted'));
  const name = show('input', '', show('label', 'File name', block));
  const number = ++includeNumber;
  name.setAttribute('aria-label','File name for include '+number);
  name.placeholder = 'data.inc';
  const text = show('textarea', '', show('label', 'Contents', block));
  text.spellcheck = false;
  text.setAttribute('aria-label','Contents for include '+number);
  const remove = show('button', 'Remove', block);
  remove.setAttribute('aria-label','Remove include '+number);
  remove.onclick = () => { block.remove(); byId('add').focus(); };
  name.focus();
};
function finish(message) {
  clearTimeout(timeout);
  worker?.terminate();
  worker = null;
  run.disabled = !modules;
  stop.disabled = true;
  for (const field of document.querySelectorAll('input,select,textarea,#add,#pasted button')) field.disabled = false;
  status.textContent = message;
  if (message.startsWith('Stopped')) run.focus();
  else if (message && message !== 'Ready') status.focus();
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
  for (const field of document.querySelectorAll('input,select,textarea,#add,#pasted button')) field.disabled = true;
  status.textContent = 'Running…';
  stop.focus();
  let current;
  try {
    current = worker = new Worker('./worker.js', {type:'module'});
    const seconds = Number(byId('seconds').value);
    timeout = setTimeout(() => finish('Stopped after ' + seconds + ' seconds'), seconds * 1000);
    current.onerror = () => finish('Worker failed');
    current.onmessage = ({data}) => {
      if (current !== worker) return;
      finish('');
      report(data);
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
    if (current === worker) current.postMessage({source:program, files, modules, seconds, main:entry, preview:true, gdx:byId("gdx").checked},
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
    const notice = () => {
      offline.textContent = registration.waiting
        ? 'Update ready. Save your work and close all tabs for this page.'
        : 'Available offline';
    };
    function watchUpdate() {
      const update = registration.installing;
      update?.addEventListener('statechange', () => {
        if (update.state === 'installed') notice();
        if (update.state === 'redundant' && registration.active)
          offline.textContent = 'Update failed. The saved version still works.';
      });
    }
    registration.addEventListener('updatefound', watchUpdate);
    watchUpdate();
    notice();
  } catch { offline.textContent = 'Offline copy unavailable. Check storage and reload while connected.'; }
}
await prepare();
try {
  modules = [await WebAssembly.compileStreaming(fetch('engine.wasm'))];
  finish('Ready');
} catch { finish('Cannot load engine. Reconnect and reload.'); }
