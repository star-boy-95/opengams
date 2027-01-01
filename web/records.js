// Display records use different shapes for sets, scalars and indexed values.
export function* records(display) {
  if (!Array.isArray(display.data)) yield [[],display.data];
  else for (const row of display.data)
    yield display.kind === 'SET' ? [row,1] : row;
}

function field(value) {
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : '""';
  let text = String(value ?? '');
  // Keep model-provided text literal when opened in a spreadsheet.
  if (/^\s*[=+@-]/.test(text)) text = "'" + text;
  return '"' + text.replaceAll('"','""') + '"';
}

function cmpField(value) {
  if (value === null || value === undefined || value === '') return '';
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : '';
  return field(value);
}

export function csv({solves,state}) {
  const parts = ['\uFEFF'];
  let chunk = '';
  function row(...fields) {
    chunk += fields.map(field).join(',')+'\r\n';
    if (chunk.length >= 65536) {
      parts.push(new TextEncoder().encode(chunk));
      chunk = '';
    }
  }
  row('Table','Number','Model','Symbol','Indices (JSON)','Value','Reduced cost or dual','Total rows');
  for (const [i,s] of solves.entries()) {
    row('Objective',i+1,s.model,'','',s.objective,'',1);
    s.rows.forEach(([name,keys],j) =>
      row('Equation',i+1,s.model,name,JSON.stringify(keys),s.equation_levels[j],s.duals[j],s.rows.length));
    s.columns.forEach(([name,keys],j) =>
      row('Solve',i+1,s.model,name,JSON.stringify(keys),s.primal[j],s.reduced_costs[j],s.columns.length));
  }
  for (const [i,d] of state.displays.entries()) {
    const total = d.total_rows ?? (Array.isArray(d.data) ? d.data.length : 1);
    for (const [keys,value] of records(d))
      row('Display',i+1,'',d.label,JSON.stringify(keys),value,'',total);
  }
  parts.push(chunk);
  return new Blob(parts,{type:'text/csv;charset=utf-8'});
}

// Quote-aware comma splitter for GAMS parameter index lists such as
// `a('a,b')` or `p('new,york', 'san.diego')`.
export function splitIndexList(raw) {
  const parts = [];
  let current = '';
  let quote = null;
  let sawQuote = false;
  for (let i = 0; i < raw.length; i++) {
    const ch = raw[i];
    if (quote) {
      if (ch === quote) {
        if (raw[i + 1] === quote) {
          current += ch;
          i += 1;
        } else {
          quote = null;
        }
      } else {
        current += ch;
      }
    } else if (ch === "'" || ch === '"') {
      if (current.trim().length > 0 || sawQuote) {
        throw Error('Unexpected quote in parameter index: ' + raw);
      }
      current = '';
      quote = ch;
      sawQuote = true;
    } else if (ch === ',') {
      const value = sawQuote ? current : current.trim();
      if (!value) throw Error('Missing index in parameter override: ' + raw);
      parts.push(value);
      current = '';
      sawQuote = false;
    } else {
      if (sawQuote && !/\s/.test(ch)) {
        throw Error('Unexpected characters after closing quote in parameter index: ' + raw);
      }
      if (!sawQuote) current += ch;
    }
  }
  if (quote) throw Error('Unclosed quote in parameter index: ' + raw);
  const last = sawQuote ? current : current.trim();
  if (!last) throw Error('Missing index in parameter override: ' + raw);
  parts.push(last);
  return parts;
}

export function parseShockTarget(rawName) {
  const name = String(rawName ?? '').trim();
  if (!name) throw Error('Enter a parameter name for each shock row.');
  if (name.startsWith('--')) {
    if (name.length < 3 || /\s/.test(name)) throw Error('Invalid macro name: ' + name);
    return {kind: 'macro', key: name};
  }
  const paren = /^([A-Za-z_][A-Za-z0-9_]*)\s*\(([\s\S]+)\)$/.exec(name);
  if (paren) {
    const param = paren[1].toLowerCase();
    const keys = splitIndexList(paren[2]);
    return {kind: 'indexed', param, keys};
  }
  if (name.includes('.')) {
    const [param, ...rest] = name.split('.');
    const keys = rest.map(p => p.trim());
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(param) || !keys.length || keys.some(k => !k)) {
      throw Error('Invalid parameter override: ' + name);
    }
    return {kind: 'indexed', param: param.toLowerCase(), keys};
  }
  if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) throw Error('Invalid parameter name: ' + name);
  return {kind: 'scalar', param: name.toLowerCase()};
}

function isFiniteNum(v) {
  return typeof v === 'number' && Number.isFinite(v);
}

function diffValues(base, next) {
  if (!isFiniteNum(base) || !isFiniteNum(next)) return {delta: null, pct: null};
  const delta = next - base;
  let pct = null;
  if (Math.abs(base) <= 1e-12) {
    pct = Math.abs(delta) <= 1e-12 ? 0 : null;
  } else {
    pct = (delta / Math.abs(base)) * 100;
  }
  return {delta, pct};
}

function symbolLabel([name, keys]) {
  return keys && keys.length ? `${name}(${keys.join(', ')})` : name;
}

function mapVector(entries, values) {
  const map = new Map();
  if (!Array.isArray(entries)) return map;
  const hasValues = Array.isArray(values);
  for (let i = 0; i < entries.length; i++) {
    const val = hasValues && i < values.length && values[i] !== undefined ? values[i] : null;
    map.set(symbolLabel(entries[i]), val);
  }
  return map;
}

function resolveSolve(input) {
  if (!input) return null;
  if (Array.isArray(input.solves)) return input.solves.at(-1) || null;
  return input;
}

// Compare full variable primal and equation dual vectors between two solves.
// Missing entries remain `null` (never coerced to 0), and non-numeric GAMS
// special values ("INF", "EPS", etc.) produce null deltas rather than NaN.
export function compareSolveVectors(baselineInput, shockedInput) {
  const bSolve = resolveSolve(baselineInput);
  const sSolve = resolveSolve(shockedInput);
  if (!bSolve || !sSolve) {
    return {objective: null, variables: [], equations: [], hasDuals: false};
  }

  const bObj = bSolve.objective ?? null;
  const sObj = sSolve.objective ?? null;
  const objective = (bObj !== null || sObj !== null)
    ? {model: bSolve.model || sSolve.model || '', baseline: bObj, shocked: sObj, ...diffValues(bObj, sObj)}
    : null;

  const bVars = mapVector(bSolve.columns, bSolve.primal);
  const sVars = mapVector(sSolve.columns, sSolve.primal);
  const varKeys = [...new Set([...bVars.keys(), ...sVars.keys()])];
  const variables = varKeys.map(key => {
    const baseline = bVars.has(key) ? bVars.get(key) : null;
    const shocked = sVars.has(key) ? sVars.get(key) : null;
    return {key, baseline, shocked, ...diffValues(baseline, shocked)};
  });

  const hasDuals = (Array.isArray(bSolve.duals) && bSolve.duals.length > 0) ||
    (Array.isArray(sSolve.duals) && sSolve.duals.length > 0);
  let equations = [];
  if (hasDuals) {
    const bEqs = mapVector(bSolve.rows, bSolve.duals);
    const sEqs = mapVector(sSolve.rows, sSolve.duals);
    const eqKeys = [...new Set([...bEqs.keys(), ...sEqs.keys()])];
    equations = eqKeys.map(key => {
      const baseline = bEqs.has(key) ? bEqs.get(key) : null;
      const shocked = sEqs.has(key) ? sEqs.get(key) : null;
      return {key, baseline, shocked, ...diffValues(baseline, shocked)};
    });
  }

  return {objective, variables, equations, hasDuals};
}

export function comparisonCsv(baselineInput, shockedInput) {
  const {objective, variables, equations, hasDuals} = compareSolveVectors(baselineInput, shockedInput);
  const parts = ['\uFEFF'];
  let chunk = '';
  function row(...fields) {
    chunk += fields.map(cmpField).join(',') + '\r\n';
    if (chunk.length >= 65536) {
      parts.push(new TextEncoder().encode(chunk));
      chunk = '';
    }
  }
  row('Section', 'Symbol', 'Baseline', 'Shocked', 'Delta', 'Delta (%)');
  if (objective) {
    row('Objective', objective.model, objective.baseline, objective.shocked, objective.delta, objective.pct);
  }
  for (const item of variables) {
    row('Variable (.l)', item.key, item.baseline, item.shocked, item.delta, item.pct);
  }
  if (hasDuals) {
    for (const item of equations) {
      row('Equation (.m)', item.key, item.baseline, item.shocked, item.delta, item.pct);
    }
  }
  parts.push(chunk);
  return new Blob(parts, {type:'text/csv;charset=utf-8'});
}
