$title Four-dimensional trade data, sparse, displays in several layouts
Set r /USA,EUR,CHN,IND,BRA/, g /agr,oil,mfg/, t /2010,2015,2020/, m /sea,air/; Alias(r,s);
Parameter trd(r,s,g,t), md(r,s,g,t,m), bal(r,t), top(r,g);
trd(r,s,g,t)$(ord(r) <> ord(s) and mod(ord(r)*3 + ord(s)*5 + ord(g)*7 + ord(t), 4) = 0) = round(ord(r)*10/ord(s) + ord(g)*ord(t)*1.37, 2);
md(r,s,g,t,m)$trd(r,s,g,t) = trd(r,s,g,t)*(0.8$sameas(m,'sea') + 0.2$sameas(m,'air')); Scalar nr; nr = card(md); display nr;
display trd; option trd:1:2:2; display trd; option trd:1:0:3; display trd; option trd:0:3:1; display trd; option md:3:2:1; display md; option md:1:0:1; display md;
bal(r,t) = sum((s,g), trd(r,s,g,t) - trd(s,r,g,t)); display bal; Parameter w(t); w(t) = sum(r, bal(r,t)); w(t) = round(w(t),8); display w;
Set rt(r,s) 'pairs', rg(r,g); option rt < trd; option rg < trd; display rt, rg; Parameter cnt(r); option cnt < rt; display cnt; top(r,g)$rg(r,g) = smax((s,t), trd(r,s,g,t)); display top;
Parameter tot(g,t); option tot < trd; display tot; Parameter tr2(t,g,s,r); option tr2 < trd; option tr2:2:1:2; display tr2;
trd('USA',s,g,t) = 0; trd(r,s,'oil',t)$(trd(r,s,'oil',t) < 10) = 0; display trd;
Set big(r,s,g,t); big(r,s,g,t) = trd(r,s,g,t) > 8; display big; option big:0:2:2; display big; option big:0:0:4; display big;
