import {records, comparisonCsv} from './records.js';
const byId = id => document.getElementById(id);
const runBtn = byId('run'), compareBtn = byId('run-compare'), stopBtn = byId('stop');
const statusEl = byId('status'), resultsEl = byId('results'), sourceEl = byId('source');
const comparisonEl = byId('comparison'), progressLogEl = byId('progressLog');
const liveProgressEl = byId('liveProgress'), progressTextEl = byId('progressText');
const progressElapsedEl = byId('progressElapsed'), progressBarEl = byId('progressBar');
const mainEl = byId('main-content');

const PRESETS = {
  factory: `* Maximize production with a limited supply of labour.
scalar labour_limit /120/, labour_per_unit /3/;
positive variable units;
equation labour;
labour.. labour_per_unit * units =l= labour_limit;
model factory /all/;
solve factory using lp maximizing units;
display units.l;`,
  transport: `* Classic Dantzig transportation LP with editable supply, demand, and freight cost.
sets i /seattle, san-diego/, j /new-york, chicago, topeka/;
scalar f /90/;
parameters
  a(i) /seattle 350, san-diego 600/
  b(j) /new-york 325, chicago 300, topeka 275/;
table d(i,j)
            new-york chicago topeka
  seattle        2.5     1.7    1.8
  san-diego      2.5     1.8    1.4;
parameter c(i,j);
c(i,j) = f * d(i,j) / 1000;
positive variables x(i,j);
variable z;
equations cost, supply(i), demand(j);
cost.. z =e= sum((i,j), c(i,j) * x(i,j));
supply(i).. sum(j, x(i,j)) =l= a(i);
demand(j).. sum(i, x(i,j)) =g= b(j);
model transport /all/;
solve transport using lp minimizing z;
display x.l, z.l;`,
  'dynamic-cns': `* 5-year recursive-dynamic multi-region trade CNS with editable TFP shock.
sets i /s1*s6/, r /r1*r3/, t /y2025*y2029/;
scalar tfp_shock /1.0/, annual_growth /0.02/;
parameter base_prod(i,r), prod(i,r), real_out(t), price_idx(t);
base_prod(i,r) = 1 + 0.04 * ord(i)/card(i) * ord(r)/card(r);
positive variables p(i,r), q(i,r);
p.lo(i,r) = 0.01;
p.l(i,r) = 1;
q.l(i,r) = 1;
equations cost(i,r), market(i,r);
cost(i,r).. p(i,r)*prod(i,r) =e= p(i--1,r)**0.2 * p(i,r++1)**0.1;
market(i,r).. p(i,r)*q(i,r) =e= 0.7 + 0.2*p(i++1,r)*q(i++1,r)
    + 0.1*p(i,r--1)*q(i,r--1);
model trade_dyn /all/;
loop(t,
  prod(i,r) = base_prod(i,r) * tfp_shock * power(1 + annual_growth, ord(t) - 1);
  solve trade_dyn using cns;
  real_out(t) = sum((i,r), q.l(i,r));
  price_idx(t) = sum((i,r), p.l(i,r)) / (card(i) * card(r));
);
display real_out, price_idx;`
};

let modules, worker = null, timeout = null, ticker = null;
let workerGen = 0, runSeq = 0, busy = false;
let baselineRun = null, lastRunSource = null, discoveredForSource = null;
const resultUrls = [];
const compareUrls = [];
let progressEvents = [];

function show(tag, text, parent = resultsEl) {
  const node = document.createElement(tag);
  if (text !== '') node.textContent = text;
  parent.append(node);
  return node;
}

function fmtNum(value) {
  if (value == null || value === '') return '—';
  if (typeof value !== 'number') return String(value);
  if (!Number.isFinite(value)) return String(value);
  if (value === 0) return '0';
  if (Math.abs(value) < 1e-4 || Math.abs(value) >= 1e7) return value.toExponential(4);
  return Number(value.toPrecision(8)).toString();
}

function fmtPct(base, next) {
  if (typeof base !== 'number' || typeof next !== 'number' || !Number.isFinite(base) || !Number.isFinite(next)) return '—';
  if (Math.abs(base) <= 1e-12) return Math.abs(next - base) <= 1e-12 ? '0.00%' : '—';
  const pct = ((next - base) / Math.abs(base)) * 100;
  return (pct >= 0 ? '+' : '') + pct.toFixed(2) + '%';
}

function download(name, data, parent = resultsEl, pool = resultUrls) {
  const link = show('a', name, parent);
  link.download = name;
  link.href = URL.createObjectURL(data instanceof Blob ? data : new Blob([data]));
  pool.push(link.href);
  return link;
}

function resultTable(label, headings, parent = resultsEl, captionText = '') {
  const region = show('div', '', parent);
  region.className = 'table-scroll';
  region.tabIndex = 0;
  region.setAttribute('role', 'region');
  region.setAttribute('aria-label', label);
  const table = show('table', '', region);
  table.setAttribute('aria-label', label);
  const cap = show('caption', captionText || label, table);
  cap.className = 'sr-only';
  const thead = show('thead', '', table);
  const head = show('tr', '', thead);
  for (const name of headings) show('th', name, head).scope = 'col';
  return show('tbody', '', table);
}

function solutionTable(parent, label, kind, price, items, levels, prices, total) {
  const tbody = resultTable(label, [kind, 'Level', price], parent);
  items.forEach(([name, keys], i) => {
    const row = show('tr', '', tbody);
    show('td', keys.length ? name + '(' + keys.join(', ') + ')' : name, row);
    show('td', levels[i] ?? '', row);
    show('td', prices[i] ?? '', row);
  });
  if (total > items.length) show('p', 'First 500 rows shown. Download for all rows.', parent);
}

// --- WAI-ARIA Tablist ---
const tabs = [...document.querySelectorAll('[role="tab"]')];
const tabpanels = [...document.querySelectorAll('[role="tabpanel"]')];
function switchTab(name, focusTab = false) {
  for (const tab of tabs) {
    const active = tab.dataset.tab === name;
    tab.setAttribute('aria-selected', active ? 'true' : 'false');
    tab.tabIndex = active ? 0 : -1;
    if (active && focusTab) tab.focus();
  }
  for (const panel of tabpanels) {
    panel.hidden = panel.id !== 'tab-' + name;
  }
}
for (const tab of tabs) {
  tab.onclick = () => switchTab(tab.dataset.tab, false);
}
const tablist = document.querySelector('[role="tablist"]');
tablist.addEventListener('keydown', event => {
  const current = tabs.indexOf(event.target);
  if (current === -1) return;
  let next = -1;
  if (event.key === 'ArrowRight') next = (current + 1) % tabs.length;
  else if (event.key === 'ArrowLeft') next = (current - 1 + tabs.length) % tabs.length;
  else if (event.key === 'Home') next = 0;
  else if (event.key === 'End') next = tabs.length - 1;
  else return;
  event.preventDefault();
  switchTab(tabs[next].dataset.tab, true);
});

// --- Progress streaming view ---
function renderProgressLog() {
  progressLogEl.replaceChildren();
  if (!progressEvents.length) {
    const empty = show('p', 'Structured Web Worker phases and solve-by-solve status updates appear here when a model runs.', progressLogEl);
    empty.className = 'hint';
    return;
  }
  const solves = progressEvents.filter(e => e.phase === 'solve');
  if (solves.length) {
    show('h3', `Solve progress (${solves.length})`, progressLogEl);
    const tbody = resultTable('Worker solve progress', ['Scenario', 'Solve', 'Model', 'Type', 'Solver', 'Status', 'Objective', 'Max residual', 'Elapsed (ms)'], progressLogEl);
    for (const s of solves) {
      const row = show('tr', '', tbody);
      show('td', s.scenario || 'Run', row);
      show('td', `${s.index}/${s.total}`, row);
      show('td', s.model, row);
      show('td', String(s.modelType || '').toUpperCase(), row);
      show('td', s.solver || '—', row);
      show('td', `M${s.model_status} / S${s.solve_status}`, row);
      show('td', fmtNum(s.objective), row);
      show('td', fmtNum(s.max_residual), row);
      show('td', String(s.elapsedMs ?? 0), row);
    }
  }
  show('h3', 'Worker phase timeline', progressLogEl);
  const tbody = resultTable('Worker phase timeline', ['Elapsed (ms)', 'Scenario', 'Phase', 'Detail'], progressLogEl);
  for (const ev of progressEvents) {
    const row = show('tr', '', tbody);
    show('td', String(ev.elapsedMs ?? 0), row);
    show('td', ev.scenario || 'Run', row);
    show('td', ev.phase, row);
    show('td', ev.message || '', row);
  }
}

function recordProgress(ev, stepIndex = 0, stepCount = 1) {
  progressEvents.push(ev);
  progressTextEl.textContent = (ev.scenario ? ev.scenario + ': ' : '') + (ev.message || ev.phase);
  const phaseFraction = {init: 0.1, 'solver-load': 0.25, execute: 0.45, validate: 0.7, solve: 0.85, export: 0.95}[ev.phase] ?? 0.5;
  let frac = phaseFraction;
  if (ev.phase === 'solve' && ev.total > 0) {
    frac = 0.6 + 0.3 * (ev.index / ev.total);
  }
  progressBarEl.value = Math.min(100, Math.round(((stepIndex + frac) / stepCount) * 100));
  progressBarEl.hidden = false;
  renderProgressLog();
}

// --- Parameter shock inputs & auto-discovered parameters ---
let shockNumber = 0;
function addShockRow(initialName = '', initialValue = '') {
  const row = show('div', '', byId('shocks'));
  row.className = 'shock-row';
  const num = ++shockNumber;
  const nameLabel = show('label', 'Parameter or --macro', row);
  const nameInput = show('input', '', nameLabel);
  nameInput.type = 'text';
  nameInput.value = initialName;
  nameInput.placeholder = "labour_limit or a('seattle') or --tax";
  nameInput.setAttribute('aria-label', 'Parameter name for shock ' + num);

  const valLabel = show('label', 'Value', row);
  const valInput = show('input', '', valLabel);
  valInput.type = 'text';
  valInput.value = initialValue;
  valInput.placeholder = '150';
  valInput.setAttribute('aria-label', 'Value for shock ' + num);

  const remove = show('button', 'Delete shock', row);
  remove.type = 'button';
  remove.setAttribute('aria-label', 'Remove parameter shock ' + num);
  remove.onclick = () => { row.remove(); byId('add-shock').focus(); };
  return nameInput;
}

byId('add-shock').onclick = () => {
  addShockRow().focus();
};

function sanitizeId(raw) {
  return String(raw).toLowerCase().replace(/[^a-z0-9_-]+/g, '-').replace(/^-+|-+$/g, '') || 'param';
}

function updateParamCount(shown, total) {
  const badge = byId('paramCount');
  badge.textContent = total === 0 ? '0 parameters' : `Showing ${shown} of ${total} parameters`;
}

function renderDiscoveredParams(paramInfo) {
  const box = byId('discoveredBox');
  const grid = byId('discoveredParams');
  const filter = byId('paramFilter');
  const items = paramInfo?.items || [];
  if (!items.length) {
    box.hidden = true;
    grid.replaceChildren();
    updateParamCount(0, 0);
    return;
  }
  box.hidden = false;
  filter.value = '';
  const usedIds = new Set();
  const frag = document.createDocumentFragment();
  for (const item of items) {
    const baseId = 'og-param-' + sanitizeId(item.label);
    let inputId = baseId;
    let suffix = 2;
    while (usedIds.has(inputId)) inputId = `${baseId}-${suffix++}`;
    usedIds.add(inputId);

    const cell = document.createElement('div');
    cell.className = 'param-field';
    cell.dataset.search = `${item.label} ${item.description}`.toLowerCase();

    const lbl = document.createElement('label');
    lbl.setAttribute('for', inputId);
    lbl.textContent = item.description ? `${item.label} — ${item.description}` : item.label;

    const inp = document.createElement('input');
    inp.type = 'number';
    inp.step = 'any';
    inp.id = inputId;
    inp.dataset.param = item.param;
    inp.dataset.index = item.index ?? '';
    inp.dataset.orig = String(item.value);
    inp.value = String(item.value);

    cell.append(lbl, inp);
    frag.append(cell);
  }
  grid.replaceChildren(frag);
  updateParamCount(items.length, paramInfo.total || items.length);
}

byId('paramFilter').oninput = () => {
  const q = byId('paramFilter').value.trim().toLowerCase();
  const fields = [...byId('discoveredParams').querySelectorAll('.param-field')];
  let shown = 0;
  for (const el of fields) {
    const match = !q || (el.dataset.search || '').includes(q);
    el.hidden = !match;
    if (match) shown += 1;
  }
  updateParamCount(shown, fields.length);
};

byId('reset-shocks').onclick = () => {
  byId('shocks').replaceChildren();
  for (const inp of byId('discoveredParams').querySelectorAll('input')) {
    inp.value = inp.dataset.orig;
  }
  statusEl.textContent = 'Shocks reset';
};

function parseShockTarget(rawName) {
  const name = rawName.trim();
  if (!name) throw Error('Enter a parameter name for each shock row.');
  if (name.startsWith('--')) {
    if (name.length < 3 || /\s/.test(name)) throw Error('Invalid macro name: ' + name);
    return {kind: 'macro', key: name};
  }
  const paren = /^([A-Za-z_][A-Za-z0-9_]*)\s*\((.+)\)$/.exec(name);
  if (paren) {
    const param = paren[1].toLowerCase();
    const parts = paren[2].split(',').map(p => p.trim().replace(/^['"]|['"]$/g, '')).filter(Boolean);
    if (!parts.length) throw Error('Missing index in parameter override: ' + name);
    return {kind: 'indexed', param, index: parts.join('.')};
  }
  if (name.includes('.')) {
    const [param, ...rest] = name.split('.');
    const index = rest.join('.').trim();
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(param) || !index) throw Error('Invalid parameter override: ' + name);
    return {kind: 'indexed', param: param.toLowerCase(), index};
  }
  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) throw Error('Invalid parameter name: ' + name);
  return {kind: 'scalar', param: name.toLowerCase()};
}

function collectShocks() {
  const paramOverrides = {};
  const gamsArgs = {};
  const labels = [];

  if (discoveredForSource === sourceEl.value) {
    for (const inp of byId('discoveredParams').querySelectorAll('input')) {
      const val = Number(inp.value);
      const orig = Number(inp.dataset.orig);
      if (!Number.isFinite(val)) throw Error(`Enter a finite number for ${inp.dataset.param}.`);
      if (Math.abs(val - orig) <= 1e-12) continue;
      const p = inp.dataset.param;
      const idx = inp.dataset.index;
      if (idx) {
        if (typeof paramOverrides[p] !== 'object' || paramOverrides[p] === null) paramOverrides[p] = {};
        paramOverrides[p][idx] = val;
        labels.push(`${p}('${idx}')=${val}`);
      } else {
        paramOverrides[p] = val;
        labels.push(`${p}=${val}`);
      }
    }
  }

  for (const row of byId('shocks').querySelectorAll('.shock-row')) {
    const [nameEl, valEl] = row.querySelectorAll('input');
    const rawName = nameEl.value.trim();
    const rawVal = valEl.value.trim();
    if (!rawName && !rawVal) continue;
    const target = parseShockTarget(rawName);
    if (target.kind === 'macro') {
      if (!rawVal) throw Error(`Enter a value for ${target.key}.`);
      gamsArgs[target.key] = rawVal;
      labels.push(`${target.key}=${rawVal}`);
    } else {
      const num = Number(rawVal);
      if (!rawVal || !Number.isFinite(num)) throw Error(`Enter a numeric value for ${rawName}.`);
      if (target.kind === 'scalar') {
        paramOverrides[target.param] = num;
        labels.push(`${target.param}=${num}`);
      } else {
        if (typeof paramOverrides[target.param] !== 'object' || paramOverrides[target.param] === null) {
          paramOverrides[target.param] = {};
        }
        paramOverrides[target.param][target.index] = num;
        labels.push(`${target.param}('${target.index}')=${num}`);
      }
    }
  }
  return {paramOverrides, gamsArgs, labels};
}

// --- Scenario comparison rendering ---
function renderComparison(baseline, shocked, shockLabels) {
  compareUrls.splice(0).forEach(url => URL.revokeObjectURL(url));
  comparisonEl.replaceChildren();
  const bSolve = baseline?.result?.solves?.at(-1);
  const sSolve = shocked?.result?.solves?.at(-1);
  if (!bSolve || !sSolve) {
    show('p', 'Both baseline and shocked runs must complete with at least one solve to compare.', comparisonEl);
    return;
  }

  const bar = show('div', '', comparisonEl);
  bar.className = 'export-bar';
  show('span', 'Local export:', bar);
  download('comparison.csv', comparisonCsv(baseline.result, shocked.result), bar, compareUrls);

  show('h3', 'Scenario summary', comparisonEl);
  const summaryBody = resultTable('Scenario summary', ['Scenario', 'Shocks', 'Model', 'Status', 'Objective', 'Delta', 'Delta (%)', 'Max residual', 'Time (ms)'], comparisonEl);
  const addSummary = (name, shocks, solve, elapsedMs, refObj) => {
    const row = show('tr', '', summaryBody);
    show('td', name, row);
    show('td', shocks, row);
    show('td', solve.model, row);
    show('td', `M${solve.model_status} / S${solve.solve_status}`, row);
    show('td', fmtNum(solve.objective), row);
    show('td', refObj == null || solve.objective == null ? '—' : fmtNum(solve.objective - refObj), row);
    show('td', refObj == null ? '—' : fmtPct(refObj, solve.objective), row);
    show('td', fmtNum(solve.max_residual), row);
    show('td', String(elapsedMs ?? 0), row);
  };
  addSummary('Baseline', 'None', bSolve, baseline.elapsedMs, null);
  addSummary('Shocked', shockLabels.join(', ') || 'None', sSolve, shocked.elapsedMs, bSolve.objective);

  const labelKey = ([name, keys]) => keys.length ? `${name}(${keys.join(', ')})` : name;
  const bVars = new Map(bSolve.columns.map((c, i) => [labelKey(c), bSolve.primal[i]]));
  const sVars = new Map(sSolve.columns.map((c, i) => [labelKey(c), sSolve.primal[i]]));
  const varKeys = [...new Set([...bVars.keys(), ...sVars.keys()])];
  show('h3', `Primal comparison (${varKeys.length} variables shown)`, comparisonEl);
  const varBody = resultTable('Primal scenario comparison', ['Variable', 'Baseline (.l)', 'Shocked (.l)', 'Delta', 'Delta (%)'], comparisonEl);
  for (const k of varKeys) {
    const bv = bVars.get(k) ?? 0;
    const sv = sVars.get(k) ?? 0;
    const row = show('tr', '', varBody);
    show('td', k, row);
    show('td', fmtNum(bv), row);
    show('td', fmtNum(sv), row);
    show('td', fmtNum(sv - bv), row);
    show('td', fmtPct(bv, sv), row);
  }

  if (bSolve.rowCount || sSolve.rowCount) {
    const bEqs = new Map(bSolve.rows.map((r, i) => [labelKey(r), bSolve.duals[i]]));
    const sEqs = new Map(sSolve.rows.map((r, i) => [labelKey(r), sSolve.duals[i]]));
    const eqKeys = [...new Set([...bEqs.keys(), ...sEqs.keys()])];
    show('h3', `Dual comparison (${eqKeys.length} equations shown)`, comparisonEl);
    const eqBody = resultTable('Dual scenario comparison', ['Equation', 'Baseline (.m)', 'Shocked (.m)', 'Delta', 'Delta (%)'], comparisonEl);
    for (const k of eqKeys) {
      const bv = bEqs.get(k) ?? 0;
      const sv = sEqs.get(k) ?? 0;
      const row = show('tr', '', eqBody);
      show('td', k, row);
      show('td', fmtNum(bv), row);
      show('td', fmtNum(sv), row);
      show('td', fmtNum(sv - bv), row);
      show('td', fmtPct(bv, sv), row);
    }
  }
}

// --- Primary results rendering ---
function report(reply) {
  const {result, files, json, gdx, csv, listing, listingPreview, listingTruncated} = reply;
  if (listing) {
    const bar = show('div', '', resultsEl);
    bar.className = 'export-bar';
    download('results.lst', listing, bar);
    const details = show('details', '', resultsEl);
    show('summary', 'Listing', details);
    show('pre', listingPreview, details).tabIndex = 0;
    if (listingTruncated) show('p', 'Download the listing for the rest.', details);
  }
  const error = result.error || result.unsupported;
  if (error) {
    statusEl.textContent = 'Declined';
    const where = [error.file, error.line && 'Line ' + error.line].filter(Boolean).join(' ');
    const diagnostic = show('p', [where, error.message].filter(Boolean).join(' — '), resultsEl);
    diagnostic.className = 'alert-error';
    diagnostic.setAttribute('role', 'alert');
    diagnostic.tabIndex = -1;
    switchTab('results');
    diagnostic.focus();
    return false;
  }
  statusEl.textContent = 'Done';
  const exportsBar = show('div', '', resultsEl);
  exportsBar.className = 'export-bar';
  exportsBar.setAttribute('role', 'region');
  exportsBar.setAttribute('aria-label', 'Local downloads');
  download('results.json', json, exportsBar);
  download('results.csv', csv, exportsBar);
  if (gdx) download('results.gdx', gdx, exportsBar);
  for (const [name, data] of files) {
    download(/^results\.(json|gdx|csv|lst)$/i.test(name) ? 'model-' + name : name, data, exportsBar);
  }
  if (result.gdx_error) show('p', 'GDX export failed. ' + result.gdx_error);

  for (const [i, s] of result.solves.entries()) {
    show('h2', s.model + (s.model_status === 2 ? ' · Locally optimal' : s.type === 'cns' || s.type === 'mcp' ? ' · Solved' : ' · Optimal'));
    const parts = [];
    if (s.objective != null) parts.push('Objective ' + s.objective);
    parts.push('Solve status ' + s.solve_status);
    parts.push('Model status ' + s.model_status);
    if (s.max_residual != null) parts.push('Max residual ' + fmtNum(s.max_residual));
    if (s.solver) parts.push('Solver ' + s.solver);
    show('p', parts.join(' · '));
    const label = s.model + ' · Solve ' + (i + 1);
    const tables = parent => {
      solutionTable(parent, label, 'Variable', 'Reduced cost', s.columns, s.primal, s.reduced_costs, s.total);
      if (s.rowCount) solutionTable(parent, label + ' · Equations', 'Equation', 'Dual', s.rows, s.levels, s.duals, s.rowCount);
    };
    if (i === 0) tables(resultsEl);
    else {
      const details = show('details', '', resultsEl);
      show('summary', label + ' · Tables', details);
      details.ontoggle = () => {
        if (details.open) tables(details);
        else details.querySelectorAll(':scope > div,:scope > p').forEach(node => node.remove());
      };
    }
  }
  if (result.state.symbols_omitted || result.before?.symbols_omitted)
    show('p', 'Large symbol tables omitted from JSON.');
  for (const [i, d] of result.state.displays.entries()) {
    if (d.total_rows) show('p', 'Showing ' + d.data.length + ' of ' + d.total_rows + ' rows. JSON and CSV have the same display limit.');
    show('h2', d.label || 'Display');
    if (!Array.isArray(d.data)) {
      show('pre', String(d.data)).tabIndex = 0;
      continue;
    }
    const tbody = resultTable((d.label || 'Display') + ' · Display ' + (i + 1), ['Indices', 'Value']);
    for (const [keys, value] of records(d)) {
      const row = show('tr', '', tbody);
      show('td', JSON.stringify(keys), row);
      show('td', value, row);
    }
  }
  return true;
}

// --- Pasted includes ---
let includeNumber = 0;
byId('add').onclick = () => {
  const block = show('div', '', byId('pasted'));
  const name = show('input', '', show('label', 'File name', block));
  const number = ++includeNumber;
  name.setAttribute('aria-label', 'File name for include ' + number);
  name.placeholder = 'data.inc';
  const text = show('textarea', '', show('label', 'Contents', block));
  text.spellcheck = false;
  text.setAttribute('aria-label', 'Contents for include ' + number);
  const remove = show('button', 'Remove', block);
  remove.type = 'button';
  remove.setAttribute('aria-label', 'Remove include ' + number);
  remove.onclick = () => { block.remove(); byId('add').focus(); };
  name.focus();
};

// --- Worker lifecycle, cancel & clean respawn ---
function setControlsDisabled(disabled) {
  for (const field of document.querySelectorAll('input,select,textarea,#add,#pasted button,#load-preset,#add-shock,#reset-shocks,#shocks button')) {
    field.disabled = disabled;
  }
}

function spawnWorker() {
  worker?.terminate();
  worker = new Worker('./worker.js', {type: 'module'});
  workerGen += 1;
  document.documentElement.dataset.workerGen = String(workerGen);
  return new Promise((resolve, reject) => {
    const current = worker;
    const onMessage = ({data}) => {
      if (data?.type === 'ready') {
        current.removeEventListener('message', onMessage);
        current.removeEventListener('error', onError);
        resolve(current);
      }
    };
    const onError = err => {
      current.removeEventListener('message', onMessage);
      current.removeEventListener('error', onError);
      reject(err);
    };
    current.addEventListener('message', onMessage);
    current.addEventListener('error', onError);
    current.postMessage({type: 'ping'});
  });
}

async function finish(message, {respawn = false} = {}) {
  runSeq += 1;
  busy = false;
  clearTimeout(timeout);
  clearInterval(ticker);
  timeout = null;
  ticker = null;
  mainEl.removeAttribute('aria-busy');
  liveProgressEl.hidden = true;
  progressBarEl.value = 0;
  progressTextEl.textContent = 'Idle';
  progressElapsedEl.textContent = '';

  if (respawn) {
    worker?.terminate();
    worker = null;
    try { await spawnWorker(); }
    catch { /* next run will attempt fresh spawn */ }
  }

  runBtn.disabled = !modules;
  compareBtn.disabled = !modules;
  stopBtn.disabled = true;
  setControlsDisabled(false);
  if (message !== undefined) statusEl.textContent = message;
  if (message && message.startsWith('Stopped')) runBtn.focus();
  else if (message && message !== 'Ready') statusEl.focus();
}

stopBtn.onclick = () => {
  if (!busy) return;
  resultsEl.replaceChildren();
  progressEvents = [];
  renderProgressLog();
  finish('Stopped', {respawn: true});
};

// --- Files, folders & presets ---
const mainSelect = byId('main');
const folderInput = byId('folder');
const relative = f => f.webkitRelativePath.split('/').slice(1).join('/');
folderInput.onchange = () => {
  mainSelect.replaceChildren(new Option('Use editor', ''));
  for (const file of folderInput.files) {
    if (/\.gms$/i.test(file.name)) mainSelect.add(new Option(relative(file), relative(file)));
  }
};
const programFiles = byId('program'), entryFile = byId('entry');
mainSelect.onchange = () => {
  if (mainSelect.value) {
    programFiles.value = '';
    entryFile.replaceChildren();
    byId('entryLabel').hidden = true;
    loadProgram([...folderInput.files].find(f => relative(f) === mainSelect.value));
  }
};
entryFile.onchange = () => loadProgram(programFiles.files[entryFile.selectedIndex]);
programFiles.onchange = () => {
  mainSelect.value = '';
  folderInput.value = '';
  folderInput.onchange();
  const files = [...programFiles.files];
  entryFile.replaceChildren(...files.map(f => new Option(f.name, f.name)));
  byId('entryLabel').hidden = files.length < 2;
  entryFile.selectedIndex = Math.max(0, files.findIndex(f => /\.gms$/i.test(f.name)));
  entryFile.onchange();
};

byId('load-preset').onclick = () => {
  const key = byId('preset').value;
  if (!PRESETS[key]) return;
  sourceEl.value = PRESETS[key];
  baselineRun = null;
  lastRunSource = null;
  byId('shocks').replaceChildren();
  renderDiscoveredParams({items: [], total: 0});
  statusEl.textContent = 'Ready';
  sourceEl.focus();
};

let generation = 0;
async function loadProgram(file) {
  if (!file) return;
  runBtn.disabled = true;
  compareBtn.disabled = true;
  const request = ++generation;
  try {
    const text = await file.text();
    if (request !== generation) return;
    sourceEl.value = text;
    baselineRun = null;
    lastRunSource = null;
    renderDiscoveredParams({items: [], total: 0});
  } catch {
    if (request === generation) finish('Cannot read program');
    return;
  }
  finish('Ready');
}

async function gatherInputFiles() {
  const selected = [
    ...byId('includes').files,
    ...[...programFiles.files].filter((_, i) => i !== entryFile.selectedIndex)
  ];
  for (const block of byId('pasted').children) {
    const name = block.querySelector('input').value.trim();
    if (!name || ['.', '..'].includes(name) || /[\\/]/.test(name)) throw Error('Enter a file name without folders');
    selected.push(new File([block.querySelector('textarea').value], name));
  }
  if (new Set(selected.map(f => f.name)).size !== selected.length) throw Error('Duplicate file name');
  const files = await Promise.all(selected.map(async f => [f.name, new Uint8Array(await f.arrayBuffer())]));
  for (const f of [...folderInput.files]) {
    files.push([relative(f), new Uint8Array(await f.arrayBuffer())]);
  }
  return files;
}

function runWorkerJob(activeId, job, stepIndex, stepCount) {
  return new Promise((resolve, reject) => {
    const current = worker;
    const onMessage = ({data}) => {
      if (activeId !== runSeq || current !== worker) {
        current.removeEventListener('message', onMessage);
        current.removeEventListener('error', onError);
        return;
      }
      if (data?.type === 'progress') {
        recordProgress(data, stepIndex, stepCount);
        return;
      }
      current.removeEventListener('message', onMessage);
      current.removeEventListener('error', onError);
      resolve(data);
    };
    const onError = () => {
      current.removeEventListener('message', onMessage);
      current.removeEventListener('error', onError);
      reject(Error('Worker stopped unexpectedly. The browser may be out of memory. No results were accepted.'));
    };
    current.addEventListener('message', onMessage);
    current.addEventListener('error', onError);
    const clonedFiles = job.files.map(([name, bytes]) => {
      const copy = bytes.slice();
      return [name, copy.buffer];
    });
    current.postMessage(
      {...job, files: clonedFiles, runId: activeId, progress: true},
      clonedFiles.map(([, buffer]) => buffer)
    );
  });
}

async function executeRun({compare = false} = {}) {
  if (busy || !modules) return;
  resultsEl.replaceChildren();
  resultUrls.splice(0).forEach(url => URL.revokeObjectURL(url));
  progressEvents = [];
  renderProgressLog();

  let shocks;
  try {
    shocks = collectShocks();
  } catch (e) {
    finish(e.message);
    return;
  }
  if (compare && !shocks.labels.length) {
    finish('Add or edit at least one parameter shock to compare against baseline.');
    return;
  }

  busy = true;
  const activeId = ++runSeq;
  runBtn.disabled = true;
  compareBtn.disabled = true;
  stopBtn.disabled = false;
  setControlsDisabled(true);
  mainEl.setAttribute('aria-busy', 'true');
  statusEl.textContent = compare ? 'Running baseline vs shocked…' : 'Running…';
  liveProgressEl.hidden = false;
  progressTextEl.textContent = 'Starting Web Worker…';
  progressBarEl.value = 5;
  progressBarEl.hidden = false;
  const runStart = performance.now();
  progressElapsedEl.textContent = '0.0 s';
  ticker = setInterval(() => {
    if (activeId !== runSeq) return;
    progressElapsedEl.textContent = ((performance.now() - runStart) / 1000).toFixed(1) + ' s';
  }, 150);
  stopBtn.focus();

  try {
    if (!worker) await spawnWorker();
    if (activeId !== runSeq) return;
    const seconds = Number(byId('seconds').value);
    const budgetMs = (compare ? seconds * 2 : seconds) * 1000;
    timeout = setTimeout(() => {
      if (activeId !== runSeq) return;
      resultsEl.replaceChildren();
      finish('Stopped after ' + (compare ? seconds * 2 : seconds) + ' seconds', {respawn: true});
    }, budgetMs);

    const program = sourceEl.value;
    const entry = mainSelect.value;
    const files = await gatherInputFiles();
    if (activeId !== runSeq) return;
    const baseJob = {
      source: program,
      files,
      modules,
      seconds,
      main: entry,
      preview: true,
      listing: byId('listing').checked,
      gdx: byId('gdx').checked
    };

    if (compare) {
      const baseReply = await runWorkerJob(activeId, {...baseJob, scenario: 'Baseline'}, 0, 2);
      if (activeId !== runSeq) return;
      if (baseReply.result?.error || baseReply.result?.unsupported) {
        await finish('');
        report(baseReply);
        return;
      }
      baselineRun = {result: baseReply.result, elapsedMs: baseReply.elapsedMs};
      lastRunSource = program;
      discoveredForSource = program;
      if (baseReply.parameters) renderDiscoveredParams(baseReply.parameters);

      const shockReply = await runWorkerJob(
        activeId,
        {...baseJob, scenario: 'Shocked', param_overrides: shocks.paramOverrides, gams_args: shocks.gamsArgs},
        1,
        2
      );
      if (activeId !== runSeq) return;
      await finish('');
      const ok = report(shockReply);
      if (ok) {
        renderComparison(baseReply, shockReply, shocks.labels);
        switchTab('compare');
      }
      return;
    }

    const hasShocks = shocks.labels.length > 0;
    const reply = await runWorkerJob(
      activeId,
      {
        ...baseJob,
        scenario: hasShocks ? 'Shocked' : 'Baseline',
        param_overrides: hasShocks ? shocks.paramOverrides : null,
        gams_args: hasShocks ? shocks.gamsArgs : null
      },
      0,
      1
    );
    if (activeId !== runSeq) return;
    await finish('');
    const ok = report(reply);
    if (ok) {
      if (!hasShocks) {
        baselineRun = {result: reply.result, elapsedMs: reply.elapsedMs};
        lastRunSource = program;
        discoveredForSource = program;
        if (reply.parameters) renderDiscoveredParams(reply.parameters);
      } else if (baselineRun && lastRunSource === program) {
        renderComparison(baselineRun, reply, shocks.labels);
      }
    }
  } catch (e) {
    if (activeId === runSeq) {
      await finish(e.message, {respawn: true});
    }
  }
}

runBtn.onclick = () => executeRun({compare: false});
compareBtn.onclick = () => executeRun({compare: true});

document.addEventListener('keydown', event => {
  if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') {
    if (!runBtn.disabled) {
      event.preventDefault();
      executeRun({compare: false});
    }
  } else if (event.key === 'Escape' && busy) {
    event.preventDefault();
    stopBtn.click();
  }
});

// --- Service worker & engine startup ---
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
  } catch {
    offline.textContent = 'Offline copy unavailable. Check storage and reload while connected.';
  }
}

await prepare();
try {
  modules = [await WebAssembly.compileStreaming(fetch('engine.wasm'))];
  await spawnWorker();
  await finish('Ready');
} catch {
  await finish('Cannot load engine. Reconnect and reload.');
}
