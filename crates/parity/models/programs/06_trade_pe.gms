$title Spatial partial equilibrium with tariffs, Takayama-Judge as QCP and as MCP
$eolcom //
Set r 'regions' /USA,EU,'Rest of World'/;   // quoted label with blanks
Alias (r,rr);
Parameters
   a(r) demand intercept   / USA 120, EU 140, 'Rest of World' 90 /
   b(r) demand slope       / USA 1.0, EU 1.5, "Rest of World" 0.6 /
   c(r) supply intercept   / USA 10, EU 30, 'Rest of World' 5 /
   d(r) supply slope       / USA 0.5, EU 1, 'Rest of World' .25 /;
Table tc(r,r) 'transport cost'
                   USA    EU   'Rest of World'
 USA                 0    10         14
 EU                 10     0          9
 'Rest of World'    14     9          0 ;
Parameter tar(r,r) 'tariff by exporter and importer';
tar(r,rr) = 0;
Positive Variables ship(r,rr), dem(r), sup(r), p(r); Variable w;
Equations edem(r), esup(r), welf, foc(r,rr), qd(r), qs(r);
edem(r).. sum(rr, ship(rr,r)) =g= dem(r);
esup(r).. sup(r) =g= sum(rr, ship(r,rr));
welf..    w =e= sum(r, (a(r)*dem(r) - 0.5*b(r)*sqr(dem(r))) - (c(r)*sup(r) + 0.5*d(r)*sup(r)*sup(r)))
                - sum((r,rr), (tc(r,rr)+tar(r,rr))*ship(r,rr));
Model tj /edem,esup,welf/;
solve tj using qcp maximizing w;
Parameter price(r,*); price(r,'qcp') = -edem.m(r);
display ship.l, dem.l, sup.l, price;
Positive Variable ps(r);
foc(r,rr).. ps(r) + tc(r,rr) + tar(r,rr) =g= p(rr);
qd(r)..     sum(rr, ship(rr,r)) =g= (a(r) - p(r))/b(r);
qs(r)..     (ps(r) - c(r))/d(r) =g= sum(rr, ship(r,rr));
Model eq /foc.ship, qd.p, qs.ps/;
p.l(r) = 50; ps.l(r) = 50;
solve eq using mcp;
price(r,'mcp') = p.l(r);
abort$(smax(r, abs(price(r,'mcp') - abs(price(r,'qcp')))) > 1e-3) 'models differ', price;
Set sc /free, eu10, eu20, war/; Parameter rep(sc,*,r), rev(sc);
loop(sc,
   tar(r,rr) = 0;
   tar(r,'EU')$(not sameas(r,'EU')) = 10$(ord(sc)=2) + 20$(ord(sc)=3);
   tar(r,rr)$(sameas(sc,'war') and ord(r) <> ord(rr)) = 15;
   solve eq using mcp;
   rep(sc,'price',r) = p.l(r);
   rep(sc,'import',r) = sum(rr$(not sameas(r,rr)), ship.l(rr,r));
   rep(sc,'export',r) = sum(rr$(not sameas(r,rr)), ship.l(r,rr));
   rev(sc) = sum((r,rr), tar(r,rr)*ship.l(r,rr));
);
display rep, rev;
option rep:2:2:1; display rep;
Parameter nettrade(sc,r); nettrade(sc,r) = rep(sc,'export',r) - rep(sc,'import',r); display nettrade;
