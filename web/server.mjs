// Test-only loopback origin. The production host serves dist/ with headers.json.
import {createServer} from 'node:http';
import {readFileSync,readdirSync} from 'node:fs';
import {extname,sep} from 'node:path';

export const headers = JSON.parse(readFileSync('headers.json'));
const types = {'.html':'text/html; charset=utf-8','.css':'text/css',
  '.js':'text/javascript','.mjs':'text/javascript','.wasm':'application/wasm',
  '.txt':'text/plain','.webmanifest':'application/manifest+json','.svg':'image/svg+xml'};

export async function origin(intercept = () => {}) {
  const files = new Set(readdirSync('dist',{recursive:true}).map(f => f.split(sep).join('/')));
  const server = createServer((req,res) => {
    const name = req.url === '/' ? 'index.html' : req.url.slice(1);
    const type = types[extname(name)];
    if (!files.has(name) || !type) return res.writeHead(404,headers).end();
    res.setHeaders(new Headers(headers));
    res.setHeader('Content-Type',type);
    const data = readFileSync('dist/'+name);
    const body = intercept(name,data,res);
    if (!res.writableEnded && !res.destroyed) res.end(body ?? data);
  });
  await new Promise(resolve => server.listen(0,'127.0.0.1',resolve));
  return server;
}
