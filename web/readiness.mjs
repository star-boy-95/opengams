if (process.env.BROWSER && process.env.BROWSER !== "chromium") process.exit(0);
import {chromium} from 'playwright-core';
import assert from 'node:assert/strict';
import {origin,headers} from './server.mjs';

let version = 'one', fault = '';
const server = await origin((name,data,res) => {
  if (fault === 'interrupt' && name === 'highs.wasm') return res.destroy();
  if (name === 'index.html') return data.toString().replace('<title>','<title>'+version+' ');
  if (name === 'sw.js') {
    // Inject storage failures inside the real installer without filling the disk.
    const unavailable = ['SecurityError','QuotaExceededError'].includes(fault)
      ? `CacheStorage.prototype.open = async () => { throw new DOMException('storage','${fault}'); };\n` : '';
    return unavailable + data.toString().replace(/const version = "[^"]+"/,'const version = "'+version+'"');
  }
});
const url = 'http://127.0.0.1:'+server.address().port+'/';
let browser;
try {
  for (const file of ['','worker.js','sw.js','engine.wasm','manifest.webmanifest','icon.svg']) {
    const response = await fetch(url+file);
    assert.equal(response.status, 200, `Expected 200 for ${file || '/'}`);
    for (const [k,v] of Object.entries(headers)) assert.equal(response.headers.get(k),v);
    await response.body.cancel();
  }
  browser = await chromium.launch({executablePath:process.env.CHROMIUM || '/usr/bin/chromium',
    args:process.env.SINGLE_PROCESS ? ['--single-process','--no-zygote','--disable-gpu'] : []});
  const context = await browser.newContext();
  const page = await context.newPage();
  const pageErrors = [];
  page.on('pageerror', err => { pageErrors.push(String(err)); console.error(err); });
  page.setDefaultTimeout(15000);
  const ready = p => p.locator('#run:enabled').waitFor();
  const update = () => page.evaluate(async () => { await (await navigator.serviceWorker.ready).update(); });
  for (fault of ['SecurityError','QuotaExceededError','interrupt']) {
    await page.goto(url);
    await page.getByText(/Offline copy unavailable/).waitFor();
    await ready(page);
    assert.equal(await page.evaluate(()=>navigator.serviceWorker.controller),null);
    console.log('Recovered online after',fault);
  }
  fault = '';
  await page.reload();
  await page.getByText('Available offline').waitFor();
  await ready(page);
  const ratios = await page.evaluate(() => {
    function luminance(rgb) {
      const [r,g,b] = rgb.match(/\d+/g).map(Number).map(channel => {
        const c = channel / 255;
        return c <= .04045 ? c / 12.92 : ((c+.055)/1.055)**2.4;
      });
      return .2126*r + .7152*g + .0722*b;
    }
    return ['body','header','#run','#run-compare','#add','#add-shock','.skip-link','footer a','#tab-btn-results'].map(selector => {
      const style = getComputedStyle(document.querySelector(selector));
      const foreground = luminance(style.color);
      const background = luminance(style.backgroundColor === 'rgba(0, 0, 0, 0)'
        ? getComputedStyle(document.body).backgroundColor : style.backgroundColor);
      return (Math.max(foreground,background)+.05)/(Math.min(foreground,background)+.05);
    });
  });
  assert.ok(Math.min(...ratios) >= 4.5, `Minimum contrast below 4.5: ${Math.min(...ratios)}`);
  console.log('Minimum sampled text contrast',Math.min(...ratios));
  await page.setViewportSize({width:320,height:640});
  await page.evaluate(()=>document.documentElement.style.fontSize='200%');
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth),true);
  await page.setViewportSize({width:1000,height:700});
  await page.evaluate(()=>document.documentElement.style.fontSize='');
  const second = await context.newPage();
  await second.goto(url);
  await ready(second);
  version = 'broken';
  fault = 'interrupt';
  await update();
  await page.getByText(/Update failed/).waitFor();
  assert.match(await second.title(),/^one /);
  version = 'two';
  fault = '';
  await update();
  await page.getByText(/Update ready/).waitFor();
  await second.getByText(/Update ready/).waitFor();
  server.close();
  await context.setOffline(true);
  await second.reload();
  await ready(second);
  assert.match(await second.title(),/^one /);
  await page.click('#run');
  await page.getByText('Objective 40',{exact:false}).waitFor();
  await second.close();
  await page.close();
  const fresh = await context.newPage();
  await fresh.goto(url);
  await ready(fresh);
  assert.match(await fresh.title(),/^two /);
  assert.equal(await fresh.evaluate(async()=> (await caches.keys()).length),1);
  assert.deepEqual(pageErrors, [], 'Unexpected page errors in readiness check');
  console.log('Old tabs, interrupted update, offline activation, cache cleanup and reflow passed');
} finally {
  await browser?.close();
  if (server.listening) server.close();
}
