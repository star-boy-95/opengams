import {records} from './records.js';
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
function resultTable(label, headings, parent = results) {
  const region = show('div','',parent);
  region.className = 'table-scroll';
  region.tabIndex = 0;
  region.setAttribute('role','region');
  region.setAttribute('aria-label',label);
  const table = show('table','',region);
  table.setAttribute('aria-label',label);
  const head = show('tr','',table);
  for (const name of headings) show('th',name,head).scope = 'col';
  return table;
}
function solutionTable(parent,label,kind,price,items,levels,prices,total) {
  const table = resultTable(label,[kind,'Level',price],parent);
  items.forEach(([name,keys],i) => {
    const row = show('tr','',table);
    show('td',keys.length ? name+'('+keys.join(', ')+')' : name,row);
    show('td',levels[i] ?? '',row);
    show('td',prices[i] ?? '',row);
  });
  if (total > items.length) show('p','First 500 rows shown. Download for all rows.',parent);
}
function report({result, files, json, gdx, csv, listing, listingPreview, listingTruncated}) {
  if (listing) {
    download('results.lst', listing);
    const details = show('details','');
    show('summary','Listing',details);
    show('pre',listingPreview,details).tabIndex = 0;
    if (listingTruncated) show('p','Download the listing for the rest.',details);
  }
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
  download('results.csv', csv);
  if (gdx) download('results.gdx', gdx);
  if (result.gdx_error) show('p','GDX export failed. ' + result.gdx_error);
  for (const [name, data] of files) download(/^results\.(json|gdx|csv|lst)$/i.test(name) ? 'model-'+name : name, data);
  for (const [i,s] of result.solves.entries()) {
    show('h2', s.model + (s.model_status === 2 ? ' · Locally optimal' : s.type === 'cns' || s.type === 'mcp' ? ' · Solved' : ' · Optimal'));
    show('p', (s.objective == null ? '' : 'Objective ' + s.objective + ' · ') + 'Solve status ' + s.solve_status + ' · Model status ' + s.model_status);
    const label = s.model+' · Solve '+(i+1);
    const tables = parent => {
      solutionTable(parent,label,'Variable','Reduced cost',s.columns,s.primal,s.reduced_costs,s.total);
      if (s.rowCount) solutionTable(parent,label+' · Equations','Equation','Dual',s.rows,s.levels,s.duals,s.rowCount);
    };
    if (i === 0) tables(results);
    else {
      const details = show('details','');
      show('summary',label+' · Tables',details);
      details.ontoggle = () => {
        if (details.open) tables(details);
        else details.querySelectorAll(':scope > div,:scope > p').forEach(node=>node.remove());
      };
    }
  }
  if (result.state.symbols_omitted || result.before?.symbols_omitted)
    show('p','Large symbol tables omitted from JSON.');
  for (const [i,d] of result.state.displays.entries()) {
    if (d.total_rows) show('p', 'Showing ' + d.data.length + ' of ' + d.total_rows + ' rows. JSON and CSV have the same display limit.');
    show('h2', d.label || 'Display');
    if (!Array.isArray(d.data)) {
      show('pre',String(d.data)).tabIndex = 0;
      continue;
    }
    const table = resultTable((d.label || 'Display')+' · Display '+(i+1), ['Indices','Value']);
    for (const [keys,value] of records(d)) {
      const row = show('tr','',table);
      show('td',JSON.stringify(keys),row);
      show('td',value,row);
    }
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
const programFiles = byId('program'), entryFile = byId('entry');
main.onchange = () => {
  if (main.value) {
    programFiles.value = '';
    entryFile.replaceChildren();
    byId('entryLabel').hidden = true;
    loadProgram([...folder.files].find(f => relative(f) === main.value));
  }
};
entryFile.onchange = () => loadProgram(programFiles.files[entryFile.selectedIndex]);
programFiles.onchange = () => {
  main.value = '';
  folder.value = '';
  folder.onchange();
  const files = [...programFiles.files];
  entryFile.replaceChildren(...files.map(f=>new Option(f.name,f.name)));
  byId('entryLabel').hidden = files.length < 2;
  entryFile.selectedIndex = Math.max(0,files.findIndex(f=>/\.gms$/i.test(f.name)));
  entryFile.onchange();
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
  catch { if (request === generation) finish('Cannot read program'); return; }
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
    current.onerror = () => finish('Worker stopped unexpectedly. The browser may be out of memory. No results were accepted.');
    current.onmessage = ({data}) => {
      if (current !== worker) return;
      finish('');
      report(data);
    };
    const program = source.value, entry = main.value;
    const selected = [...byId('includes').files,
      ...[...programFiles.files].filter((_,i)=>i !== entryFile.selectedIndex)];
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
    if (current === worker) current.postMessage({source:program, files, modules, seconds, main:entry, preview:true, listing:byId('listing').checked, gdx:byId("gdx").checked},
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
