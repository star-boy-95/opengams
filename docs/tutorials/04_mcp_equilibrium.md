# Tutorial 4: Equilibrium models (MCP)

A **mixed complementarity problem (MCP)** describes an equilibrium without an objective. Each equation is paired with a variable (`eq.var` in the model list). With `F` = left side minus right side of the equation:

- `F = 0` if the variable lies between its bounds,
- `F >= 0` if the variable is at its lower bound, for example an activity at 0 that makes a loss,
- `F <= 0` if the variable is at its upper bound, for example a binding quota.

The type of the equation must fit the bounds of the variable:

| Variable | Equation type | Example |
| --- | --- | --- |
| Lower bound only (`Positive Variable`) | `=g=` | Zero profit: cost - price >= 0 with output >= 0. Market: supply - demand >= 0 with price >= 0 |
| Upper bound only | `=l=` | |
| Both bounds | `=n=` | Quota, price band |
| No bounds | `=e=` | Household income |
| Fixed (`x.fx`) | any; the equation is not used | Numeraire: `w.fx('labor') = 1` |

The [complete rules](../FEATURE_SUPPORT.md#mcp-rules) are in the feature list.

---

## 1. Trade with a tariff and an export quota

Two regions (`north`, `south`) sell to two markets (`east`, `west`). Supply and demand are linear. Trade has transport costs `trn(r,m)` and a tariff `tau(r,m)`, and exports from `north` to `west` are limited to 15 (`x.up`).

The equation `arb` is paired with the shipments `x`. It compares the cost of a delivered unit with the market price:

- `x = 0`: the cost is higher than the price (`x.m > 0`).
- `x` between 0 and the quota: the cost equals the price (`x.m = 0`).
- `x` at the quota: the price is higher than the cost. The difference, `-x.m`, is the **quota rent** per unit.

`origin_bal` and `dest_bal` are paired with the prices `ps` and `pd`, and `cap_bal` with the scarcity price `mu` of capacity.

```gams
$title Tax-Distorted Spatial Price Equilibrium with Export Quota (MCP)

Sets
   r  producing regions / north, south /
   m  consuming markets / east, west / ;

Parameters
   a_sup(r)  'supply intercept ($/unit)'      / north 4,    south 12 /
   b_sup(r)  'supply slope ($/unit^2)'        / north 0.10, south 0.14 /
   cap(r)    'regional export capacity'       / north 80,   south 90 /
   a_dem(m)  'demand intercept ($/unit)'      / east 40,    west 50 /
   b_dem(m)  'demand slope ($/unit^2)'        / east 0.25,  west 0.20 / ;

Table trn(r,m) 'per-unit transport cost ($/unit)'
            east  west
   north     2.0   1.5
   south     3.5   2.5 ;

Table tau(r,m) ad-valorem tariff rate (fraction of origin price)
            east  west
   north    0.00  0.05
   south    0.10  0.00 ;

Positive Variables
   qs(r)     regional supply quantity
   qd(m)     market demand quantity
   x(r,m)    bilateral shipment quantity
   ps(r)     origin producer price
   pd(m)     destination market price
   mu(r)     shadow price on regional capacity ;

* Impose a binding export quota on the north -> west corridor
x.up('north','west') = 15 ;

* Provide positive initial levels
ps.l(r) = 15 ;
pd.l(m) = 25 ;
qs.l(r) = 40 ;
qd.l(m) = 40 ;

Equations
   sup_curve(r)  producer supply pricing
   dem_curve(m)  consumer demand pricing
   origin_bal(r) origin shipments cannot exceed supply
   dest_bal(m)   destination inflows meet market demand
   cap_bal(r)    regional capacity constraint
   arb(r,m)      spatial no-arbitrage condition (with tariff & quota) ;

sup_curve(r) ..   a_sup(r) + b_sup(r)*qs(r) - ps(r) =g= 0 ;
dem_curve(m) ..   pd(m) - (a_dem(m) - b_dem(m)*qd(m)) =g= 0 ;
origin_bal(r) ..  qs(r) - sum(m, x(r,m)) =g= 0 ;
dest_bal(m) ..    sum(r, x(r,m)) - qd(m) =g= 0 ;
cap_bal(r) ..     cap(r) - qs(r) =g= 0 ;
arb(r,m) ..       ps(r)*(1 + tau(r,m)) + trn(r,m) + mu(r) - pd(m) =n= 0 ;

Model spatial_mcp /
   sup_curve.qs,
   dem_curve.qd,
   origin_bal.ps,
   dest_bal.pd,
   cap_bal.mu,
   arb.x
/ ;

Solve spatial_mcp using mcp ;

Scalars mstat, sstat, nredef, quota_rent, tariff_rev, trade_bal ;
mstat      = spatial_mcp.modelStat ;
sstat      = spatial_mcp.solveStat ;
nredef     = spatial_mcp.numRedef ;
quota_rent = -x.m('north','west') ;
tariff_rev = sum((r,m), tau(r,m)*ps.l(r)*x.l(r,m)) ;
trade_bal  = abs(sum(r, qs.l(r)) - sum(m, qd.l(m))) ;

abort$(mstat <> 1) 'Spatial MCP did not solve to Optimal', mstat ;
abort$(nredef <> 0) 'Expected zero redefined rows with =n=', nredef ;
abort$(trade_bal > 1e-6) 'Aggregate quantity balance failed', trade_bal ;

Display mstat, nredef, ps.l, pd.l, qs.l, qd.l, x.l, x.m, mu.l, quota_rent, tariff_rev ;
```

In the results, `north` ships 15 to `west`, the quota rent is 5.15 per unit and the tariff revenue 9. `nredef = 0` means that no equation was *redefined*, that is, all equations also hold as written. With `=g=` instead of `=n=` in `arb`, the binding quota would count as a redefined equation.

---

## 2. General equilibrium with a tax

Only relative prices matter in this model, so the wage is fixed as the **numeraire** (`w.fx('labor') = 1`). The equation of the labor market is then not used. By **Walras' law**, the labor market must still clear if all other markets do. The model tests this with `w.m('labor')`.

There are two sectors (`mfg`, `srv`) and two factors (`capital`, `labor`). An old technology for `mfg` (`y_leg`) is too expensive and is not used. The revenue of the output tax goes back to the household.

```gams
$title Tax-Distorted General Equilibrium MCP with Walras' Law Check

Sets
   i  commodities / mfg, srv /
   f  factors     / capital, labor / ;

Parameters
   endow(f)   factor endowments       / capital 100, labor 150 /
   theta(i)   Cobb-Douglas budget share / mfg 0.45, srv 0.55 /
   k_share(i) capital cost share      / mfg 0.60, srv 0.30 /
   tax(i)     ad-valorem output tax   / mfg 0.10, srv 0.00 / ;

Positive Variables
   y(i)       modern sector output
   y_leg      legacy mfg output (competing high-cost technology)
   p(i)       consumer commodity prices
   w(f)       factor rental prices ;

Variable
   income     representative household income (factors + rebated tax) ;

* Strict positive lower bounds for Cobb-Douglas price ratios & demands
p.lo(i) = 1e-4 ;
w.lo(f) = 1e-4 ;

* Fix labor wage as numeraire
w.fx('labor') = 1.0 ;

* Interior starting point
y.l(i) = 50 ; y_leg.l = 0 ; p.l(i) = 1.2 ; w.l('capital') = 1.0 ; income.l = 250 ;

Equations
   zp_mod(i)    zero-profit for modern Cobb-Douglas technology
   zp_leg       zero-profit for legacy labor-intensive mfg technology
   mkt_good(i)  commodity market clearing (supply >= demand)
   mkt_fac(f)   factor market clearing (endowment >= factor demand)
   hh_budget    household income identity (factor income + tax rebate) ;

* Unit cost of Cobb-Douglas production: A_i * w_k^a * w_l^(1-a)
* with A_i = k_share^(-k_share) * (1-k_share)^(-(1-k_share))
zp_mod(i) ..
   ((w('capital') / k_share(i))**k_share(i))
   * ((w('labor') / (1 - k_share(i)))**(1 - k_share(i)))
   * (1 + tax(i)) - p(i) =g= 0 ;

* Legacy mfg uses 2.4 units of labor per unit output (too expensive at equilibrium)
zp_leg ..
   2.4 * w('labor') * (1 + tax('mfg')) - p('mfg') =g= 0 ;

mkt_good(i) ..
   y(i) + y_leg$sameas(i,'mfg') - theta(i) * income / p(i) =g= 0 ;

* Shephard's lemma factor demands: d(unit_cost)/dw_f * y(i)
mkt_fac(f) ..
   endow(f) - sum(i,
      (k_share(i)$sameas(f,'capital') + (1 - k_share(i))$sameas(f,'labor'))
      * ((w('capital') / k_share(i))**k_share(i))
      * ((w('labor') / (1 - k_share(i)))**(1 - k_share(i)))
      / w(f) * y(i)
   ) - (2.4 * y_leg)$sameas(f,'labor') =g= 0 ;

hh_budget ..
   income =e= sum(f, w(f) * endow(f))
            + sum(i, tax(i) / (1 + tax(i)) * p(i) * (y(i) + y_leg$sameas(i,'mfg'))) ;

Model cge_mcp /
   zp_mod.y,
   zp_leg.y_leg,
   mkt_good.p,
   mkt_fac.w,
   hh_budget
/ ;

Solve cge_mcp using mcp ;

Scalars walras_residual, gdp_exp, gdp_inc, gdp_gap, leg_loss ;
* Labor was fixed as numeraire: its marginal w.m('labor') is the Walras' law check
walras_residual = abs(w.m('labor')) ;
gdp_exp         = sum(i, p.l(i) * (y.l(i) + y_leg.l$sameas(i,'mfg'))) ;
gdp_inc         = income.l ;
gdp_gap         = abs(gdp_exp - gdp_inc) ;
leg_loss        = y_leg.m ;

abort$(cge_mcp.modelStat <> 1) 'CGE MCP did not solve to Optimal' ;
abort$(walras_residual > 1e-5) 'Walras law check failed', walras_residual ;
abort$(gdp_gap > 1e-5) 'GDP expenditure-income balance failed', gdp_gap ;
abort$(y_leg.l > 1e-6) 'Legacy technology should be priced out', y_leg.l ;
abort$(leg_loss <= 0)  'Priced-out legacy tech must have positive unit loss', leg_loss ;

Display p.l, w.l, y.l, y_leg.l, leg_loss, income.l, walras_residual, gdp_gap ;
```

The `abort$` lines are checks that are useful in any general equilibrium model:

1. The old technology is not used (`y_leg.l = 0`), and one unit of it would lose money (`y_leg.m > 0`).
2. The labor market clears, although its equation was not used (Walras' law).
3. GDP by expenditure equals GDP by income.

---

## 3. The same in Python, and common errors

In Python, give the pairs with `matches={eq: var}`. The function `complementarity_failures` lists the conditions that a point violates. The second part of the example shows two common errors and their messages: an equation type that does not fit the bounds, and a model with more free variables than equations.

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
    run_gams,
)
from opengams.errors import ModelError
from opengams.ir import complementarity_failures

# --- Part A: Tax-Distorted Multi-Market Supply-Demand Equilibrium in OpenGAMSPy ---
c = Container()
g = Set(c, "g", records=["wheat", "corn"])

# Inverse supply: ps = s0 + s1 * q ; Inverse demand: pd = d0 - d1 * q
s0 = Parameter(c, "s0", [g], records={"wheat": 4.0, "corn": 3.0})
s1 = Parameter(c, "s1", [g], records={"wheat": 0.20, "corn": 0.15})
d0 = Parameter(c, "d0", [g], records={"wheat": 28.0, "corn": 22.0})
d1 = Parameter(c, "d1", [g], records={"wheat": 0.30, "corn": 0.25})
tax = Parameter(c, "tax", [g], records={"wheat": 2.0, "corn": 1.5})  # per-unit excise tax

q = Variable(c, "q", type="positive", domain=[g])
p = Variable(c, "p", type="positive", domain=[g])  # producer price

# Zero-profit: (marginal cost + tax) - buyer_willingness_to_pay >= 0  perp  q >= 0
# Market pricing: p - supply price >= 0  perp  p >= 0
supply_cond = Equation(c, "supply_cond", [g])
demand_cond = Equation(c, "demand_cond", [g])

for k in g:
    # Producer marginal cost + excise tax >= buyer price (d0 - d1*q)
    supply_cond[k] = (s0[k] + s1[k] * q[k] + tax[k]) >= (d0[k] - d1[k] * q[k])
    # Producer price equals marginal cost: p == s0 + s1*q (written as complementarity)
    demand_cond[k] = p[k] - (s0[k] + s1[k] * q[k]) >= 0.0

mcp = Model(
    c,
    "excise_mcp",
    problem="MCP",
    matches={supply_cond: q, demand_cond: p},
)
res = mcp.solve()

assert res.solve_status == SolveStatus.NORMAL_COMPLETION
assert res.model_status == ModelStatus.OPTIMAL

# Analytical check: (s0 + s1*q + tax) = (d0 - d1*q) => q* = (d0 - s0 - tax) / (s1 + d1)
for k in g:
    q_star = (d0[k] - s0[k] - tax[k]) / (s1[k] + d1[k])
    p_star = s0[k] + s1[k] * q_star
    assert abs(q.l[(k,)] - q_star) < 1e-6
    assert abs(p.l[(k,)] - p_star) < 1e-6
    print(f"  {k:<6s}: q*={q.l[(k,)]:6.2f}, producer p*=${p.l[(k,)]:5.2f}, consumer p=${p.l[(k,)] + tax[k]:5.2f}")

# 1) Interval-verified complementarity residual check: should report zero failures
failures = complementarity_failures(mcp.last_problem, res.primal)
assert failures == []
print("Exact interval complementarity_failures at solution:", failures)

# 2) Perturb the solution to inspect how diagnostic messages pinpoint violations
perturbed = list(res.primal)
perturbed[0] += 1.0
bad = complementarity_failures(mcp.last_problem, perturbed)
assert len(bad) > 0
print("Sample diagnostic after +1.0 perturbation:", bad[0][1])

# --- Part B: Pre-Solve MCP Formulation Diagnostics ---
# Error 1: Matching a `=l=` equation with a lower-bounded positive variable
try:
    run_gams("""
    Positive Variable x ;
    Equation e ;
    e .. x =l= 5 ;
    Model bad_sense / e.x / ;
    Solve bad_sense using mcp ;
    """)
    raise AssertionError("Expected ModelError for =l= matched with Positive Variable")
except ModelError as exc:
    assert "only a lower bound" in str(exc)
    print("Caught expected sense/bound mismatch:", exc)

# Error 2: Non-square unmatched equations vs unmatched free variables
try:
    run_gams("""
    Variables x, y ;
    Equation e ;
    e .. x + y =e= 1 ;
    Model nonsquare / e / ;
    Solve nonsquare using mcp ;
    """)
    raise AssertionError("Expected ModelError for non-square MCP")
except ModelError as exc:
    assert "not square" in str(exc)
    print("Caught expected non-square MCP error:", exc)
```

---

## 4. Larger models

The built-in solver `mcp` is meant for models of up to 500 equations. For larger ones, such as national CGE models, [install IPOPT](../GETTING_STARTED.md#1-installation). OpenGAMS then uses it without a change in the model and checks the solution in the same way.

---

Next: [Tutorial 5, a small open-economy CGE model](05_small_cge.md)
