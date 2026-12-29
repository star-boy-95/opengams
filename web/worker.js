import {WASI, OpenFile, File, PreopenDirectory} from './wasi/index.js';
// WASI calls are synchronous. If the engine actually asks for HiGHS,
// restart in a fresh private filesystem after the asynchronous import.
// No external writes or messages can escape the first attempt.
const needsHighs = Symbol();
function requestHighs() { throw needsHighs; }

async function run({source, files, modules}, solver) {
  const inputs = files.map(([name, data]) => [name, new File(new Uint8Array(data))]);
  const root = new PreopenDirectory('.', inputs);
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
  const data = new TextEncoder().encode(JSON.stringify({source}));
  const start = e.reserve(data.length);
  new Uint8Array(e.memory.buffer, start, data.length).set(data);
  const ptr = e.execute();
  const result = JSON.parse(new TextDecoder().decode(new Uint8Array(e.memory.buffer, ptr, e.length())));
  if (result.error || result.unsupported) {
    const error = result.error || result.unsupported;
    if (error.message.includes('IPOPT unavailable')) error.message = 'This model needs a nonlinear solver.';
    return {result:{error}, files:[]};
  }
  for (const s of result.solves || []) {
    if (!['lp','mip','rmip','mcp','cns'].includes(s.type) || s.model_status !== (s.type === 'cns' ? 16 : 1) || s.solve_status !== 1) {
      return {result:{unsupported: {line:s.line, message:'This solve could not be confirmed in the browser.'}}, files:[]};
    }
  }
  const outputs = [];
  for (const [name, file] of root.dir.contents) {
    if (file instanceof File && !inputs.some(([key]) => key === name)) outputs.push([name,file.data]);
  }
  return {result, files:outputs};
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
      ? 'The engine stopped unexpectedly. The model may exceed browser memory. No results were accepted.'
      : 'Could not run this model. ' + error.message;
    postMessage({result:{error:{message}},files:[]});
  }
};
