import {relative, join, sep} from 'node:path';
import {createHash} from 'node:crypto';
import {readFileSync, readdirSync, writeFileSync} from 'node:fs';

const files = readdirSync('dist', {recursive:true, withFileTypes:true})
  .filter(entry => entry.isFile() && entry.name !== 'sw.js')
  .map(entry => relative('dist', join(entry.parentPath,entry.name)).split(sep).join('/'))
  .sort();
const hash = createHash('sha256');
for (const name of files) hash.update(name).update(readFileSync('dist/'+name));
const code = readFileSync('sw.js','utf8');
const version = hash.update(code).digest('hex').slice(0,16);
writeFileSync('dist/sw.js', 'const version = '+JSON.stringify(version)+
  ', files = '+JSON.stringify(files)+';\n'+code);
