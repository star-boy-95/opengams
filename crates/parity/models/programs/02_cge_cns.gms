$title Static two-sector CGE solved as CNS
$if not set tax $set tax 0.15
Sets i 'goods' /x 'food', y 'manufactures'/, h 'factors' /cap,lab/;
Alias (i,j), (h,k);
Table f0(h,i) 'factor use'
        x    y
  cap   5   20
  lab  15   10;
Table io(i,j) 'intermediate use'
        x    y
  x     4    8
  y     6   12;
Parameters
  y0(i) value added, z0(i) output, a(i,j), ay(i), beta(h,i), b(i) scale
  c0(i) consumption, alpha(i), endw(h) endowment, t(i) 'sales tax' /x 0, y 0/;
y0(i)   = sum(h, f0(h,i));
z0(i)   = y0(i) + sum(j, io(j,i));
a(i,j)  = io(i,j)/z0(j);
ay(i)   = y0(i)/z0(i);
beta(h,i) = f0(h,i)/y0(i);
b(i)    = y0(i)/prod(h, f0(h,i)**beta(h,i));
c0(i)   = z0(i) - sum(j, io(i,j));
alpha(i) = c0(i)/sum(j, c0(j));
endw(h) = sum(i, f0(h,i));
display y0,z0,a,ay,beta,b,c0,alpha;
abort$(abs(sum(i, alpha(i)) - 1) > 1e-12) "shares", alpha;

Positive Variables Z(i) output, F(h,i) factor demand, C(i), P(i) price, PV(i), W(h), INC;
Equations
  eva(i), eff(h,i), ezp(i) 'zero profit', ecm(i) 'goods market', efm(h) 'factor market', edem(i), einc, enum;
eva(i)..   ay(i)*Z(i) =e= b(i)*prod(h, F(h,i)**beta(h,i));
eff(h,i).. W(h)*F(h,i) =e= beta(h,i)*PV(i)*ay(i)*Z(i);
ezp(i)..   P(i)*(1-t(i)) =e= ay(i)*PV(i) + sum(j, a(j,i)*P(j));
ecm(i)..   Z(i) =e= C(i) + sum(j, a(i,j)*Z(j));
efm(h)$(not sameas(h,'lab')).. sum(i, F(h,i)) =e= endw(h);
edem(i)..  P(i)*C(i) =e= alpha(i)*INC;
einc..     INC =e= sum(h, W(h)*endw(h)) + sum(i, t(i)*P(i)*Z(i));
enum..     W('lab') =e= 1;
Z.l(i)=z0(i); F.l(h,i)=f0(h,i); C.l(i)=c0(i); P.l(i)=1; PV.l(i)=1; W.l(h)=1; INC.l=sum(h,endw(h));
Z.lo(i)=1e-4; F.lo(h,i)=1e-4; C.lo(i)=1e-4; P.lo(i)=1e-4; PV.lo(i)=1e-4; W.lo(h)=1e-4;
Model cge /all/;
option cns=ipopt;
Set sc /base, tax, double/;
Parameter res(sc,*,*) 'results', ev(sc);
Scalar u0;
loop(sc,
  t('y') = 0$sameas(sc,'base') + %tax%$sameas(sc,'tax') + 2*%tax%$sameas(sc,'double');
  solve cge using cns;
  abort$(cge.modelstat <> 16 and cge.modelstat <> 15) 'not solved', cge.modelstat, cge.solvestat;
  res(sc,i,'Z') = Z.l(i);   res(sc,i,'P') = P.l(i);
  res(sc,h,'W') = W.l(h);   res(sc,'total','INC') = INC.l;
  if(sameas(sc,'base'), u0 = prod(i, C.l(i)**alpha(i)));
  ev(sc) = 100*(prod(i, C.l(i)**alpha(i))/u0 - 1);
);
option res:4:1:2, ev:6; display res, ev;
* Walras: the market that was left out must clear
Scalar walras; walras = sum(i, F.l('lab',i)) - endw('lab');
abort$(abs(walras) > 1e-6) 'Walras', walras;
