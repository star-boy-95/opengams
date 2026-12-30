$title Scenario runs with bound changes, holdfixed and saved results
Sets p /p1*p4/, m machines /m1,m2,m3/, scen / base, 'high demand', breakdown, both, impossible /;
Table t(p,m) hours
      m1  m2  m3
 p1   1   2
 p2   3       1
 p3       1   2
 p4   2   2   2 ;
Parameter price(p) /p1 9, p2 12, p3 8, p4 16/, avail(m) /m1 100, m2 80, m3 90/, dem(p) /p1 20, p2 30, p3 40, p4 25/;
Table chg(scen,*) 'changes'
               demand  m1   m2   m3   min
 base            1     1    1    1
 'high demand'   1.5   1    1    1
 breakdown       1     .5   1    1
 both            1.5   .5   1    1
 impossible      1     1    1    .1   20  ;
Variables x(p), profit; Positive Variable x;
Equations hrs(m), sell(p), obj;
hrs(m).. sum(p, t(p,m)*x(p)) =l= avail(m);
sell(p).. x(p) =l= dem(p);
obj.. profit =e= sum(p, price(p)*x(p));
Model plan 'production plan' /all/;
Parameter res(scen,*,*), av0(m), d0(p); av0(m) = avail(m); d0(p) = dem(p);
Scalar nfail /0/;
loop(scen,
   avail(m) = av0(m)*chg(scen,m); dem(p) = d0(p)*chg(scen,'demand');
   x.lo(p) = chg(scen,'min');
   x.fx('p2')$sameas(scen,'both') = 10;
   plan.holdfixed = 1;
   solve plan using lp maximizing profit;
   if(plan.modelstat = %modelStat.optimal%,
      res(scen,p,'x') = x.l(p); res(scen,m,'dual') = hrs.m(m); res(scen,'total','profit') = profit.l;
      res(scen,p,'rc') = x.m(p);
   elseif plan.modelstat = %modelStat.infeasible%,
      nfail = nfail + 1; res(scen,'total','profit') = na;
   else
      abort 'unexpected status', plan.modelstat;
   );
   res(scen,'total','n') = plan.numvar;
   x.lo(p) = 0; x.up(p) = inf;
);
display res, nfail;
Parameter dev(scen); dev(scen) = res(scen,'total','profit') - res('base','total','profit'); display dev;
dev(scen)$(dev(scen) = na) = -999; display dev;
Alias (scen,s2); Set worst(scen); worst(scen)$(dev(scen) = smin(s2, dev(s2))) = yes; display worst;
