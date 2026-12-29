# Tutorial 5: A small open-economy CGE model

This tutorial builds a static computable general equilibrium (CGE) model of a small open economy, from a Social Accounting Matrix (SAM) to a tariff-removal policy experiment and a CSV results table.

You will copy one file (`small_cge.gms`), run it with `opengams run small_cge.gms`, and see how each block works so you can replace the SAM with your own. Sections 2 to 7 explain each part of the file in order; the complete program to copy and run is at the end of [section 7](#complete-program-small_cgegms).

---

## 1. What the model answers and the economy it describes

This model shows how a permanent change in import tariffs affects output, trade, factor incomes, government revenue, investment, real GDP and household welfare across sectors. It also shows how those outcomes depend on how the government replaces the lost tariff revenue. It is a static model: it compares one equilibrium against another, not a year-by-year path.

The economy has three sectors — agriculture (`agr`), manufacturing (`mfg`) and services (`srv`) — and two mobile factors, labor (`lab`) and capital (`cap`). One representative household owns both factors, pays an income tax (`ty`), saves a fixed share of disposable income and spends the rest on goods. The government collects import tariffs (`tm`) and the income tax, buys fixed real quantities of goods and saves the rest. The country is small in world markets: world import and export prices are fixed, and foreign saving (`row`) closes the balance of payments.

---

## 2. The Social Accounting Matrix (SAM)

The numbers below are invented round numbers in currency units. Each row records receipts of an account; each column records payments by that account.

- **Sectors (`agr`, `mfg`, `srv`)** pay for intermediate inputs, labor, capital, imports (at world CIF prices, paid to `row`) and import tariffs (paid to `tm`). They receive payments from intermediate users, the household (`hh`), the government (`gov`), investment (`inv`) and exports (`row`).
- **Factors (`lab`, `cap`)** receive payments from sectors and pay all factor income to `hh`.
- **Taxes (`tm`, `ty`)** collect import tariffs from sectors and income tax from `hh`, and transfer their totals to `gov`.
- **Investment (`inv`)** receives household saving (`95`), government saving (`20`) and foreign saving (`20`), and spends `135` on investment goods (mostly `mfg`).

In the base data, total value added at factor cost is `700` (`400` labor, `300` capital) and tariff revenue is `35` (`10%` on `agr`, `20%` on `mfg`, `0%` on `srv`), so base GDP at market prices is `735`. Agriculture is labor-intensive and a net exporter (`70` exported, `50` imported); manufacturing is capital-intensive, protected and a net importer (`100` exported, `150` imported); services is the largest sector and has no tariff.

<!-- tutorial: skip -->
```gams
Table SAM(ac,acp) 'Social Accounting Matrix (row receives, column pays)'
          agr   mfg   srv   lab   cap    tm    ty    hh   gov   inv   row
   agr     20    40    10                           100    10     5    70
   mfg     30   100    50                           200    30   120   100
   srv     20    60    80                           200    80    10    50
   lab     90   110   200
   cap     40   140   120
   tm       5    30
   ty                                               105
   hh                       400   300
   gov                                   35   105
   inv                                               95    20          20
   row     50   150    40 ;

row_tot(ac)  = sum(acp, SAM(ac,acp)) ;
col_tot(ac)  = sum(acp, SAM(acp,ac)) ;
sam_diff(ac) = row_tot(ac) - col_tot(ac) ;
abort$(smax(ac, abs(sam_diff(ac))) > 1e-9) 'SAM is not balanced', sam_diff ;
```

The `abort$` check stops the run immediately if any account's row total differs from its column total. An unbalanced SAM violates the budget identities of the model and cannot be reproduced in the base run.

---

## 3. Calibration from the SAM

Every share, tax rate, input-output coefficient and scale parameter is computed by the program from `SAM` and the chosen elasticities. No calibrated number is typed in by hand.

1. **Base prices.** Domestic prices (`W0`, `PD0`, `PE0`, `PX0`, `PVA0`, `PQ0`), world prices (`pwm`, `pwe`) and the exchange rate (`ER0`) are normalized to `1`. Domestic import prices include the base tariff: `PM0(i) = ER0 * pwm(i) * (1 + tm0(i))`, so `PM0` is `1.10` for `agr`, `1.20` for `mfg` and `1.00` for `srv`. Measuring imports `M0(i)` at world prices makes the trade balance and real GDP formulas direct.
2. **Base quantities and rates.** Sector output `X0(i)` is the sum of intermediate inputs and factor payments. Domestic sales are `D0(i) = (PX0(i)*X0(i) - PE0(i)*E0(i)) / PD0(i)`, and composite supply is `Q0(i) = (PD0(i)*D0(i) + PM0(i)*M0(i)) / PQ0(i)`. Tax rates come directly from the SAM: `tm0(i) = SAM('tm',i) / SAM('row',i)` and `ty0 = SAM('ty','hh') / YH0` (`0.15`).
3. **Elasticities.** All CES and CET elasticities are chosen different from `1` (`sigma_va`: `0.6, 0.8, 0.8`; `sigma_m` and `sigma_e`: `2.0, 2.5, 1.5`) so that the exponents `rho_va = (sigma_va - 1)/sigma_va`, `rho_m = (sigma_m - 1)/sigma_m` and `rho_e = (sigma_e + 1)/sigma_e` are nonzero and the base equilibrium can be checked exactly.
4. **Shares and scale parameters.** For each CES and CET function, the first-order condition at base prices and quantities gives the share parameter (`alpha_va`, `delta_m`, `delta_e`), and dividing the base quantity by the unscaled aggregate gives the scale parameter (`a_va`, `a_m`, `a_e`):

<!-- tutorial: skip -->
```gams
rho_m(i)   = (sigma_m(i) - 1) / sigma_m(i) ;
delta_m(i) = (PM0(i) * M0(i)**(1 - rho_m(i)))
           / (PM0(i) * M0(i)**(1 - rho_m(i)) + PD0(i) * D0(i)**(1 - rho_m(i))) ;
a_m(i)     = Q0(i) / (delta_m(i) * M0(i)**rho_m(i) + (1 - delta_m(i)) * D0(i)**rho_m(i))**(1 / rho_m(i)) ;
```

Household consumption shares `beta_c(i)` and investment shares `beta_inv(i)` are the base expenditure shares. The consumer price index weights `cwts(i)` equal `beta_c(i)`.

---

## 4. Equations and closure rules

The model is a square system of 59 equations in 59 unfixed variables, solved as a constrained nonlinear system (`CNS`).

### Production

At the top level, gross output `X(i)` uses value added `VA(i)` and intermediate inputs `io(j,i) * X(i)` in fixed (Leontief) proportions. Inside value added, firms combine labor and capital with a CES function. Zero profit fixes the output price `PX(i)` to unit cost:

<!-- tutorial: skip -->
```gams
eq_va_leontief(i) .. VA(i) =e= io_va(i) * X(i) ;
eq_va_ces(i) ..      VA(i) =e= a_va(i) * sum(f, alpha_va(f,i) * FD(f,i)**rho_va(i))**(1 / rho_va(i)) ;
eq_px(i) ..          PX(i) =e= PVA(i) * io_va(i) + sum(j, PQ(j) * io(j,i)) ;
```

### Factor demand

Cost minimization gives each sector's demand `FD(f,i)` for labor and capital as a function of value added and the ratio of value-added price `PVA(i)` to factor price `W(f)`:

<!-- tutorial: skip -->
```gams
eq_fac_dem(f,i) ..   FD(f,i) =e= VA(i) * (a_va(i)**(sigma_va(i) - 1))
                               * (alpha_va(f,i) * PVA(i) / W(f))**sigma_va(i) ;
```

### Armington imports

Domestic buyers treat imports `M(i)` and domestic goods `D(i)` as imperfect substitutes (Armington CES) combined into a composite good `Q(i)`. The domestic import price `PM(i)` converts the fixed world price `pwm(i)` through the exchange rate `ER` and adds the tariff `tm(i)`. Zero profit pins down the composite price `PQ(i)`:

<!-- tutorial: skip -->
```gams
eq_pm(i) ..          PM(i) =e= ER * pwm(i) * (1 + tm(i)) ;
eq_armington(i) ..   Q(i)  =e= a_m(i) * (delta_m(i) * M(i)**rho_m(i)
                                       + (1 - delta_m(i)) * D(i)**rho_m(i))**(1 / rho_m(i)) ;
eq_m_ratio(i) ..     M(i)  =e= D(i) * ((delta_m(i) / (1 - delta_m(i))) * (PD(i) / PM(i)))**sigma_m(i) ;
eq_pq(i) ..          PQ(i) * Q(i) =e= PD(i) * D(i) + PM(i) * M(i) ;
```

### Exports (CET)

Producers split gross output `X(i)` between domestic sales `D(i)` and exports `E(i)` along a constant elasticity of transformation (CET) frontier. When the export price `PE(i) = ER * pwe(i)` rises relative to `PD(i)`, output shifts toward exports:

<!-- tutorial: skip -->
```gams
eq_pe(i) ..          PE(i) =e= ER * pwe(i) ;
eq_cet(i) ..         X(i)  =e= a_e(i) * (delta_e(i) * E(i)**rho_e(i)
                                       + (1 - delta_e(i)) * D(i)**rho_e(i))**(1 / rho_e(i)) ;
eq_e_ratio(i) ..     E(i)  =e= D(i) * (((1 - delta_e(i)) / delta_e(i)) * (PE(i) / PD(i)))**sigma_e(i) ;
eq_px_rev(i) ..      PX(i) * X(i) =e= PD(i) * D(i) + PE(i) * E(i) ;
```

### Household

The household earns factor income `YH`, pays the income tax `ty * YH`, saves a fixed fraction `mps` of disposable income `YD` and allocates consumption spending `YD - SH` across commodities with fixed Cobb-Douglas budget shares `beta_c(i)`:

<!-- tutorial: skip -->
```gams
eq_yh ..             YH =e= sum(f, W(f) * FS(f)) ;
eq_yd ..             YD =e= (1 - ty) * YH ;
eq_sh ..             SH =e= mps * YD ;
eq_c(i) ..           PQ(i) * C(i) =e= beta_c(i) * (YD - SH) ;
```

### Government

Government revenue `YG` is tariff collections plus income tax. Government saving `SG` is revenue minus nominal spending on government consumption `G(i)`:

<!-- tutorial: skip -->
```gams
eq_yg ..             YG =e= sum(i, tm(i) * ER * pwm(i) * M(i)) + ty * YH ;
eq_sg ..             SG =e= YG - sum(i, PQ(i) * G(i)) ;
```

### Investment and savings

Total savings `S_TOT` sums household saving, government saving and foreign saving converted to domestic currency. Total investment `I_TOT` equals total savings plus the slack variable `WALRAS`, and is spent across sectors in fixed shares `beta_inv(i)`:

<!-- tutorial: skip -->
```gams
eq_stot ..           S_TOT =e= SH + SG + ER * FSAV ;
eq_si ..             I_TOT =e= S_TOT + WALRAS ;
eq_inv(i) ..         PQ(i) * INV(i) =e= beta_inv(i) * I_TOT ;
```

Adding `WALRAS` to `eq_si` keeps every economic equation in the model while making the square system nonsingular. By Walras' law, if all other markets and budget constraints hold, `WALRAS` must equal zero at every solution.

### Trade balance

In foreign currency, imports equal exports plus foreign saving:

<!-- tutorial: skip -->
```gams
eq_bop ..            sum(i, pwm(i) * M(i)) =e= sum(i, pwe(i) * E(i)) + FSAV ;
```

### Market clearing

Composite supply meets intermediate, household, government and investment demand; factor demand across sectors equals factor supply:

<!-- tutorial: skip -->
```gams
eq_mkt_q(i) ..       Q(i) =e= sum(j, io(i,j) * X(j)) + C(i) + G(i) + INV(i) ;
eq_mkt_f(f) ..       sum(i, FD(f,i)) =e= FS(f) ;
```

### Price index as numeraire

A general equilibrium model determines only relative prices. Fixing the consumer price index `CPI` anchors the price level:

<!-- tutorial: skip -->
```gams
eq_cpi ..            CPI =e= sum(i, cwts(i) * PQ(i)) ;
```

### Closure rules and why they matter

A closure rule chooses which macroeconomic variables are held fixed and which adjust to clear each balance. Four closures shape this model:

| Balance | Fixed (exogenous) | Adjusting (endogenous) | Economic meaning |
| --- | --- | --- | --- |
| Factor markets | Factor supplies `FS(f)` | Factor prices `W(f)` | Full employment; factors move freely across sectors |
| External balance | Foreign saving `FSAV` | Exchange rate `ER` | Foreign borrowing cannot expand to pay for extra imports; `ER` must depreciate so exports rise with imports |
| Savings-investment | Household saving rate `mps` | Investment `INV(i)` | Savings-driven (neoclassical) closure: any drop in savings crowds out investment |
| Government budget | Real spending `G(i)` and either `SG` (`tar_tax`) or `ty` (`tar_sav`) | Income tax rate `ty` (`tar_tax`) or government saving `SG` (`tar_sav`) | Decides whether taxpayers or investment absorb the lost tariff revenue |

Closures matter because they change the policy answer. In this model, keeping real government spending fixed while switching only the fiscal closure (`tar_tax` vs `tar_sav`) reverses the sign of household welfare and swings real investment by 20 percentage points.

---

## 5. Base run and verification checks

Before running any policy shock, the program checks three properties of a valid CGE model:

1. **SAM reproduction.** Solve with base tariffs and base closures (`Solve small_cge using cns ;`) and `abort$` if any base quantity, price or macro flow differs from the SAM by more than `1e-7`.
2. **Walras' law.** Check `abs(WALRAS.l) <= 1e-7`. Because `WALRAS` is a free variable in `eq_si`, a zero value confirms that all budget identities are consistent.
3. **Price homogeneity.** Double the numeraire (`CPI.fx = 2 * CPI0`) and solve again. Every price and nominal income must double (`hom_price_err <= 1e-6`), and every real quantity and `WALRAS` must stay unchanged (`hom_qty_err <= 1e-6`). If this fails, an equation contains a hidden money illusion (for example, a nominal variable fixed instead of a real one).

After the homogeneity test, the program resets `CPI.fx = CPI0` and restores the base starting values.

---

## 6. Policy scenarios in a loop

Both scenarios remove all import tariffs (`tm(i) = 0`), solved inside `Loop(scen, ...)`:

- **`tar_tax` (revenue-neutral replacement):** government saving stays fixed (`SG.fx = SG0`), and the household income tax rate `ty` is unfixed so it adjusts to replace the lost tariff revenue.
- **`tar_sav` (fiscal deficit adjustment):** the income tax rate stays fixed (`ty.fx = ty0`), and government saving `SG` is unfixed so it absorbs the revenue shortfall.

Each pass of the loop checks that the model solved (`modelStat = 16`) and that Walras' law holds (`abs(WALRAS.l) <= 1e-7`).

---

## 7. Results table and CSV output

For each scenario, the program records percentage changes relative to the base:

- **Real GDP** at base market prices: `sum(i, PQ0(i)*(C + G + INV) + PE0(i)*E - ER0*pwm(i)*M)`.
- **Welfare (equivalent variation, EV)** as a percentage of base household consumption. For Cobb-Douglas utility with shares `beta_c(i)`, the exact Hicksian equivalent variation divided by base consumption is `prod(i, (C.l(i) / C0(i))**beta_c(i)) - 1`.
- **Sector output (`out_*`), imports (`imp_*`), exports (`exp_*`)**, **factor prices (`w_lab`, `w_cap`)**, **exchange rate (`er`)**, **government revenue (`gov_rev`)** and **real investment (`real_inv`)**.

It also prints a small `fiscal` table with levels of government revenue, government saving and the income tax rate (`%`), displays everything with `Display`, and writes the percentage changes to `cge_results.csv` using `File` and `put`.

### Complete program (`small_cge.gms`)

Save the following model as `small_cge.gms`:

```gams
$title Small Open-Economy CGE Model

* 1. Sets
Sets
   ac      all SAM accounts
           / agr, mfg, srv, lab, cap, tm, ty, hh, gov, inv, row /
   i(ac)   sectors and commodities
           / agr, mfg, srv /
   f(ac)   production factors
           / lab, cap /
   scen    policy scenarios
           / tar_tax, tar_sav / ;

Alias (ac, acp), (i, j), (f, fp) ;

* 2. Social Accounting Matrix (invented round numbers, in currency units)
Table SAM(ac,acp) 'Social Accounting Matrix (row receives, column pays)'
          agr   mfg   srv   lab   cap    tm    ty    hh   gov   inv   row
   agr     20    40    10                           100    10     5    70
   mfg     30   100    50                           200    30   120   100
   srv     20    60    80                           200    80    10    50
   lab     90   110   200
   cap     40   140   120
   tm       5    30
   ty                                               105
   hh                       400   300
   gov                                   35   105
   inv                                               95    20          20
   row     50   150    40 ;

* Check SAM balance: row totals must equal column totals for every account
Parameters
   row_tot(ac)  SAM row totals
   col_tot(ac)  SAM column totals
   sam_diff(ac) row minus column total ;

row_tot(ac)  = sum(acp, SAM(ac,acp)) ;
col_tot(ac)  = sum(acp, SAM(acp,ac)) ;
sam_diff(ac) = row_tot(ac) - col_tot(ac) ;
abort$(smax(ac, abs(sam_diff(ac))) > 1e-9) 'SAM is not balanced', sam_diff ;

* 3. Elasticities (all different from 1 so CES and CET calibration is exact)
Parameters
   sigma_va(i)  elasticity of substitution between labor and capital
                / agr 0.6, mfg 0.8, srv 0.8 /
   sigma_m(i)   Armington elasticity of substitution (imports vs domestic)
                / agr 2.0, mfg 2.5, srv 1.5 /
   sigma_e(i)   CET elasticity of transformation (exports vs domestic)
                / agr 2.0, mfg 2.5, srv 1.5 / ;

* 4. Calibration from the SAM
Parameters
   FD0(f,i)      base factor demands
   FS0(f)        base factor endowments
   VA0(i)        base value added
   X0(i)         base domestic gross output
   M0(i)         base imports at world (CIF) price
   E0(i)         base exports
   D0(i)         base domestic sales of domestic output
   Q0(i)         base composite (Armington) supply
   C0(i)         base household consumption
   G0(i)         base government consumption
   INV0(i)       base investment demand
   tm0(i)        base ad-valorem import tariff rate
   tm(i)         active ad-valorem import tariff rate
   pwm(i)        world import price (foreign currency)
   pwe(i)        world export price (foreign currency)
   PM0(i)        base domestic import price (tariff-inclusive)
   PD0(i)        base domestic price
   PE0(i)        base domestic export price
   PX0(i)        base producer output price
   PVA0(i)       base value-added price
   PQ0(i)        base composite price
   W0(f)         base factor price
   io(j,i)       intermediate input-output coefficients
   io_va(i)      value-added share in gross output
   rho_va(i)     CES value-added exponent
   alpha_va(f,i) CES value-added share parameter
   a_va(i)       CES value-added scale parameter
   rho_m(i)      Armington CES exponent
   delta_m(i)    Armington import share parameter
   a_m(i)        Armington scale parameter
   rho_e(i)      CET exponent
   delta_e(i)    CET export share parameter
   a_e(i)        CET scale parameter
   beta_c(i)     household consumption budget share
   beta_inv(i)   investment expenditure share
   cwts(i)       consumer price index weights ;

Scalars
   ER0    base nominal exchange rate         / 1 /
   CPI0   base consumer price index          / 1 /
   YH0    base household factor income
   ty0    base household income tax rate
   YD0    base household disposable income
   SH0    base household saving
   mps    household marginal propensity to save
   YG0    base government revenue
   SG0    base government saving
   FSAV0  base foreign saving (foreign currency)
   STOT0  base total savings
   ITOT0  base total investment
   GDP0   base GDP at market prices
   CTOT0  base total household consumption ;

* Normalize base domestic and world prices to 1; PM0 includes the base tariff
W0(f)   = 1 ;
PD0(i)  = 1 ;
PE0(i)  = 1 ;
PX0(i)  = 1 ;
PVA0(i) = 1 ;
PQ0(i)  = 1 ;
pwm(i)  = 1 ;
pwe(i)  = 1 ;

* Base quantities and tax rates read directly from the SAM
FD0(f,i) = SAM(f,i) / W0(f) ;
FS0(f)   = sum(i, FD0(f,i)) ;
VA0(i)   = sum(f, SAM(f,i)) / PVA0(i) ;
X0(i)    = (sum(j, SAM(j,i)) + sum(f, SAM(f,i))) / PX0(i) ;
M0(i)    = SAM('row',i) / (ER0 * pwm(i)) ;
tm0(i)   = SAM('tm',i) / SAM('row',i) ;
tm(i)    = tm0(i) ;
PM0(i)   = ER0 * pwm(i) * (1 + tm0(i)) ;
E0(i)    = SAM(i,'row') / PE0(i) ;
D0(i)    = (PX0(i)*X0(i) - PE0(i)*E0(i)) / PD0(i) ;
Q0(i)    = (PD0(i)*D0(i) + PM0(i)*M0(i)) / PQ0(i) ;
C0(i)    = SAM(i,'hh') / PQ0(i) ;
G0(i)    = SAM(i,'gov') / PQ0(i) ;
INV0(i)  = SAM(i,'inv') / PQ0(i) ;

YH0      = sum(f, SAM('hh',f)) ;
ty0      = SAM('ty','hh') / YH0 ;
YD0      = (1 - ty0) * YH0 ;
SH0      = SAM('inv','hh') ;
mps      = SH0 / YD0 ;
CTOT0    = sum(i, PQ0(i)*C0(i)) ;
YG0      = SAM('gov','tm') + SAM('gov','ty') ;
SG0      = SAM('inv','gov') ;
FSAV0    = SAM('inv','row') / ER0 ;
STOT0    = SH0 + SG0 + ER0 * FSAV0 ;
ITOT0    = sum(i, PQ0(i)*INV0(i)) ;
GDP0     = sum(i, PQ0(i)*(C0(i) + G0(i) + INV0(i)) + PE0(i)*E0(i) - ER0*pwm(i)*M0(i)) ;

* Technology, trade and demand share/scale parameters
io(j,i)       = (SAM(j,i) / PQ0(j)) / X0(i) ;
io_va(i)      = VA0(i) / X0(i) ;

rho_va(i)     = (sigma_va(i) - 1) / sigma_va(i) ;
alpha_va(f,i) = (W0(f) * FD0(f,i)**(1 - rho_va(i)))
              / sum(fp, W0(fp) * FD0(fp,i)**(1 - rho_va(i))) ;
a_va(i)       = VA0(i) / sum(f, alpha_va(f,i) * FD0(f,i)**rho_va(i))**(1 / rho_va(i)) ;

rho_m(i)      = (sigma_m(i) - 1) / sigma_m(i) ;
delta_m(i)    = (PM0(i) * M0(i)**(1 - rho_m(i)))
              / (PM0(i) * M0(i)**(1 - rho_m(i)) + PD0(i) * D0(i)**(1 - rho_m(i))) ;
a_m(i)        = Q0(i) / (delta_m(i) * M0(i)**rho_m(i) + (1 - delta_m(i)) * D0(i)**rho_m(i))**(1 / rho_m(i)) ;

rho_e(i)      = (sigma_e(i) + 1) / sigma_e(i) ;
delta_e(i)    = (PE0(i) * E0(i)**(1 - rho_e(i)))
              / (PE0(i) * E0(i)**(1 - rho_e(i)) + PD0(i) * D0(i)**(1 - rho_e(i))) ;
a_e(i)        = X0(i) / (delta_e(i) * E0(i)**rho_e(i) + (1 - delta_e(i)) * D0(i)**rho_e(i))**(1 / rho_e(i)) ;

beta_c(i)     = (PQ0(i) * C0(i)) / CTOT0 ;
beta_inv(i)   = (PQ0(i) * INV0(i)) / ITOT0 ;
cwts(i)       = beta_c(i) ;

* 5. Variables
Variables
   X(i)     domestic gross output
   VA(i)    value added
   FD(f,i)  factor demand
   D(i)     domestic sales of domestic output
   M(i)     imports (world-price volume)
   E(i)     exports
   Q(i)     composite supply
   C(i)     household consumption
   G(i)     government consumption
   INV(i)   investment demand
   PX(i)    producer output price
   PVA(i)   value-added price
   PD(i)    domestic good price
   PM(i)    domestic import price (tariff-inclusive)
   PE(i)    domestic export price
   PQ(i)    composite good price
   W(f)     factor rental price
   FS(f)    factor supply
   ER       nominal exchange rate
   CPI      consumer price index (numeraire)
   YH       household factor income
   YD       household disposable income
   SH       household saving
   YG       government revenue
   SG       government saving
   ty       household income tax rate
   FSAV     foreign saving (foreign currency)
   S_TOT    total nominal savings
   I_TOT    total nominal investment
   WALRAS   Walras law check variable (must be zero) ;

* 6. Equations
Equations
   eq_va_leontief(i)  Leontief value-added share
   eq_va_ces(i)       CES value-added production function
   eq_px(i)           zero-profit output price
   eq_fac_dem(f,i)    CES factor demand
   eq_pm(i)           domestic import price with tariff
   eq_armington(i)    Armington CES composite supply
   eq_m_ratio(i)      optimal import-to-domestic ratio
   eq_pq(i)           composite supply zero profit
   eq_pe(i)           domestic export price
   eq_cet(i)          CET export-domestic transformation
   eq_e_ratio(i)      optimal export-to-domestic ratio
   eq_px_rev(i)       producer revenue identity
   eq_yh              household factor income
   eq_yd              household disposable income
   eq_sh              household saving
   eq_c(i)            household Cobb-Douglas consumption
   eq_yg              government revenue
   eq_sg              government saving
   eq_stot            total savings
   eq_si              savings-investment balance with Walras check
   eq_inv(i)          investment demand by sector
   eq_bop             balance of payments (trade balance)
   eq_mkt_q(i)        composite commodity market clearing
   eq_mkt_f(f)        factor market clearing
   eq_cpi             consumer price index (numeraire) ;

* Production
eq_va_leontief(i) .. VA(i) =e= io_va(i) * X(i) ;
eq_va_ces(i) ..      VA(i) =e= a_va(i) * sum(f, alpha_va(f,i) * FD(f,i)**rho_va(i))**(1 / rho_va(i)) ;
eq_px(i) ..          PX(i) =e= PVA(i) * io_va(i) + sum(j, PQ(j) * io(j,i)) ;

* Factor demand
eq_fac_dem(f,i) ..   FD(f,i) =e= VA(i) * (a_va(i)**(sigma_va(i) - 1))
                               * (alpha_va(f,i) * PVA(i) / W(f))**sigma_va(i) ;

* Armington imports
eq_pm(i) ..          PM(i) =e= ER * pwm(i) * (1 + tm(i)) ;
eq_armington(i) ..   Q(i)  =e= a_m(i) * (delta_m(i) * M(i)**rho_m(i)
                                       + (1 - delta_m(i)) * D(i)**rho_m(i))**(1 / rho_m(i)) ;
eq_m_ratio(i) ..     M(i)  =e= D(i) * ((delta_m(i) / (1 - delta_m(i))) * (PD(i) / PM(i)))**sigma_m(i) ;
eq_pq(i) ..          PQ(i) * Q(i) =e= PD(i) * D(i) + PM(i) * M(i) ;

* Exports (CET)
eq_pe(i) ..          PE(i) =e= ER * pwe(i) ;
eq_cet(i) ..         X(i)  =e= a_e(i) * (delta_e(i) * E(i)**rho_e(i)
                                       + (1 - delta_e(i)) * D(i)**rho_e(i))**(1 / rho_e(i)) ;
eq_e_ratio(i) ..     E(i)  =e= D(i) * (((1 - delta_e(i)) / delta_e(i)) * (PE(i) / PD(i)))**sigma_e(i) ;
eq_px_rev(i) ..      PX(i) * X(i) =e= PD(i) * D(i) + PE(i) * E(i) ;

* Household
eq_yh ..             YH =e= sum(f, W(f) * FS(f)) ;
eq_yd ..             YD =e= (1 - ty) * YH ;
eq_sh ..             SH =e= mps * YD ;
eq_c(i) ..           PQ(i) * C(i) =e= beta_c(i) * (YD - SH) ;

* Government
eq_yg ..             YG =e= sum(i, tm(i) * ER * pwm(i) * M(i)) + ty * YH ;
eq_sg ..             SG =e= YG - sum(i, PQ(i) * G(i)) ;

* Investment and savings
eq_stot ..           S_TOT =e= SH + SG + ER * FSAV ;
eq_si ..             I_TOT =e= S_TOT + WALRAS ;
eq_inv(i) ..         PQ(i) * INV(i) =e= beta_inv(i) * I_TOT ;

* Trade balance
eq_bop ..            sum(i, pwm(i) * M(i)) =e= sum(i, pwe(i) * E(i)) + FSAV ;

* Market clearing
eq_mkt_q(i) ..       Q(i) =e= sum(j, io(i,j) * X(j)) + C(i) + G(i) + INV(i) ;
eq_mkt_f(f) ..       sum(i, FD(f,i)) =e= FS(f) ;

* Price index as numeraire
eq_cpi ..            CPI =e= sum(i, cwts(i) * PQ(i)) ;

Model small_cge / all / ;

* 7. Starting values, bounds and closure rules
X.l(i)    = X0(i) ;     X.lo(i)    = 1e-6 ;
VA.l(i)   = VA0(i) ;    VA.lo(i)   = 1e-6 ;
FD.l(f,i) = FD0(f,i) ;  FD.lo(f,i) = 1e-6 ;
D.l(i)    = D0(i) ;     D.lo(i)    = 1e-6 ;
M.l(i)    = M0(i) ;     M.lo(i)    = 1e-6 ;
E.l(i)    = E0(i) ;     E.lo(i)    = 1e-6 ;
Q.l(i)    = Q0(i) ;     Q.lo(i)    = 1e-6 ;
C.l(i)    = C0(i) ;     C.lo(i)    = 1e-6 ;
INV.l(i)  = INV0(i) ;   INV.lo(i)  = 1e-6 ;
PX.l(i)   = PX0(i) ;    PX.lo(i)   = 1e-6 ;
PVA.l(i)  = PVA0(i) ;   PVA.lo(i)  = 1e-6 ;
PD.l(i)   = PD0(i) ;    PD.lo(i)   = 1e-6 ;
PM.l(i)   = PM0(i) ;    PM.lo(i)   = 1e-6 ;
PE.l(i)   = PE0(i) ;    PE.lo(i)   = 1e-6 ;
PQ.l(i)   = PQ0(i) ;    PQ.lo(i)   = 1e-6 ;
W.l(f)    = W0(f) ;     W.lo(f)    = 1e-6 ;
ER.l      = ER0 ;       ER.lo      = 1e-6 ;
YH.l      = YH0 ;
YD.l      = YD0 ;
SH.l      = SH0 ;
YG.l      = YG0 ;
SG.l      = SG0 ;
S_TOT.l   = STOT0 ;
I_TOT.l   = ITOT0 ;
WALRAS.l  = 0 ;

* Base closures: fixed factor endowments, real gov spending, foreign saving, tax rate, CPI
FS.fx(f)  = FS0(f) ;
G.fx(i)   = G0(i) ;
FSAV.fx   = FSAV0 ;
ty.fx     = ty0 ;
CPI.fx    = CPI0 ;

* 8. Base run and verification checks
Solve small_cge using cns ;
abort$(small_cge.modelStat <> 16) 'Base run did not solve', small_cge.modelStat ;

Scalars base_err, walras_base, hom_price_err, hom_qty_err ;
base_err = max(
   smax(i, abs(X.l(i) - X0(i))),
   smax(i, abs(VA.l(i) - VA0(i))),
   smax((f,i), abs(FD.l(f,i) - FD0(f,i))),
   smax(i, abs(D.l(i) - D0(i))),
   smax(i, abs(M.l(i) - M0(i))),
   smax(i, abs(E.l(i) - E0(i))),
   smax(i, abs(Q.l(i) - Q0(i))),
   smax(i, abs(C.l(i) - C0(i))),
   smax(i, abs(INV.l(i) - INV0(i))),
   smax(i, abs(PX.l(i) - PX0(i))),
   smax(i, abs(PQ.l(i) - PQ0(i))),
   smax(f, abs(W.l(f) - W0(f))),
   abs(ER.l - ER0),
   abs(YH.l - YH0),
   abs(YG.l - YG0),
   abs(SG.l - SG0)
) ;
walras_base = abs(WALRAS.l) ;
abort$(base_err > 1e-7) 'Base run failed to reproduce SAM', base_err ;
abort$(walras_base > 1e-7) 'Walras law failed in base run', walras_base ;

* Homogeneity test: double the numeraire; all prices double, quantities stay unchanged
CPI.fx = 2 * CPI0 ;
Solve small_cge using cns ;
abort$(small_cge.modelStat <> 16) 'Homogeneity run did not solve', small_cge.modelStat ;

hom_price_err = max(
   smax(i, abs(PQ.l(i)  - 2*PQ0(i))),
   smax(i, abs(PX.l(i)  - 2*PX0(i))),
   smax(i, abs(PVA.l(i) - 2*PVA0(i))),
   smax(i, abs(PD.l(i)  - 2*PD0(i))),
   smax(i, abs(PM.l(i)  - 2*PM0(i))),
   smax(i, abs(PE.l(i)  - 2*PE0(i))),
   smax(f, abs(W.l(f)   - 2*W0(f))),
   abs(ER.l - 2*ER0),
   abs(YH.l - 2*YH0),
   abs(YG.l - 2*YG0),
   abs(SG.l - 2*SG0)
) ;
hom_qty_err = max(
   smax(i, abs(X.l(i)   - X0(i))),
   smax(i, abs(VA.l(i)  - VA0(i))),
   smax((f,i), abs(FD.l(f,i) - FD0(f,i))),
   smax(i, abs(D.l(i)   - D0(i))),
   smax(i, abs(M.l(i)   - M0(i))),
   smax(i, abs(E.l(i)   - E0(i))),
   smax(i, abs(Q.l(i)   - Q0(i))),
   smax(i, abs(C.l(i)   - C0(i))),
   smax(i, abs(INV.l(i) - INV0(i))),
   abs(WALRAS.l)
) ;
abort$(hom_price_err > 1e-6) 'Price homogeneity check failed', hom_price_err ;
abort$(hom_qty_err   > 1e-6) 'Quantity homogeneity check failed', hom_qty_err ;

* Restore base numeraire and starting values before policy runs
CPI.fx   = CPI0 ;
X.l(i)   = X0(i) ;   VA.l(i)  = VA0(i) ;  FD.l(f,i) = FD0(f,i) ;
D.l(i)   = D0(i) ;   M.l(i)   = M0(i) ;   E.l(i)    = E0(i) ;
Q.l(i)   = Q0(i) ;   C.l(i)   = C0(i) ;   INV.l(i)  = INV0(i) ;
PX.l(i)  = PX0(i) ;  PVA.l(i) = PVA0(i) ; PD.l(i)   = PD0(i) ;
PM.l(i)  = PM0(i) ;  PE.l(i)  = PE0(i) ;  PQ.l(i)   = PQ0(i) ;
W.l(f)   = W0(f) ;   ER.l     = ER0 ;     YH.l      = YH0 ;
YD.l     = YD0 ;     SH.l     = SH0 ;     YG.l      = YG0 ;
SG.l     = SG0 ;     S_TOT.l  = STOT0 ;   I_TOT.l   = ITOT0 ;
WALRAS.l = 0 ;

* 9. Policy scenarios in a loop
Set item reporting rows
   / real_gdp, welfare_ev,
     out_agr, out_mfg, out_srv,
     imp_agr, imp_mfg, imp_srv,
     exp_agr, exp_mfg, exp_srv,
     w_lab, w_cap, er,
     gov_rev, real_inv / ;

Set fcol fiscal summary columns
   / gov_rev, gov_sav, ty_pct / ;

Parameter
   results(item,scen)  percentage changes to base
   fiscal(scen,fcol)   government budget levels in each scenario
   walras_chk(scen)    Walras law residual in each scenario ;

Scalars rgdp, ev_pct, rinv, rinv0 ;
rinv0 = sum(i, PQ0(i) * INV0(i)) ;

Loop(scen,
   tm(i) = 0 ;
   if(sameas(scen, 'tar_tax'),
      ty.lo = 0 ; ty.up = 0.9 ;
      SG.fx = SG0 ;
   else
      SG.lo = -inf ; SG.up = inf ;
      ty.fx = ty0 ;
   ) ;

   Solve small_cge using cns ;
   abort$(small_cge.modelStat <> 16) 'Scenario did not solve', small_cge.modelStat ;
   abort$(abs(WALRAS.l) > 1e-7) 'Walras law failed in scenario', WALRAS.l ;

   rgdp   = sum(i, PQ0(i)*(C.l(i) + G.l(i) + INV.l(i)) + PE0(i)*E.l(i) - ER0*pwm(i)*M.l(i)) ;
   ev_pct = 100 * (prod(i, (C.l(i) / C0(i))**beta_c(i)) - 1) ;
   rinv   = sum(i, PQ0(i) * INV.l(i)) ;

   results('real_gdp',   scen) = 100 * (rgdp / GDP0 - 1) ;
   results('welfare_ev', scen) = ev_pct ;
   results('out_agr',    scen) = 100 * (X.l('agr') / X0('agr') - 1) ;
   results('out_mfg',    scen) = 100 * (X.l('mfg') / X0('mfg') - 1) ;
   results('out_srv',    scen) = 100 * (X.l('srv') / X0('srv') - 1) ;
   results('imp_agr',    scen) = 100 * (M.l('agr') / M0('agr') - 1) ;
   results('imp_mfg',    scen) = 100 * (M.l('mfg') / M0('mfg') - 1) ;
   results('imp_srv',    scen) = 100 * (M.l('srv') / M0('srv') - 1) ;
   results('exp_agr',    scen) = 100 * (E.l('agr') / E0('agr') - 1) ;
   results('exp_mfg',    scen) = 100 * (E.l('mfg') / E0('mfg') - 1) ;
   results('exp_srv',    scen) = 100 * (E.l('srv') / E0('srv') - 1) ;
   results('w_lab',      scen) = 100 * (W.l('lab') / W0('lab') - 1) ;
   results('w_cap',      scen) = 100 * (W.l('cap') / W0('cap') - 1) ;
   results('er',         scen) = 100 * (ER.l / ER0 - 1) ;
   results('gov_rev',    scen) = 100 * (YG.l / YG0 - 1) ;
   results('real_inv',   scen) = 100 * (rinv / rinv0 - 1) ;

   fiscal(scen, 'gov_rev') = YG.l ;
   fiscal(scen, 'gov_sav') = SG.l ;
   fiscal(scen, 'ty_pct')  = 100 * ty.l ;
   walras_chk(scen)        = abs(WALRAS.l) ;
) ;

option results:4, fiscal:4 ;
Display base_err, walras_base, hom_price_err, hom_qty_err, results, fiscal, walras_chk ;

File csv / 'cge_results.csv' / ;
csv.pc = 5 ;
csv.nd = 6 ;
put csv 'indicator', 'tar_tax', 'tar_sav' / ;
Loop(item,
   put csv item.tl, results(item,'tar_tax'), results(item,'tar_sav') / ;
) ;
putclose csv ;
```

Run it from the folder containing `small_cge.gms`:

```bash
opengams run small_cge.gms
```

At the end of the listing, `Display` prints the results tables (and writes `cge_results.csv` to the same folder):

```text
               tar_tax     tar_sav

real_gdp        0.4609      0.3624
welfare_ev     -0.3934      4.9245
out_agr         5.7418      6.9678
out_mfg        -2.5175     -5.4181
out_srv        -0.3693      1.3902
imp_agr         1.9274      4.5463
imp_mfg        20.4934     17.4518
imp_srv        -8.5653     -6.5233
exp_agr        17.1482     17.8161
exp_mfg        12.9469      9.2959
exp_srv         6.6541      8.1487
w_lab           5.4786      5.9868
w_cap           4.0872      3.3872
er              8.5111      8.2869
gov_rev         1.2837    -21.3455
real_inv        3.7920    -16.4573
```

```text
            gov_rev     gov_sav      ty_pct

tar_tax    141.7972     20.0000     19.3138
tar_sav    110.1163    -11.6958     15.0000
```

Without optional packages, OpenGAMS solves `small_cge` with its built-in `mcp` solver; with `opengams[all]` or `opengams[ipopt]`, it uses IPOPT. Both produce the same numbers to six decimal places.

---

## 8. How to read the results

### Economic mechanism

- **Imports and the exchange rate.** Removing the `20%` manufacturing tariff cuts the domestic price of imported manufactures, so `imp_mfg` jumps (`+20.49%` in `tar_tax`, `+17.45%` in `tar_sav`). Because foreign saving `FSAV` is fixed, the extra imports must be paid for by higher exports: the exchange rate depreciates (`+8.51%` and `+8.29%`), raising export prices in domestic currency and lifting exports across all three sectors. Services had no tariff (`0%`), so depreciation makes imported services more expensive and `imp_srv` falls (`-8.57%` and `-6.52%`).
- **Sector output and factor prices.** Manufacturing loses its protection and contracts (`-2.52%` and `-5.42%`), releasing capital and labor. Agriculture — which is labor-intensive and export-oriented — expands (`+5.74%` and `+6.97%`). Both factor prices rise relative to the CPI because eliminating tariffs lowers the consumer price of imported goods (`PQ('mfg')` falls from `1.000` to `0.967` in `tar_tax` and `0.966` in `tar_sav`). Wages (`+5.48%` and `+5.99%`) rise more than capital rentals (`+4.09%` and `+3.39%`) because the expanding sector is labor-intensive and the contracting sector is capital-intensive.
- **Real GDP.** Removing tariff distortions raises real GDP in both scenarios (`+0.46%` in `tar_tax`, `+0.36%` in `tar_sav`).
- **Why welfare (EV) and investment move in opposite directions across closures.** Equivalent variation measures only current household consumption, not investment.
  - In **`tar_tax`**, the income tax rate rises from `15.00%` to `19.31%` to keep government saving fixed at `20.00` and pay for fixed real government consumption (which is mostly services, whose composite price rises to `1.035`). Nominal government revenue rises `+1.28%` (`141.80`). Because investment consists largely of manufacturing (`120` of `135`), cheaper manufacturing goods allow roughly constant nominal savings to buy `+3.79%` more real investment. That shift of real resources into investment leaves current household consumption slightly lower (`welfare_ev = -0.39%`) even though real GDP rises.
  - In **`tar_sav`**, the income tax rate stays at `15.00%`, government revenue falls `-21.35%` (to `110.12`) and government saving drops from `+20.00` to `-11.70` (a budget deficit). Under the savings-driven closure, lower total saving cuts real investment by `-16.46%` (hitting manufacturing even harder: `-5.42%`). Households keep the tax cut and spend it on current consumption, pushing `welfare_ev` up to `+4.92%`.

### What the model cannot say

- **No future cost of lower investment.** Because the model is static, investment counts as final demand today but does not add to future capital stock or future household utility. The `+4.92%` EV gain in `tar_sav` is largely bought by cutting real investment by `16.46%`; it does not mean a permanent deficit raises long-run welfare.
- **No transition costs or unemployment.** Labor and capital reallocate across sectors without adjustment costs, unemployment spells or regional frictions.
- **No distributional effects across households.** One representative household owns all labor and capital, so the model cannot show how tariff removal affects poorer versus richer households.
- **No economies of scale or productivity gains.** Competition, technology spillovers and changes in world prices (terms of trade) are outside this small-open-economy framework.

---

## 9. How to use your own SAM, and common errors

### Replacing the SAM

To run the model on your own country or dataset, change these parts of `small_cge.gms`:

1. **Sets (`ac`, `i`, `f`)**: replace `agr, mfg, srv` with your sector names and `lab, cap` with your factor names (for example, `skilled`, `unskilled`, `cap`, `land`). Keep the macro account labels (`tm`, `ty`, `hh`, `gov`, `inv`, `row`), or update their names consistently wherever they appear in calibration.
2. **Table `SAM(ac,acp)`**: paste your balanced SAM in the same layout (rows receive, columns pay). Keep the units readable (for example, millions or billions of currency units rather than raw single units) so prices and quantities stay within a few orders of magnitude.
3. **Elasticities (`sigma_va`, `sigma_m`, `sigma_e`)**: supply one positive value different from `1` for every sector in `i`.
4. **Reporting rows (`Set item` and the assignments in `Loop(scen, ...)`)**: update the `out_*`, `imp_*`, `exp_*` and `w_*` labels to match your sector and factor names.

If your SAM has sectors with **zero imports** (`SAM('row',i) = 0`) or **zero exports** (`SAM(i,'row') = 0`), do not compute `tm0(i)`, Armington (`eq_armington`, `eq_m_ratio`) or CET (`eq_cet`, `eq_e_ratio`) for those sectors without guarding them with `$(M0(i) > 0)` and `$(E0(i) > 0)`; otherwise `Q(i) = D(i)` and `X(i) = D(i)` directly.

### Common errors and what to do

| Error or symptom | Cause | What to do |
| --- | --- | --- |
| `SAM is not balanced` (`abort$`) | A row sum does not match its column sum in `SAM` | Look at `sam_diff` in the listing to see which account is off; fix the table or balance the SAM before running |
| Division by zero during calibration (`EvaluationError`) | An elasticity equals `1` (`rho = 0`), a sector has zero imports or exports, or a sector has zero output | Use elasticities different from `1` (e.g. `0.8` or `1.5`), and guard zero-trade sectors with `$(M0(i) > 0)` / `$(E0(i) > 0)` |
| `Base run failed to reproduce SAM` | A calibration formula does not match the corresponding equation, or a tax/transfer cell in the SAM was left out of an income equation | Check which variable differs in the listing (`X.l` vs `X0`, `YG.l` vs `YG0`) and compare its equation with the calibration formula |
| `Walras law failed` (`WALRAS.l` far from zero) | A flow in the SAM is missing from one agent's budget constraint or counted twice | Sum the household, government, investment and trade-balance equations on paper; every tax, transfer and factor payment must appear once as an income and once as an outlay |
| `Price homogeneity check failed` | A nominal variable was fixed (`SG.fx` in a test that scales `CPI`) or a constant number appears in a price equation | Check that every fixed quantity is real and every fixed external flow (`FSAV`) is multiplied by `ER` |
| Model not square (`CNS` error) | Too many or too few variables fixed with `.fx` | Count fixed variables: in a closure switch, every variable you fix (`.fx`) must be paired with one you free (`.lo = -inf; .up = inf;`) |
| `Model did not solve` (`modelStat <> 16`) | Starting values too far from the solution, a variable hit `0` inside a fractional power, or a very large shock | Keep positive lower bounds (`1e-6`), scale SAM numbers to hundreds or thousands, or install IPOPT (`pip install "opengams[ipopt]"`) for larger models |

---

Back to the [tutorials overview](README.md).
