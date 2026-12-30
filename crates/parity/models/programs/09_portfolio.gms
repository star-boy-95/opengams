$title Mean-variance portfolio: QCP frontier and shadow price of the return
Set a assets /stock,bond,gold,cash/, y /y1*y12/;
Alias (a,b);
option seed = 1234;
Parameter ret(y,a), mu(a), cov(a,b), sd(a) /stock .18, bond .06, gold .14, cash .005/, m0(a) /stock .08,bond .03,gold .045,cash .01/;
ret(y,a) = round(m0(a) + sd(a)*sin(ord(y)*(1.3 + ord(a)*0.77)), 4);
mu(a) = sum(y, ret(y,a))/card(y);
cov(a,b) = sum(y, (ret(y,a) - mu(a))*(ret(y,b) - mu(b)))/(card(y) - 1);
option ret:4:0:2, cov:8; display ret, mu, cov;
Positive Variable w(a); Free Variable var;
Scalar target; Equation risk, budget, goal;
risk..   var =e= sum((a,b), w(a)*cov(a,b)*w(b));
budget.. sum(a, w(a)) =e= 1;
goal..   sum(a, mu(a)*w(a)) =g= target;
Model mv /risk,budget,goal/;
w.l(a) = 1/card(a); w.up(a) = 0.7;
Set p /p0*p8/; Parameter front(p,*); Scalar lo, hi;
hi = smax(a, mu(a)); lo = smin(a, mu(a));
loop(p,
  target = lo + (ord(p)-1)/(card(p)-1)*0.65*(hi - lo);
  solve mv using qcp minimizing var;
  front(p,'target') = target; front(p,'std') = sqrt(var.l);
  front(p,'lambda') = goal.m; front(p,a) = w.l(a);
  front(p,'stat') = mv.modelstat;
);
option front:4:1:1; display front;
Set mono(p); mono(p)$(ord(p) > 1) = front(p,'std') < front(p-1,'std') - 1e-6;
abort$card(mono) 'frontier is not monotone', mono;
