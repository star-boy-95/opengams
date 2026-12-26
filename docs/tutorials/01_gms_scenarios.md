# Tutorial 1: Scenario-Driven Multi-Period `.gms` Workflows (LP, MIP, NLP)

This tutorial takes the classic static transportation model ([`opengams/models/trnsport.gms`](../../opengams/models/trnsport.gms)) and develops it into a complete multi-period, scenario-driven `.gms` planning workflow across **LP**, **MIP**, and **NLP** models — using only OpenGAMS's zero-dependency core engine.

You will learn how to:
1. Extend a static LP into a multi-period supply-chain model with inventory balance and dynamic subsets (`route(i,j)`).
2. Parameterize runs with compile-time `$set` / `$eval` directives, `--gams-arg`, and `--param` overrides.
3. Sweep scenarios inside a GAMS `Loop`, record model/solver statuses, and export a CSV summary with `File` / `Put`.
4. Extend the workflow to a **MIP** (plant opening decisions + LP relaxation gap) and an **NLP** (convex congestion-priced shipping).
5. Inspect `.lst` listings and status codes from Python and the CLI.

---

## 1. Multi-Period Transportation LP with Dynamic Subsets & Scenario Loop

Instead of shipping in a single period, suppose our plants (`seattle`, `san-diego`) produce and hold inventory over a multi-period horizon (`t1*t3`) to meet time-varying market demand (`new-york`, `chicago`, `topeka`).

We also add three real-world GAMS workflow features:
- **Compile-time parameters (`$if not set`, `$eval`)**: control the default freight rate (`--freight`) and maximum eligible shipping distance (`--max_dist`) at compile time.
- **Dynamic subset (`route(i,j)`)**: restrict eligible lanes inside the scenario loop (for example, simulating a long-haul corridor closure in a disruption scenario).
- **`File` / `Put` CSV export (`pc = 5`)**: write a clean `scenario_summary.csv` table alongside `Display` summaries in the `.lst` listing.

Save the following model as `scenario_model.gms` (the commands below use that name):

```gams
$title Multi-Period Supply Chain Scenario Model (LP)

$if not set freight   $set freight   90
$if not set max_dist  $set max_dist  3.0
$eval freight_per_k   %freight% / 1000

Sets
   i     canning plants   / seattle, san-diego /
   j     markets          / new-york, chicago, topeka /
   t     planning periods / t1*t3 /
   scen  scenarios        / base, fuel_shock, high_demand, corridor_cut /
   route(i,j) active shipping lanes ;

Parameters
   cap(i)    per-period plant capacity (cases)
     / seattle    380
       san-diego  620 /

   init_inv(i) initial inventory at plants (cases)
     / seattle     40
       san-diego   20 /

   hold_cost(i) inventory holding cost ($k per case per period)
     / seattle    0.015
       san-diego  0.012 /

   base_dem(j) baseline per-period demand (cases)
     / new-york   300
       chicago    280
       topeka     250 /

   t_factor(t) seasonal demand multiplier
     / t1 0.90, t2 1.00, t3 1.10 /

   f_mult(scen) freight multiplier by scenario
     / base 1.00, fuel_shock 1.35, high_demand 1.00, corridor_cut 1.00 /

   d_mult(scen) demand multiplier by scenario
     / base 1.00, fuel_shock 1.00, high_demand 1.12, corridor_cut 1.00 /

   dist_lim(scen) maximum active lane distance by scenario
     / base %max_dist%, fuel_shock %max_dist%, high_demand %max_dist%, corridor_cut 2.4 / ;

Table d(i,j) distance in thousands of miles
               new-york  chicago  topeka
   seattle          2.5      1.7     1.8
   san-diego        2.5      1.8     1.4 ;

Scalar f  base freight rate ($ per case per thousand miles) / %freight% / ;

Parameters
   c(i,j)    unit shipping cost ($k per case)
   dem(j,t)  scenario period demand (cases)
   rep(scen,*) scenario summary table ;

Positive Variables
   make(i,t)   production at plant i in period t
   inv(i,t)    ending inventory at plant i in period t
   x(i,j,t)    shipments from i to j in period t ;

Variable
   z           total multi-period cost ($k) ;

Equations
   obj             total shipping and holding cost
   cap_lim(i,t)    plant production capacity
   inv_bal(i,t)    plant inventory balance
   dem_sat(j,t)    market demand satisfaction ;

obj ..
   z =e= sum((i,j,t)$route(i,j), c(i,j)*x(i,j,t))
       + sum((i,t), hold_cost(i)*inv(i,t)) ;

cap_lim(i,t) ..
   make(i,t) =l= cap(i) ;

inv_bal(i,t) ..
   inv(i,t) =e= init_inv(i)$(ord(t) = 1)
              + inv(i,t-1)$(ord(t) > 1)
              + make(i,t)
              - sum(j$route(i,j), x(i,j,t)) ;

dem_sat(j,t) ..
   sum(i$route(i,j), x(i,j,t)) =g= dem(j,t) ;

Model supply_chain / all / ;

File report / 'scenario_summary.csv' / ;
report.pc = 5 ;
report.nd = 4 ;
put report 'scenario', 'modelstat', 'solvestat', 'total_cost', 'total_shipped', 'ending_inv' / ;

Loop(scen,
   route(i,j) = yes$(d(i,j) <= dist_lim(scen)) ;
   c(i,j)     = (f * f_mult(scen)) * d(i,j) / 1000 ;
   dem(j,t)   = base_dem(j) * t_factor(t) * d_mult(scen) ;

   Solve supply_chain using lp minimizing z ;

   rep(scen, 'modelstat') = supply_chain.modelStat ;
   rep(scen, 'solvestat') = supply_chain.solveStat ;
   rep(scen, 'cost')      = z.l ;
   rep(scen, 'shipped')   = sum((i,j,t)$route(i,j), x.l(i,j,t)) ;
   rep(scen, 'end_inv')   = sum(i, inv.l(i,'t3')) ;

   put report scen.tl, supply_chain.modelStat:0:0, supply_chain.solveStat:0:0,
       z.l, rep(scen,'shipped'), rep(scen,'end_inv') / ;
) ;

putclose report ;

Display rep ;
```

### What Happens in `corridor_cut`?

Notice the `corridor_cut` scenario sets `dist_lim('corridor_cut') = 2.4`. Because both `seattle -> new-york` and `san-diego -> new-york` have distance `2.5 > 2.4`, `route(i,'new-york')` becomes empty while `dem('new-york',t) > 0`! OpenGAMS's exact rational verifier catches this cleanly and reports **`modelStat = 4` (Infeasible)** for that scenario while the first three scenarios solve to proven **`modelStat = 1` (Optimal)** — without crashing the rest of the loop.

---

## 2. Running Overrides (`--param` / `--gams-arg`) and Inspecting `.lst`

From the CLI, you can override either the runtime scalar `f` or compile-time double-dash parameters:

```bash
# Override runtime scalar f (freight rate) and write a .lst file quietly
opengams run scenario_model.gms --param f=110 --quiet --lst scenario.lst

# Override compile-time --freight and --max_dist flags
opengams run scenario_model.gms --gams-arg=--freight=105 --gams-arg=--max_dist=2.6
```

In Python, pass `param_overrides` and `gams_args` to `run_gams`, then generate the `.lst` report with `generate_listing(ctx)` and inspect each solve's `SolveStatus` and `ModelStatus`:

```python
import csv
import tempfile
from pathlib import Path
from opengams import ModelStatus, SolveStatus, generate_listing, run_gams

MODEL_SRC = r"""
$if not set freight $set freight 90
$eval freight_scaled %freight% / 1000

Sets
   i    / seattle, san-diego /
   j    / new-york, chicago, topeka /
   scen / base, rush / ;

Parameters
   a(i) / seattle 350, san-diego 600 /
   b(j) / new-york 325, chicago 300, topeka 275 /
   d_mult(scen) / base 1.0, rush 1.05 / ;

Table d(i,j)
              new-york  chicago  topeka
   seattle         2.5      1.7     1.8
   san-diego       2.5      1.8     1.4 ;

Scalar f / %freight% / ;
Parameter c(i,j), dem(j), summary(scen,*);

Positive Variable x(i,j);
Variable z;
Equations cost, supply(i), demand(j);
cost..      z =e= sum((i,j), c(i,j)*x(i,j));
supply(i).. sum(j, x(i,j)) =l= a(i);
demand(j).. sum(i, x(i,j)) =g= dem(j);
Model trn / all /;

File out / 'summary.csv' /;
out.pc = 5;
put out 'scenario', 'status', 'cost' /;

Loop(scen,
   c(i,j) = f * d(i,j) / 1000;
   dem(j) = b(j) * d_mult(scen);
   Solve trn using lp minimizing z;
   summary(scen, 'cost') = z.l;
   summary(scen, 'mstat') = trn.modelStat;
   put out scen.tl, trn.modelStat:0:0, z.l:0:4 /;
);
putclose out;
Display summary;
"""

with tempfile.TemporaryDirectory() as tmp:
    # 1) Compile-time --freight override (sets default f = 100)
    ctx_compile = run_gams(
        MODEL_SRC,
        base_dir=tmp,
        gams_args={"--freight": "100"},
    )
    # 2) Runtime --param override (overrides scalar f = 120)
    ctx_override = run_gams(
        MODEL_SRC,
        base_dir=tmp,
        param_overrides={"f": 120.0},
    )

    assert len(ctx_compile.solves) == 2
    assert all(s.result.solve_status == SolveStatus.NORMAL_COMPLETION for s in ctx_compile.solves)
    assert all(s.result.model_status == ModelStatus.OPTIMAL for s in ctx_compile.solves)

    base_100 = ctx_compile.params["summary"].get(("base", "cost"))
    base_120 = ctx_override.params["summary"].get(("base", "cost"))
    # Freight scales cost linearly: 120/100 = 1.2x
    assert abs(base_120 - 1.2 * base_100) < 1e-6

    # Inspect the classic GAMS .lst listing
    listing = generate_listing(ctx_override)
    assert "MODEL STATUS      1 Optimal" in listing
    assert "SOLVER STATUS     1 Normal Completion" in listing

    # Read back the CSV written by File/Put
    with (Path(tmp) / "summary.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2
    print(f"Compile-time f=100 base cost: {base_100:.4f}")
    print(f"Runtime override f=120 base cost: {base_120:.4f}")
    print("CSV rows:", rows)
```

---

## 3. MIP Extension: Capacitated Hub Opening & Integrality Gap

Next, extend the supply-chain model into a **Mixed-Integer Program (MIP)** where candidate hubs (`north`, `south`, `east`, `west`) incur annual fixed opening costs (`fixcost(w)`). Solving first as a relaxed MIP (`using rmip`) and then as an integer program (`using mip`) lets you measure the exact integrality gap in one `.gms` run.

```gams
$title Capacitated Hub Opening with RMIP vs MIP Gap Check

Sets
   w   candidate warehouses / north, south, east, west /
   c   customer zones       / c1*c4 / ;

Parameters
   fixcost(w)  annual fixed opening cost
     / north 400, south 500, east 300, west 350 /

   cap(w)      warehouse capacity
     / north 100, south 120, east 80, west 90 /

   dem(c)      customer demand
     / c1 40, c2 55, c3 35, c4 50 / ;

Table shipcost(w,c) unit shipping cost
            c1   c2   c3   c4
   north     4    6    9    5
   south     5    4    7    6
   east      6    3    4    8
   west      8    5    3    4 ;

Binary Variable    open(w)    1 if warehouse w is opened ;
Positive Variable  ship(w,c)  units shipped from w to c ;
Variable           z          total annual cost ;

Equations
   obj         minimize fixed plus variable shipping costs
   demand(c)   satisfy customer demand
   capacity(w) link shipments to open warehouses ;

obj ..         z =e= sum(w, fixcost(w)*open(w)) + sum((w,c), shipcost(w,c)*ship(w,c)) ;
demand(c) ..   sum(w, ship(w,c)) =g= dem(c) ;
capacity(w) .. sum(c, ship(w,c)) =l= cap(w)*open(w) ;

Model hub_mip / all / ;

Scalars rmip_cost, mip_cost, abs_gap, rel_gap_pct, rmip_stat, mip_stat ;

Solve hub_mip using rmip minimizing z ;
rmip_cost = z.l ;
rmip_stat = hub_mip.modelStat ;

Solve hub_mip using mip minimizing z ;
mip_cost    = z.l ;
mip_stat    = hub_mip.modelStat ;
abs_gap     = mip_cost - rmip_cost ;
rel_gap_pct = 100 * abs_gap / mip_cost ;

Display rmip_cost, mip_cost, abs_gap, rel_gap_pct, open.l, ship.l ;
```

With zero external solvers installed, OpenGAMS solves `rmip` with built-in exact-verified `simplex` and `mip` with built-in exact-verified branch-and-bound (`bnb`), certifying `mip_stat = 1` (Optimal) with `mip_cost = 1445` against the relaxed LP bound `rmip_cost`.

---

## 4. NLP Extension: Convex Congestion-Priced Dispatch

When lanes experience congestion, unit transport cost rises with shipment volume:

$$\text{cost}(i,j) = c_{ij} x_{ij} + \gamma_{ij} x_{ij}^2$$

OpenGAMS differentiates nonlinear equations automatically (`opengams/lang/ad.py`) and solves smooth NLPs with its built-in PHR Augmented Lagrangian + Projected L-BFGS solver (`auglag`) when IPOPT is not installed.

```gams
$title Congestion-Priced Transportation Dispatch (NLP)

Sets
   i  plants  / seattle, san-diego /
   j  markets / new-york, chicago, topeka / ;

Parameters
   a(i)  plant capacity / seattle 350, san-diego 600 /
   b(j)  market demand  / new-york 325, chicago 300, topeka 275 / ;

Table c(i,j) base linear shipping cost ($k per case)
               new-york  chicago  topeka
   seattle        0.225    0.153   0.162
   san-diego      0.225    0.162   0.126 ;

Scalar quad_pen  quadratic congestion coefficient ($k per case^2) / 0.0002 / ;

Positive Variable x(i,j) shipment cases ;
Variable          z      total linear plus congestion cost ($k) ;

* Provide a nonzero starting point for the NLP solver
x.l(i,j) = 150 ;

Equations
   obj        linear + quadratic congestion cost
   supply(i)  plant capacity limit
   demand(j)  market demand requirement ;

obj ..       z =e= sum((i,j), c(i,j)*x(i,j) + quad_pen*sqr(x(i,j))) ;
supply(i) .. sum(j, x(i,j)) =l= a(i) ;
demand(j) .. sum(i, x(i,j)) =g= b(j) ;

Model congested_trn / all / ;

Solve congested_trn using nlp minimizing z ;

Scalars nlp_cost, nlp_mstat, nlp_sstat, total_shipped ;
nlp_cost      = z.l ;
nlp_mstat     = congested_trn.modelStat ;
nlp_sstat     = congested_trn.solveStat ;
total_shipped = sum((i,j), x.l(i,j)) ;

Display nlp_cost, nlp_mstat, nlp_sstat, total_shipped, x.l ;
```

Notice how adding the strictly convex congestion penalty `quad_pen * sqr(x(i,j))` spreads shipments smoothly across both plants for `new-york` instead of concentrating everything on a single corner point — and increases total cost above the linear baseline (`153.675`).

---

## Next Tutorial

Continue to [Tutorial 2: Algebraic Modeling in Python (`OpenGAMSPy`)](02_opengamspy.md) to build LP, MIP, and NLP models directly in Python, inspect duals, run sweeps, and export to `.gms`, `.lp`, and `.mps`.
