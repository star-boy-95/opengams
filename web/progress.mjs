// Rows while a run goes on, and no network request during a run.
import assert from 'node:assert/strict';
import {chromium} from 'playwright-core';
import {origin} from './server.mjs';
import {dynamicCge} from './cge.mjs';

const requests = [];
const server = await origin();
// Also counts requests for files that do not exist.
server.prependListener('request', request => { requests.push(request.method + ' ' + request.url); });
const url = 'http://127.0.0.1:' + server.address().port + '/';
let browser;

// A program that keeps the worker busy for a moment between two solves.
const busy = 'w = sum(j, sin(ord(j) + w));';
const endless = `set j /j1*j100000/; scalar w /0/;
positive variable x; equation e; e.. x =l= 7; model m /all/; option lp=simplex;
solve m using lp max x;
scalar k; for(k = 1 to 40, ${busy});
solve m using lp max x;
while(1, ${busy});`;

const programs = {
  highs: `positive variable x; equation e; e.. x =l= 7; model m /all/; solve m using lp max x;`,
  mip: `integer variables x, y; x.up = 10; y.up = 10; variable z;
equations obj, c1, c2;
obj.. z =e= 5*x + 4*y; c1.. x + y =l= 5; c2.. 10*x + 6*y =l= 45;
model m /all/; solve m using mip max z;`,
  cns: dynamicCge(6, 3, 5)
};

async function open(context) {
  const page = await context.newPage();
  page.setDefaultTimeout(30000);
  const errors = [];
  page.on('pageerror', error => errors.push(String(error)));
  await page.goto(url);
  await page.locator('#run:enabled').waitFor();
  return {page, errors};
}

const rows = page => page.getByRole('region', {name: 'Worker solve summary'}).locator('tbody tr');
const cells = async (page, i) => rows(page).nth(i).locator('td').allInnerTexts();

async function run(page, source, status = 'Done') {
  await page.fill('#source', source);
  await page.click('#run');
  await page.locator('#run:enabled').waitFor();
  assert.equal(await page.innerText('#status'), status, await page.innerText('#results'));
}

// No request leaves the browser from the first click on Run to the end of the
// last run: none reaches the server, and each one that the page or its worker
// makes is answered by the service worker from its cache. The browser's own
// check for a new sw.js is the one exception. It has its own clock, the page
// cannot stop it and it carries nothing of the model.
async function withoutNetwork(context, label, action) {
  const seen = [];
  const listen = request => { if (!/^(blob|data):/.test(request.url())) seen.push(request); };
  const before = requests.length;
  context.on('request', listen);
  await action();
  context.off('request', listen);
  assert.deepEqual(requests.slice(before).filter(line => line !== 'GET /sw.js'), [], label + ': the server was asked during a run');
  const outside = [];
  for (const request of seen) {
    if (!(await request.response())?.fromServiceWorker()) outside.push(request.url());
  }
  assert.deepEqual(outside, [], label + ': a request went to the network during a run');
}

try {
  browser = await chromium.launch({executablePath: process.env.CHROMIUM || '/usr/bin/chromium',
    args: process.env.SINGLE_PROCESS ? ['--single-process', '--no-zygote', '--disable-gpu'] : []});

  for (const offlineCopy of [true, false]) {
    const label = offlineCopy ? 'With the offline copy' : 'Without an offline copy';
    const context = await browser.newContext({acceptDownloads: true});
    // The server stays up, so a request would succeed and be counted.
    if (!offlineCopy) await context.addInitScript(() => {
      navigator.serviceWorker.register = () => Promise.reject(Error('storage denied'));
    });
    const {page, errors} = await open(context);
    await page.getByText(offlineCopy ? 'Available offline' : 'Offline copy unavailable').first().waitFor();
    await withoutNetwork(context, label, async () => {
      await run(page, programs.highs);
      await run(page, programs.mip);
      await page.check('#gdx');
      await page.check('#listing');
      await run(page, programs.cns);
      await page.click('#add-shock');
      await page.getByRole('textbox', {name: 'Parameter name for shock 1'}).fill('tfp_shock');
      await page.getByRole('textbox', {name: 'Value for shock 1'}).fill('1.05');
      await page.click('#run-compare');
      await page.locator('#run:enabled').waitFor();
      assert.equal(await page.innerText('#status'), 'Done');
    });
    assert.deepEqual(errors, []);
    console.log(label + ': no network request during runs with HiGHS, CNS, GDX, listing and comparison');
    await context.close();
  }

  const context = await browser.newContext();
  const {page, errors} = await open(context);
  await page.click('#tab-btn-progress');

  await page.fill('#source', endless);
  await page.click('#run');
  await rows(page).first().waitFor();
  assert.equal(await page.innerText('#status'), 'Running…');
  const region = page.getByRole('region', {name: 'Worker solve summary'});
  await region.focus();
  await rows(page).nth(1).waitFor();
  assert.equal(await page.innerText('#status'), 'Running…');
  assert.ok(await region.evaluate(element => element === document.activeElement), 'New rows must not take the focus');
  const live = await cells(page, 1);
  assert.deepEqual(live.slice(1, 10), ['2', 'm', 'LP', 'simplex', 'M1 / S1', '0', '—', '1', '1']);
  assert.equal(live[11], 'Pending');
  console.log('Both solves are in the table while the program still runs');
  await page.click('#stop');
  await page.getByText('Stopped').waitFor();
  assert.equal(await rows(page).count(), 0, 'Cancel must clear the rows of the stopped run');

  await page.selectOption('#seconds', '60');
  await run(page, `positive variable x; equation e; e.. x =l= 7; model m /all/; solve m using lp max x;
equation f; f.. x =l= -1; model n /e, f/; solve n using lp max x;`, 'Declined');
  await page.click('#tab-btn-progress');
  assert.equal(await rows(page).count(), 2);
  for (const i of [0, 1]) {
    const row = await cells(page, i);
    assert.equal(row[7], '—', 'A declined run must not show an objective');
    assert.equal(row[11], 'Not accepted');
  }
  console.log('A declined run keeps its statuses and shows no objective');

  // The first solve needs no HiGHS, the second restarts the model with it.
  await run(page, `variable y; equation c; c.. sqr(y) =e= 4; y.l = 1; model s /all/; solve s using cns;
positive variable x; equation e; e.. x =l= 7; model m /e/; solve m using lp max x;`);
  await page.click('#tab-btn-progress');
  assert.equal(await rows(page).count(), 2, 'A restart must not repeat rows');
  const [first, second] = [await cells(page, 0), await cells(page, 1)];
  assert.equal(first[1], '1/2');
  assert.ok(Number(first[6]) <= 1e-8, 'Largest violation of the CNS: ' + first[6]);
  assert.equal(second[1], '2/2');
  assert.equal(second[4], 'highs');
  assert.equal(second[7], '7');
  assert.equal(second[11], 'Accepted');
  console.log('A restart with HiGHS lists each solve once');

  await run(page, `set i /a,b,c/; parameter cap(i) /a 2, b 4, c 8/; positive variable x(i); variable z;
equations o, u(i); o.. z =e= sum(i, x(i)); u(i).. x(i) =l= cap(i); model m /all/; solve m using lp max z;`);
  await page.click('#tab-btn-results');
  const bars = page.getByRole('region', {name: 'm · Solve 1', exact: true}).locator('meter');
  assert.deepEqual(await bars.evaluateAll(all => all.map(bar => [bar.value, bar.max, bar.ariaHidden])),
    [[14, 14, 'true'], [2, 14, 'true'], [4, 14, 'true'], [8, 14, 'true']]);
  assert.deepEqual(errors, []);
  console.log('Level bars follow the values and are hidden from screen readers');
} finally {
  await browser?.close();
  server.close();
}
