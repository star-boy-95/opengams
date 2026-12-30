$title EPS, NA, INF and UNDF in data, conditions and results
$onUndf
Set i /a,b,c,d,e,f,g/; Parameter v(i) /a eps, b na, c inf, d -inf, e undf, f 0, g 1e-300/;
Parameter r(i,*); r(i,'plus1') = v(i) + 1; r(i,'x2') = v(i)*2; r(i,'neg') = -v(i); r(i,'cond') = 1$v(i); r(i,'eq0') = v(i) = 0; r(i,'not') = not v(i);
r(i,'max') = max(v(i),3); r(i,'min') = min(v(i),3); r(i,'gt')$(mapval(v(i)) <> 5 and mapval(v(i)) <> 4) = v(i) > 0; r(i,'isna') = v(i) = na; r(i,'iseps') = v(i) = eps; r(i,'isinf') = v(i) = inf;
display v, r; Scalar s1, s2, s3, n1, n2; s1 = sum(i$(ord(i) <= 1), v(i)); n1 = card(v); n2 = sum(i$v(i), 1); s2 = smax(i$(ord(i) = 3 or ord(i) = 1), v(i));
s3 = smin(i$(ord(i) = 6 or ord(i) = 1), v(i)); display s1,s2,s3,n1,n2;
Parameter w(i); w(i) = v(i); w('f') = eps; w(i)$(w(i) = na) = -99; w(i)$(mapval(w(i)) = 4) = -98; display w; v(i)$(mapval(v(i)) = 0) = 0; display v;
Parameter m(i); m(i) = mapval(v(i)); display m; Set nz(i); nz(i) = v(i); display nz; option nz:0:0:2; display nz;
Positive Variable x(i); Variable z; Equation o, c(i); o.. z =e= sum(i, ord(i)*x(i)); c(i).. x(i) =g= 1$(ord(i) < 3);
x.up(i) = inf; x.up('c') = 0; Model mm /all/; solve mm using lp min z; display x.l, x.m, c.m, x.up; Parameter dm(i); dm(i) = c.m(i); Scalar ncm; ncm = card(dm); display dm, ncm;
dm(i)$(c.m(i) = 0) = eps; display dm; x.l(i)$(not x.l(i)) = eps; ncm = sum(i$x.l(i), 1); display x.l, ncm; dm(i)$(mapval(v(i)) = 8) = 0*v(i); display dm;
Scalar z0, z1, z2; z0 = 1; z1 = undf; z2 = eps*0; display z0,z1,z2; Scalar q; q = 5; q$(z1 = undf) = 6; display q;
option clear = dm; display dm; dm(i) = 1; option kill = dm; dm('a') = 2; display dm;
