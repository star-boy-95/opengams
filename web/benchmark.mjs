// Reproducible offline Chromium benchmark for OpenGAMS WASM (#103 & #36).
// Measures bundle sizes (raw, gzip, brotli), cold boot, offline cached reload,
// solve latency, engine Wasm linear memory, and post-run main-thread page JS
// heap on the host machine (plus a 4x main-thread CDP CPU-throttled pass).
// Note: This script runs on the host OS/CPU (e.g. Linux headless Chromium);
// it does NOT replace a native constrained-Windows hardware measurement.
import assert from 'node:assert/strict';
import os from 'node:os';
import {readdirSync, readFileSync} from 'node:fs';
import {join, relative, sep} from 'node:path';
import {brotliCompressSync, constants, gzipSync} from 'node:zlib';
import {chromium} from 'playwright-core';
import {cge, dynamicCge} from './cge.mjs';
import {origin} from './server.mjs';

const mib = bytes => +(bytes / (1024 * 1024)).toFixed(3);
const median = values => {
  const s = [...values].sort((a, b) => a - b);
  return s[Math.floor(s.length / 2)];
};

function measureBundle() {
  const files = readdirSync('dist', {recursive: true, withFileTypes: true})
    .filter(e => e.isFile())
    .map(e => relative('dist', join(e.parentPath, e.name)).split(sep).join('/'))
    .sort();
  const rows = [];
  let totalRaw = 0, totalGz = 0, totalBr = 0;
  let coreRaw = 0, coreGz = 0, coreBr = 0;
  for (const name of files) {
    const raw = readFileSync('dist/' + name);
    const gz = gzipSync(raw, {level: 9}).length;
    const br = brotliCompressSync(raw, {params: {[constants.BROTLI_PARAM_QUALITY]: 11}}).length;
    rows.push({name, raw: raw.length, gzip: gz, brotli: br});
    totalRaw += raw.length; totalGz += gz; totalBr += br;
    if (!name.startsWith('highs.')) {
      coreRaw += raw.length; coreGz += gz; coreBr += br;
    }
  }
  return {
    rows,
    core: {raw: coreRaw, gzip: coreGz, brotli: coreBr},
    total: {raw: totalRaw, gzip: totalGz, brotli: totalBr},
  };
}

const MODELS = [
  {
    name: 'Factory LP (simplex, 1 eq)',
    source: `scalar labour_limit /120/, labour_per_unit /3/;
positive variable units; equation labour;
labour.. labour_per_unit * units =l= labour_limit;
model factory /all/; option lp=simplex; solve factory using lp maximizing units;`
  },
  {
    name: 'Transport LP (HiGHS offline, 6 eqs)',
    source: `sets i /seattle, san-diego/, j /new-york, chicago, topeka/;
scalar f /90/;
parameters a(i) /seattle 350, san-diego 600/, b(j) /new-york 325, chicago 300, topeka 275/;
table d(i,j)
            new-york chicago topeka
  seattle        2.5     1.7    1.8
  san-diego      2.5     1.8    1.4;
positive variables x(i,j); variable z;
equations cost, supply(i), demand(j);
cost.. z =e= sum((i,j), f*d(i,j)/1000 * x(i,j));
supply(i).. sum(j, x(i,j)) =l= a(i);
demand(j).. sum(i, x(i,j)) =g= b(j);
model transport /all/; solve transport using lp min z;`
  },
  {
    name: 'Integer MIP (HiGHS / BnB, 3 eqs)',
    source: `integer variables x, y; x.up = 10; y.up = 10; variable z;
equations obj, c1, c2;
obj.. z =e= 5*x + 4*y; c1.. x + y =l= 5; c2.. 10*x + 6*y =l= 45;
model m /all/; solve m using mip max z;`
  },
  {
    name: 'Nonlinear NLP (Auglag, 2 eqs)',
    source: `positive variables x, y; variable z; x.l = 1; y.l = 1;
equations obj, budget;
obj.. z =e= sqr(x - 3) + sqr(y - 2); budget.. x + 2*y =l= 5;
model m /all/; solve m using nlp min z;`
  },
  {
    name: 'Equilibrium MCP (2 eqs)',
    source: `positive variables x, y; x.l = 1; y.l = 1;
equations f, g; f.. 2*x + y - 3 =g= 0; g.. x + 2*y - 1 =g= 0;
model m /f.x, g.y/; solve m using mcp;`
  },
  {name: 'Static CGE/CNS (20x4 = 160 eqs)', source: cge(20, 4)},
  {name: 'Static CGE/CNS (100x5 = 1,000 eqs)', source: cge(100, 5)},
  {name: 'Static CGE/CNS (201x5 = 2,010 eqs)', source: cge(201, 5)},
  {name: 'Dynamic CNS (20x4 x 5 yrs = 800 eq-yrs)', source: dynamicCge(20, 4, 5)},
  {name: 'Dynamic CNS (50x4 x 10 yrs = 4,000 eq-yrs)', source: dynamicCge(50, 4, 10)},
  {name: 'Dynamic CNS (100x5 x 5 yrs = 5,000 eq-yrs)', source: dynamicCge(100, 5, 5)},
];

const bundle = measureBundle();
const requests = [];
const server = await origin(name => { requests.push(name); });
const baseOrigin = 'http://127.0.0.1:' + server.address().port + '/';
let browser;

try {
  browser = await chromium.launch({
    executablePath: process.env.CHROMIUM || '/usr/bin/chromium',
    headless: true,
    args: process.env.SINGLE_PROCESS ? ['--single-process', '--no-zygote', '--disable-gpu'] : [],
  });
  const page = await browser.newPage();
  await page.addInitScript(() => {
    window.Worker = class extends Worker {
      constructor(...args) {
        super(...args);
        this.addEventListener('message', e => {
          if (e.data && typeof e.data.engineBytes === 'number') {
            window.__lastEngineBytes = e.data.engineBytes;
            window.__lastWorkerMs = e.data.elapsedMs;
          }
        });
      }
    };
  });
  page.setDefaultTimeout(60000);
  const ready = async () => {
    await page.waitForFunction(() => !document.querySelector('#run').disabled);
    return page.evaluate(() => performance.now());
  };

  await page.goto(baseOrigin);
  const coldBootMs = await ready();
  await page.getByText('Available offline').waitFor();

  await page.context().setOffline(true);
  server.close();
  const serverCountAtOffline = requests.length;

  const offlineBoots = [];
  for (let i = 0; i < 5; i++) {
    await page.reload();
    offlineBoots.push(await ready());
  }
  const cdp = await page.context().newCDPSession(page);

  async function runCase(tc) {
    await page.fill('#source', tc.source);
    const t0 = performance.now();
    await page.click('#run');
    await ready();
    const wallMs = performance.now() - t0;
    const status = await page.innerText('#status');
    assert.equal(status, 'Done', `${tc.name} failed: ${await page.innerText('#results')}`);
    const {usedSize} = await cdp.send('Runtime.getHeapUsage');
    const {engineBytes, workerMs} = await page.evaluate(() => ({
      engineBytes: window.__lastEngineBytes || 0,
      workerMs: window.__lastWorkerMs || 0,
    }));
    return {
      name: tc.name,
      wallMs: +wallMs.toFixed(1),
      workerMs: +(workerMs || wallMs).toFixed(1),
      engineWasmLinearMiB: mib(engineBytes),
      postRunPageJsHeapMiB: mib(usedSize),
    };
  }

  const nativeResults = [];
  for (const tc of MODELS) nativeResults.push(await runCase(tc));

  // Baseline vs Shocked scenario comparison benchmark on 5-year Dynamic CNS.
  await page.fill('#source', dynamicCge(20, 4, 5));
  await page.click('#add-shock');
  await page.getByRole('textbox', {name: 'Parameter name for shock 1'}).fill('tfp_shock');
  await page.getByRole('textbox', {name: 'Value for shock 1'}).fill('1.05');
  const tCmp = performance.now();
  await page.click('#run-compare');
  await ready();
  const compareMs = +(performance.now() - tCmp).toFixed(1);
  await page.click('#reset-shocks');
  await page.click('#tab-btn-results');

  // Main-thread 4x CPU throttling via Chromium CDP (throttles the page main
  // thread, not the dedicated Web Worker thread).
  await cdp.send('Emulation.setCPUThrottlingRate', {rate: 4});
  const throttledBoots = [];
  for (let i = 0; i < 3; i++) {
    await page.reload();
    throttledBoots.push(await ready());
  }
  const constrainedCases = [MODELS[0], MODELS[1], MODELS[7], MODELS[8], MODELS[9]];
  const throttledResults = [];
  for (const tc of constrainedCases) throttledResults.push(await runCase(tc));
  await cdp.send('Emulation.setCPUThrottlingRate', {rate: 1});

  assert.equal(requests.length, serverCountAtOffline, 'Server received requests while offline');

  const out = {
    environment: {
      browser: `chromium ${browser.version()}`,
      platform: `${os.platform()} ${os.arch()}`,
      cpus: os.cpus().length,
      cpuModel: os.cpus()[0]?.model || 'unknown',
      totalRamGiB: +(os.totalmem() / (1024 ** 3)).toFixed(1),
      memoryNote: 'engineWasmLinearMiB is engine.wasm linear memory only (excludes lazy highs.wasm linear memory); postRunPageJsHeapMiB is main-thread page JS heap after completion (excludes Web Worker JS heap and browser process overhead).',
      throttlingNote: 'Chromium CDP Emulation.setCPUThrottlingRate(4) throttles the page main thread only, not the dedicated Web Worker thread, and is not a substitute for native constrained Windows hardware measurements.',
    },
    bundle: {
      core: {rawMiB: mib(bundle.core.raw), gzipMiB: mib(bundle.core.gzip), brotliMiB: mib(bundle.core.brotli)},
      total: {rawMiB: mib(bundle.total.raw), gzipMiB: mib(bundle.total.gzip), brotliMiB: mib(bundle.total.brotli)},
      engine: bundle.rows.find(r => r.name === 'engine.wasm'),
      highs: bundle.rows.find(r => r.name === 'highs.wasm'),
    },
    boot: {
      coldOnlineMs: +coldBootMs.toFixed(1),
      offlineMedianMs: +median(offlineBoots).toFixed(1),
      offlineMinMs: +Math.min(...offlineBoots).toFixed(1),
      offlineMaxMs: +Math.max(...offlineBoots).toFixed(1),
      throttled4xOfflineMedianMs: +median(throttledBoots).toFixed(1),
    },
    compareDynamic5yrMs: compareMs,
    nativeResults,
    throttledResults,
  };
  console.log(JSON.stringify(out, null, 2));
} finally {
  await browser?.close();
  if (server.listening) server.close();
}
