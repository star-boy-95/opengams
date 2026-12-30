$title Dispatch with storage over linked days, results in several reports
Set d /mon,tue/, h /h1*h6/, dh(d,h), g /solar,gas,peaker/, o(d,h,d,h) 'previous hour'; Alias(d,dd),(h,hh); dh(d,h) = yes;
o(d,h,dd,hh)$((ord(d)-1)*card(h)+ord(h) = (ord(dd)-1)*card(h)+ord(hh)+1) = yes; Scalar nlink; nlink = card(o); display nlink;
Parameter dem(d,h), av(g,h), mc(g) /gas 40, peaker 95/, cap(g) /solar 60, gas 50, peaker 30/; dem(d,h) = 50 + 20*sin(ord(h)) + 5*ord(d); av('solar',h) = max(0, 1 - abs(ord(h)-3.5)/3); av(g,h)$(not av(g,h) and mc(g)) = 1;
Positive Variables gen(g,d,h), ch(d,h), dis(d,h), soc(d,h), curt(d,h), lost(d,h); Variable c; Equations bal(d,h), st(d,h), mx(g,d,h), ob, cyc;
bal(dh(d,h)).. sum(g, gen(g,d,h)) + dis(dh) + lost(dh) =e= dem(dh) + ch(dh); mx(g,dh(d,h)).. gen(g,dh) =l= av(g,h)*cap(g); st(dh(d,h)).. soc(dh) =e= sum(o(dh,dd,hh), soc(dd,hh)) + 0.9*ch(dh) - dis(dh);
cyc.. soc('tue','h6') =g= 5; soc.up(dh) = 25; ch.up(dh) = 10; dis.up(dh) = 10; ob.. c =e= sum((g,dh), mc(g)*gen(g,dh)) + 1000*sum(dh, lost(dh)); Model dsp /all/; solve dsp using lp min c;
Parameter p(d,h), rev(g), cf(g), day(d,*); p(dh) = bal.m(dh); rev(g) = sum(dh, p(dh)*gen.l(g,dh)); cf(g) = sum(dh, gen.l(g,dh))/(cap(g)*card(dh)); day(d,'avg') = sum(h, p(d,h))/card(h); day(d,'max') = smax(h, p(d,h)); day(d,g) = sum(h, gen.l(g,d,h));
option p:1, rev:0, cf:3; display p, rev, cf, day, soc.l; abort$(abs(sum(dh, p(dh)*dem(dh)) - sum(dh, bal.m(dh)*(dem(dh)))) > 1e-6) 'p';
File csv /disp.csv/; csv.pc = 5; csv.pw = 200; put csv 'day' 'hour'; loop(g, put g.tl); put 'price' /; loop(dh(d,h), put d.tl h.tl; loop(g, put gen.l(g,dh):0:2); put p(dh):0:3 /); putclose csv;
