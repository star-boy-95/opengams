import {cge} from './cge.mjs';
import {chromium,firefox,webkit} from 'playwright-core';
import assert from 'node:assert/strict';
import {origin,headers} from './server.mjs';
import {readFileSync} from 'node:fs';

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
        this.addEventListener('message', e => { window.engineBytes = e.data.engineBytes; });
      }
    };
  });
  page.on('pageerror',console.error);
  page.on('console',m=>{ if (m.type()==='error') console.error(m.text()); });
  page.setDefaultTimeout(10000);
  const ready = async () => {
    await page.waitForFunction(()=>!document.querySelector('#run').disabled);
    return page.evaluate(()=>performance.now());
  };
  const response = await page.goto('http://127.0.0.1:'+server.address().port+'/');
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
  console.log('Offline ready ms', await ready());
  const count = requests.length;
  const cdp = engine === chromium && await page.context().newCDPSession(page);
  async function memory(stage) {
    if (!cdp) return;
    const {usedSize,embedderHeapUsedSize,backingStorageSize} = await cdp.send('Runtime.getHeapUsage');
    console.log(stage, 'page heap bytes', {usedSize,embedderHeapUsedSize,backingStorageSize});
  }
  await memory('Ready');
  async function solve() {
    await page.click('#run');
    await ready();
    const text = await page.locator('#results').innerText();
    assert.equal(await page.innerText('#status'), 'Done',text);
    return text;
  }
  assert.match(await solve(), /Objective 40/);
  assert.equal(await page.locator('#status').getAttribute('role'),'status');
  const table = page.getByRole('region',{name:'factory · Solve 1',exact:true});
  await table.focus();
  assert.ok(await table.evaluate(el=>el === document.activeElement));
  assert.equal(await table.getByRole('columnheader').count(),3);
  assert.match(await page.getByRole('region',{name:'factory · Solve 1 · Equations'}).innerText(),/labour/i);
  const input = (name, body) => ({name, mimeType:'text/plain',buffer:Buffer.from(body)});
  async function textDownload(name) {
    const [download] = await Promise.all([
      page.waitForEvent('download'),page.getByRole('link',{name,exact:true}).click()
    ]);
    return readFileSync(await download.path(),'utf8');
  }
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
  await memory('After 2010 rows');
  const bytes = await page.evaluate(() => window.engineBytes);
  assert.ok(bytes > 0 && bytes <= 512 * 1024 * 1024);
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
  await page.fill('#source','set i /i1*i10000/; scalar x /0/; while(1, x=sum(i,sin(x+ord(i))););');
  await page.click('#run');
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await page.innerText('#status'), 'Running…', await page.innerText('#results'));
  const stopStart = Date.now();
  await page.click('#stop');
  await page.getByText('Stopped').waitFor();
  assert.equal(await page.evaluate(()=>document.activeElement.id),'run');
  console.log('Stop ms',Date.now()-stopStart);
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
        worker.onmessage = e => resolve(e.data.result.error.message);
        worker.onerror = reject;
        worker.postMessage({source:'',files:[],modules:[module]});
      });
    } finally { worker.terminate(); }
  });
  assert.match(trap, /512 MiB.*No results were accepted/);
  assert.deepEqual(requests.slice(count),[]);
  console.log('Offline run, include, download, output, error, refusal, cancellation and restart passed');
} finally {
  await browser?.close();
  if (server.listening) server.close();
}
