$title Labour market with rationing: NLP with max, conditional equations and scaling
Set h /unskilled,skilled/, s /s1*s3/; Parameter ls(h) /unskilled 100, skilled 40/, wmin(h) /unskilled 0.9/, tfp(s) /s1 1, s2 1.2, s3 .8/, pw(s) /s1 1,s2 1,s3 1.3/, dl(h,s);
Table sh(h,s)
           s1  s2  s3
unskilled  .5  .3  .6
skilled    .2  .45 .1 ;
Variables w(h), l(h,s), y(s), un(h), obj; Positive Variable un; Equation prod_(s), fo(h,s), lm(h), ob; w.lo(h) = max(0.01, wmin(h)); l.lo(h,s) = 0.01; l.l(h,s) = ls(h)/card(s); w.l(h) = 1; y.l(s) = 10;
prod_(s).. y(s) =e= tfp(s)*prod(h, l(h,s)**sh(h,s)); fo(h,s).. w(h)*l(h,s) =e= pw(s)*sh(h,s)*y(s)*3; lm(h).. sum(s, l(h,s)) + un(h) =e= ls(h);
Equation cs(h); cs(h)$wmin(h).. un(h)*(w(h) - wmin(h)) =l= 0; un.fx(h)$(not wmin(h)) = 0; ob.. obj =e= sum(h, un(h));
Model lab /all/; lab.holdfixed = 1; solve lab using nlp minimizing obj; display w.l, l.l, un.l, y.l; Parameter rate(h); rate(h) = 100*un.l(h)/ls(h); display rate, lab.modelstat;
wmin('unskilled') = 0; w.lo(h) = 0.01; un.fx(h) = 0; Model lab2 /prod_, fo, lm/; option cns = ipopt; w.l(h) = 1; solve lab2 using cns; display w.l, l.l, lab2.numequ, lab2.numvar;
Parameter wb(h); wb(h) = sum(s, w.l(h)*l.l(h,s)); display wb;
