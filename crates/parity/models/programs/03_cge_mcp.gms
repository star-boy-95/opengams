$title The same kind of economy as a mixed complementarity problem
Sets s sectors /agr,mfg,srv/, g(s) 'goods', fa /L,K/;
g(s) = yes;
Parameters
  cons(s) /agr 30, mfg 50, srv 70/
  theta(fa,s) / L.(agr,srv) 0.7, L.mfg 0.4, K.(agr,srv) 0.3, K.mfg 0.6 /
  E(fa), tariff /0/, sigma /0.8/;
E(fa) = sum(s, theta(fa,s)*cons(s));
Positive Variables X(s) activity, PC(s) price, W(fa) wage, RA income;
Equations zpf(s), mkt(s), fac(fa), inc;
zpf(s)..  prod(fa, W(fa)**theta(fa,s))*(1 + tariff$sameas(s,'mfg')) =g= PC(s);
mkt(s)..  X(s)*cons(s) =g= cons(s)*(RA/sum(g, cons(g)))*(sum(g, cons(g)/sum(s.local, cons(s))*PC(g)**(1-sigma))**(1/(1-sigma)))**(sigma-1)*PC(s)**(-sigma);
fac(fa).. E(fa) =g= sum(s, theta(fa,s)*X(s)*cons(s)*prod(fa.local, W(fa)**theta(fa,s))/W(fa));
inc..     RA =e= sum(fa, W(fa)*E(fa)) + tariff*sum(s$sameas(s,'mfg'), X(s)*cons(s)*prod(fa, W(fa)**theta(fa,s)));
Model ge / zpf.X, mkt.PC, fac.W, inc.RA /;
X.l(s) = 1; PC.l(s) = 1; W.l(fa) = 1; RA.l = sum(fa, E(fa));
PC.lo(s) = 1e-5; W.lo(fa) = 1e-5;
W.fx('L') = 1;
ge.iterlim = 0;
solve ge using mcp;
display ge.modelstat, ge.objval;
abort$(smax(s, abs(zpf.l(s))) > 1e-6) 'benchmark is not an equilibrium';
ge.iterlim = 1000;
Set run /t0,t10,t25/; Parameter tval(run) /t10 0.1, t25 0.25/, out(run,*);
loop(run,
  tariff = tval(run);
  solve ge using mcp;
  out(run,s) = X.l(s);
  out(run,'rK') = W.l('K')/sum(s, cons(s)*PC.l(s))*sum(s, cons(s));
  out(run,'ms') = ge.modelstat;
  out(run,'welfare') = RA.l/(sum(s, cons(s)/sum(g,cons(g))*PC.l(s)**(1-sigma))**(1/(1-sigma)));
);
option out:5; display out, mkt.m, X.m;
