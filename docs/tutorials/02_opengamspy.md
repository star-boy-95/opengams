# Tutorial 2: Models in Python

You can write a model in Python instead of GAMS, with `Container`, `Set`, `Parameter`, `Variable`, `Equation`, `Model` and `Sum`, and the functions `exp`, `log`, `sqrt` and `sqr`. This tutorial needs some knowledge of Python. You will:

1. build an electricity model (**LP**) and read quantities and prices,
2. build a model with on/off decisions (**MIP**) and a consumer model (**NLP**),
3. solve a model for several carbon prices,
4. export a model as `.gms`, `.lp` and `.mps` files.

---

## 1. An electricity model (LP)

Three regions produce and use electricity and are connected by lines with limited capacity. In GAMS you would write `Alias(n, n2)` to use the set of regions twice. In Python, use the same `Set` twice in `domain=[nodes, nodes]`; `dest = nodes` only gives it a second name.

```python
from opengams import (
    Container,
    Equation,
    Model,
    ModelStatus,
    Parameter,
    Set,
    SolveStatus,
    Sum,
    Variable,
)

c = Container()

# Primary set + Python alias for 2-D origin/destination indexing
nodes = Set(c, "n", records=["north", "central", "south"], description="Grid regions")
dest = nodes  # Alias for second index position

gen_cap = Parameter(
    c,
    "gen_cap",
    [nodes],
    records={"north": 120.0, "central": 90.0, "south": 110.0},
    description="Generation capacity (MW)",
)
gen_cost = Parameter(
    c,
    "gen_cost",
    [nodes],
    records={"north": 28.0, "central": 42.0, "south": 35.0},
    description="Marginal generation cost ($/MWh)",
)
demand = Parameter(
    c,
    "demand",
    [nodes],
    records={"north": 70.0, "central": 115.0, "south": 80.0},
    description="Regional load (MW)",
)

# Directed transmission corridors (sparse subset of nodes x dest)
corridors = [
    ("north", "central"),
    ("central", "north"),
    ("south", "central"),
    ("central", "south"),
    ("north", "south"),
]
line_cost = Parameter(
    c,
    "line_cost",
    [nodes, dest],
    records={
        ("north", "central"): 4.0,
        ("central", "north"): 4.0,
        ("south", "central"): 3.0,
        ("central", "south"): 3.0,
        ("north", "south"): 6.0,
    },
)
line_cap = Parameter(
    c,
    "line_cap",
    [nodes, dest],
    records={
        ("north", "central"): 45.0,
        ("central", "north"): 45.0,
        ("south", "central"): 35.0,
        ("central", "south"): 35.0,
        ("north", "south"): 25.0,
    },
)

gen = Variable(c, "gen", type="positive", domain=[nodes])
flow = Variable(c, "flow", type="positive", domain=[nodes, dest])
total_cost = Variable(c, "total_cost", type="free")

# Apply per-element upper bounds
for n in nodes:
    gen.set_upper(n, gen_cap[n])
for u, v in corridors:
    flow.set_upper((u, v), line_cap[u, v])

obj = Equation(c, "obj", description="Total dispatch + transmission cost")
obj.define(
    total_cost
    == Sum(gen_cost[n] * gen[n] for n in nodes)
    + Sum(line_cost[u, v] * flow[u, v] for u, v in corridors)
)

balance = Equation(c, "balance", [nodes], description="Nodal power balance")
for n in nodes:
    inflow = Sum(flow[u, n] for u, v in corridors if v == n)
    outflow = Sum(flow[n, v] for u, v in corridors if u == n)
    balance[n] = gen[n] + inflow - outflow == demand[n]

dispatch = Model(c, "dispatch", problem="LP", sense="MIN", objective=total_cost)
res = dispatch.solve()

assert res.solve_status == SolveStatus.NORMAL_COMPLETION
assert res.model_status == ModelStatus.OPTIMAL

print(f"Status: {res.model_status.name} | Total cost: ${res.objective_value:,.2f}")
print("\nGeneration & nodal locational marginal prices (LMP = balance.m):")
for n in nodes:
    print(
        f"  {n:<8s} gen={gen.l[(n,)]:6.1f} MW (cap={gen_cap[n]:5.1f}) "
        f"| LMP=${balance.m[(n,)]:5.2f}/MWh | gen.m=${gen.m[(n,)]:6.2f}"
    )

print("\nActive transmission flows & congestion marginals:")
for u, v in corridors:
    lvl = flow.l[(u, v)]
    mrg = flow.m[(u, v)]
    if lvl > 1e-6 or abs(mrg) > 1e-6:
        print(f"  {u} -> {v:<8s} flow={lvl:5.1f}/{line_cap[u, v]:4.1f} MW | reduced_cost={mrg:6.2f}")

# Verify complementary slackness on generation upper bounds:
# If gen[n] < gen_cap[n] and gen[n] > 0, reduced cost gen.m[n] must be 0.
for n in nodes:
    lvl = gen.l[(n,)]
    if 1e-6 < lvl < gen_cap[n] - 1e-6:
        assert abs(gen.m[(n,)]) < 1e-6

# Verify exact objective value
assert abs(res.objective_value - 8995.0) < 1e-6
```

The marginals (`.m`) have an economic meaning:

- `balance.m` is the price of electricity in a region: the cost of one more MW of demand there.
- `flow.m` of a line at its limit is zero or negative: what one more MW of capacity would save.

In this model, several sets of marginals are correct, because the generators in the north and south are at their limits, too. Which one you see depends on the solver: `flow.m` of `south -> central` is `0.00` with `simplex` and `-4.00` with HiGHS.

---

## 2. On/off decisions (MIP) and a consumer (NLP)

Set `problem="MIP"` or `problem="NLP"`. The first model decides which power plants run. The second maximizes a Cobb-Douglas utility and compares the result with the formula for the exact solution.

```python
import math
from opengams import (
    Container,
    Equation,
    Model,
    ModelStatus,
    Parameter,
    Set,
    Sum,
    Variable,
    log,
)

# --- Part A: MIP Generator Commitment with Minimum Output ---
m_mip = Container()
units = Set(m_mip, "u", records=["coal", "gas", "peaker"])
fixed_cost = Parameter(m_mip, "fc", [units], records={"coal": 500, "gas": 220, "peaker": 90})
var_cost = Parameter(m_mip, "vc", [units], records={"coal": 20, "gas": 32, "peaker": 55})
pmin = Parameter(m_mip, "pmin", [units], records={"coal": 60, "gas": 25, "peaker": 5})
pmax = Parameter(m_mip, "pmax", [units], records={"coal": 140, "gas": 90, "peaker": 40})

commit = Variable(m_mip, "commit", type="binary", domain=[units])
power = Variable(m_mip, "power", type="positive", domain=[units])
z_mip = Variable(m_mip, "z", type="free")

obj_mip = Equation(m_mip, "obj")
obj_mip.define(
    z_mip == Sum(fixed_cost[u] * commit[u] + var_cost[u] * power[u] for u in units)
)

load_eq = Equation(m_mip, "load")
load_eq.define(Sum(power[u] for u in units) == 150.0)

min_out = Equation(m_mip, "min_out", [units])
max_out = Equation(m_mip, "max_out", [units])
for u in units:
    min_out[u] = power[u] >= pmin[u] * commit[u]
    max_out[u] = power[u] <= pmax[u] * commit[u]

uc_rmip = Model(m_mip, "uc_rmip", problem="RMIP", sense="MIN", objective=z_mip)
uc_mip = Model(m_mip, "uc_mip", problem="MIP", sense="MIN", objective=z_mip)

res_rmip = uc_rmip.solve()
res_mip = uc_mip.solve()

assert res_rmip.model_status == ModelStatus.OPTIMAL
assert res_mip.model_status == ModelStatus.OPTIMAL
assert res_mip.objective_value >= res_rmip.objective_value - 1e-6

print(f"MIP Unit Commitment: RMIP=${res_rmip.objective_value:.2f}, MIP=${res_mip.objective_value:.2f}")
for u in units:
    print(f"  {u:<7s} commit={commit.l[(u,)]:.0f}  power={power.l[(u,)]:5.1f} MW")

# --- Part B: NLP Cobb-Douglas Utility Maximization ---
m_nlp = Container()
goods = Set(m_nlp, "g", records=["food", "housing", "leisure"])
alpha = Parameter(m_nlp, "alpha", [goods], records={"food": 0.30, "housing": 0.50, "leisure": 0.20})
price = Parameter(m_nlp, "price", [goods], records={"food": 5.0, "housing": 20.0, "leisure": 10.0})
income = 1000.0

q = Variable(m_nlp, "q", type="positive", domain=[goods])
util = Variable(m_nlp, "u", type="free")

for g in goods:
    q.set_lower(g, 0.1)
    q.l[(g,)] = 10.0  # Interior initial point away from log(0)

u_eq = Equation(m_nlp, "u_eq")
u_eq.define(util == Sum(alpha[g] * log(q[g]) for g in goods))

budget_eq = Equation(m_nlp, "budget")
budget_eq.define(Sum(price[g] * q[g] for g in goods) <= income)

consumer = Model(m_nlp, "consumer", problem="NLP", sense="MAX", objective=util)
res_nlp = consumer.solve()

assert res_nlp.model_status in (ModelStatus.OPTIMAL, ModelStatus.LOCALLY_OPTIMAL)

# Verify against exact closed-form Cobb-Douglas demand: q*(g) = alpha(g) * income / price(g)
expected_u = 0.0
for g in goods:
    q_star = alpha[g] * income / price[g]
    expected_u += alpha[g] * math.log(q_star)
    assert abs(q.l[(g,)] - q_star) < 1e-3, (g, q.l[(g,)], q_star)

assert abs(res_nlp.objective_value - expected_u) < 1e-4
print(f"\nNLP Cobb-Douglas utility: {res_nlp.objective_value:.6f} (analytical: {expected_u:.6f})")
```

---

## 3. Several scenarios

Put the model into a function and call it for each scenario. Each call then builds a new model with the new data. You can also change the data of one model and solve it again: see [Changing prices and sets](../GETTING_STARTED.md#changing-prices-and-sets-between-solves).

```python
from opengams import Container, Equation, Model, ModelStatus, Parameter, Set, Sum, Variable


def solve_carbon_dispatch(carbon_price: float) -> dict[str, float]:
    c = Container()
    tech = Set(c, "t", records=["coal", "gas", "wind"])
    cap = Parameter(c, "cap", [tech], records={"coal": 120.0, "gas": 100.0, "wind": 60.0})
    mc = Parameter(c, "mc", [tech], records={"coal": 25.0, "gas": 40.0, "wind": 5.0})
    ef = Parameter(c, "ef", [tech], records={"coal": 0.95, "gas": 0.40, "wind": 0.0})

    g = Variable(c, "g", type="positive", domain=[tech])
    z = Variable(c, "z", type="free")
    for t in tech:
        g.set_upper(t, cap[t])

    obj = Equation(c, "obj")
    obj.define(z == Sum((mc[t] + carbon_price * ef[t]) * g[t] for t in tech))

    load = Equation(c, "load")
    load.define(Sum(g[t] for t in tech) == 180.0)

    model = Model(c, "carbon_dispatch", problem="LP", sense="MIN", objective=z)
    res = model.solve()
    assert res.model_status == ModelStatus.OPTIMAL

    emissions = sum(ef[t] * g.l[(t,)] for t in tech)
    return {
        "carbon_price": carbon_price,
        "total_cost": res.objective_value,
        "lmp": load.m[()],
        "coal_mw": g.l[("coal",)],
        "gas_mw": g.l[("gas",)],
        "emissions": emissions,
    }


prices = [0.0, 20.0, 30.0, 40.0, 60.0]
sweep = [solve_carbon_dispatch(p) for p in prices]

print(f"{'CO2 $/t':>8} {'Cost $':>10} {'LMP $/MWh':>10} {'Coal MW':>9} {'Gas MW':>8} {'CO2 t':>8}")
for row in sweep:
    print(
        f"{row['carbon_price']:8.1f} {row['total_cost']:10.2f} {row['lmp']:10.2f} "
        f"{row['coal_mw']:9.1f} {row['gas_mw']:8.1f} {row['emissions']:8.1f}"
    )

# Coal-to-gas switching occurs at (40 - 25) / (0.95 - 0.40) = $27.27/tCO2
assert sweep[0]["coal_mw"] == 120.0 and sweep[0]["gas_mw"] == 0.0
assert sweep[-1]["coal_mw"] == 20.0 and sweep[-1]["gas_mw"] == 100.0
assert sweep[-1]["emissions"] < sweep[0]["emissions"]
```

Above a carbon price of 27.27 $ per tonne, gas is cheaper than coal. Emissions fall from 114 to 59 tonnes.

---

## 4. Export to `.gms`, `.lp` and `.mps`

`model.to_gams()` returns the model as GAMS code. For linear and integer models, `export_cplex_lp` and `export_mps` return the text of an LP or MPS file for other solvers. The example also runs the exported GAMS code and compares the results.

```python
import tempfile
from pathlib import Path
from opengams import Container, Equation, Model, ModelStatus, Parameter, Set, Sum, Variable, run_gams
from opengams.solvers.external import export_cplex_lp, export_mps

c = Container()
items = Set(c, "k", records=["a", "b", "c", "d"])
val = Parameter(c, "v", [items], records={"a": 14, "b": 22, "c": 18, "d": 9})
wt = Parameter(c, "w", [items], records={"a": 3, "b": 5, "c": 4, "d": 2})

pick = Variable(c, "pick", type="binary", domain=[items])
z = Variable(c, "z", type="free")

obj = Equation(c, "obj")
obj.define(z == Sum(val[k] * pick[k] for k in items))

knap = Equation(c, "knap")
knap.define(Sum(wt[k] * pick[k] for k in items) <= 9.0)

model = Model(c, "knapsack_py", problem="MIP", sense="MAX", objective=z)
res = model.solve()
assert res.model_status == ModelStatus.OPTIMAL

gms_text = model.to_gams()
lp_text = export_cplex_lp(model.last_problem)
mps_text = export_mps(model.last_problem)

with tempfile.TemporaryDirectory() as tmp:
    tmp_path = Path(tmp)
    (tmp_path / "knapsack_py.gms").write_text(gms_text, encoding="utf-8")
    (tmp_path / "knapsack_py.lp").write_text(lp_text, encoding="utf-8")
    (tmp_path / "knapsack_py.mps").write_text(mps_text, encoding="utf-8")

    # Sanity-check exported CPLEX LP and MPS structure
    assert "Maximize" in lp_text and "Binary" in lp_text and "End" in lp_text
    assert "OBJSENSE" in mps_text and "INTORG" in mps_text and "ENDATA" in mps_text

    # Round-trip the exported .gms source through OpenGAMS's GAMS runtime
    ctx_rt = run_gams((tmp_path / "knapsack_py.gms").read_text(encoding="utf-8"))
    rt_res = ctx_rt.solves[-1].result
    assert rt_res.model_status == ModelStatus.OPTIMAL
    assert abs(rt_res.objective_value - res.objective_value) < 1e-6

print(f"Exported & verified .gms / .lp / .mps | Objective = {res.objective_value:.1f}")
```

---

The exported files use the names of your model. Characters that a format does not allow are replaced, and a table in the comments of the LP or MPS file gives the original names.

---

Next: [Tutorial 3, data exchange](03_gdx_ogdx_connect.md)
