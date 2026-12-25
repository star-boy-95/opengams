# Tutorial 3: Binary GDX v7, OGDX JSON/CSV, and GAMS Connect ETL

OpenGAMS ships with a pure-Python **binary GDX version 7** reader/writer (`opengams/gdx/binary.py`), a human-readable **OGDX JSON & CSV** exporter/loader (`opengams/gdx/ogdx.py`), and an in-process **GAMS Connect** ETL engine (`opengams/gdx/connect.py`, `opengams/gdx/etl.py`) — all working with **zero external dependencies** (no external GDX DLLs and no `pandas` required).

In this tutorial you will run complete, self-contained round-trips inside temporary directories covering:
1. Direct Python binary **GDX v7** read/write (`write_gdx`, `GdxFile`, `is_gdx`) with compression, domains, special values (`EPS`, `NA`), and acronyms.
2. GAMS-level binary GDX exchange (`execute_unload`, `$gdxin` / `$load`, `execute_load`, domain projection `<`, and variable field extraction `x.l`).
3. **OGDX JSON & CSV** export and transactional load (`save_ogdx`, `load_ogdx`, `export_symbol_csv`).
4. A multi-stage **GAMS Connect** ETL pipeline (`CSVReader` → `Filter` → `Projection` → `GDXWriter` → `GAMSWriter` → solve → `GAMSReader` → `Projection` → `CSVWriter` / `GDXWriter` / `GDXReader`).

---

## 1. Direct Binary GDX v7 Read & Write in Python

`opengams.gdx.binary` reads and writes standard GAMS GDX version 7 files (both uncompressed and zlib block-compressed). Variable and equation records use the standard 5-tuple order `(level, marginal, lower, upper, scale)`.

```python
import math
import tempfile
from pathlib import Path
from opengams.gdx.binary import GdxFile, is_gdx, write_gdx
from opengams.gdx.model import EPS, NA, GdxSymbol, is_eps, is_na

ACRONYM_BASE = 10.0e300  # 1e301 * n encodes the n-th acronym in GDX v7

symbols = [
    GdxSymbol(
        name="i",
        kind="set",
        dim=1,
        text="supply plants",
        domain=["*"],
        records={("seattle",): "Pacific NW", ("san-diego",): "Southern CA"},
    ),
    GdxSymbol(
        name="j",
        kind="set",
        dim=1,
        text="destination markets",
        domain=["*"],
        records={("new-york",): "", ("chicago",): "", ("topeka",): ""},
    ),
    GdxSymbol(
        name="c",
        kind="par",
        dim=2,
        text="unit transport cost ($k/case)",
        domain=["i", "j"],
        records={
            ("seattle", "new-york"): 0.225,
            ("seattle", "chicago"): 0.153,
            ("san-diego", "topeka"): 0.126,
        },
    ),
    GdxSymbol(
        name="flags",
        kind="par",
        dim=1,
        text="special value and acronym showcase",
        domain=["i"],
        records={
            ("seattle",): EPS,           # explicit stored zero (EPS)
            ("san-diego",): NA,          # missing value (NA)
        },
    ),
    GdxSymbol(
        name="scenario_tag",
        kind="par",
        dim=0,
        text="scalar holding acronym BaseCase",
        records={(): ACRONYM_BASE * 1},
    ),
    GdxSymbol(
        name="x",
        kind="var",
        dim=2,
        text="optimal shipments",
        domain=["i", "j"],
        subtype="positive",
        records={
            ("seattle", "chicago"): (300.0, 0.0, 0.0, math.inf, 1.0),
            ("san-diego", "topeka"): (275.0, 0.0, 0.0, math.inf, 1.0),
        },
    ),
]

with tempfile.TemporaryDirectory() as tmp:
    raw_path = Path(tmp) / "uncompressed.gdx"
    zip_path = Path(tmp) / "compressed.gdx"

    write_gdx(raw_path, symbols, compress=False, acronyms=("BaseCase",))
    write_gdx(zip_path, symbols, compress=True, acronyms=("BaseCase",))

    assert is_gdx(raw_path) and is_gdx(zip_path)

    for path, expect_compressed in ((raw_path, False), (zip_path, True)):
        with GdxFile(path) as gdx:
            # Declare expected acronyms (lowercase, declaration order) before loading
            gdx.acronyms = ("basecase",)
            assert gdx.version == 7
            assert gdx.compressed is expect_compressed

            c_sym = gdx.load("c")
            assert c_sym.domain == ["i", "j"]
            assert abs(c_sym.records[("seattle", "chicago")] - 0.153) < 1e-12

            f_sym = gdx.load("flags")
            assert is_eps(f_sym.records[("seattle",)])
            assert is_na(f_sym.records[("san-diego",)])

            tag_sym = gdx.load("scenario_tag")
            assert tag_sym.records[()] == ACRONYM_BASE * 1

            x_sym = gdx.load("x")
            assert x_sym.subtype == "positive"
            assert x_sym.records[("seattle", "chicago")][0] == 300.0

    print(
        f"Binary GDX v7 round-trip OK | uncompressed={raw_path.stat().st_size}B, "
        f"compressed={zip_path.stat().st_size}B"
    )
```

---

## 2. GAMS-Level Binary GDX Exchange (`execute_unload`, `execute_load`, `$gdxin` / `$load`)

Inside `.gms` models, `execute_unload` writes binary `.gdx` files at execution time, `execute_load` reads symbols (with optional renaming `target=source`, variable field extraction `p=x.l`, and domain projection `s<c.dim1`), and `$gdxin` / `$load` loads data at compile time.

### 2a. Execution-Time Unload & Projected Reload in `.gms`

```gams
$title Binary GDX Unload, Field Extraction, and Domain Projection

Sets
   i  plants  / seattle, san-diego /
   j  markets / new-york, chicago, topeka / ;

Parameters
   a(i) / seattle 350, san-diego 600 /
   b(j) / new-york 325, chicago 300, topeka 275 / ;

Table c(i,j) unit shipping cost ($k per case)
               new-york  chicago  topeka
   seattle        0.225    0.153   0.162
   san-diego      0.225    0.162   0.126 ;

Positive Variable x(i,j) ;
Variable          z ;

Equations cost, supply(i), demand(j) ;
cost ..      z =e= sum((i,j), c(i,j)*x(i,j)) ;
supply(i) .. sum(j, x(i,j)) =l= a(i) ;
demand(j) .. sum(i, x(i,j)) =g= b(j) ;

Model trn / all / ;
Solve trn using lp minimizing z ;

* Write binary GDX v7 containing sets, parameters, and solved variables
execute_unload 'trn_solution.gdx', i, j, c, x, z ;

* Reload variable levels into parameters and project domain labels from c
Set active_plants(*), active_markets(*) ;
Parameter x_saved(i,j) ;
Scalar    z_saved, check_diff ;

execute_load 'trn_solution.gdx',
   x_saved = x.l,
   z_saved = z.l,
   active_plants  < c.dim1,
   active_markets < c.dim2 ;

check_diff = abs(z_saved - z.l) + sum((i,j), abs(x_saved(i,j) - x.l(i,j))) ;
abort$(check_diff > 1e-9) 'GDX reload mismatch', check_diff ;

Display z_saved, active_plants, active_markets, x_saved ;
```

### 2b. Two-Stage Producer → Consumer Model via `$gdxin` / `$load`

A common multi-file pattern separates data preparation (Stage 1) from optimization (Stage 2) via a binary `.gdx` handoff:

```python
import tempfile
from pathlib import Path
from opengams import ModelStatus, run_gams
from opengams.gdx.binary import is_gdx

PRODUCER_GMS = r"""
Sets
   i / seattle, san-diego /
   j / new-york, chicago, topeka / ;
Parameters
   a(i) / seattle 350, san-diego 600 /
   b(j) / new-york 325, chicago 300, topeka 275 / ;
Table c(i,j)
              new-york  chicago  topeka
   seattle       0.225    0.153   0.162
   san-diego     0.225    0.162   0.126 ;
execute_unload 'inputs.gdx', i, j, a, b, c ;
"""

CONSUMER_GMS = r"""
Sets i(*), j(*) ;
Parameters a(i), b(j), c(i,j) ;

$gdxin inputs.gdx
$load i j
$load a b c
$gdxin

Positive Variable x(i,j) ;
Variable z ;
Equations cost, supply(i), demand(j) ;
cost..      z =e= sum((i,j), c(i,j)*x(i,j)) ;
supply(i).. sum(j, x(i,j)) =l= a(i) ;
demand(j).. sum(i, x(i,j)) =g= b(j) ;

Model consumer / all / ;
Solve consumer using lp minimizing z ;
"""

with tempfile.TemporaryDirectory() as tmp:
    run_gams(PRODUCER_GMS, base_dir=tmp)
    gdx_file = Path(tmp) / "inputs.gdx"
    assert is_gdx(gdx_file)

    ctx = run_gams(CONSUMER_GMS, base_dir=tmp)
    res = ctx.solves[-1].result
    assert res.model_status == ModelStatus.OPTIMAL
    assert abs(res.objective_value - 153.675) < 1e-6
    print(f"Stage 2 solved from $gdxin inputs.gdx | Objective = {res.objective_value:.3f}")
```

---

## 3. OGDX JSON & CSV Export and Reload

When you want version-control-friendly JSON or flat CSV tables instead of binary `.gdx`, use `opengams.gdx.ogdx`:
- `save_ogdx(ctx, path)` writes a clean, schema-stable OGDX 1.0 JSON file.
- `load_ogdx(fresh_ctx, path, symbols=...)` loads selected (or all) symbols transactionally into an `ExecutionContext`.
- `export_symbol_csv(ctx, symbol_name)` renders any parameter, variable, or equation to CSV text.

```python
import csv
import io
import json
import tempfile
from pathlib import Path
from opengams import ExecutionContext, ModelStatus, run_gams
from opengams.gdx.ogdx import export_symbol_csv, load_ogdx, save_ogdx

GMS_SRC = r"""
Sets i / seattle, san-diego /, j / new-york, chicago, topeka / ;
Parameters
   a(i) / seattle 350, san-diego 600 /
   b(j) / new-york 325, chicago 300, topeka 275 / ;
Table c(i,j)
              new-york  chicago  topeka
   seattle       0.225    0.153   0.162
   san-diego     0.225    0.162   0.126 ;
Positive Variable x(i,j) ;
Variable z ;
Equations cost, supply(i), demand(j) ;
cost..      z =e= sum((i,j), c(i,j)*x(i,j)) ;
supply(i).. sum(j, x(i,j)) =l= a(i) ;
demand(j).. sum(i, x(i,j)) =g= b(j) ;
Model m / all / ;
Solve m using lp minimizing z ;
"""

with tempfile.TemporaryDirectory() as tmp:
    ctx = run_gams(GMS_SRC, base_dir=tmp)
    assert ctx.solves[-1].result.model_status == ModelStatus.OPTIMAL

    # 1) Save full solved context to OGDX JSON
    ogdx_path = Path(tmp) / "transport.ogdx.json"
    save_ogdx(ctx, ogdx_path)

    payload = json.loads(ogdx_path.read_text(encoding="utf-8"))
    assert payload["format"] == "ogdx" and payload["version"] == "1.0"
    assert set(payload["variables"]) == {"x", "z"}

    # 2) Reload a subset of symbols into a fresh ExecutionContext
    fresh = ExecutionContext()
    loaded = load_ogdx(fresh, ogdx_path, symbols=["i", "j", "c", "x", "z"])
    assert {"i", "j", "c"}.issubset(loaded)
    assert abs(fresh.vars["z"].level[()] - 153.675) < 1e-6

    # 3) Export variable levels/marginals and parameter table to CSV
    x_csv = export_symbol_csv(ctx, "x")
    c_csv = export_symbol_csv(ctx, "c")

    x_rows = list(csv.DictReader(io.StringIO(x_csv)))
    c_rows = list(csv.DictReader(io.StringIO(c_csv)))
    assert len(x_rows) == 6 and len(c_rows) == 6
    total_shipped = sum(float(r["level"]) for r in x_rows)
    assert abs(total_shipped - 900.0) < 1e-6

    print(f"OGDX JSON & CSV round-trip OK | z.l = {fresh.vars['z'].level[()]:.3f} | rows = {len(x_rows)}")
```

---

## 4. In-Process GAMS Connect ETL Pipeline (`CSV` ↔ `Filter` ↔ `Projection` ↔ `GDX` ↔ `GAMS`)

**GAMS Connect** lets you declare declarative YAML ETL pipelines directly inside a `.gms` model using `embeddedCode Connect:` (or `$onEmbeddedCode Connect:` at compile time).

> **Security note:** Embedded Connect blocks require explicit opt-in via `--allow-exec` (CLI) or `allow_exec=True` (Python API). Execution is transactional: if any agent fails, none of the block's `GAMSWriter` updates are applied.

The example below runs a full zero-dependency ETL loop in a temporary directory:
1. **Ingest**: `CSVReader` reads `raw_routes.csv` (which contains a retired plant `retired` and a zero-cost invalid row).
2. **Clean & Transform**: `Filter` drops `retired` (label filter) and non-positive costs (value filter); `Projection` derives active plant/market sets (`asSet: true`) and computes average/sum route metrics (`aggregationMethod: sum`).
3. **Persist & Load**: `GDXWriter` saves the curated snapshot to `curated.gdx`; `GAMSWriter` loads the sets and cost parameter into the GAMS model.
4. **Solve**: GAMS solves the LP on the cleaned data.
5. **Publish & Verify**: A second Connect block runs `GAMSReader` → `Projection` (extracting variable levels `x.l(i,j)` into parameter `ship_plan`) → `CSVWriter` (`unstack: true` to a clean matrix CSV) → `GDXWriter` (`solution.gdx`) → `GDXReader` (verifying binary GDX round-trip inside Connect).

```python
import csv
import tempfile
from pathlib import Path
from opengams import ModelStatus, run_gams
from opengams.gdx.binary import GdxFile

RAW_CSV = """plant,market,cost
seattle,new-york,0.225
seattle,chicago,0.153
seattle,topeka,0.162
san-diego,new-york,0.225
san-diego,chicago,0.162
san-diego,topeka,0.126
retired,chicago,0.100
seattle,obsolete,0.0
"""

CONNECT_ETL_GMS = r"""
Sets
   i(*)  active plants
   j(*)  active markets ;

Parameters
   c(i,j)       curated shipping cost ($k per case)
   plant_sum(i) sum of route unit costs per plant (from Connect Projection)
   a(i)         plant capacity
   b(j)         market demand ;

embeddedCode Connect:
- CSVReader:
    file: raw_routes.csv
    name: raw_c
    indexColumns: [1, 2]
    valueColumns: 3
- Filter:
    name: raw_c
    newName: clean_c
    labelFilters:
      - dimension: 1
        reject: [retired]
    valueFilters:
      - rule: x > 0
- Projection:
    name: clean_c(p,m)
    newName: active_i(p)
    asSet: true
- Projection:
    name: clean_c(p,m)
    newName: active_j(m)
    asSet: true
- Projection:
    name: clean_c(p,m)
    newName: plant_cost_sum(p)
    aggregationMethod: sum
- GDXWriter:
    file: curated.gdx
    symbols:
      - name: active_i
      - name: active_j
      - name: clean_c
      - name: plant_cost_sum
- GAMSWriter:
    symbols:
      - name: active_i
        newName: i
      - name: active_j
        newName: j
      - name: clean_c
        newName: c
      - name: plant_cost_sum
        newName: plant_sum
endEmbeddedCode i j c plant_sum

* Populate capacities and demands once sets i and j are loaded by Connect
a('seattle') = 350 ; a('san-diego') = 600 ;
b('new-york') = 325 ; b('chicago') = 300 ; b('topeka') = 275 ;

Positive Variable x(i,j) ;
Variable z ;

Equations cost, supply(i), demand(j) ;
cost ..      z =e= sum((i,j), c(i,j)*x(i,j)) ;
supply(i) .. sum(j, x(i,j)) =l= a(i) ;
demand(j) .. sum(i, x(i,j)) =g= b(j) ;

Model etl_transport / all / ;
Solve etl_transport using lp minimizing z ;

* Stage 2 Connect block: project x.l, write matrix CSV + solution GDX, and read GDX back
Parameter verified_ship(i,j) ;

embeddedCode Connect:
- GAMSReader:
    symbols:
      - name: x
- Projection:
    name: x.l(i,j)
    newName: ship_plan(i,j)
- CSVWriter:
    file: optimal_plan.csv
    name: ship_plan
    unstack: true
- GDXWriter:
    file: solution.gdx
    symbols:
      - name: ship_plan
- GDXReader:
    file: solution.gdx
    symbols:
      - name: ship_plan
        newName: reloaded_plan
- GAMSWriter:
    symbols:
      - name: reloaded_plan
        newName: verified_ship
endEmbeddedCode verified_ship
"""

with tempfile.TemporaryDirectory() as tmp:
    tmp_path = Path(tmp)
    (tmp_path / "raw_routes.csv").write_text(RAW_CSV, encoding="utf-8")

    ctx = run_gams(CONNECT_ETL_GMS, base_dir=tmp, allow_exec=True)
    res = ctx.solves[-1].result
    assert res.model_status == ModelStatus.OPTIMAL
    assert abs(res.objective_value - 153.675) < 1e-6

    # Check Connect Filter + Projection results loaded into GAMS
    assert set(ctx.sets["i"].elements) == {("seattle",), ("san-diego",)}
    assert set(ctx.sets["j"].elements) == {("new-york",), ("chicago",), ("topeka",)}
    assert abs(ctx.params["plant_sum"].get(("seattle",)) - (0.225 + 0.153 + 0.162)) < 1e-9

    # Verify curated.gdx written by GDXWriter
    with GdxFile(tmp_path / "curated.gdx") as gdx:
        clean_c = gdx.load("clean_c")
        assert len(clean_c.records) == 6
        assert ("retired", "chicago") not in clean_c.records

    # Verify unstacked CSV written by CSVWriter
    plan_csv = (tmp_path / "optimal_plan.csv").read_text(encoding="utf-8")
    rows = list(csv.DictReader(plan_csv.splitlines()))
    assert len(rows) == 2
    assert set(rows[0].keys()) == {"i", "new-york", "chicago", "topeka"}

    # Verify GDXReader round-trip back into GAMS parameter verified_ship
    total_verified = sum(ctx.params["verified_ship"].values.values())
    assert abs(total_verified - 900.0) < 1e-6

    print(f"Connect ETL round-trip OK | z.l = {res.objective_value:.3f}")
    print(plan_csv.strip())
```

---

## Next Tutorial

Continue to [Tutorial 4: Formulating, Diagnosing, and Solving Economic MCP Equilibrium Models](04_mcp_equilibrium.md) to build and certify spatial and general equilibrium MCP models.
