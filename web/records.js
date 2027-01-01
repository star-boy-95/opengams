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
