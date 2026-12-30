$title Social accounting matrix: aggregation, RAS and least-squares balancing
$ontext
  A small open economy. Raw flows come from different sources and do not balance.
  The matrix is balanced by RAS and then by a quadratic programme.
$offtext
Sets
  ac       'all accounts' / agr 'Agriculture', ind 'Industry', ser 'Services'
                            lab 'Labour', cap 'Capital'
                            hh  'Households', gov 'Government', inv 'Investment', row 'Rest of world', total /
  acnt(ac) 'accounts without total'
  i(ac)    'sectors'  / agr, ind, ser /
  f(ac)    'factors'  / lab, cap /
  ins(ac)  'institutions' / hh, gov, inv, row /;
Alias (ac,acp), (acnt,acntp), (i,j);
acnt(ac) = yes;  acnt('total') = no;

Table sam0(ac,acp) 'raw matrix (billion)'
           agr     ind     ser     lab     cap
 agr      12.4    31.0     4.2
 ind      18.1    85.3    39.9
 ser       9.7    44.1    62.0
 lab      28.0    52.2   101.5
 cap      21.6    37.4    66.1
 hh                              181.7   118.0
 gov       2.2    11.9     6.4             7.1
 row       7.5    46.0    14.8
 +          hh     gov     inv     row
 agr      31.8     1.0     2.9    15.2
 ind     101.4     4.5    62.7     5.1
 ser     118.6    58.2     8.8    12.0
 gov      36.3                     1.9
 inv      24.0    -5.2            44.9
 row      -8.3 ;

Parameter diff(ac) 'column minus row', colsum(ac), rowsum(ac), sam(ac,acp);
sam(acnt,acntp) = sam0(acnt,acntp);
sam('total',acntp) = sum(acnt, sam(acnt,acntp));
sam(acnt,'total')  = sum(acntp, sam(acnt,acntp));
diff(acnt) = sam('total',acnt) - sam(acnt,'total');
option sam:1:1:1, diff:4;
display sam, diff;

* RAS on the non-negative part
Parameter a(ac,acp), r(ac), s(ac), target(ac), maxdev;
a(acnt,acntp) = max(0, sam0(acnt,acntp)) + max(0, -sam0(acntp,acnt));
target(acnt) = 0.5*(sum(acntp, a(acnt,acntp)) + sum(acntp, a(acntp,acnt)));
Scalar iter /0/, tol /1e-7/;
maxdev = inf;
while(maxdev > tol and iter < 500,
   iter = iter + 1;
   r(acnt) = 0; r(acnt)$sum(acntp, a(acnt,acntp)) = target(acnt)/sum(acntp, a(acnt,acntp));
   a(acnt,acntp) = r(acnt)*a(acnt,acntp);
   s(acntp)$sum(acnt, a(acnt,acntp)) = target(acntp)/sum(acnt, a(acnt,acntp));
   a(acnt,acntp)$a(acnt,acntp) = a(acnt,acntp)*s(acntp);
   maxdev = smax(acnt, abs(sum(acntp, a(acnt,acntp)) - target(acnt)));
);
display iter, maxdev, a, target;
abort$(iter >= 500) 'RAS did not converge', maxdev;

* Least squares: stay close to the raw flow, relative weights
Set nz(ac,acp) 'cells that may change';
nz(acnt,acntp) = yes$(sam0(acnt,acntp) <> 0);
Variables q(ac,acp) 'balanced cell', obj;
Equations balance(ac) 'row = column', defobj;
balance(acnt).. sum(acntp$nz(acnt,acntp), q(acnt,acntp)) =e= sum(nz(acntp,acnt), q(nz));
defobj.. obj =e= sum(nz(acnt,acntp), sqr(q(nz) - sam0(nz))/abs(sam0(nz)));
q.l(nz) = sam0(nz);
q.lo(nz)$(sam0(nz) > 0) = 0;
q.up(nz)$(sam0(nz) < 0) = 0;
Model bal / balance, defobj /;
option qcp = ipopt;
solve bal using qcp minimizing obj;
abort$(bal.modelstat > 2) 'no balance';
Parameter rep(*,*) 'changes in per cent';
rep(acnt,'before') = diff(acnt);
rep(acnt,'after')  = round(sum(acntp, q.l(acntp,acnt)) - sum(acntp, q.l(acnt,acntp)), 6);
rep(acnt,'maxpc')  = smax(acntp$nz(acnt,acntp), 100*abs(q.l(acnt,acntp)/sam0(acnt,acntp) - 1));
option rep:3:1:1; display rep, nz, obj.l;
