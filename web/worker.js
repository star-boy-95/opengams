import {WASI, OpenFile, File, PreopenDirectory} from './wasi/index.js';
import {bridge} from './highs.js';

async function run({source, files, modules}) {
  const inputs = files.map(([name, data]) => [name, new File(new Uint8Array(data))]);
  const root = new PreopenDirectory('.', inputs);
  const wasi = new WASI([], [], [
    ...[0,1,2].map(() => new OpenFile(new File([]))),
    root
  ], {debug:false});
  let instance;
  const env = await bridge(modules[1], () => instance.exports.memory);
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

self.onmessage = async event => {
  try { postMessage(await run(event.data)); }
  catch (error) { postMessage({result:{error:{message:String(error)}},files:[]}); }
};
