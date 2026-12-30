$title Overlapping generations: transition path as CNS, steady state by iteration
Set g ages /1*4/, t /1*12/; Alias(g,a); Scalar beta /0.9/, alpha /0.33/, k /0.4/, w, r, kn, it /0/; Parameter e(g) /1 1, 2 1.3, 3 .8/, c(g), s(g);
Scalar pv, life; Parameter hist(*,*);
repeat w = (1-alpha)*k**alpha; r = alpha*k**(alpha-1); pv = sum(g, w*e(g)/r**(ord(g)-1)); c('1') = pv/sum(g, beta**(ord(g)-1)); loop(g$(ord(g) > 1), c(g) = beta*r*c(g-1)); s('1') = w*e('1') - c('1'); loop(g$(ord(g) > 1), s(g) = r*s(g-1) + w*e(g) - c(g)); kn = max(0.001, sum(g$(ord(g) < card(g)), s(g))/sum(g, e(g))); it = it + 1; k = 0.7*k + 0.3*kn;
until abs(k - kn) < 1e-10 or it >= 400;
display k, w, r, it, c, s; abort$(abs(s('4')) > 1e-9) 'last cohort leaves assets', s;
Variables kk(t), ww(t), rr(t); Equations ek(t), ew(t), er(t); ew(t).. ww(t) =e= (1-alpha)*kk(t)**alpha; er(t).. rr(t) =e= alpha*kk(t)**(alpha-1); ek(t+1).. kk(t+1) =e= 0.3*ww(t) + 0.2*kk(t); kk.fx('1') = 0.5*k; kk.lo(t)$(ord(t) > 1) = 1e-3; kk.l(t)$(ord(t) > 1) = k; ww.l(t) = 1; rr.l(t) = 1;
Model olg /all/; olg.holdfixed = 1; solve olg using cns; display kk.l, ww.l, rr.l, olg.numvar, olg.numequ; loop(t, hist(t,'k') = kk.l(t)/k); option hist:6; display hist;
