$title GDX exchange with subsets, aliases, special values and domain loading
Set i /i1*i5/, j(i) /i2,i4/, k /a 'first', b, c 'third one'/;
Alias (i,ii);
Parameter p(i,k) /i1.a 1, i2.b na, i3.c inf, i4.a eps, i5.b -1.5/, s(i); Scalar sc 'a scalar' /12.25/;
Positive Variable x(i,k) 'flow'; Equation e(i); Variable z; Equation o;
e(i).. sum(k, x(i,k)) =g= ord(i); o.. z =e= sum((i,k), ord(k)*x(i,k));
x.up(i,k) = 3; Model m /all/; solve m using lp minimizing z;
execute_unload 'all.gdx';
execute_unload 'some.gdx', i, j, k, p=price, x, e, sc, z;
$onEcho > data.gms
Set n /n3,n1,n2,n10/; Parameter d(n,*) /n1.x 1, n2.y 2, n10.x 10, n3.z 3/;
$offEcho
Parameter q(i,k), xl(i,k), xm(i,k), el(i); Scalar zz, count;
execute_load 'some.gdx', q=price, xl=x.l, xm=x.m, el=e.l, zz=z.l;
display q, xl, xm, el, zz;
p(i,k) = 0; x.l(i,k) = 0; x.up(i,k) = 0;
execute_load 'all.gdx', p, x;
display p, x.l, x.up;
Set jj(i), kk(k), ik(i,k);
option jj < p, kk < p, ik < p; display jj, kk, ik;
count = card(p); display count;
Parameter sums(i); option sums < xl; display sums;
$gdxOut comp.gdx
$unload k
$gdxOut
Set k2(*);
$gdxIn comp.gdx
$load k2=k
$gdxIn
display k2;
execute_loadpoint 'some.gdx'; display x.l;
s(ii) = sum(k$ik(ii,k), 1$(mapval(p(ii,k)) > 0)); display s;
