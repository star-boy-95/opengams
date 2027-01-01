// Measure release .wasm sizes (raw, gzip, brotli) and verify pure-Rust
// WebAssembly solves against native `ogrun` across built-in model classes.
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { WASI } from 'node:wasi';
import { brotliCompressSync, constants, gzipSync } from 'node:zlib';
import { cge } from './cge.mjs';

const here = dirname(fileURLToPath(import.meta.url));
const root = resolve(here, '..');
const targetDir = process.env.CARGO_TARGET_DIR || resolve(root, 'target');

const wasmUnknown = resolve(targetDir, 'wasm32-unknown-unknown/release/opengams_web.wasm');
const wasmWasi = resolve(targetDir, 'wasm32-wasip1/release/opengams_web.wasm');
const ogrun = resolve(targetDir, 'debug/ogrun');

function measure(label, path) {
  if (!existsSync(path)) return null;
  const raw = readFileSync(path);
  const gz = gzipSync(raw, { level: 9 });
  const br = brotliCompressSync(raw, {
    params: { [constants.BROTLI_PARAM_QUALITY]: 11 },
  });
  const mb = n => (n / (1024 * 1024)).toFixed(3);
  console.log(
    `${label}: raw=${raw.length} B (${mb(raw.length)} MiB), ` +
    `gzip=${gz.length} B (${mb(gz.length)} MiB), ` +
    `brotli=${br.length} B (${mb(br.length)} MiB)`
  );
  return { raw: raw.length, gzip: gz.length, brotli: br.length };
}

console.log('=== WASM Release Artifact Sizes ===');
const unknownSize = measure('wasm32-unknown-unknown (pure-Rust solvers)', wasmUnknown);
const wasiSize = measure('wasm32-wasip1 (pure-Rust solvers)', wasmWasi);
assert.ok(wasiSize, `missing ${wasmWasi}`);
assert.ok(wasiSize.brotli <= 3 * 1024 * 1024, 'brotli exceeds 3 MiB');
function runWasmUnknown(mod, source) {
  // Clarabel pulls web-time on wasm32-unknown-unknown; non-Clarabel solves
  // never invoke those hooks, so minimal stubs allow direct execution in Node.
  const stub = () => 0;
  const imports = {};
  for (const imp of WebAssembly.Module.imports(mod)) {
    imports[imp.module] ??= {};
    imports[imp.module][imp.name] = stub;
  }
  const instance = new WebAssembly.Instance(mod, imports);
  const e = instance.exports;
  const payload = new TextEncoder().encode(JSON.stringify({ source, options: {} }));
  const ptr = e.reserve(payload.length);
  new Uint8Array(e.memory.buffer, ptr, payload.length).set(payload);
  const outPtr = e.execute(60, false);
  const outBytes = new Uint8Array(e.memory.buffer, outPtr, e.length());
  return JSON.parse(new TextDecoder().decode(outBytes));
}

if (unknownSize) {
  assert.ok(unknownSize.brotli <= 3 * 1024 * 1024, 'unknown brotli exceeds 3 MiB');
  const mod = new WebAssembly.Module(readFileSync(wasmUnknown));
  const imports = WebAssembly.Module.imports(mod);
  console.log(`wasm32-unknown-unknown imports (${imports.length}):`, imports.map(i => `${i.module}.${i.name}`));
  // Execute LP, NLP, CNS, and MCP directly on the wasm32-unknown-unknown artifact.
  for (const [label, src, expectStatus] of [
    ['LP', 'positive variable x; equation e; e.. 3*x =l= 120; model m/all/; option lp=simplex; solve m using lp max x;', [1, 1]],
    ['NLP', 'positive variables x,y; variable z; x.l=1; y.l=1; equations o,b; o.. z=e=sqr(x-3)+sqr(y-2); b.. x+2*y=l=5; model m/all/; option nlp=auglag; solve m using nlp min z;', [2, 1]],
    ['CNS', cge(4, 3), [16, 1]],
    ['MCP', 'positive variables x,y; x.l=1; y.l=1; equations f,g; f.. 2*x+y-3=g=0; g.. x+2*y-1=g=0; model m/f.x,g.y/; solve m using mcp;', [1, 1]],
  ]) {
    const out = runWasmUnknown(mod, src);
    assert.ok(!out.error && !out.unsupported, `wasm32-unknown-unknown ${label} failed: ${JSON.stringify(out.error || out.unsupported)}`);
    const s = out.solves[0];
    assert.deepEqual([s.model_status, s.solve_status], expectStatus, `wasm32-unknown-unknown ${label} status`);
  }
  for (const attr of ['date', 'time']) {
    const out = runWasmUnknown(mod, `display system.${attr};`);
    assert.ok(
      out.unsupported && /local time unavailable/.test(out.unsupported.message),
      `wasm32-unknown-unknown system.${attr} expected unsupported diagnostic, got: ${JSON.stringify(out)}`
    );
  }
  console.log('PASS wasm32-unknown-unknown direct execution: LP (1/1), NLP (2/1), CNS/CGE (16/1), MCP (1/1), system.date/time unsupported');
}

const wasiModule = new WebAssembly.Module(readFileSync(wasmWasi));
const wasiImports = WebAssembly.Module.imports(wasiModule);
console.log(
  `wasm32-wasip1 imports (${wasiImports.length}):`,
  [...new Set(wasiImports.map(i => i.module))]
);

function runWasm(source) {
  const wasi = new WASI({ version: 'preview1', args: [], env: {}, preopens: {} });
  const instance = new WebAssembly.Instance(wasiModule, {
    wasi_snapshot_preview1: wasi.wasiImport,
  });
  wasi.initialize(instance);
  const e = instance.exports;
  const payload = new TextEncoder().encode(JSON.stringify({ source, options: {} }));
  const ptr = e.reserve(payload.length);
  new Uint8Array(e.memory.buffer, ptr, payload.length).set(payload);
  const outPtr = e.execute(60, false);
  const outBytes = new Uint8Array(e.memory.buffer, outPtr, e.length());
  return JSON.parse(new TextDecoder().decode(outBytes));
}

function runNative(source) {
  assert.ok(existsSync(ogrun), `missing ${ogrun}`);
  const stdout = execFileSync(ogrun, ['--json'], {
    input: JSON.stringify({ source, options: {} }),
    encoding: 'utf8',
    maxBuffer: 32 * 1024 * 1024,
  });
  return JSON.parse(stdout);
}

function maxDiff(a, b) {
  assert.equal(a.length, b.length, `vector length mismatch ${a.length} vs ${b.length}`);
  let worst = 0;
  for (let i = 0; i < a.length; i++) {
    worst = Math.max(worst, Math.abs(a[i] - b[i]));
  }
  return worst;
}

const cases = [
  {
    name: 'LP (simplex transport)',
    expectedStatus: [1, 1],
    source: `
      sets i /seattle, san-diego/, j /new-york, chicago, topeka/;
      parameters a(i) /seattle 350, san-diego 600/,
                 b(j) /new-york 325, chicago 300, topeka 275/;
      table d(i,j)
                  new-york chicago topeka
        seattle        2.5     1.7    1.8
        san-diego      2.5     1.8    1.4;
      positive variables x(i,j);
      variable z;
      equations cost, supply(i), demand(j);
      cost.. z =e= sum((i,j), 0.09*d(i,j)*x(i,j));
      supply(i).. sum(j, x(i,j)) =l= a(i);
      demand(j).. sum(i, x(i,j)) =g= b(j);
      model transport /all/;
      option lp=simplex;
      solve transport using lp min z;
    `,
  },
  {
    name: 'LP (Clarabel pure-Rust)',
    expectedStatus: [1, 1],
    source: `
      positive variables x, y;
      variable z;
      equations obj, c1, c2;
      obj.. z =e= 3*x + 2*y;
      c1.. x + y =l= 4;
      c2.. 2*x + y =l= 5;
      model m /all/;
      option lp=clarabel;
      solve m using lp max z;
    `,
  },
  {
    name: 'QCP (Clarabel pure-Rust)',
    expectedStatus: [2, 1],
    source: `
      variables x, y, z;
      equations obj, disk;
      obj.. z =e= -x - y;
      disk.. sqr(x) + sqr(y) =l= 1;
      model m /all/;
      option qcp=clarabel;
      solve m using qcp min z;
    `,
  },
  {
    name: 'NLP (Auglag pure-Rust)',
    expectedStatus: [2, 1],
    source: `
      positive variables x, y;
      variable z;
      x.l = 1; y.l = 1;
      equations obj, budget;
      obj.. z =e= sqr(x - 3) + sqr(y - 2);
      budget.. x + 2*y =l= 5;
      model m /all/;
      option nlp=auglag;
      solve m using nlp min z;
    `,
  },
  {
    name: 'CNS / CGE (coupled 10x4 trade, 80 eqs)',
    expectedStatus: [16, 1],
    source: cge(10, 4),
  },
  {
    name: 'CNS / CGE (coupled 200x4 trade, 1600 eqs)',
    expectedStatus: [16, 1],
    source: cge(200, 4),
  },
  {
    name: 'MCP (active bounds + nonlinear)',
    expectedStatus: [1, 1],
    source: `
      positive variables x, y;
      x.l = 1; y.l = 1;
      equations f, g;
      f.. 2*x + y - 3 =g= 0;
      g.. x + 2*y - 1 =g= 0;
      model m /f.x, g.y/;
      option mcp=mcp;
      solve m using mcp;
    `,
  },
  {
    name: 'MIP (pure-Rust BnB)',
    expectedStatus: [1, 1],
    source: `
      integer variables x, y;
      x.up = 10; y.up = 10;
      variable z;
      equations obj, c1, c2;
      obj.. z =e= 5*x + 4*y;
      c1.. x + y =l= 5;
      c2.. 10*x + 6*y =l= 45;
      model m /all/;
      option mip=bnb;
      solve m using mip max z;
    `,
  },
  {
    name: 'MINLP (pure-Rust Auglag + BnB)',
    expectedStatus: [1, 1],
    source: `
      integer variable x; x.lo = 0; x.up = 5;
      variable z;
      equation obj;
      obj.. z =e= sqr(x - 2.3);
      model m /all/;
      solve m using minlp min z;
    `,
  },
];

console.log('\n=== Native vs WASM Parity Verification ===');
for (const tc of cases) {
  const t0 = performance.now();
  const w = runWasm(tc.source);
  const dt = (performance.now() - t0).toFixed(1);
  const n = runNative(tc.source);
  assert.ok(!w.error && !w.unsupported, `${tc.name} wasm failed: ${JSON.stringify(w.error || w.unsupported)}`);
  assert.ok(!n.error && !n.unsupported, `${tc.name} native failed: ${JSON.stringify(n.error || n.unsupported)}`);
  const ws = w.solves[0];
  const ns = n.solves[0];
  assert.deepEqual(
    [ws.model_status, ws.solve_status],
    tc.expectedStatus,
    `${tc.name} wasm status mismatch: got ${ws.model_status}/${ws.solve_status}`
  );
  assert.deepEqual(
    [ns.model_status, ns.solve_status],
    tc.expectedStatus,
    `${tc.name} native status mismatch: got ${ns.model_status}/${ns.solve_status}`
  );
  const primalDiff = maxDiff(ws.primal, ns.primal);
  const levelDiff = maxDiff(ws.equation_levels, ns.equation_levels);
  const objDiff = ws.objective == null ? 0 : Math.abs(ws.objective - ns.objective);
  assert.ok(primalDiff < 1e-8, `${tc.name} primal diff ${primalDiff}`);
  assert.ok(levelDiff < 1e-8, `${tc.name} level diff ${levelDiff}`);
  assert.ok(objDiff < 1e-8, `${tc.name} obj diff ${objDiff}`);
  console.log(
    `PASS ${tc.name}: solver=${ws.solver}, status=${ws.model_status}/${ws.solve_status}, ` +
    `obj=${ws.objective ?? 'n/a'}, max|dx|=${primalDiff.toExponential(2)}, ` +
    `max|dres|=${levelDiff.toExponential(2)}, wasm_ms=${dt}`
  );
}

console.log('\n=== Soundness / Zero-Silent-Wrong-Answer Checks ===');
const refusals = [
  {
    name: 'Cancellation LP (1e16+1-1e16)',
    forbidden: [1, 2, 16],
    source: `
      variable x; x.up = 1e12;
      equation e; e.. x =g= ((1e16 + 1) - 1e16) * (1 - x);
      model m /all/; option lp=simplex; solve m using lp min x;
    `,
  },
  {
    name: 'Infeasible LP',
    forbidden: [1, 2, 16],
    source: `
      positive variable x; equation e; e.. x =l= -1;
      model m /all/; option lp=simplex; solve m using lp max x;
    `,
  },
  {
    name: 'Unbounded LP',
    forbidden: [1, 2, 16],
    source: `
      positive variable x; variable z; equations o, c;
      o.. z =e= x; c.. x =g= 1;
      model m /all/; option lp=simplex; solve m using lp max z;
    `,
  },
  {
    name: 'Undefined domain (sqrt(x) on x <= -0.5 in CNS)',
    forbidden: [1, 2, 16],
    source: `
      variable x; x.lo = -2; x.up = -0.5; x.l = -1;
      equation e; e.. sqrt(x) =e= 0;
      model m /all/; solve m using cns;
    `,
  },
  {
    name: 'Infeasible NLP (x^2 >= 4 on [0, 1])',
    forbidden: [1, 2, 16],
    source: `
      variables x, z; x.lo = 0; x.up = 1;
      equations a, o;
      a.. sqr(x) =g= 4;
      o.. z =e= x;
      model m /all/; option nlp=auglag; solve m using nlp min z;
    `,
  },
  {
    name: 'Tiny-slope infeasible NLP (fixed shock cannot hide contradiction)',
    forbidden: [1, 2, 16],
    source: `
      variables p, q, t, z; t.fx = 0; p.l = 2; q.l = 2;
      equations a, b, o;
      a.. 1e-7*(p + q - 1) + 1e3*t =e= 0;
      b.. p + q =e= 1.5;
      o.. z =e= 1;
      model m /all/; option nlp=auglag; solve m using nlp min z;
    `,
  },
  {
    name: 'Cancellation CNS ((1e16+1)-1e16 + x^2 = 0)',
    forbidden: [1, 2, 16],
    source: `
      variable x; x.l = 0;
      equation e; e.. ((1e16 + 1) - 1e16) + sqr(x) =e= 0;
      model m /all/; solve m using cns;
    `,
  },
];

for (const tc of refusals) {
  const w = runWasm(tc.source);
  if (w.error || w.unsupported) {
    console.log(`PASS ${tc.name}: declined cleanly (${(w.error || w.unsupported).message})`);
  } else {
    const s = w.solves[0];
    assert.ok(
      !tc.forbidden.includes(s.model_status),
      `${tc.name} falsely confirmed model_status=${s.model_status}/${s.solve_status}`
    );
    console.log(`PASS ${tc.name}: conservative status=${s.model_status}/${s.solve_status}`);
  }
}
console.log('\nAll WASM size, parity, and soundness checks passed.');
