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
