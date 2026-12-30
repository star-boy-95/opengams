$title Two-stage stochastic capacity plan, value of information
Set s /low,mid,high/, k /plantA,plantB/, d /north,south/; Alias(s,ss);
Parameter pr(s) /low .3, mid .5, high .2/, cc(k) /plantA 6, plantB 4/, dem(d,s), oc(k,d) /plantA.north 1, plantA.south 3, plantB.north 4, plantB.south 2/, dd(d);
dem('north',s) = 20 + 15*ord(s); dem('south',s) = 40 - 5*ord(s)$(ord(s) > 1);
Positive Variables x(k), y(k,d,s), u(d,s); Variable z; Set on(s) /low,mid,high/;
Equation cap(k,s), sat(d,s), obj, na_(s);
cap(k,on(s)).. sum(d, y(k,d,s)) =l= x(k); sat(d,on(s)).. sum(k, y(k,d,s)) + u(d,s) =g= dem(d,s);
obj.. z =e= sum(k, cc(k)*x(k)) + sum(on(s), pr(s)*(sum((k,d), oc(k,d)*y(k,d,s)) + 30*sum(d, u(d,s))));
na_(s)$(not on(s)).. sum(d, u(d,s)) =e= 0;
Model tp /cap,sat,obj/; x.up('plantA') = 45;
solve tp using lp minimizing z; Scalar rp, ws /0/, ev, eev; rp = z.l; Parameter xs(*,k), pp(s); xs('rp',k) = x.l(k); pp(s) = pr(s);
loop(ss, on(s) = sameas(s,ss); pr(s) = 1$on(s); solve tp using lp min z; ws = ws + pp(ss)*z.l; xs(ss,k) = x.l(k));
pr(s) = pp(s); on(s) = yes; dd(d) = sum(s, pr(s)*dem(d,s));
Parameter demo(d,s); demo(d,s) = dem(d,s); dem(d,s) = dd(d); solve tp using lp min z; ev = z.l; x.fx(k) = x.l(k); dem(d,s) = demo(d,s);
solve tp using lp min z; eev = z.l; Scalar evpi, vss; evpi = rp - ws; vss = eev - rp; display rp, ws, ev, eev, evpi, vss, xs;
abort$(evpi < -1e-6 or vss < -1e-6) 'Jensen is violated', evpi, vss; display x.m, x.lo, x.up, sat.m, cap.m;
