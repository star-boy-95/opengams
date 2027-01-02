import {csv} from './records.js';
import {WASI, OpenFile, File, Directory, PreopenDirectory} from './wasi/index.js';
// WASI calls are synchronous. If the engine actually asks for HiGHS,
// restart in a fresh private filesystem after the asynchronous import.
// No external writes or messages can escape the first attempt.
const needsHighs = Symbol();
function requestHighs() { throw needsHighs; }

// Keep the project root as the WASI boundary. Resolve relative paths
// from the selected main file's directory, including sibling folders.
function project(files, cwd) {
  const root = new PreopenDirectory('.', []);
  for (const [name, data] of files) {
    const parts = name.split('/');
    if (parts.some(p => !p || p === '.' || p === '..')) throw Error('Invalid project path');
    const leaf = parts.pop();
    let dir = root.dir;
    for (const p of parts) {
      if (!dir.contents.has(p)) dir.contents.set(p, new Directory([]));
      dir = dir.contents.get(p);
    }
    if (dir.contents.has(leaf)) throw Error('Duplicate project file');
    dir.contents.set(leaf, new File(new Uint8Array(data)));
  }
  if (cwd) {
    // path_create_directory delegates to path_open in the pinned shim.
    for (const key of ['path_filestat_get','path_open','path_lookup','path_link',
                       'path_unlink','path_unlink_file','path_remove_directory']) {
      const original = root[key].bind(root);
      const index = key === 'path_filestat_get' || key === 'path_open' ? 1 : 0;
      root[key] = (...args) => {
        args[index] = cwd + '/' + args[index];
        return original(...args);
      };
    }
  }
  return root;
}

function listingFiles(text) {
  if (!text) return {};
  return {listing:new Blob([text],{type:'text/plain;charset=utf-8'}),
    listingPreview:text.slice(0,32000), listingTruncated:text.length > 32000};
}

function extractParameters(result, limit = 200) {
  const source = result.before?.params || result.state?.params;
  if (!source || typeof source !== 'object') return {items: [], total: 0, truncated: false};
  const items = [];
  let total = 0;
  for (const [name, info] of Object.entries(source)) {
    const domain = Array.isArray(info?.domain) ? info.domain : [];
    const records = Array.isArray(info?.records) ? info.records : [];
    const description = typeof info?.description === 'string' ? info.description : '';
    if (domain.length === 0) {
      const value = records.length && typeof records[0]?.[1] === 'number' ? records[0][1] : null;
      if (value != null && Number.isFinite(value)) {
        total += 1;
        if (items.length < limit) {
          items.push({param: name, index: null, label: name, value, description});
        }
      }
    } else if (domain.length === 1) {
      for (const rec of records) {
        const key = Array.isArray(rec?.[0]) ? rec[0][0] : null;
        const value = rec?.[1];
        if (key != null && typeof value === 'number' && Number.isFinite(value)) {
          total += 1;
          if (items.length < limit) {
            items.push({param: name, index: String(key), label: `${name}('${key}')`, value, description});
          }
        }
      }
    }
  }
  return {items, total, truncated: total > items.length};
}

function checkOverrideWarnings(paramOverrides, state) {
  if (!paramOverrides || !state?.params || state.symbols_omitted) return [];
  const warnings = [];
  for (const [rawParam, rawSpec] of Object.entries(paramOverrides)) {
    const param = rawParam.toLowerCase();
    const info = state.params[param];
    if (!info || !Array.isArray(info.records)) continue;
    const byKey = new Map();
    for (const rec of info.records) {
      if (!Array.isArray(rec) || !Array.isArray(rec[0])) continue;
      const k = JSON.stringify(rec[0].map(part => String(part).toLowerCase()));
      byKey.set(k, rec[1]);
    }
    const entries = [];
    if (typeof rawSpec === 'number') {
      entries.push({keys: [], requested: rawSpec, label: rawParam});
    } else if (Array.isArray(rawSpec)) {
      for (const pair of rawSpec) {
        if (!Array.isArray(pair) || pair.length !== 2) continue;
        const [k, v] = pair;
        const keys = Array.isArray(k) ? k.map(String) : [String(k)];
        entries.push({
          keys,
          requested: Number(v),
          label: `${rawParam}(${keys.map(s => `'${s}'`).join(', ')})`
        });
      }
    } else if (rawSpec && typeof rawSpec === 'object') {
      for (const [k, v] of Object.entries(rawSpec)) {
        const keys = k ? k.split('.') : [];
        entries.push({
          keys,
          requested: Number(v),
          label: keys.length ? `${rawParam}(${keys.map(s => `'${s}'`).join(', ')})` : rawParam
        });
      }
    }
    for (const {keys, requested, label} of entries) {
      if (!Number.isFinite(requested)) continue;
      const lookup = JSON.stringify(keys.map(part => part.toLowerCase()));
      // Sparse GAMS parameters omit zero records.
      const actual = byKey.has(lookup) ? byKey.get(lookup) : 0;
      const matches = typeof actual === 'number' && Number.isFinite(actual) &&
        Math.abs(actual - requested) <= 1e-9 * Math.max(1, Math.abs(requested));
      if (!matches) {
        warnings.push(
          `Override '${label} = ${requested}' differed from the final parameter value (${actual}). The model may have reassigned it during execution.`
        );
      }
    }
  }
  return warnings;
}

async function run(job, solver, emit) {
  const {
    source, files, modules, seconds = 60, gdx = false, preview = false,
    listing = false, main = '', param_overrides = null, gams_args = null
  } = job;
  const path = main.split('/');
  const filename = path.pop();
  const cwd = path.join('/');
  emit('init', {message: solver ? 'Preparing isolated HiGHS workspace…' : 'Preparing virtual workspace and Wasm instance…'});
  const root = project(files, cwd);
  const wasi = new WASI([], [], [
    ...[0,1,2].map(() => new OpenFile(new File([]))),
    root
  ], {debug:false});
  let instance;
  const env = solver
    ? await solver.bridge(solver.module, () => instance.exports.memory)
    : Object.fromEntries(WebAssembly.Module.imports(modules[0])
        .filter(i => i.module === 'env' && i.name.startsWith('Highs_'))
        .map(i => [i.name, requestHighs]));
  // Called from inside execute(). The message reaches the page while the
  // program goes on. The checks below still decide what the run accepts.
  let solved = 0;
  env.og_solved = (data, length) => {
    const {type, ...s} = JSON.parse(new TextDecoder().decode(new Uint8Array(instance.exports.memory.buffer, data, length)));
    solved += 1;
    emit('solve', {...s, modelType: type, index: solved,
      message: `Solve ${solved}: ${s.model} (${type.toUpperCase()}, model ${s.model_status}, solve ${s.solve_status})`});
  };
  instance = new WebAssembly.Instance(modules[0], {env, wasi_snapshot_preview1: wasi.wasiImport});
  wasi.initialize(instance);
  const e = instance.exports;
  const options = {listing, filename:filename || null};
  if (param_overrides && Object.keys(param_overrides).length) {
    options.param_overrides = param_overrides;
    // Enable strict engine validation so unknown parameter names fail with CallOptionError.
    options.cli_options = [];
  }
  if (gams_args && Object.keys(gams_args).length) options.gams_args = gams_args;
  const data = new TextEncoder().encode(JSON.stringify({source, options}));
  const start = e.reserve(data.length);
  new Uint8Array(e.memory.buffer, start, data.length).set(data);
  emit('execute', {message: solver ? 'Solving LP/MIP with offline HiGHS solver…' : 'Executing model in Web Worker…'});
  const ptr = e.execute(seconds, gdx);
  const bytes = new Uint8Array(e.memory.buffer, ptr, e.length());
  const result = JSON.parse(new TextDecoder().decode(bytes));
  if (result.error || result.unsupported) {
    const error = result.error || result.unsupported;
    if (/IPOPT unavailable|IPOPT is not supported/.test(error.message))
      error.message = 'IPOPT is unavailable in this browser. Try the built-in solver if your model allows it.';
    if (/external code|allow.exec/i.test(error.message))
      error.message = 'External commands are disabled in this browser. Prepare the input files separately and remove the command.';
    return {type:'complete', runId:job.runId ?? 0, result:{error}, files:[], ...listingFiles(result.listing)};
  }
  const solves = result.solves || [];
  if (solves.length) {
    emit('validate', {
      total: solves.length,
      message: `Verifying ${solves.length} solve${solves.length === 1 ? '' : 's'}…`
    });
  }
  for (const s of solves) {
    const nonlinear = s.type === 'nlp' || s.type === 'qcp';
    // A one-row nonlinear model can reduce to a box search. Auglag and
    // IPOPT may reach different stationary points there. Decline if the
    // non-objective gradient needs a bound multiplier above engine tolerance.
    if (nonlinear && s.model_status === 2 && s.rows.length === 1 &&
        s.reduced_costs.slice(1).some(v => !Number.isFinite(v) || Math.abs(v) > 1e-6)) {
      return {type:'complete', runId:job.runId ?? 0, result:{unsupported:{line:s.line, message:'Cannot confirm this bound-dependent nonlinear optimum.'}}, files:[]};
    }
    const mixed = ['minlp','miqcp'].includes(s.type) && s.solver === 'minlp';
    const confirmed = nonlinear
      ? (s.solver === 'auglag' && s.model_status === 2) ||
        (s.type === 'qcp' && s.solver === 'clarabel' && (s.model_status === 1 || s.model_status === 2))
      : (mixed || ['lp','mip','rmip','mcp','cns'].includes(s.type)) && s.model_status === (s.type === 'cns' ? 16 : 1);
    if (!confirmed || s.solve_status !== 1) {
      const reason = s.solve_status === 1
        ? ({3:'Solver reported unboundedness',4:'Infeasible according to the solver',5:'Local solver found no feasible point. Feasibility remains open',8:'Integer solution without a proof of optimality',10:'Integer infeasible according to the solver'})[s.model_status]
        : ({2:'Iteration limit reached',3:'Resource limit reached',5:'Evaluation failed'})[s.solve_status];
      const message = (reason || 'No confirmed solution') + ' (' + s.type.toUpperCase() +
        ', model ' + s.model_status + ', solve ' + s.solve_status + ').';
      return {type:'complete', runId:job.runId ?? 0, result:{unsupported:{line:s.line,message}}, files:[]};
    }
  }
  const outputs = [];
  const dir = path.reduce((d, p) => d.contents.get(p), root.dir);
  const inputs = new Set(files.map(([key]) => key));
  for (const [name, file] of dir.contents) {
    if (file instanceof File && !inputs.has(cwd ? cwd+'/'+name : name)) outputs.push([name,file.data]);
  }
  emit('export', {message: 'Preparing local results and downloads…'});
  const reply = {
    type:'complete',
    runId:job.runId ?? 0,
    result,
    files:outputs,
    engineBytes:e.memory.buffer.byteLength,
    overrideWarnings: checkOverrideWarnings(param_overrides, result.state)
  };
  if (gdx && e.gdx_length()) {
    reply.gdx = new Blob([new Uint8Array(e.memory.buffer,e.gdx_data(),e.gdx_length())]);
  }
  if (preview) {
    reply.csv = csv(result);
    Object.assign(reply,listingFiles(result.listing));
    // Snapshot the original JSON in the worker. Only clone the visible rows
    // for the primary DOM tables, while keeping full last-solve primal/dual
    // arrays for exact scenario comparison and comparison.csv export.
    reply.json = new Blob([bytes],{type:'application/json'});
    reply.parameters = extractParameters(result);
    const {state,before,solves:rawSolves,gdx_error} = result;
    const lastSolve = rawSolves.at(-1);
    if (lastSolve) {
      reply.comparisonSolve = {
        model: lastSolve.model,
        type: lastSolve.type,
        solver: lastSolve.solver,
        model_status: lastSolve.model_status,
        solve_status: lastSolve.solve_status,
        objective: lastSolve.objective,
        columns: lastSolve.columns,
        primal: lastSolve.primal,
        rows: lastSolve.rows,
        duals: lastSolve.duals
      };
    }
    reply.result = {gdx_error, state:{displays:state.displays,
      symbols_omitted:state.symbols_omitted || before?.symbols_omitted},
      solves:rawSolves.map(s => ({
        model:s.model, type:s.type, solver:s.solver,
        model_status:s.model_status, solve_status:s.solve_status,
        objective:s.objective,
        total:s.columns.length, columns:s.columns.slice(0,500),
        rowCount:s.rows.length, rows:s.rows.slice(0,500),
        levels:s.equation_levels.slice(0,500), duals:s.duals.slice(0,500),
        primal:s.primal.slice(0,500), reduced_costs:s.reduced_costs.slice(0,500)
      }))};
  }
  return reply;
}

// With an offline copy, the service worker answers from its cache and HiGHS is
// loaded only when a model needs it. Without one it is loaded at the start, so
// that a run makes no network request. A failed load is tried again later.
let highs = null;
function loadHighs() {
  highs ??= Promise.all([import('./highs.js'), WebAssembly.compileStreaming(fetch('./highs.wasm'))])
    .catch(error => { highs = null; throw error; });
  return highs;
}

async function execute(job, emit) {
  try { return await run(job, null, emit); }
  catch (e) {
    if (e !== needsHighs) throw e;
    emit('solver-load', {message: 'Starting HiGHS. The model starts again.'});
    const [{bridge}, module] = await loadHighs();
    return run(job, {bridge, module}, emit);
  }
}

self.onmessage = async event => {
  const job = event.data;
  if (job?.type === 'ping') {
    if (job.preload) try { await loadHighs(); } catch {}
    postMessage({type:'ready'});
    return;
  }
  const started = performance.now();
  const stream = job?.progress === true;
  const emit = (phase, detail = {}) => {
    if (!stream) return;
    postMessage({
      type: 'progress',
      runId: job.runId ?? 0,
      scenario: job.scenario || '',
      phase,
      elapsedMs: Math.round(performance.now() - started),
      ...detail
    });
  };
  try {
    const reply = await execute(job, emit);
    reply.elapsedMs = Math.round(performance.now() - started);
    postMessage(reply);
  }
  catch (error) {
    const message = error instanceof WebAssembly.RuntimeError || error instanceof RangeError
      ? 'The engine stopped unexpectedly. Its memory limit is 512 MiB. The browser may have less available. No results were accepted.'
      : 'Could not run this model. ' + error.message;
    postMessage({type:'complete', runId:job?.runId ?? 0, result:{error:{message}}, files:[]});
  }
};
