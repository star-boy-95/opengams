import assert from 'node:assert/strict';
import {parseShockTarget, splitIndexList, compareSolveVectors, comparisonCsv} from './records.js';

// --- Quoted index parsing (must preserve commas, dots, and escaped quotes) ---
assert.deepEqual(splitIndexList("'a,b'"), ['a,b']);
assert.deepEqual(splitIndexList("'a,b', 'c.d'"), ['a,b', 'c.d']);
assert.deepEqual(splitIndexList(`"x,y", "z""w"`), ['x,y', 'z"w']);
assert.deepEqual(splitIndexList("'it''s,ok', plain"), ["it's,ok", 'plain']);
assert.throws(() => splitIndexList("'a,b"), /Unclosed quote/);
assert.throws(() => splitIndexList("a,"), /Missing index/);

assert.deepEqual(parseShockTarget("a('a,b')"), {kind: 'indexed', param: 'a', keys: ['a,b']});
assert.deepEqual(parseShockTarget("P('a,b', 'v1.0')"), {kind: 'indexed', param: 'p', keys: ['a,b', 'v1.0']});
assert.deepEqual(parseShockTarget('rate.seattle'), {kind: 'indexed', param: 'rate', keys: ['seattle']});
assert.deepEqual(parseShockTarget('--tax'), {kind: 'macro', key: '--tax'});
assert.deepEqual(parseShockTarget('Cap'), {kind: 'scalar', param: 'cap'});
assert.throws(() => parseShockTarget("a('unterminated)"), /Unclosed quote/);

// --- Full 501+ variable comparison with boundary shift and missing vs 0 ---
{
  const n = 520;
  const bCols = Array.from({length: n}, (_, i) => ['x', [`i${i + 1}`]]);
  const bPrimal = Array.from({length: n}, (_, i) => i + 1);
  bCols.push(['only_base', []]);
  bPrimal.push(7);

  const sCols = Array.from({length: n}, (_, i) => ['x', [`i${i + 1}`]]);
  const sPrimal = Array.from({length: n}, (_, i) => (i === 505 ? (i + 1) + 5 : i + 1));
  sCols.push(['only_shock', []]);
  sPrimal.push(5);

  const base = {model: 'big', objective: 100, columns: bCols, primal: bPrimal, rows: [['e', []]], duals: [1]};
  const shock = {model: 'big', objective: 105, columns: sCols, primal: sPrimal, rows: [['e', []]], duals: [2]};
  const cmp = compareSolveVectors(base, shock);
  assert.equal(cmp.variables.length, n + 2);
  const v506 = cmp.variables.find(v => v.key === 'x(i506)');
  assert.equal(v506.baseline, 506);
  assert.equal(v506.shocked, 511);
  assert.equal(v506.delta, 5);

  const onlyBase = cmp.variables.find(v => v.key === 'only_base');
  assert.equal(onlyBase.baseline, 7);
  assert.equal(onlyBase.shocked, null);
  assert.equal(onlyBase.delta, null);
  assert.equal(onlyBase.pct, null);

  const onlyShock = cmp.variables.find(v => v.key === 'only_shock');
  assert.equal(onlyShock.baseline, null);
  assert.equal(onlyShock.shocked, 5);
  assert.equal(onlyShock.delta, null);
  assert.equal(onlyShock.pct, null);

  const csvText = await comparisonCsv(base, shock).text();
  const varLines = csvText.split('\r\n').filter(l => l.startsWith('"Variable (.l)"'));
  assert.equal(varLines.length, n + 2);
  assert.ok(csvText.includes('"Variable (.l)","x(i506)",506,511,5,'));
  assert.ok(csvText.includes('"Variable (.l)","only_shock",,5,,\r\n'));
  assert.ok(csvText.includes('"Variable (.l)","only_base",7,,,\r\n'));
  assert.ok(!csvText.includes('NaN'));
}

// --- Distinguish genuine 0 from missing, and handle non-numeric INF/EPS without NaN ---
{
  const base = {
    model: 'special',
    objective: 'INF',
    columns: [['z0', []], ['inf_var', []], ['eps_var', []], ['missing_shock', []]],
    primal: [0, 'INF', 'EPS', 4],
    rows: [['e1', []], ['e2', []]],
    duals: [0, 'EPS'],
  };
  const shock = {
    model: 'special',
    objective: 10,
    columns: [['z0', []], ['inf_var', []], ['eps_var', []], ['missing_base', []]],
    primal: [5, 10, 2, 9],
    rows: [['e1', []], ['e2', []]],
    duals: [3, '-INF'],
  };
  const cmp = compareSolveVectors(base, shock);
  assert.equal(cmp.objective.baseline, 'INF');
  assert.equal(cmp.objective.shocked, 10);
  assert.equal(cmp.objective.delta, null);
  assert.equal(cmp.objective.pct, null);

  const z0 = cmp.variables.find(v => v.key === 'z0');
  assert.equal(z0.baseline, 0);
  assert.equal(z0.shocked, 5);
  assert.equal(z0.delta, 5);
  assert.equal(z0.pct, null);

  const infVar = cmp.variables.find(v => v.key === 'inf_var');
  assert.equal(infVar.baseline, 'INF');
  assert.equal(infVar.delta, null);
  assert.equal(infVar.pct, null);

  const epsVar = cmp.variables.find(v => v.key === 'eps_var');
  assert.equal(epsVar.baseline, 'EPS');
  assert.equal(epsVar.delta, null);

  const csvText = await comparisonCsv(base, shock).text();
  assert.ok(!csvText.includes('NaN'), `Unexpected NaN in CSV:\n${csvText}`);
  assert.ok(csvText.includes('"Variable (.l)","z0",0,5,5,\r\n'));
  assert.ok(csvText.includes('"Variable (.l)","inf_var","INF",10,,\r\n'));
  assert.ok(csvText.includes('"Variable (.l)","eps_var","EPS",2,,\r\n'));
  assert.ok(csvText.includes('"Variable (.l)","missing_base",,9,,\r\n'));
}

// --- Empty duals (e.g. CNS) must omit Equation rows rather than fabricating zeros ---
{
  const base = {
    model: 'cns_m',
    objective: null,
    columns: [['p', ['s1']], ['q', ['s1']]],
    primal: [1.0, 2.0],
    rows: [['cost', ['s1']], ['market', ['s1']]],
    duals: [],
  };
  const shock = {
    model: 'cns_m',
    objective: null,
    columns: [['p', ['s1']], ['q', ['s1']]],
    primal: [0.95, 2.1],
    rows: [['cost', ['s1']], ['market', ['s1']]],
    duals: [],
  };
  const cmp = compareSolveVectors(base, shock);
  assert.equal(cmp.hasDuals, false);
  assert.deepEqual(cmp.equations, []);
  const csvText = await comparisonCsv(base, shock).text();
  assert.ok(!csvText.includes('"Equation (.m)"'));
  assert.ok(!csvText.includes('"Objective"'));
  assert.ok(csvText.includes('"Variable (.l)","p(s1)",1,0.95,'));
}

console.log('All records.js comparison, CSV, and shock-target unit tests passed');
