// Benchmark of the offline page (#103): cold start, offline reload, solve time
// and peak memory of the whole browser process tree. On Windows every browser
// runs in a job object (job.py), and a second pass limits its memory and
// processor. The limits stand in for a small computer. They do not make this
// machine one.
//
//   npm run benchmark [-- --headed] [--memory-mib=1024] [--cpu-percent=50]
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync} from 'node:fs';
import os from 'node:os';
import {join, relative, resolve, sep} from 'node:path';
import {createInterface} from 'node:readline';
import {brotliCompressSync, constants, gzipSync} from 'node:zlib';
import {chromium} from 'playwright-core';
import {cge, dynamicCge} from './cge.mjs';
import {origin} from './server.mjs';

const option = (name, fallback) =>
  process.argv.find(a => a.startsWith('--' + name + '='))?.split('=')[1] ?? fallback;
const windows = process.platform === 'win32';
const headless = !process.argv.includes('--headed');
const out = resolve(option('out', 'bench-results'));
const limit = {memoryMiB: Number(option('memory-mib', 1024)), cpuPercent: Number(option('cpu-percent', 50))};
const chrome = process.env.CHROMIUM || [
  'C:/Program Files/Google/Chrome/Application/chrome.exe',
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  '/usr/bin/google-chrome', '/usr/bin/chromium'
].find(existsSync);
const flags = [
  ...(headless ? ['--headless=new'] : []),
  // As in the browser tests, Chrome has no sandbox on Linux.
  ...(process.platform === 'linux' ? ['--no-sandbox'] : []),
  '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
  '--disable-component-update', '--disable-extensions'
];

const mib = bytes => bytes == null ? null : +(bytes / 2 ** 20).toFixed(1);
const round = value => +value.toFixed(1);
const sleep = ms => new Promise(done => setTimeout(done, ms));
const median = values => [...values].sort((a, b) => a - b)[Math.floor(values.length / 2)];
const summary = values => ({median: round(median(values)), max: round(Math.max(...values)), samples: values.map(round)});

// --- Memory of the browser and all its child processes ---
function linuxTree(root) {
  const children = new Map();
  for (const name of readdirSync('/proc')) {
    if (!/^\d+$/.test(name)) continue;
    try {
      const stat = readFileSync(`/proc/${name}/stat`, 'utf8');
      const parent = Number(stat.slice(stat.lastIndexOf(')') + 2).split(' ')[1]);
      children.set(parent, [...children.get(parent) || [], Number(name)]);
    } catch {}
  }
  const tree = [root];
  for (const pid of tree) tree.push(...children.get(pid) || []);
  return tree;
}

function linuxMonitor(root) {
  let proportional = 0;
  const peaks = {};
  const value = (text, key) => Number(text.match(new RegExp('^' + key + ':\\s+(\\d+)', 'm'))?.[1] || 0) * 1024;
  function sample() {
    let sum = 0;
    for (const pid of linuxTree(root)) {
      try {
        sum += value(readFileSync(`/proc/${pid}/smaps_rollup`, 'utf8'), 'Pss');
        peaks[pid] = value(readFileSync(`/proc/${pid}/status`, 'utf8'), 'VmHWM');
      } catch {}
    }
    proportional = Math.max(proportional, sum);
  }
  const timer = setInterval(sample, 100);
  return {
    async report() {
      sample();
      return {peakProportionalSumBytes: proportional, processPeakWorkingSetBytes: peaks};
    },
    stop() { clearInterval(timer); }
  };
}

// --- One browser process with its own profile ---
async function start(profile, limits = {memoryMiB: 0, cpuPercent: 0}) {
  const portFile = join(profile, 'DevToolsActivePort');
  rmSync(portFile, {force: true});
  const args = [...flags, '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank'];
  const launched = performance.now();
  const child = windows
    ? spawn('python', ['job.py', String(limits.memoryMiB), String(limits.cpuPercent), chrome, ...args],
      {stdio: ['pipe', 'pipe', 'inherit']})
    : spawn(chrome, args, {stdio: 'ignore'});
  const exited = new Promise(done => child.once('exit', done));
  let monitor;
  if (windows) {
    const lines = createInterface({input: child.stdout})[Symbol.asyncIterator]();
    monitor = {
      async report() {
        child.stdin.write('query\n');
        const {value, done} = await lines.next();
        assert.ok(!done, 'The job object helper ended');
        return JSON.parse(value);
      },
      stop() { child.stdin.end(); }
    };
  } else monitor = linuxMonitor(child.pid);
  let port;
  for (let i = 0; !port && i < 600; i++) {
    assert.equal(child.exitCode, null, 'The browser ended during its start');
    try { port = readFileSync(portFile, 'utf8').split('\n')[0]; } catch { await sleep(50); }
  }
  assert.ok(port, 'The browser gave no debugging port');
  const browser = await chromium.connectOverCDP('http://127.0.0.1:' + port);
  const context = browser.contexts()[0];
  const session = await browser.newBrowserCDPSession();
  return {
    browser, context, launched,
    async memory() {
      const raw = await monitor.report();
      const {processInfo} = await session.send('SystemInfo.getProcessInfo');
      const renderers = processInfo.filter(p => p.type === 'renderer')
        .map(p => raw.processPeakWorkingSetBytes[p.id] || 0);
      return {
        treePeakCommitMiB: mib(raw.peakCommitBytes),
        treePeakWorkingSetSumMiB: mib(raw.peakWorkingSetSumBytes),
        treePeakPrivateSumMiB: mib(raw.peakPrivateSumBytes),
        treePeakProportionalMiB: mib(raw.peakProportionalSumBytes),
        largestRendererPeakWorkingSetMiB: mib(Math.max(0, ...renderers)),
        processes: Object.keys(raw.processPeakWorkingSetBytes).length,
        memoryLimitMiB: raw.memoryLimitBytes ? mib(raw.memoryLimitBytes) : 0,
        cpuRateOfAllProcessorsPercent: raw.cpuRate ? raw.cpuRate / 100 : 0
      };
    },
    async close() {
      await session.send('Browser.close').catch(() => {});
      await browser.close().catch(() => {});
      monitor.stop();
      if (!windows) setTimeout(() => child.kill('SIGKILL'), 15000).unref();
      await exited;
    }
  };
}

// --- Checks that the limits really act ---
const BUSY = 'let x = 0; for (let i = 0; i < 2e8; i++) x = (x + i * 7) % 1000003;';

async function probe(profile, limits) {
  const run = await start(profile, limits);
  try {
    const page = await run.context.newPage();
    const inWorker = () => page.evaluate(code => new Promise(done => {
      const url = URL.createObjectURL(new Blob([
        `const t = performance.now(); ${code} postMessage(performance.now() - t + x * 0);`], {type: 'text/javascript'}));
      new Worker(url).onmessage = event => done(event.data);
    }), BUSY);
    const inPage = () => page.evaluate(code => new Function(
      `const t = performance.now(); ${code} return performance.now() - t + x * 0;`)(), BUSY);
    const result = {workerMs: round(await inWorker()), pageMs: round(await inPage())};
    const cdp = await run.context.newCDPSession(page);
    await cdp.send('Emulation.setCPUThrottlingRate', {rate: 4});
    result.cdpRate4 = {workerMs: round(await inWorker()), pageMs: round(await inPage())};
    await cdp.send('Emulation.setCPUThrottlingRate', {rate: 1});
    // Take and fill memory in 64 MiB blocks until it fails or passes the limit.
    result.allocatedMiB = 0;
    await page.exposeFunction('allocated', value => { result.allocatedMiB = value; });
    try {
      await page.evaluate(async goal => {
        const blocks = [];
        for (let total = 64; total <= goal; total += 64) {
          blocks.push(new Uint8Array(64 * 1024 * 1024).fill(1));
          await window.allocated(total);
        }
      }, limit.memoryMiB + 256);
      result.allocationStopped = null;
    } catch (error) { result.allocationStopped = error.message.split('\n')[0]; }
    return result;
  } finally { await run.close(); }
}

async function limitChecks(base) {
  const free = await probe(mkdtempSync(join(base, 'probe-')), {memoryMiB: 0, cpuPercent: 0});
  const held = await probe(mkdtempSync(join(base, 'probe-')), limit);
  const checks = {
    withoutLimits: free,
    withLimits: held,
    memoryLimitActs: free.allocatedMiB >= limit.memoryMiB + 192 && held.allocatedMiB < limit.memoryMiB,
    workerSlowdownByJob: +(held.workerMs / free.workerMs).toFixed(2),
    pageSlowdownByCdpRate4: +(free.cdpRate4.pageMs / free.pageMs).toFixed(2),
    workerSlowdownByCdpRate4: +(free.cdpRate4.workerMs / free.workerMs).toFixed(2)
  };
  checks.cpuLimitActs = checks.workerSlowdownByJob >= 1.4;
  return checks;
}

// --- The measurements ---
const transport = `sets i /seattle, san-diego/, j /new-york, chicago, topeka/;
parameters a(i) /seattle 350, san-diego 600/, b(j) /new-york 325, chicago 300, topeka 275/;
table d(i,j)
            new-york chicago topeka
  seattle        2.5     1.7    1.8
  san-diego      2.5     1.8    1.4;
positive variables x(i,j); variable z;
equations cost, supply(i), demand(j);
cost.. z =e= sum((i,j), 0.09*d(i,j) * x(i,j));
supply(i).. sum(j, x(i,j)) =l= a(i);
demand(j).. sum(i, x(i,j)) =g= b(j);
model transport /all/; solve transport using lp min z;`;

const CASES = [
  {name: 'Factory LP, 1 equation', repeats: 3,
    source: `positive variable units; equation labour; labour.. 3 * units =l= 120;
model factory /all/; solve factory using lp maximizing units;`},
  {name: 'Transport LP, 6 equations (HiGHS)', source: transport, repeats: 3},
  {name: 'Recursive CNS, 36 periods of 160 equations', source: dynamicCge(20, 4, 36), repeats: 3, trade: true},
  {name: 'Static CNS, 2,010 equations', source: cge(201, 5), repeats: 3, trade: true},
  {name: 'Static CNS, 20,000 equations', source: cge(2000, 5), repeats: 1, trade: true}
];

async function load(context, url, errors) {
  const page = await context.newPage();
  page.setDefaultTimeout(600000);
  page.on('pageerror', error => errors.push(String(error)));
  await page.addInitScript(() => {
    new MutationObserver((_, observer) => {
      const button = document.querySelector('#run');
      if (button && !button.disabled) {
        window.readyMs = performance.now();
        observer.disconnect();
      }
    }).observe(document, {subtree: true, childList: true, attributes: true});
    window.Worker = class extends Worker {
      constructor(...args) {
        super(...args);
        this.addEventListener('message', ({data}) => { if (data?.type === 'complete') window.reply = data; });
      }
    };
  });
  await page.goto(url);
  await page.waitForFunction(() => window.readyMs);
  return page;
}

async function solve(page, tc) {
  await page.fill('#source', tc.source);
  await page.selectOption('#seconds', '300');
  const started = performance.now();
  await page.click('#run');
  await page.locator('#run:enabled').waitFor();
  const wallMs = performance.now() - started;
  const status = await page.innerText('#status');
  assert.equal(status, 'Done', tc.name + ': ' + status + ' ' + await page.innerText('#results'));
  const reply = await page.evaluate(trade => {
    const {elapsedMs, engineBytes, comparisonSolve: s} = window.reply;
    // Each price times its quantity is 1 at the equilibrium of these models.
    let residual = null;
    if (trade) {
      const values = new Map(s.columns.map(([name, key], i) => [name + key, s.primal[i]]));
      residual = Math.max(...s.columns.filter(([name]) => name === 'q')
        .map(([, key]) => Math.abs(values.get('p' + key) * values.get('q' + key) - 1)));
    }
    return {elapsedMs, engineBytes, residual};
  }, Boolean(tc.trade));
  if (tc.trade) assert.ok(reply.residual < 1e-8, tc.name + ': residual ' + reply.residual);
  return {wallMs, ...reply};
}

async function pass(name, limits, base, url) {
  const errors = [], profile = mkdtempSync(join(base, 'profile-'));
  // The first visit stores the offline copy. The server is closed after it.
  const server = await origin();
  await new Promise(done => server.close(done));
  server.listen(url.port, '127.0.0.1');
  let run = await start(profile, limits);
  let page = await load(run.context, url.href, errors);
  await page.getByText('Available offline').waitFor();
  const firstVisitMs = round(await page.evaluate(() => window.readyMs));
  await run.close();
  await new Promise(done => server.close(done));

  const offline = async () => {
    const next = await start(profile, limits);
    await next.context.setOffline(true);
    const opened = await load(next.context, url.href, errors);
    const launchToReadyMs = performance.now() - next.launched;
    return {run: next, page: opened, launchToReadyMs};
  };
  const cold = [], whole = [], reload = [];
  for (let i = 0; i < 5; i++) {
    const next = await offline();
    cold.push(await next.page.evaluate(() => window.readyMs));
    whole.push(next.launchToReadyMs);
    await next.run.close();
  }
  ({run, page} = await offline());
  for (let i = 0; i < 5; i++) {
    await page.reload();
    await page.waitForFunction(() => window.readyMs);
    reload.push(await page.evaluate(() => window.readyMs));
  }
  await run.close();

  let network = 0, cached = 0;
  const idle = await offline();
  await sleep(2000);
  const idleMemory = await idle.run.memory();
  await idle.run.close();
  const cases = [];
  for (const tc of CASES) {
    // A new browser for each model, so that its peak is its own.
    ({run, page} = await offline());
    const seen = [];
    run.context.on('request', request => { if (!/^(blob|data):/.test(request.url())) seen.push(request); });
    const first = await solve(page, tc);
    const memory = await run.memory();
    const times = [first];
    while (times.length < tc.repeats) times.push(await solve(page, tc));
    // What the service worker answers from its cache does not use the network.
    for (const request of seen) {
      if ((await request.response().catch(() => null))?.fromServiceWorker()) cached++;
      else network++;
    }
    await run.close();
    cases.push({name: tc.name, runs: times.length, solveWallMs: summary(times.map(t => t.wallMs)),
      workerMs: summary(times.map(t => t.elapsedMs)), engineWasmMiB: mib(first.engineBytes),
      residual: first.residual, memory});
    console.log(name, '·', tc.name, '·', cases.at(-1).solveWallMs.median, 'ms');
  }
  assert.deepEqual(errors, []);
  assert.equal(network, 0, 'A run made a network request');
  return {name, limits, firstVisitReadyMs: firstVisitMs,
    coldStartFromCache: {pageReadyMs: summary(cold), browserLaunchToReadyMs: summary(whole)},
    offlineReloadReadyMs: summary(reload), idleMemory, cases,
    duringRuns: {networkRequests: network, answeredFromCache: cached}};
}

function distSize() {
  const size = {rawMiB: 0, gzipMiB: 0, brotliMiB: 0};
  for (const entry of readdirSync('dist', {recursive: true, withFileTypes: true})) {
    if (!entry.isFile()) continue;
    const data = readFileSync(join(entry.parentPath, entry.name));
    size.rawMiB += data.length / 2 ** 20;
    size.gzipMiB += gzipSync(data, {level: 9}).length / 2 ** 20;
    size.brotliMiB += brotliCompressSync(data, {params: {[constants.BROTLI_PARAM_QUALITY]: 11}}).length / 2 ** 20;
  }
  for (const key in size) size[key] = +size[key].toFixed(3);
  return size;
}

function markdown(result) {
  const m = result.machine;
  const memory = x => x.treePeakCommitMiB != null
    ? `${x.treePeakCommitMiB} | ${x.treePeakWorkingSetSumMiB} | ${x.largestRendererPeakWorkingSetMiB}`
    : `— | ${x.treePeakProportionalMiB} | ${x.largestRendererPeakWorkingSetMiB}`;
  const lines = [`# Offline browser benchmark — ${result.label}`, '',
    `${result.generatedAt} · ${m.system} · ${m.processors} × ${m.processor} · ${m.ramGiB} GiB · ` +
    `${result.browser.version} (${result.browser.headless ? 'headless' : 'headed'})`, ''];
  if (result.limitChecks) {
    const c = result.limitChecks;
    lines.push('## Do the limits act?', '',
      `- Memory: without limits ${c.withoutLimits.allocatedMiB} MiB could be taken, with the limit ${c.withLimits.allocatedMiB} MiB.`,
      `- Processor: the job object makes a worker ${c.workerSlowdownByJob} times slower.`,
      `- Chrome's CPU throttling at rate 4: page ${c.pageSlowdownByCdpRate4} times slower, worker ${c.workerSlowdownByCdpRate4} times. It does not reach the solver.`, '');
  }
  for (const p of result.passes) {
    lines.push(`## ${p.name}`, '',
      '| Start | Median ms | Largest ms |', '| --- | ---: | ---: |',
      `| Cold start from cache, offline: page ready | ${p.coldStartFromCache.pageReadyMs.median} | ${p.coldStartFromCache.pageReadyMs.max} |`,
      `| The same, from the start of the browser | ${p.coldStartFromCache.browserLaunchToReadyMs.median} | ${p.coldStartFromCache.browserLaunchToReadyMs.max} |`,
      `| Offline reload | ${p.offlineReloadReadyMs.median} | ${p.offlineReloadReadyMs.max} |`, '',
      'Peak memory in MiB, from the start of the browser through the first solve. "Tree" is the browser and all its processes. ' +
      (windows ? 'Commit is counted by Windows for the job. The working set sum counts shared pages once in each process.'
        : 'The tree figure is the sum of proportional set sizes, sampled.'), '',
      '| Model | Solve ms | Tree commit | Tree ' + (windows ? 'working set sum' : 'proportional') + ' | Largest renderer |',
      '| --- | ---: | ---: | ---: | ---: |',
      `| No solve | — | ${memory(p.idleMemory)} |`,
      ...p.cases.map(c => `| ${c.name} | ${c.solveWallMs.median} | ${memory(c.memory)} |`), '',
      `Network requests during the runs: ${p.duringRuns.networkRequests}. Files answered from the offline copy: ${p.duringRuns.answeredFromCache}.`, '');
  }
  lines.push('This is not a measurement on a laptop with 4 to 8 GB of memory.', '');
  return lines.join('\n');
}

// --- Main ---
mkdirSync(out, {recursive: true});
const base = mkdtempSync(join(os.tmpdir(), 'og-bench-'));
const ci = process.env.GITHUB_ACTIONS === 'true';
try {
  const server = await origin();
  const url = new URL('http://127.0.0.1:' + server.address().port + '/');
  await new Promise(done => server.close(done));
  const version = await start(mkdtempSync(join(base, 'version-')));
  const browserVersion = version.browser.version();
  await version.close();
  const result = {
    label: ci ? 'CI virtual machine' : 'this computer',
    generatedAt: new Date().toISOString(),
    commit: process.env.GITHUB_SHA || null,
    machine: {system: `${os.type()} ${os.release()} ${os.arch()}`, processors: os.cpus().length,
      processor: os.cpus()[0]?.model.trim() || 'unknown', ramGiB: round(os.totalmem() / 2 ** 30), ci},
    browser: {path: chrome, version: browserVersion, headless, flags},
    dist: distSize(),
    limitChecks: windows ? await limitChecks(base) : null,
    passes: []
  };
  const none = {memoryMiB: 0, cpuPercent: 0};
  result.passes.push(await pass(ci ? 'CI machine without limits' : 'Without limits', none, base, url));
  if (windows) result.passes.push(await pass(
    `Limited ${ci ? 'CI machine' : 'computer'}: ${limit.memoryMiB} MiB of memory, ${limit.cpuPercent}% of one processor`,
    limit, base, url));
  writeFileSync(join(out, 'benchmark.json'), JSON.stringify(result, null, 2));
  writeFileSync(join(out, 'benchmark.md'), markdown(result));
  console.log(markdown(result));
  console.log('Written to', relative('.', out) + sep);
  // Checked last, so that a failed check still leaves its numbers.
  if (result.limitChecks) {
    assert.ok(result.limitChecks.memoryLimitActs, 'The memory limit did not act');
    assert.ok(result.limitChecks.cpuLimitActs, 'The processor limit did not act');
  }
} finally {
  rmSync(base, {recursive: true, force: true, maxRetries: 5, retryDelay: 200});
}
