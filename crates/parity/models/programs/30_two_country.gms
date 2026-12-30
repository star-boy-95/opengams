$title Armington two-country model, CNS, calibration in nested CES form
Set r /home,row_/, g /x,m/, sim /base,tar10,tar30/; Alias (r,s);
Parameter sig(g) /x 2, m 4/, d0(g,r,s) 'flows r to s', tau(g,r,s), theta(g,r,s), endow(g,r), mu(g,s), inc0(s), py0;
d0(g,r,s) = 10 + 5*ord(g)*ord(r) - 3*ord(s) + 20$sameas(r,s); tau(g,r,s) = 0; endow(g,r) = sum(s, d0(g,r,s)); inc0(s) = sum((g,r), d0(g,r,s)); theta(g,r,s) = d0(g,r,s)/sum(r.local, d0(g,r,s)); mu(g,s) = sum(r, d0(g,r,s))/inc0(s); option d0:0:1:2; display d0, theta, mu;
Variables p(g,r), pc(g,s), inc(s), c(g,s), tb(s); Equations mk(g,r), cpi(g,s), bud(s), dem(g,s), num;
cpi(g,s).. pc(g,s) =e= sum(r, theta(g,r,s)*(p(g,r)*(1+tau(g,r,s)))**(1-sig(g)))**(1/(1-sig(g)));
dem(g,s).. pc(g,s)*c(g,s) =e= mu(g,s)*inc(s);
bud(s)$(ord(s) = 1).. inc(s) =e= sum(g, p(g,s)*endow(g,s)) + tb.l(s) + sum((g,r), tau(g,r,s)*p(g,r)*theta(g,r,s)*c(g,s)*(pc(g,s)/(p(g,r)*(1+tau(g,r,s))))**sig(g));
mk(g,r).. endow(g,r) =e= sum(s, theta(g,r,s)*c(g,s)*(pc(g,s)/(p(g,r)*(1+tau(g,r,s))))**sig(g));
num.. p('x','home') =e= 1; tb.l(s) = inc0(s) - sum(g, endow(g,s));
p.lo(g,r) = .001; pc.lo(g,s) = .001; p.l(g,r) = 1; pc.l(g,s) = 1; inc.l(s) = inc0(s); c.l(g,s) = mu(g,s)*inc0(s);
Model tw /all/; Parameter o(sim,*,*), wel(sim,s);
loop(sim, tau(g,'row_','home') = 0.1$sameas(sim,'tar10') + 0.3$sameas(sim,'tar30'); solve tw using cns; o(sim,g,r) = p.l(g,r); o(sim,'inc',s) = inc.l(s); wel(sim,s) = prod(g, c.l(g,s)**mu(g,s)););
wel(sim,s) = 100*(wel(sim,s)/wel('base',s) - 1); display o, wel;
