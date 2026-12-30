$title Saved points, warm starts, option statements and model attributes
Set i /1*4/; Variable x(i), z; Equation e(i), o; e(i).. x(i) + x(i++1) =g= ord(i); o.. z =e= sum(i, ord(i)*x(i)); x.lo(i) = 0;
Model m 'four rows' /all/; option savepoint = 1; solve m using lp min z; display x.l, e.m; option savepoint = 0;
Parameter keep(i); keep(i) = x.l(i); x.l(i) = 0; e.m(i) = 0; z.l = 0; execute_loadpoint 'm_p.gdx'; display x.l, e.m, z.l;
abort$sum(i, abs(keep(i) - x.l(i))) 'point';
m.optfile = 0; m.reslim = 30; m.iterlim = 500; option limrow = 5, limcol = 5; option solprint = on, sysout = off; option lp = highs; solve m using lp min z;
option lp = default; Parameter att(*); att('eq') = m.numequ; att('var') = m.numvar; att('nz') = m.numnz; att('inf') = m.numinfes; att('sum') = m.suminfes; att('obj') = m.objval; att('ms') = m.modelstat; att('ss') = m.solvestat; att('line') = m.line; att('num') = m.number;
display att; Parameter sl(i,*); sl(i,'slack') = e.slack(i); sl(i,'lo') = e.slacklo(i); sl(i,'up') = e.slackup(i); sl(i,'range') = x.range(i); sl(i,'inf') = x.infeas(i); display sl;
x.scale(i) = 10; m.scaleopt = 1; solve m using lp min z; display z.l, x.scale; x.l(i) = uniform(0,1); display x.l; option clear = x; display x.l, x.lo, x.up;
