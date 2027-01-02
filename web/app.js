import {records, parseShockTarget, compareSolveVectors, comparisonCsv} from './records.js';
const byId = id => document.getElementById(id);
const runBtn = byId('run'), compareBtn = byId('run-compare'), stopBtn = byId('stop');
const statusEl = byId('status'), resultsEl = byId('results'), sourceEl = byId('source');
const comparisonEl = byId('comparison'), progressLogEl = byId('progressLog');
const liveProgressEl = byId('liveProgress'), progressTextEl = byId('progressText');
const progressElapsedEl = byId('progressElapsed'), progressBarEl = byId('progressBar');
const mainEl = byId('main-content');

const COMPARE_PREVIEW_LIMIT = 500;
const COMPARISON_EMPTY_HINT = 'Run a baseline and a shocked scenario (using parameter shocks above) to compare objectives, primal levels, and equation duals side by side.';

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
let baselineRun = null, discoveredForFingerprint = null;
const resultUrls = [];
const compareUrls = [];

function show(tag, text, parent = resultsEl) {
  const node = document.createElement(tag);
  if (text !== '') node.textContent = text;
  parent.append(node);
  return node;
}

function fmtCell(value) {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value !== 'number') return String(value);
  if (!Number.isFinite(value)) return String(value);
  if (value === 0) return '0';
  if (Math.abs(value) < 1e-4 || Math.abs(value) >= 1e7) return value.toExponential(4);
  return Number(value.toPrecision(8)).toString();
}

function fmtPctValue(pct) {
  if (typeof pct !== 'number' || !Number.isFinite(pct)) return '—';
  return (pct >= 0 ? '+' : '') + pct.toFixed(2) + '%';
}

function download(name, data, parent = resultsEl, pool = resultUrls) {
  const link = show('a', name, parent);
  link.download = name;
  link.href = URL.createObjectURL(data instanceof Blob ? data : new Blob([data]));
  pool.push(link.href);
  return link;
}

function clearComparison() {
  compareUrls.splice(0).forEach(url => URL.revokeObjectURL(url));
  comparisonEl.replaceChildren();
  const hint = show('p', COMPARISON_EMPTY_HINT, comparisonEl);
  hint.className = 'hint';
}

function invalidateBaseline() {
  baselineRun = null;
  discoveredForFingerprint = null;
  renderDiscoveredParams({items: [], total: 0});
  clearComparison();
}

async function digestBytes(bytes) {
  if (globalThis.crypto?.subtle) {
    const hash = await crypto.subtle.digest('SHA-256', bytes);
    return [...new Uint8Array(hash)].map(b => b.toString(16).padStart(2, '0')).join('');
  }
  let h1 = 0x811c9dc5, h2 = 0x9e3779b9;
  for (let i = 0; i < bytes.length; i++) {
    h1 = Math.imul(h1 ^ bytes[i], 0x01000193) >>> 0;
    h2 = Math.imul(h2 ^ bytes[i], 0x85ebca6b) >>> 0;
  }
  return `${bytes.length}:${h1.toString(16)}:${h2.toString(16)}`;
}

async function fingerprintInputs(entry, program, files) {
  const enc = new TextEncoder();
  const parts = [
    'entry:' + entry,
    'source:' + program.length + ':' + await digestBytes(enc.encode(program))
  ];
  const sorted = [...files].sort((a, b) => a[0].localeCompare(b[0]));
  for (const [name, bytes] of sorted) {
    parts.push('file:' + name + ':' + bytes.byteLength + ':' + await digestBytes(bytes));
  }
  return parts.join('\n');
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
  // Bars of the variable levels by size, as in Studio. The number says it all
  // to a screen reader.
  const largest = kind === 'Variable' && items.length > 1
    ? Math.max(0, ...levels.map(Math.abs).filter(Number.isFinite)) : 0;
  items.forEach(([name, keys], i) => {
    const row = show('tr', '', tbody);
    show('td', keys.length ? name + '(' + keys.join(', ') + ')' : name, row);
    const level = show('td', levels[i] ?? '', row);
    if (largest > 0 && typeof levels[i] === 'number') {
      const bar = show('meter', '', level);
      bar.max = largest;
      bar.value = Math.abs(levels[i]);
      bar.setAttribute('aria-hidden', 'true');
    }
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

// --- Progress view ---
// Rows are added while a run goes on. Existing rows stay in place, so keyboard
// focus and screen readers keep their position in the tables.
const PROGRESS_ROWS = 500;
const SOLVE_HEADINGS = ['Scenario', 'Solve', 'Model', 'Type', 'Solver', 'Status', 'Max infeasibility', 'Objective', 'Vars', 'Eqs', 'Elapsed (ms)', 'Page check'];
let solveRows = [], solveCount = 0, solveView = null, timelineView = null;

function progressSection(title, label, headings, before = null) {
  const section = show('div', '', progressLogEl);
  progressLogEl.insertBefore(section, before);
  const heading = show('h3', title, section);
  const body = resultTable(label, headings, section);
  const note = show('p', '', section);
  note.hidden = true;
  return {section, heading, body, note, region: body.closest('.table-scroll')};
}

function resetProgress() {
  solveRows = [];
  solveCount = 0;
  solveView = timelineView = null;
  progressLogEl.replaceChildren();
  const empty = show('p', 'Each solve appears here as it ends, with the lifecycle phases of the Web Worker.', progressLogEl);
  empty.className = 'hint';
}

function appendRow(view, values) {
  const atEnd = view.region.scrollTop + view.region.clientHeight >= view.region.scrollHeight - 4;
  const row = show('tr', '', view.body);
  for (const value of values) show('td', value, row);
  while (view.body.rows.length > PROGRESS_ROWS) {
    view.body.rows[0].remove();
    view.note.textContent = 'The last ' + PROGRESS_ROWS + ' rows are shown.';
    view.note.hidden = false;
  }
  if (atEnd) view.region.scrollTop = view.region.scrollHeight;
  return row;
}

function titleSolves() {
  if (solveView) solveView.heading.textContent = `Solve summary (${solveCount})`;
}

function addSolve(ev) {
  if (!solveView) solveView = progressSection('', 'Worker solve summary', SOLVE_HEADINGS, timelineView?.section);
  const row = appendRow(solveView, [
    ev.scenario || 'Run', String(ev.index), ev.model, String(ev.modelType || '').toUpperCase(), ev.solver || '—',
    `M${ev.model_status} / S${ev.solve_status}`, fmtCell(ev.max_infeasibility), '—',
    String(ev.cols ?? '—'), String(ev.rows ?? '—'), String(ev.elapsedMs ?? 0), 'Pending'
  ]);
  solveRows.push({row, scenario: ev.scenario || '', index: ev.index, objective: ev.objective, pending: true});
  if (solveRows.length > PROGRESS_ROWS) solveRows.shift();
  solveCount += 1;
  titleSolves();
}

// HiGHS starts the model again, so the solves heard so far will come again.
function dropSolves(scenario) {
  let dropped = 0;
  solveRows = solveRows.filter(entry => {
    if (!entry.pending || entry.scenario !== scenario) return true;
    entry.row.remove();
    dropped = Math.max(dropped, entry.index);
    return false;
  });
  // Rows beyond the limit of the table are counted too.
  solveCount -= dropped;
  titleSolves();
}

// An objective is shown only after the run has passed the checks of the page.
function settleSolves(accepted) {
  const total = solveRows.reduce((n, entry) => entry.pending ? Math.max(n, entry.index) : n, 0);
  for (const entry of solveRows) {
    if (!entry.pending) continue;
    entry.pending = false;
    const cells = entry.row.cells;
    if (accepted) {
      cells[1].textContent = `${entry.index}/${total}`;
      cells[7].textContent = fmtCell(entry.objective);
    }
    cells[11].textContent = accepted ? 'Accepted' : 'Not accepted';
  }
}

function recordProgress(ev, stepIndex = 0, stepCount = 1) {
  if (!timelineView) progressLogEl.replaceChildren();
  if (ev.phase === 'solver-load') dropSolves(ev.scenario || '');
  if (ev.phase === 'solve') addSolve(ev);
  if (!timelineView) timelineView = progressSection('Worker phase timeline', 'Worker phase timeline', ['Elapsed (ms)', 'Scenario', 'Phase', 'Detail']);
  appendRow(timelineView, [String(ev.elapsedMs ?? 0), ev.scenario || 'Run', ev.phase, ev.message || '']);
  progressTextEl.textContent = (ev.scenario ? ev.scenario + ': ' : '') + (ev.message || ev.phase);
  // The number of solves is not known while the program runs.
  const frac = {init: 0.1, 'solver-load': 0.25, execute: 0.45, solve: 0.45, validate: 0.85, export: 0.95}[ev.phase] ?? 0.5;
  progressBarEl.value = Math.min(100, Math.round(((stepIndex + frac) / stepCount) * 100));
  progressBarEl.hidden = false;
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
    filter.value = '';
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

function addIndexedOverride(paramOverrides, param, keys, num) {
  if (paramOverrides[param] !== undefined && !Array.isArray(paramOverrides[param])) {
    throw Error(`Conflicting scalar and indexed overrides for '${param}'.`);
  }
  if (!Array.isArray(paramOverrides[param])) paramOverrides[param] = [];
  paramOverrides[param].push([keys, num]);
}

function collectShocks(currentFingerprint) {
  const paramOverrides = {};
  const gamsArgs = {};
  const labels = [];

  if (discoveredForFingerprint && discoveredForFingerprint === currentFingerprint) {
    for (const inp of byId('discoveredParams').querySelectorAll('input')) {
      const raw = inp.value.trim();
      const displayName = inp.dataset.index ? `${inp.dataset.param}('${inp.dataset.index}')` : inp.dataset.param;
      if (raw === '') {
        throw Error(`Enter a numeric value for ${displayName} (or click Reset shocks).`);
      }
      const val = Number(raw);
      const orig = Number(inp.dataset.orig);
      if (!Number.isFinite(val)) throw Error(`Enter a finite number for ${displayName}.`);
      if (Math.abs(val - orig) <= 1e-12) continue;
      const p = inp.dataset.param.toLowerCase();
      const idx = inp.dataset.index;
      if (idx) {
        addIndexedOverride(paramOverrides, p, [idx], val);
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
        if (Array.isArray(paramOverrides[target.param])) {
          throw Error(`Conflicting scalar and indexed overrides for '${target.param}'.`);
        }
        paramOverrides[target.param] = num;
        labels.push(`${target.param}=${num}`);
      } else {
        addIndexedOverride(paramOverrides, target.param, target.keys, num);
        labels.push(`${target.param}(${target.keys.map(k => `'${k}'`).join(', ')})=${num}`);
      }
    }
  }
  return {paramOverrides, gamsArgs, labels};
}

function renderWarnings(warnings, parent) {
  if (!Array.isArray(warnings) || !warnings.length) return;
  for (const msg of warnings) {
    const box = show('p', msg, parent);
    box.className = 'alert-warn';
    box.setAttribute('role', 'status');
  }
}

// --- Scenario comparison rendering ---
function renderComparison(baseline, shocked, shockLabels, warnings = []) {
  compareUrls.splice(0).forEach(url => URL.revokeObjectURL(url));
  comparisonEl.replaceChildren();
  const bSolve = baseline?.solve;
  const sSolve = shocked?.solve;
  if (!bSolve || !sSolve) {
    show('p', 'Both baseline and shocked runs must complete with at least one solve to compare.', comparisonEl);
    return;
  }

  renderWarnings(warnings, comparisonEl);

  const cmp = compareSolveVectors(bSolve, sSolve);
  const bar = show('div', '', comparisonEl);
  bar.className = 'export-bar';
  show('span', 'Local export:', bar);
  download('comparison.csv', comparisonCsv(bSolve, sSolve), bar, compareUrls);

  show('h3', 'Scenario summary', comparisonEl);
  const summaryBody = resultTable('Scenario summary', ['Scenario', 'Shocks', 'Model', 'Status', 'Objective', 'Delta', 'Delta (%)', 'Time (ms)'], comparisonEl);
  const addSummary = (name, shocks, solve, elapsedMs, diffObj) => {
    const row = show('tr', '', summaryBody);
    show('td', name, row);
    show('td', shocks, row);
    show('td', solve.model, row);
    show('td', `M${solve.model_status} / S${solve.solve_status}`, row);
    show('td', fmtCell(solve.objective), row);
    show('td', diffObj ? fmtCell(diffObj.delta) : '—', row);
    show('td', diffObj ? fmtPctValue(diffObj.pct) : '—', row);
    show('td', String(elapsedMs ?? 0), row);
  };
  addSummary('Baseline', 'None', bSolve, baseline.elapsedMs, null);
  addSummary('Shocked', shockLabels.join(', ') || 'None', sSolve, shocked.elapsedMs, cmp.objective);

  const shownVars = cmp.variables.slice(0, COMPARE_PREVIEW_LIMIT);
  show('h3', `Primal comparison (${cmp.variables.length} total variables)`, comparisonEl);
  const varBody = resultTable('Primal scenario comparison', ['Variable', 'Baseline (.l)', 'Shocked (.l)', 'Delta', 'Delta (%)'], comparisonEl);
  for (const item of shownVars) {
    const row = show('tr', '', varBody);
    show('td', item.key, row);
    show('td', fmtCell(item.baseline), row);
    show('td', fmtCell(item.shocked), row);
    show('td', fmtCell(item.delta), row);
    show('td', fmtPctValue(item.pct), row);
  }
  if (cmp.variables.length > shownVars.length) {
    show('p', `First ${shownVars.length} of ${cmp.variables.length} variables shown. Download comparison.csv for all rows.`, comparisonEl);
  }

  if (cmp.hasDuals) {
    const shownEqs = cmp.equations.slice(0, COMPARE_PREVIEW_LIMIT);
    show('h3', `Dual comparison (${cmp.equations.length} total equations)`, comparisonEl);
    const eqBody = resultTable('Dual scenario comparison', ['Equation', 'Baseline (.m)', 'Shocked (.m)', 'Delta', 'Delta (%)'], comparisonEl);
    for (const item of shownEqs) {
      const row = show('tr', '', eqBody);
      show('td', item.key, row);
      show('td', fmtCell(item.baseline), row);
      show('td', fmtCell(item.shocked), row);
      show('td', fmtCell(item.delta), row);
      show('td', fmtPctValue(item.pct), row);
    }
    if (cmp.equations.length > shownEqs.length) {
      show('p', `First ${shownEqs.length} of ${cmp.equations.length} equations shown. Download comparison.csv for all rows.`, comparisonEl);
    }
  } else {
    const note = show('p', 'No equation duals were returned by these solves (for example, CNS solves do not report duals).', comparisonEl);
    note.className = 'hint';
  }
}

// --- Primary results rendering ---
function report(reply) {
  const {result, files, json, gdx, csv, listing, listingPreview, listingTruncated, overrideWarnings} = reply;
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
    clearComparison();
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
  renderWarnings(overrideWarnings, resultsEl);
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
  invalidateBaseline();
  const block = show('div', '', byId('pasted'));
  const name = show('input', '', show('label', 'File name', block));
  const number = ++includeNumber;
  name.setAttribute('aria-label', 'File name for include ' + number);
  name.placeholder = 'data.inc';
  name.oninput = invalidateBaseline;
  const text = show('textarea', '', show('label', 'Contents', block));
  text.spellcheck = false;
  text.setAttribute('aria-label', 'Contents for include ' + number);
  text.oninput = invalidateBaseline;
  const remove = show('button', 'Remove', block);
  remove.type = 'button';
  remove.setAttribute('aria-label', 'Remove include ' + number);
  remove.onclick = () => { block.remove(); invalidateBaseline(); byId('add').focus(); };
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
    current.postMessage({type: 'ping', preload: !navigator.serviceWorker.controller});
  });
}

async function finish(message, {respawn = false} = {}) {
  settleSolves(false);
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
  clearComparison();
  resetProgress();
  finish('Stopped', {respawn: true});
};

// --- Files, folders & presets ---
const mainSelect = byId('main');
const folderInput = byId('folder');
const includesInput = byId('includes');
const relative = f => f.webkitRelativePath.split('/').slice(1).join('/');
folderInput.onchange = () => {
  invalidateBaseline();
  mainSelect.replaceChildren(new Option('Use editor', ''));
  for (const file of folderInput.files) {
    if (/\.gms$/i.test(file.name)) mainSelect.add(new Option(relative(file), relative(file)));
  }
};
sourceEl.oninput = () => invalidateBaseline();
includesInput.onchange = () => invalidateBaseline();
const programFiles = byId('program'), entryFile = byId('entry');
mainSelect.onchange = () => {
  invalidateBaseline();
  if (mainSelect.value) {
    programFiles.value = '';
    entryFile.replaceChildren();
    byId('entryLabel').hidden = true;
    loadProgram([...folderInput.files].find(f => relative(f) === mainSelect.value));
  }
};
entryFile.onchange = () => loadProgram(programFiles.files[entryFile.selectedIndex]);
programFiles.onchange = () => {
  invalidateBaseline();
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
  invalidateBaseline();
  byId('shocks').replaceChildren();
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
    invalidateBaseline();
  } catch {
    if (request === generation) finish('Cannot read program');
    return;
  }
  finish('Ready');
}

async function gatherInputFiles() {
  const selected = [
    ...includesInput.files,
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
      settleSolves(!data.result?.error && !data.result?.unsupported);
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
  busy = true;
  const activeId = ++runSeq;
  runBtn.disabled = true;
  compareBtn.disabled = true;
  stopBtn.disabled = false;
  resultsEl.replaceChildren();
  resultUrls.splice(0).forEach(url => URL.revokeObjectURL(url));
  clearComparison();
  resetProgress();

  const program = sourceEl.value;
  const entry = mainSelect.value;
  let files, currentFingerprint, shocks;
  try {
    files = await gatherInputFiles();
    if (activeId !== runSeq) return;
    currentFingerprint = await fingerprintInputs(entry, program, files);
    if (activeId !== runSeq) return;
    if (baselineRun && baselineRun.fingerprint !== currentFingerprint) {
      baselineRun = null;
    }
    if (discoveredForFingerprint && discoveredForFingerprint !== currentFingerprint) {
      discoveredForFingerprint = null;
      renderDiscoveredParams({items: [], total: 0});
    }
    shocks = collectShocks(currentFingerprint);
  } catch (e) {
    if (activeId === runSeq) await finish(e.message);
    return;
  }
  if (compare && !shocks.labels.length) {
    await finish('Add or edit at least one parameter shock to compare against baseline.');
    return;
  }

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
      clearComparison();
      finish('Stopped after ' + (compare ? seconds * 2 : seconds) + ' seconds', {respawn: true});
    }, budgetMs);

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
      baselineRun = {
        solve: baseReply.comparisonSolve,
        elapsedMs: baseReply.elapsedMs,
        fingerprint: currentFingerprint
      };
      discoveredForFingerprint = currentFingerprint;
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
        renderComparison(
          baselineRun,
          {solve: shockReply.comparisonSolve, elapsedMs: shockReply.elapsedMs},
          shocks.labels,
          shockReply.overrideWarnings
        );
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
        baselineRun = {
          solve: reply.comparisonSolve,
          elapsedMs: reply.elapsedMs,
          fingerprint: currentFingerprint
        };
        discoveredForFingerprint = currentFingerprint;
        if (reply.parameters) renderDiscoveredParams(reply.parameters);
      } else if (baselineRun && baselineRun.fingerprint === currentFingerprint) {
        renderComparison(
          baselineRun,
          {solve: reply.comparisonSolve, elapsedMs: reply.elapsedMs},
          shocks.labels,
          reply.overrideWarnings
        );
      }
    }
  } catch (e) {
    if (activeId === runSeq) {
      clearComparison();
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
