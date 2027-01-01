// Display records use different shapes for sets, scalars and indexed values.
export function* records(display) {
  if (!Array.isArray(display.data)) yield [[],display.data];
  else for (const row of display.data)
    yield display.kind === 'SET' ? [row,1] : row;
}

function field(value) {
  if (typeof value === 'number') return String(value);
  let text = String(value ?? '');
  // Keep model-provided text literal when opened in a spreadsheet.
  if (/^\s*[=+@-]/.test(text)) text = "'" + text;
  return '"' + text.replaceAll('"','""') + '"';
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

export function comparisonCsv(baseline, shocked) {
  const parts = ['\uFEFF'];
  let chunk = '';
  function row(...fields) {
    chunk += fields.map(field).join(',') + '\r\n';
    if (chunk.length >= 65536) {
      parts.push(new TextEncoder().encode(chunk));
      chunk = '';
    }
  }
  const pct = (base, next) => {
    if (typeof base !== 'number' || typeof next !== 'number' || !Number.isFinite(base) || !Number.isFinite(next)) return '';
    if (Math.abs(base) <= 1e-12) return Math.abs(next - base) <= 1e-12 ? 0 : '';
    return ((next - base) / Math.abs(base)) * 100;
  };
  row('Section', 'Symbol', 'Baseline', 'Shocked', 'Delta', 'Delta (%)');
  const bSolve = baseline.solves.at(-1);
  const sSolve = shocked.solves.at(-1);
  if (bSolve && sSolve && bSolve.objective != null && sSolve.objective != null) {
    row('Objective', bSolve.model, bSolve.objective, sSolve.objective, sSolve.objective - bSolve.objective, pct(bSolve.objective, sSolve.objective));
  }
  if (bSolve && sSolve) {
    const label = ([name, keys]) => keys.length ? name + '(' + keys.join(', ') + ')' : name;
    const bVars = new Map(bSolve.columns.map((c, i) => [label(c), bSolve.primal[i]]));
    const sVars = new Map(sSolve.columns.map((c, i) => [label(c), sSolve.primal[i]]));
    const allVars = new Set([...bVars.keys(), ...sVars.keys()]);
    for (const k of allVars) {
      const bv = bVars.get(k) ?? 0;
      const sv = sVars.get(k) ?? 0;
      row('Variable (.l)', k, bv, sv, sv - bv, pct(bv, sv));
    }
    const bEqs = new Map(bSolve.rows.map((r, i) => [label(r), bSolve.duals[i]]));
    const sEqs = new Map(sSolve.rows.map((r, i) => [label(r), sSolve.duals[i]]));
    const allEqs = new Set([...bEqs.keys(), ...sEqs.keys()]);
    for (const k of allEqs) {
      const bv = bEqs.get(k) ?? 0;
      const sv = sEqs.get(k) ?? 0;
      row('Equation (.m)', k, bv, sv, sv - bv, pct(bv, sv));
    }
  }
  parts.push(chunk);
  return new Blob(parts, {type:'text/csv;charset=utf-8'});
}
