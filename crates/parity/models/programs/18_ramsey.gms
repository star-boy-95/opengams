$title Ramsey growth model with terminal conditions (NLP) and transition
Set t /t0*t20/, tf(t), tl(t); tf(t) = ord(t) = 1; tl(t) = ord(t) = card(t);
Scalar rho /.05/, gr /.02/, delta /.06/, alpha /.3/, k0, a, i0, c0 /0.8/, y0 /1/;
Parameter beta(t), l(t); beta(t) = (1/(1+rho))**(ord(t)-1); beta(tl) = beta(tl)*(1+rho)/rho; l(t) = (1+gr)**(ord(t)-1);
i0 = y0 - c0; k0 = i0/(gr+delta); a = y0/k0**alpha;
Positive Variables k(t), c(t), inv(t); Variable u;
Equations util, prod_(t), acc(t), term(t);
util.. u =e= sum(t, beta(t)*log(c(t)));
prod_(t).. c(t) + inv(t) =e= a*k(t)**alpha*l(t)**(1-alpha);
acc(t+1).. k(t+1) =l= (1-delta)*k(t) + inv(t);
term(tl).. inv(tl) =g= (gr+delta)*k(tl);
k.l(t) = k0*l(t); c.l(t) = c0*l(t); inv.l(t) = i0*l(t); k.lo(t) = 0.1*k0; c.lo(t) = 0.01; k.fx(tf) = 0.7*k0;
Model ramsey /all/; option nlp = ipopt; solve ramsey using nlp maximizing u;
Parameter path(t,*); path(t,'k') = k.l(t)/l(t); path(t,'c') = c.l(t)/l(t); path(t,'s') = inv.l(t)/(c.l(t)+inv.l(t));
path(t,'r') = alpha*a*(l(t)/k.l(t))**(1-alpha) - delta; path(t,'g')$(not tf(t)) = c.l(t)/c.l(t-1) - 1;
option path:4; display path, u.l; path(t,'mu') = acc.m(t); display path;
Scalar euler; euler = smax(t$(ord(t) > 1 and ord(t) < 15), abs(c.l(t+1)/c.l(t)*(1+rho) - 1 - path(t+1,'r'))); display$(euler > 1e-5) euler;
abort$(euler > 1e-4) 'Euler equation', euler;
