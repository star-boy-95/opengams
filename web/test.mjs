import {cge, dynamicCge} from './cge.mjs';
import {chromium,firefox,webkit} from 'playwright-core';
import assert from 'node:assert/strict';
import {origin,headers} from './server.mjs';
import {readFileSync, readdirSync} from 'node:fs';
import {join, relative, sep} from 'node:path';
import {gzipSync, brotliCompressSync, constants} from 'node:zlib';

// Verify compressed bundle size budgets before launching the browser.
{
  const engineRaw = readFileSync('dist/engine.wasm');
  const engineGz = gzipSync(engineRaw, {level: 9}).length;
  const engineBr = brotliCompressSync(engineRaw, {params: {[constants.BROTLI_PARAM_QUALITY]: 11}}).length;
  const allFiles = readdirSync('dist', {recursive: true, withFileTypes: true})
    .filter(e => e.isFile())
    .map(e => relative('dist', join(e.parentPath, e.name)).split(sep).join('/'));
  let totalRaw = 0, totalGz = 0, totalBr = 0;
  for (const f of allFiles) {
    const buf = readFileSync('dist/' + f);
    totalRaw += buf.length;
    totalGz += gzipSync(buf, {level: 9}).length;
    totalBr += brotliCompressSync(buf, {params: {[constants.BROTLI_PARAM_QUALITY]: 11}}).length;
  }
  const mib = n => (n / (1024 * 1024)).toFixed(3);
  console.log(`Bundle sizes: engine.wasm raw=${mib(engineRaw.length)} MiB, gz=${mib(engineGz)} MiB, br=${mib(engineBr)} MiB | full dist raw=${mib(totalRaw)} MiB, gz=${mib(totalGz)} MiB, br=${mib(totalBr)} MiB`);
  assert.ok(engineGz <= 3 * 1024 * 1024, `engine.wasm gzip exceeds 3 MiB (${engineGz} B)`);
  assert.ok(engineBr <= 3 * 1024 * 1024, `engine.wasm brotli exceeds 3 MiB (${engineBr} B)`);
  assert.ok(totalBr <= 3 * 1024 * 1024, `full dist brotli exceeds 3 MiB (${totalBr} B)`);
}

const requests = [];
const server = await origin(name => { requests.push(name); });
let browser;
try {
  const engine = {chromium,firefox,webkit}[process.env.BROWSER || 'chromium'];
  browser = await engine.launch(engine === chromium ? {
    executablePath:process.env.CHROMIUM || '/usr/bin/chromium',
    headless:true, args:process.env.SINGLE_PROCESS ? ['--single-process','--no-zygote','--disable-gpu'] : []} : {headless:true});
  console.log(engine.name(),browser.version());
  const page = await browser.newPage({acceptDownloads:true});
  await page.addInitScript(() => {
    window.Worker = class extends Worker {
      constructor(...args) {
        super(...args);
        this.addEventListener('message', e => {
          if (e.data && typeof e.data.engineBytes === 'number') window.engineBytes = e.data.engineBytes;
        });
      }
    };
  });
  const pageErrors = [];
  const consoleErrors = [];
  const externalRequests = [];
  const baseOrigin = 'http://127.0.0.1:' + server.address().port + '/';
  page.on('pageerror', err => { pageErrors.push(String(err)); console.error(err); });
  page.on('console', m => { if (m.type() === 'error') { consoleErrors.push(m.text()); console.error(m.text()); } });
  page.on('request', req => {
    const url = req.url();
    if (!url.startsWith(baseOrigin) && !url.startsWith('blob:') && !url.startsWith('data:')) {
      externalRequests.push(url);
    }
  });
  page.setDefaultTimeout(10000);
  const ready = async () => {
    await page.waitForFunction(() => !document.querySelector('#run').disabled);
    return page.evaluate(() => performance.now());
  };
  const response = await page.goto(baseOrigin);
  for (const [key,value] of Object.entries(headers))
    assert.equal(response.headers()[key.toLowerCase()],value);
  console.log('Cold ready ms', await ready());
  await page.getByText('Available offline').waitFor();
  // WebKit emulation aborts navigation before service worker dispatch.
  // All three engines reload with the origin shut down below.
  if (engine !== webkit) await page.context().setOffline(true);
  // Browser-managed service worker updates can bypass context emulation.
  // Shut down the origin before reload so no network fallback can succeed.
  if (server.listening) server.close();
  await page.reload();
  const offlineReadyMs = await ready();
  console.log('Offline ready ms', offlineReadyMs);
  if (engine === chromium) {
    assert.ok(offlineReadyMs < 500, `Cached offline boot exceeded 500 ms target: ${offlineReadyMs.toFixed(1)} ms`);
  }
  const count = requests.length;
  const offlineNetworkRequests = [];
  page.on('request', req => {
    const url = req.url();
    if (!url.startsWith('blob:') && !url.startsWith('data:') && !url.startsWith(baseOrigin)) {
      offlineNetworkRequests.push(url);
    }
  });
  const cdp = engine === chromium && await page.context().newCDPSession(page);
  async function memory(stage) {
    if (!cdp) return null;
    const {usedSize,embedderHeapUsedSize,backingStorageSize} = await cdp.send('Runtime.getHeapUsage');
    console.log(stage, 'page heap bytes', {usedSize,embedderHeapUsedSize,backingStorageSize});
    return {usedSize,embedderHeapUsedSize,backingStorageSize};
  }
  await memory('Ready');
  async function solve() {
    await page.click('#run');
    await ready();
    const text = await page.locator('#results').innerText();
    assert.equal(await page.innerText('#status'), 'Done', text);
    return text;
  }
  assert.match(await solve(), /Objective 40/);
  assert.equal(await page.locator('#status').getAttribute('role'), 'status');
  const table = page.getByRole('region',{name:'factory · Solve 1',exact:true});
  await table.focus();
  assert.ok(await table.evaluate(el=>el === document.activeElement));
  assert.equal(await table.getByRole('columnheader').count(),3);
  assert.match(await page.getByRole('region',{name:'factory · Solve 1 · Equations'}).innerText(),/labour/i);

  // --- WAI-ARIA tablist keyboard navigation + Worker progress streaming ---
  await page.locator('#tab-btn-results').focus();
  await page.keyboard.press('ArrowRight');
  assert.equal(await page.evaluate(() => document.activeElement.id), 'tab-btn-compare');
  assert.equal(await page.locator('#tab-btn-compare').getAttribute('aria-selected'), 'true');
  await page.keyboard.press('ArrowRight');
  assert.equal(await page.evaluate(() => document.activeElement.id), 'tab-btn-progress');
  assert.match(await page.locator('#progressLog').innerText(), /factory/i);
  await page.keyboard.press('Home');
  assert.equal(await page.evaluate(() => document.activeElement.id), 'tab-btn-results');

  // --- Parameter shock inputs (auto-discovered) & Baseline vs Shocked comparison ---
  // Empty discovered parameter input must be rejected (never coerced to 0).
  await page.locator('#og-param-labour_limit').fill('');
  await page.click('#run');
  await page.getByText(/Enter a numeric value for labour_limit/).waitFor();
  assert.equal(await page.locator('#comparison a').count(), 0);

  await page.locator('#og-param-labour_limit').fill('180');
  await page.click('#run-compare');
  await ready();
  assert.equal(await page.locator('#tab-btn-compare').getAttribute('aria-selected'), 'true');
  const cmpText = await page.locator('#comparison').innerText();
  assert.match(cmpText, /Baseline/);
  assert.match(cmpText, /Shocked/);
  assert.match(cmpText, /40/);
  assert.match(cmpText, /60/);
  assert.match(cmpText, /\+50\.00%/);
  assert.ok(!/Max residual/i.test(cmpText), 'Should not fabricate Max residual');
  const input = (name, body) => ({name, mimeType:'text/plain',buffer:Buffer.from(body)});
  async function textDownload(name) {
    const [download] = await Promise.all([
      page.waitForEvent('download'),page.getByRole('link',{name,exact:true}).click()
    ]);
    return readFileSync(await download.path(),'utf8');
  }
  const cmpCsv = await textDownload('comparison.csv');
  assert.match(cmpCsv, /"Objective","factory",40,60,20,50/);
  assert.match(cmpCsv, /"Variable \(\.l\)","units",40,60,20,50/);
  assert.ok(!cmpCsv.includes('NaN'));
  await page.click('#reset-shocks');

  // --- Unknown parameter override must fail with CallOptionError and clear stale comparison ---
  await page.click('#add-shock');
  await page.getByRole('textbox', {name: 'Parameter name for shock 1'}).fill('labor_limit');
  await page.getByRole('textbox', {name: 'Value for shock 1'}).fill('180');
  await page.click('#run');
  await page.getByText('Declined').waitFor();
  assert.match(await page.locator('#results').innerText(), /Unknown parameter\(s\) in --param.*labor_limit/i);
  assert.equal(await page.locator('#comparison a').count(), 0, 'Stale comparison must clear on error');
  await page.click('#reset-shocks');

  // --- Overwritten parameter warning when model reassigns an overridden scalar ---
  await page.fill('#source', `scalar cap /100/;
cap = 120;
positive variable x; equation e; e.. 3*x =l= cap;
model m /all/; option lp=simplex; solve m using lp max x;`);
  await page.click('#add-shock');
  await page.getByRole('textbox', {name: 'Parameter name for shock 2'}).fill('cap');
  await page.getByRole('textbox', {name: 'Value for shock 2'}).fill('180');
  const warnText = await solve();
  assert.match(warnText, /differed from the final parameter value \(120\)/);
  await page.click('#reset-shocks');

  // --- Quoted comma index a('a,b') + --macro override ---
  await page.fill('#source', `$if not set tax $set tax 1.0
set i /'a,b', c/;
parameter rate(i) /'a,b' 4, c 5/;
scalar cap /100/;
positive variable x(i); variable z;
equations obj, lim;
obj.. z =e= sum(i, x(i) * %tax%);
lim.. sum(i, rate(i) * x(i)) =l= cap;
model m /all/; option lp=simplex; solve m using lp max z;`);
  await page.click('#add-shock');
  await page.getByRole('textbox', {name: 'Parameter name for shock 3'}).fill("rate('a,b')");
  await page.getByRole('textbox', {name: 'Value for shock 3'}).fill('2');
  await page.click('#add-shock');
  await page.getByRole('textbox', {name: 'Parameter name for shock 4'}).fill('--tax');
  await page.getByRole('textbox', {name: 'Value for shock 4'}).fill('1.5');
  assert.match(await solve(), /Objective 75/);
  await page.click('#reset-shocks');

  // --- 501+ variable comparison: DOM preview bounded to 500, full comparison.csv untruncated ---
  await page.fill('#source', `set i /i1*i520/;
scalar cap /10/;
positive variable x(i); variable z;
equations obj, lim(i);
obj.. z =e= sum(i, x(i));
lim(i).. x(i) =l= cap;
model big /all/; option lp=simplex; solve big using lp max z;`);
  await page.click('#add-shock');
  await page.getByRole('textbox', {name: 'Parameter name for shock 5'}).fill('cap');
  await page.getByRole('textbox', {name: 'Value for shock 5'}).fill('12');
  await page.click('#run-compare');
  await ready();
  const bigCmpText = await page.locator('#comparison').innerText();
  assert.match(bigCmpText, /First 500 of 521 variables shown/);
  const bigCmpCsv = await textDownload('comparison.csv');
  const bigVarRows = bigCmpCsv.split('\r\n').filter(l => l.startsWith('"Variable (.l)"'));
  assert.equal(bigVarRows.length, 521, 'comparison.csv must export all 521 variables');
  assert.match(bigCmpCsv, /"Variable \(\.l\)","x\(i520\)",10,12,2,20/);
  await page.click('#reset-shocks');
  await page.click('#tab-btn-results');

  // --- Multi-year synthetic CNS: post-execution solve summary + CNS omits dual comparison ---
  await page.fill('#source', dynamicCge(6, 3, 5));
  await page.click('#add-shock');
  await page.getByRole('textbox', {name: 'Parameter name for shock 6'}).fill('tfp_shock');
  await page.getByRole('textbox', {name: 'Value for shock 6'}).fill('1.05');
  await page.click('#run-compare');
  await ready();
  const cnsCmpText = await page.locator('#comparison').innerText();
  assert.match(cnsCmpText, /No equation duals were returned/);
  const cnsCmpCsv = await textDownload('comparison.csv');
  assert.ok(!cnsCmpCsv.includes('"Equation (.m)"'), 'CNS comparison.csv must not fabricate equation duals');
  await page.click('#tab-btn-progress');
  const dynLog = await page.locator('#progressLog').innerText();
  assert.match(dynLog, /Solve summary \(10\)/);
  assert.match(dynLog, /5\/5/);
  assert.match(dynLog, /trade_dyn/);
  assert.match(dynLog, /M16 \/ S1/);
  assert.ok(!/Max residual/i.test(dynLog), 'Progress log must not fabricate Max residual');
  await page.click('#reset-shocks');
  await page.click('#tab-btn-results');

  // --- Include-file change must invalidate cached baseline & clear stale discovered inputs ---
  await page.setInputFiles('#includes', input('inc_base.inc', 'scalar base_cap /8/;'));
  await page.fill('#source', `$include inc_base.inc
scalar mult /1/;
positive variable x; equation e; e.. x =l= base_cap * mult;
model m /all/; option lp=simplex; solve m using lp max x;`);
  assert.match(await solve(), /Objective 8/);
  assert.equal(await page.locator('#discoveredBox').isHidden(), false);
  assert.equal(await page.locator('#og-param-mult').count(), 1);
  // Change include file content: stale discovered inputs must clear immediately so they cannot be edited and silently ignored.
  await page.setInputFiles('#includes', input('inc_base.inc', 'scalar base_cap /20/;'));
  assert.equal(await page.locator('#discoveredBox').isHidden(), true, 'Changing include file must hide stale discovered parameters');
  assert.equal(await page.locator('#discoveredParams input').count(), 0, 'Changing include file must clear stale discovered inputs');
  assert.equal(await page.innerText('#paramCount'), '0 parameters');
  await page.click('#add-shock');
  await page.getByRole('textbox', {name: 'Parameter name for shock 7'}).fill('mult');
  await page.getByRole('textbox', {name: 'Value for shock 7'}).fill('2');
  assert.match(await solve(), /Objective 40/);
  assert.equal(await page.locator('#comparison a').count(), 0, 'Changing include file must invalidate cached baseline');
  await page.click('#reset-shocks');
  await page.setInputFiles('#includes', []);

  await page.setInputFiles('#program',[
    input('cap.inc','scalar cap /8/;'),
    input('first.gms', '$include cap.inc\npositive variable x; equation e; e.. x=l=cap; model m/all/; solve m using lp max x; x.up=4; solve m using lp max x;'),
    input('second.gms', 'set i /a,b/; parameter y(i); y(i)=-ord(i); display i,y,"=1+1";')
  ]);
  await page.check('#listing');
  assert.match(await solve(), /Objective 8[\s\S]*Objective 4/);
  await page.getByText('m · Solve 2 · Tables').click();
  await page.getByRole('region',{name:'m · Solve 2',exact:true}).waitFor();
  await page.getByText('m · Solve 2 · Tables').click();
  await page.getByRole('region',{name:'m · Solve 2',exact:true}).waitFor({state:'detached'});
  assert.match(await textDownload('results.lst'), /Optimal/);
  assert.match(await textDownload('results.csv'), /"Solve",2,"m","x","\[\]",4,/);
  assert.match(await textDownload('results.csv'), /"Equation",1,"m","e"/);
  await page.selectOption('#entry','second.gms');
  await solve();
  assert.equal(await page.getByRole('region',{name:'y · Display 2'}).getByRole('row').count(),3);
  const csv = await textDownload('results.csv');
  assert.match(csv, /"Display",2,"","y","\[""b""\]",-2,/);
  assert.ok(csv.includes("'=1+1"));
  await page.fill('#source','scalar z;\nz = ;');
  await page.click('#run');
  await page.getByText('Declined').waitFor();
  assert.match(await textDownload('results.lst'), /\*\*\*\*/);
  await page.fill('#source','set i /i1*i500/; parameter y(i); y(i)=ord(i); display y,y,y,y,y,y,y,y,y,y;');
  await solve();
  assert.ok((await textDownload('results.lst')).length > 32000);
  await page.getByText('Listing',{exact:true}).click();
  await page.getByText('Download the listing for the rest.').waitFor();
  await page.uncheck('#listing');
  await page.fill('#source','$call echo test');
  await page.click('#run');
  await page.getByText(/External commands are disabled/).waitFor();
  assert.equal(await page.locator('#results a').count(),0);
  await page.fill('#source','positive variable x; equation e; e.. x=l=-1; model m/all/; solve m using lp max x;');
  await page.click('#run');
  await page.getByText(/Infeasible .*model 4/).waitFor();
  await page.setInputFiles('#program',input('test.gms',
    '$include cost.inc\ninteger variable x; equation cap; cap.. x =l= limit; model m/all/; solve m using mip max x;'));
  await page.setInputFiles('#includes',input('cost.inc','scalar limit /3.5/;'));
  assert.match(await solve(),/Objective 3/);
  const download = page.waitForEvent('download');
  await page.getByText('results.json').click();
  assert.equal(JSON.parse(readFileSync(await (await download).path())).solves[0].objective,3);
  await page.getByText('Paste include files').click();
  await page.click('#add');
  await page.click('#add');
  await page.getByRole('textbox',{name:'File name for include 2'}).waitFor();
  await page.getByRole('button',{name:'Remove include 2'}).click();
  assert.equal(await page.evaluate(()=>document.activeElement.id),'add');
  await page.fill('#pasted input','cost.inc');
  await page.fill('#pasted textarea','scalar limit /8.5/;');
  await page.click('#run');
  await page.getByText('Duplicate file name').waitFor();
  assert.equal(await page.evaluate(()=>document.activeElement.id),'status');
  await page.setInputFiles('#includes',[]);
  assert.match(await solve(), /Objective 8/);
  await page.getByText('Remove').click();
  await page.fill('#source','file report /out.txt/; put report; put "hello"; putclose; put report; put "again"; putclose;');
  assert.match(await solve(),/out.txt/);
  await page.fill('#source','file report /results.csv/; put report; put "model output"; putclose;');
  await solve();
  assert.match(await textDownload('model-results.csv'),/model output/);
  await page.fill('#source','scalar a;\na = ;');
  await page.click('#run');
  await page.getByText(/Line 2/).waitFor();
  assert.match(await page.evaluate(()=>document.activeElement.textContent),/Line 2/);
  await page.fill('#source','variable x; equation e; e.. sqr(x)=e=4; x.l=1; model m/all/; solve m using cns;');
  assert.match(await solve(), /Model status 16/);
  assert.throws(() => cge(2,1),RangeError);
  await page.fill('#source',cge(201,5));
  page.setDefaultTimeout(60000);
  assert.match(await solve(), /Model status 16/);
  const trade = page.waitForEvent('download');
  await page.getByText('results.json').click();
  const {columns,primal} = JSON.parse(readFileSync(await (await trade).path())).solves[0];
  assert.equal(columns.length,2010);
  assert.equal((await textDownload('results.csv')).split('\r\n').filter(l=>l.startsWith('"Solve"')).length,2010);
  const rows = page.locator('.table-scroll').first();
  await rows.focus();
  await page.keyboard.press('ArrowDown');
  await page.waitForFunction(()=>document.querySelector('.table-scroll').scrollTop > 0);
  const prices = new Map(columns.map(([name,key],i)=>[name+key,primal[i]]));
  for (const [name,key] of columns) {
    if (name === 'q') assert.ok(Math.abs(prices.get('p'+key)*prices.get('q'+key)-1) < 1e-8);
  }
  const heap2010 = await memory('After 2010 rows');
  const bytes = await page.evaluate(() => window.engineBytes);
  assert.ok(bytes > 0 && bytes <= 150 * 1024 * 1024, `Engine Wasm heap exceeded 150 MiB target: ${bytes}`);
  if (heap2010) {
    assert.ok(bytes + heap2010.usedSize < 150 * 1024 * 1024, `Total Wasm + JS heap exceeded 150 MiB target`);
  }
  console.log('Engine Wasm bytes at 2010 rows',bytes);
  page.setDefaultTimeout(10000);
  await page.fill('#source','positive variable x; equation e; e.. x=g=2; model m/e.x/; solve m using mcp;');
  assert.match(await solve(), /Model status 1/);
  for (const kind of ['nlp','qcp']) {
    await page.fill('#source',`positive variable x; equation e; e.. sqr(x)=l=4; x.l=1; model m/all/; solve m using ${kind} max x;`);
    assert.match(await solve(), /Locally optimal/);
  }
  await page.fill('#source','positive variable x; variable z; equation e; e.. z=e=sqr(x+1); model m/all/; solve m using nlp min z;');
  await page.click('#run');
  await page.getByText(/bound-dependent/).waitFor();
  await page.fill('#source','scalar t; t=timeelapsed; display t;');
  await solve();
  await page.fill('#source','variable x; equation e; e.. sqr(x)=l=-4; model m/all/; solve m using nlp max x;');
  await page.click('#run');
  await page.getByText('Declined').waitFor();
  await page.fill('#source',"set i /i1*i40/; variables x(i),z; equation f; f.. z=e=sum(i,sqr(x(i)))-2*sqr(x('i40')); model m/all/; solve m using nlp min z;");
  await page.click('#run');
  await page.getByText('Declined').waitFor();
  await page.fill('#source','option nlp=conopt; positive variable x; equation e; e.. sqr(x)=l=4; x.l=1; model m/all/; solve m using nlp max x;');
  assert.match(await solve(), /Locally optimal/);
  for (const kind of ['minlp','miqcp']) {
    await page.fill('#source',`integer variable n; variable z; positive variable x; n.lo=1.5; n.up=2.7;
      equation o; o.. z=e=sqr(n-1)+sqr(x-0.5); model m/all/; solve m using ${kind} min z;`);
    assert.match(await solve(), /Objective 1(?:\.0+)?\b/);
  }
  await page.fill('#source','integer variable n; variable z; n.lo=1.5; n.up=1.7; equation e; e.. z=e=sqr(n); model m/all/; solve m using minlp min z;');
  await page.click('#run');
  await page.getByText('Declined').waitFor();
  const limits = 'variable x; equation e; e.. x=e=1; model m/all/; scalar seconds; seconds=m.reslim; display seconds;';
  await page.fill('#source',limits);
  assert.match(await solve(), /\b60\b/);
  await page.selectOption('#seconds','300');
  assert.match(await solve(), /\b300\b/);
  await page.fill('#source',limits.replace('seconds=m.reslim','m.reslim=17; seconds=m.reslim'));
  assert.match(await solve(), /\b17\b/);

  // --- Cancel button cleanly terminates & respawns Web Worker without stale UI state ---
  const genBefore = await page.evaluate(() => Number(document.documentElement.dataset.workerGen));
  await page.fill('#source','set i /i1*i10000/; scalar x /0/; while(1, x=sum(i,sin(x+ord(i))););');
  await page.click('#run');
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await page.innerText('#status'), 'Running…', await page.innerText('#results'));
  assert.equal(await page.locator('#main-content').getAttribute('aria-busy'), 'true');
  const stopStart = Date.now();
  await page.click('#stop');
  await page.getByText('Stopped').waitFor();
  assert.equal(await page.evaluate(() => document.activeElement.id), 'run');
  const genAfter = await page.evaluate(() => Number(document.documentElement.dataset.workerGen));
  assert.equal(genAfter, genBefore + 1, 'Expected Web Worker to terminate and respawn cleanly on Cancel');
  assert.equal(await page.locator('#main-content').getAttribute('aria-busy'), null);
  assert.equal(await page.locator('#results').innerText(), '');
  assert.equal(await page.locator('#comparison a').count(), 0, 'Stale comparison must clear on cancel');
  console.log('Stop + worker respawn ms', Date.now() - stopStart);
  await page.selectOption('#seconds','60');
  await page.fill('#source','scalar y /12/; display y;');
  assert.match(await solve(),/12/);

  await page.fill('#source','set i /i1*i10500/; parameter p(i); p(i)=ord(i); display p,i;');
  await page.check('#gdx');
  const large = await solve();
  assert.match(large, /Showing 500 of 10500/);
  assert.match(large, /Large symbol tables omitted/);
  const full = page.waitForEvent('download');
  await page.getByRole('link',{name:'results.gdx'}).click();
  const bytesGdx = readFileSync(await (await full).path());
  await page.uncheck('#gdx');
  await page.setInputFiles('#includes',input('full.gdx',bytesGdx));
  await page.fill('#source',"set i; parameter p(i);\n$gdxin full.gdx\n$load i p\n$gdxin\nscalar last; last=p('i10500'); display last;");
  assert.match(await solve(), /10500/);
  await page.setInputFiles('#includes',[]);
  assert.equal(await page.getByRole('link',{name:'results.gdx'}).count(),0);
  // 50,000 records in a potential 2.5 billion cells.
  await page.fill('#source','set i /i1*i50000/; parameter sparse(i,i); loop(i,sparse(i,i)=1;); scalar n; n=card(sparse); display n;');
  page.setDefaultTimeout(60000);
  const sparseStart = Date.now();
  const sparse = await solve();
  assert.match(sparse,/50000/);
  console.log('Sparse ms',Date.now()-sparseStart,'engine bytes',await page.evaluate(()=>window.engineBytes));
  page.setDefaultTimeout(10000);
  const fs = await import('node:fs/promises');
  const os = await import('node:os');
  const dir = await fs.mkdtemp(os.tmpdir() + '/og-project-');
  try {
    await fs.mkdir(dir+'/model');
    await fs.mkdir(dir+'/data');
    await fs.writeFile(dir+'/data/value.inc','scalar z /123/;');
    await fs.writeFile(dir+'/model/test.gms','$include ../data/value.inc\ndisplay z;');
    await page.getByText('Open a project folder').click();
    await page.setInputFiles('#folder',dir);
    await page.selectOption('#main','model/test.gms');
    assert.match(await solve(), /123/);
  } finally { await fs.rm(dir,{recursive:true}); }
  const trap = await page.evaluate(async () => {
    // (module (func (export "reserve") unreachable))
    const module = new WebAssembly.Module(new Uint8Array([
      0,97,115,109,1,0,0,0,1,4,1,96,0,0,3,2,1,0,
      7,11,1,7,114,101,115,101,114,118,101,0,0,10,5,1,3,0,0,11
    ]));
    const worker = new Worker('./worker.js', {type:'module'});
    try {
      return await new Promise((resolve,reject) => {
        worker.onmessage = e => {
          if (e.data?.type === 'progress') return;
          resolve(e.data.result.error.message);
        };
        worker.onerror = reject;
        worker.postMessage({source:'',files:[],modules:[module]});
      });
    } finally { worker.terminate(); }
  });
  assert.match(trap, /512 MiB.*No results were accepted/);
  assert.deepEqual(requests.slice(count), [], 'Unexpected server requests after going offline');
  assert.deepEqual(externalRequests, [], 'Unexpected external network requests');
  assert.deepEqual(offlineNetworkRequests, [], 'Unexpected non-origin requests while offline');
  assert.deepEqual(pageErrors, [], 'Unexpected page errors');
  assert.deepEqual(consoleErrors, [], 'Unexpected console errors');
  console.log('Offline run, progress streaming, scenario shocks/comparison, include, download, output, error, refusal, cancellation/respawn, and zero-network checks passed');
} finally {
  await browser?.close();
  if (server.listening) server.close();
}
