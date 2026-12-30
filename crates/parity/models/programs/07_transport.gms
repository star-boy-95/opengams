$title Transport with fixed cost: LP, MIP, sensitivity
Set i plants /rotterdam, essen, lyon/, j markets /m1*m6/, k(i,j) 'allowed routes';
Parameter cap(i) /rotterdam 400, essen 550, lyon 300/, dem(j) /m1 100, m2 150, m3 120, m4 200, m5 90, m6 130/,
  dist(i,j), fixc(i) /(rotterdam,essen) 900, lyon 500/;
dist(i,j) = round(100*abs(ord(i)*1.7 - ord(j)*0.8) + 20*ord(i) + mod(ord(j),3)*15);
k(i,j) = dist(i,j) < 400;
dist(i,j)$(not k(i,j)) = na;
display dist, k;
Scalar tcost /0.02/;
Positive Variable x(i,j) shipment; Binary Variable o(i) open; Variable z total cost;
Equations supply(i), demand(j), cost, force(i,j);
supply(i).. sum(k(i,j), x(k)) =l= cap(i)*o(i);
demand(j).. sum(i$k(i,j), x(i,j)) =g= dem(j);
cost..      z =e= tcost*sum(k, dist(k)*x(k)) + sum(i, fixc(i)*o(i));
force(k(i,j)).. x(k) =l= min(cap(i),dem(j))*o(i);
Model basic /supply,demand,cost/, strong /basic, force/;
o.fx(i) = 1;
solve basic minimizing z using rmip;
Parameter sens(*,*);
sens(i,'supply') = supply.m(i); sens(j,'demand') = demand.m(j);
sens(i,'slack') = supply.up(i) - supply.l(i);
display x.l, x.m, sens;
o.lo(i) = 0; o.up(i) = 1;
option optcr = 0, optca = 0;
solve strong using rmip minimizing z; Scalar zr; zr = z.l;
solve strong using mip minimizing z;
abort$(z.l < zr - 1e-6) 'relaxation above the integer solution';
display zr, z.l, o.l, strong.numequ, strong.numvar, strong.numnz, strong.numdvar;
Set cut /c1*c5/; Parameter curve(cut,*);
loop(cut$(ord(cut) <> 3),
   dem(j) = dem(j)*(1 + 0.05*ord(cut));
   solve strong using mip minimizing z;
   curve(cut,'cost') = z.l$(strong.modelstat = 1 or strong.modelstat = 8);
   curve(cut,'open') = sum(i, round(o.l(i)));
   curve(cut,'stat') = strong.modelstat;
   break$(strong.modelstat = 10);
);
display curve;
