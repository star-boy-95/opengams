// Mirror opengams-native/src/highs.rs. Each module has its own linear memory.
// Only copy buffers during a synchronous call. HiGHS owns the model handle.
import load from './highs.mjs';

export async function bridge(module, engine) {
  let memory;
  const h = await load({
    instantiateWasm(imports, ready) {
      const instance = new WebAssembly.Instance(module, imports);
      memory = Object.values(instance.exports).find(x => x instanceof WebAssembly.Memory);
      ready(instance, module);
      return instance.exports;
    }
  });
  const rust = () => new Uint8Array(engine().buffer);
  const bytes = () => new Uint8Array(memory.buffer);
  function call(body) {
    const allocated = [];
    function copy(ptr, size) {
      const address = h._malloc(Math.max(size, 1));
      if (!address) throw Error('Solver memory exhausted');
      allocated.push(address);
      bytes().set(new Uint8Array(engine().buffer, ptr, size), address);
      return address;
    }
    const string = ptr => copy(ptr, rust().indexOf(0, ptr) - ptr + 1);
    function output(ptr, size) {
      const address = copy(ptr, size);
      return {address, save: () => rust().set(new Uint8Array(memory.buffer, address, size), ptr)};
    }
    try { return body(copy, string, output); }
    finally { allocated.forEach(p => h._free(p)); }
  }
  const dimensions = new Map();
  const api = {
    Highs_create: h._Highs_create,
    Highs_destroy(handle) {
      dimensions.delete(handle);
      h._Highs_destroy(handle);
    },
    Highs_changeColsBoundsByRange(handle, from, to, lower, upper) {
      const size = (to-from+1)*8;
      return call(copy => h._Highs_changeColsBoundsByRange(handle, from, to,
        copy(lower,size),copy(upper,size)));
    },
    Highs_run: h._Highs_run,
    Highs_getModelStatus: h._Highs_getModelStatus,
    Highs_getObjectiveValue: h._Highs_getObjectiveValue,
    Highs_passMip(handle, n, m, nnz, format, sense, offset, ...arrays) {
      if (format !== 2) throw Error('Expected CSR');
      const cols = n * 8, rows = m * 8;
      dimensions.set(handle,{cols,rows});
      const sizes = [cols, cols, cols, rows, rows, (m+1)*4, nnz*4, nnz*8, n*4];
      return call(copy => h._Highs_passMip(handle, n, m, nnz, format, sense, offset,
        ...arrays.map((p,i) => copy(p,sizes[i]))));
    },
    Highs_getSolution(handle, ...arrays) {
      const {cols,rows} = dimensions.get(handle);
      return call((_, __, output) => {
        const buffers = arrays.map((p,i) => output(p, i < 2 ? cols : rows));
        const status = h._Highs_getSolution(handle, ...buffers.map(b => b.address));
        buffers.forEach(b => b.save());
        return status;
      });
    }
  };
  for (const type of ['Int','Bool','Double','String']) {
    const key = 'Highs_set' + type + 'OptionValue';
    api[key] = (handle,k,v) => call((_,str) =>
      h['_'+key](handle,str(k),type === 'String' ? str(v) : v));
  }
  for (const type of ['Int','Int64','Double']) {
    const key = 'Highs_get' + type + 'InfoValue';
    api[key] = (handle,k,p) => call((_,str,output) => {
      const result = output(p, type === 'Int' ? 4 : 8);
      const status = h['_'+key](handle,str(k),result.address);
      result.save();
      return status;
    });
  }
  return api;
}
