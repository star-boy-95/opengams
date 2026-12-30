$title Text reports with put
Set r rows /'North East', south, west/, t /1990*1993/;
Table v(r,t) 'income'
             1990      1991     1992       1993
'North East'  1.5   1234.567   -0.0004   1e9
south                 22         na       inf
west          -1       0        eps      1e-7 ;
File out 'report file' /report.txt/, csv /'table.csv'/;
out.pw = 120; out.nd = 2; out.nw = 11; out.lw = 14; out.tw = 0;
put out;
put 'Income report' / '=============' //;
put @20; loop(t, put t.tl:>11); put /;
loop(r, put r.tl; put @20; loop(t, put v(r,t)); put /);
put / 'text ' r.ts:0 ' ' v.ts / ;
put 'formats:' v('south','1991'):10:3 '|' v('south','1991'):<10:1 '|' v('south','1991'):<>12:0 '|' /;
out.nr = 2; put v('North East','1993'), v('west','1993') /; out.nr = 1; put v('west','1993'):0:9 /;
out.nz = 1e-3; put v('North East','1992'):12:6 /;
out.lj = 1; loop(r, put r.tl:12 '*'); put /; out.lj = 3; loop(r, put r.tl:12 '*'); put /;
put #2 @40 'inserted';
put #25 'end' /;
putclose;
csv.pc = 5; csv.nd = 4; csv.nw = 0;
put csv 'region'; loop(t, put t.tl); put /;
loop(r, put r.tl; loop(t$(v(r,t) <> 0), put v(r,t)); put /);
putclose csv;
Scalar x /3.14159/, n /42/;
File f3 / 'third.txt' /; f3.ap = 0; f3.pc = 6; put f3 x n x:6:2 'done' /; putclose f3;
f3.ap = 1; put f3 'appended' n:0:0 /; putclose f3;
file dyn; put dyn;
loop(t$(ord(t) < 3),
  put_utility dyn 'ren' / 'year_' t.tl:0 '.txt';
  put dyn 'year ' t.te(t) t.val:6:0 ' ' (sum(r, v(r,t)$(v(r,t) < inf))):12:4 /;
);
putclose dyn;
