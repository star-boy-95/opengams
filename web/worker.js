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

async function run({source, files, modules, seconds = 60, gdx = false, preview = false, listing = false, main = ''}, solver) {
  const path = main.split('/');
  const filename = path.pop();
  const cwd = path.join('/');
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
  instance = new WebAssembly.Instance(modules[0], {env, wasi_snapshot_preview1: wasi.wasiImport});
  wasi.initialize(instance);
  const e = instance.exports;
  const data = new TextEncoder().encode(JSON.stringify({source, options:{listing,filename:filename || null}}));
  const start = e.reserve(data.length);
  new Uint8Array(e.memory.buffer, start, data.length).set(data);
  const ptr = e.execute(seconds,gdx);
  const bytes = new Uint8Array(e.memory.buffer, ptr, e.length());
  const result = JSON.parse(new TextDecoder().decode(bytes));
  if (result.error || result.unsupported) {
    const error = result.error || result.unsupported;
    if (/IPOPT unavailable|IPOPT is not supported/.test(error.message))
      error.message = 'IPOPT is unavailable in this browser. Try the built-in solver if your model allows it.';
    if (/external code|allow.exec/i.test(error.message))
      error.message = 'External commands are disabled in this browser. Prepare the input files separately and remove the command.';
    return {result:{error}, files:[], ...listingFiles(result.listing)};
  }
  for (const s of result.solves || []) {
    const nonlinear = s.type === 'nlp' || s.type === 'qcp';
    // A one-row nonlinear model can reduce to a box search. Auglag and
    // IPOPT may reach different stationary points there. Decline if the
    // non-objective gradient needs a bound multiplier above engine tolerance.
    if (nonlinear && s.model_status === 2 && s.rows.length === 1 &&
        s.reduced_costs.slice(1).some(v => !Number.isFinite(v) || Math.abs(v) > 1e-6)) {
      return {result:{unsupported:{line:s.line, message:'Cannot confirm this bound-dependent nonlinear optimum.'}}, files:[]};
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
      return {result:{unsupported:{line:s.line,message}}, files:[]};
    }
  }
  const outputs = [];
  const dir = path.reduce((d, p) => d.contents.get(p), root.dir);
  const inputs = new Set(files.map(([key]) => key));
  for (const [name, file] of dir.contents) {
    if (file instanceof File && !inputs.has(cwd ? cwd+'/'+name : name)) outputs.push([name,file.data]);
  }
  const reply = {result, files:outputs, engineBytes:e.memory.buffer.byteLength};
  if (gdx && e.gdx_length()) {
    reply.gdx = new Blob([new Uint8Array(e.memory.buffer,e.gdx_data(),e.gdx_length())]);
  }
  if (preview) {
    reply.csv = csv(result);
    Object.assign(reply,listingFiles(result.listing));
    // Snapshot the original JSON in the worker. Only clone the visible rows.
    reply.json = new Blob([bytes],{type:'application/json'});
    const {state,before,solves,gdx_error} = result;
    reply.result = {gdx_error, state:{displays:state.displays,
      symbols_omitted:state.symbols_omitted || before?.symbols_omitted},
      solves:solves.map(s => ({
        model:s.model, type:s.type, model_status:s.model_status, solve_status:s.solve_status,
        objective:s.objective, total:s.columns.length, columns:s.columns.slice(0,500),
        rowCount:s.rows.length, rows:s.rows.slice(0,500),
        levels:s.equation_levels.slice(0,500), duals:s.duals.slice(0,500),
        primal:s.primal.slice(0,500), reduced_costs:s.reduced_costs.slice(0,500)
      }))};
  }
  return reply;
}

async function execute(job) {
  try { return await run(job); }
  catch (e) {
    if (e !== needsHighs) throw e;
    const [{bridge}, module] = await Promise.all([
      import('./highs.js'), WebAssembly.compileStreaming(fetch('./highs.wasm'))
    ]);
    return run(job, {bridge, module});
  }
}

self.onmessage = async event => {
  try { postMessage(await execute(event.data)); }
  catch (error) {
    const message = error instanceof WebAssembly.RuntimeError || error instanceof RangeError
      ? 'The engine stopped unexpectedly. Its memory limit is 512 MiB. The browser may have less available. No results were accepted.'
      : 'Could not run this model. ' + error.message;
    postMessage({result:{error:{message}},files:[]});
  }
};
