$title Recursive dynamics with changing sets of industries
Set t 'years' /2020*2035/, tt(t) 'solved years', t0(t) 'first', tl(t) 'last';
Set i /coal, gas, wind, solar/, act(i,t) 'active technology', new(i);
Alias (t,ts); new(i) = yes;
t0(t) = yes$(ord(t) = 1);  tl(t) = yes$(ord(t) = card(t));
Parameter start(i) /coal 1990, gas 2000, wind 2023, solar 2027/
          stop(i)  /coal 2029/, cost0(i) /coal 30, gas 45, wind 80, solar 95/
          learn(i) /wind 0.05, solar .09/, k(i,t) capital, dem(t), price(t), inv(i,t), cost(i,t);
stop(i)$(not stop(i)) = inf;
act(i,t) = start(i) <= t.val and t.val <= stop(i);
display act, stop;
k(i,t0)$act(i,t0) = 50/sum(ts$t0(ts), sum(act(new,ts), 1) + 2);
inv(i,t) = 0;
dem(t) = 100*1.02**(ord(t)-1);
cost(i,t) = cost0(i)*(1-learn(i))**max(0, t.val - start(i));
Positive variable q(i), slack; variable z;
equation d, cap(i), o;
Parameter capn(i), cn(i), dn; Set on(i);
d..            sum(on, q(on)) + slack =g= dn;
cap(on)..      q(on) =l= capn(on);
o..            z =e= sum(on(i), cn(i)*q(i)) + 500*slack;
Model yr /d,cap,o/;
tt(t) = no; on(i) = no;
Parameter log1(t,*), share(t,i) 'per cent';
loop(t,
   tt(t) = yes;
   new(i) = act(i,t) and not on(i);
   on(i) = act(i,t);
   k(on(i),t)$(not t0(t)) = 0.95*k(i,t-1) + inv(i,t-1) + 5$new(i);
   capn(i) = 2*k(i,t); cn(i) = cost(i,t); dn = dem(t);
   solve yr using lp minimizing z;
   price(t) = d.m;
   log1(t,'solved') = card(tt); log1(t,'techs') = card(on); log1(t,'new') = card(new);
   log1(t,'slack') = slack.l; log1(t,'rent') = -sum(on, cap.m(on)*capn(on));
   share(t,on) = 100*q.l(on)/dem(t);
   inv(on,t)$(price(t) > cost(on,t)) = min(20, 0.1*(price(t) - cost(on,t)));
   inv(on(i),t)$(ord(t) > 1 and q.l(i) = 0) = 0;
   if(tl(t), display 'last year', tt, on);
);
option decimals=2; display price, log1, share;
option k:1:1:1; display k, inv;
Parameter growth(t); growth(t)$(price(t-1)) = 100*(price(t)/price(t-1) - 1);
growth(t0) = na; display growth;
Scalar npv 'net present value'; npv = sum(t, price(t)*dem(t)/1.05**(ord(t)-1)); display npv;
