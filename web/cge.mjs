// Calibrated Cobb-Douglas unit costs. Labour is mobile and its wage is
// the numeraire. Each household owns 0.7 labour units per domestic sector,
// spending equally on domestic goods. Producers buy 20% from the previous
// sector and 10% from the next region. The reverse links clear goods markets.
// Summing sales gives total labour demand equal to supply (Walras' law).
export function cge(sectors, regions) {
  if (![sectors,regions].every(n => Number.isSafeInteger(n) && n >= 2))
    throw RangeError('At least two sectors and two regions required');
  return `sets i /s1*s${sectors}/, r /r1*r${regions}/;
parameter productivity(i,r);
productivity(i,r) = 1 + 0.04 * ord(i)/card(i) * ord(r)/card(r);
positive variables p(i,r), q(i,r);
p.lo(i,r)=0.01;
p.l(i,r)=1;
q.l(i,r)=1;
equations cost(i,r), market(i,r);
cost(i,r).. p(i,r)*productivity(i,r) =e= p(i--1,r)**0.2 * p(i,r++1)**0.1;
market(i,r).. p(i,r)*q(i,r) =e= 0.7 + 0.2*p(i++1,r)*q(i++1,r)
    + 0.1*p(i,r--1)*q(i,r--1);
model trade /all/;
solve trade using cns;`;
}

// Multi-year recursive-dynamic Cobb-Douglas CGE/CNS model with a shockable
// productivity growth multiplier (tfp_shock). Each period solves 2*sectors*regions
// nonlinear equilibrium equations and records aggregate output and price index.
export function dynamicCge(sectors, regions, years) {
  if (![sectors,regions,years].every(n => Number.isSafeInteger(n) && n >= 2))
    throw RangeError('At least two sectors, two regions, and two years required');
  return `sets i /s1*s${sectors}/, r /r1*r${regions}/, t /y1*y${years}/;
scalar tfp_shock /1.0/;
scalar annual_growth /0.02/;
parameter base_prod(i,r), prod(i,r), real_out(t), price_idx(t);
base_prod(i,r) = 1 + 0.04 * ord(i)/card(i) * ord(r)/card(r);
positive variables p(i,r), q(i,r);
p.lo(i,r) = 0.01;
p.l(i,r) = 1;
q.l(i,r) = 1;
equations cost(i,r), market(i,r);
cost(i,r).. p(i,r)*prod(i,r) =e= p(i--1,r)**0.2 * p(i,r++1)**0.1;
market(i,r).. p(i,r)*q(i,r) =e= 0.7 + 0.2*p(i++1,r)*q(i++1,r)
    + 0.1*p(i,r--1)*q(i,r--1);
model trade_dyn /all/;
loop(t,
  prod(i,r) = base_prod(i,r) * tfp_shock * power(1 + annual_growth, ord(t) - 1);
  solve trade_dyn using cns;
  real_out(t) = sum((i,r), q.l(i,r));
  price_idx(t) = sum((i,r), p.l(i,r)) / (card(i) * card(r));
);
display real_out, price_idx;`;
}
