$title Energy investment over periods, LP with vintages and lags
$offsymxref offsymlist
option limrow=0, limcol=0, solprint=off;
Set tec /coal,ccgt,nuc,wind,pv/, t /2025,2030,2035,2040,2045,2050/, l 'load block' /base,mid,peak/, ren(tec) /wind,pv/;
Alias(t,v);
Parameter yr(t); yr(t) = t.val;
Scalar r /0.05/, len; len = 5;
Table td(tec,*) 'technology data'
$ondelim
,inv,fix,var,eff,life,co2
coal,1600,40,3,0.44,40,0.34
ccgt,800,20,2,0.6,25,0.20
nuc,5200,100,8,0.33,60,0
wind,1300,35,0,1,20,0
pv,700,12,0,1,25,0
$offdelim
;
Table hours(l,*)
        h    f
 base  4000  0.6
 mid   3500  0.85
 peak  1260  1.2 ;
Table av(tec,l)
        base  mid  peak
 coal   .85   .85   .85
 ccgt   .9    .9    .9
 nuc    .9    .9    .9
 wind   .35   .3    .15
 pv     .02   .2    .3 ;
Parameter fuel(tec,t), disc(t), load(t,l), ctax(t), old(tec,t) 'existing GW', crf(tec);
fuel('coal',t) = 9; fuel('ccgt',t) = 22 + 1.5*(ord(t)-1); fuel('nuc',t) = 3;
disc(t) = 1/(1+r)**(yr(t) - smin(v, yr(v)));
load(t,l) = 60*hours(l,'f')*(1.01**(yr(t)-2025));
ctax(t) = 20 + 3*(yr(t)-2025);
old('coal',t) = max(0, 40 - 10*(ord(t)-1)); old('ccgt',t) = max(0, 20 - 4*(ord(t)-1)); old('nuc',t)$(ord(t) < 5) = 10;
crf(tec) = r/(1-(1+r)**(-td(tec,'life')));
display td, disc, load, old, crf;
Set alive(tec,v,t) 'vintage v still works in t';
alive(tec,v,t) = yes$(yr(v) <= yr(t) and yr(t) < yr(v) + td(tec,'life'));
Scalar nal; nal = card(alive); display nal;
Positive Variables new(tec,t) GW, cap(tec,t), gen(tec,t,l) TWh, short(t,l); Variable cost, em(t);
Equations ecap(tec,t), edem(t,l), eav(tec,t,l), eem(t), eobj, eramp(tec,t);
ecap(tec,t).. cap(tec,t) =e= old(tec,t) + sum(alive(tec,v,t), new(tec,v));
edem(t,l)..   sum(tec, gen(tec,t,l)) + short(t,l) =g= load(t,l)*hours(l,'h')/1000;
eav(tec,t,l).. gen(tec,t,l) =l= av(tec,l)*hours(l,'h')/1000*cap(tec,t);
eem(t)..      em(t) =e= sum((tec,l)$td(tec,'co2'), td(tec,'co2')/td(tec,'eff')*gen(tec,t,l));
eramp(ren(tec),t)$(ord(t) > 1).. new(tec,t) =l= 10 + 1.8*new(tec,t-1);
eobj.. cost =e= sum(t, disc(t)*len*( sum((tec,v)$alive(tec,v,t), crf(tec)*td(tec,'inv')*new(tec,v))
     + sum(tec, td(tec,'fix')*cap(tec,t))
     + sum((tec,l), (td(tec,'var') + fuel(tec,t)/td(tec,'eff'))*gen(tec,t,l))
     + ctax(t)*em(t) + 3000*sum(l, short(t,l)) ));
Model energy /all/;
solve energy using lp minimizing cost;
Parameter rep(t,*,*), pr(t,l) 'EUR per MWh';
rep(t,tec,'cap') = cap.l(tec,t); rep(t,tec,'new') = new.l(tec,t); rep(t,tec,'gen') = sum(l, gen.l(tec,t,l));
rep(t,'all','em') = em.l(t);
pr(t,l) = edem.m(t,l)/disc(t)/len;
option rep:1:1:2; display rep, pr, cost.l;
em.up(t)$(yr(t) >= 2040) = 0.2*em.l('2025');
solve energy using lp minimizing cost;
Parameter mac(t); mac(t) = -em.m(t)/disc(t)/len; display mac, em.l;
