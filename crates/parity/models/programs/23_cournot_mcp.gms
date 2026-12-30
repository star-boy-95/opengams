$title Oligopoly with capacity: Cournot MCP, Bertrand comparison, merger analysis
Set f firms /f1*f4/, m markets /home,abroad/, merge(f,f) ; Alias (f,g);
Parameter a(m) /home 100, abroad 70/, b(m) /home 1, abroad .5/, c(f) /f1 10, f2 14, f3 21, f4 45/, cap(f) /f1 60, f2 40, f3 50, f4 1000/, tr(f,m), own(f,g);
tr(f,'abroad') = 2*ord(f); own(f,f) = 1;
Positive Variable q(f,m), lam(f); Variable p(m); Equation foc(f,m), cp(f), dm(m);
foc(f,m).. c(f) + tr(f,m) + lam(f) - p(m) + b(m)*sum(g$own(f,g), q(g,m)) =g= 0;
cp(f).. cap(f) =g= sum(m, q(f,m));
dm(m).. p(m) =e= a(m) - b(m)*sum(f, q(f,m));
Model co /foc.q, cp.lam, dm.p/;
Set s /pre, post/; Parameter out(s,*,*), hhi(s,m), cs(s,m);
loop(s,
  own('f1','f2')$(ord(s) = 2) = 1; own('f2','f1')$(ord(s) = 2) = 1;
  solve co using mcp;
  abort$(co.modelstat <> 1) co.modelstat;
  out(s,f,m) = q.l(f,m); out(s,'price',m) = p.l(m); out(s,'lambda',f) = lam.l(f);
  hhi(s,m) = 10000*sum(f, sqr(q.l(f,m)/sum(g, q.l(g,m)))); cs(s,m) = 0.5*b(m)*sqr(sum(f, q.l(f,m)));
);
option out:3:1:1; display out, hhi, cs;
Set active(f,m); active(f,m) = q.l(f,m) > 1e-6; display active, own;
q.fx('f1','home') = 20; solve co using mcp; display q.l, q.m, foc.m, foc.l, p.l; q.lo('f1','home') = 0; q.up('f1','home') = inf;
