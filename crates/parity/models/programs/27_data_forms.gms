$title All ways of entering data
Set i /i1*i6/, j 'with text' /'New York' 'big city', 'San Jose', "O'Hare" airport, a-b, 4711 number/
    yr /1998*2002, 2005, 2010*2030/, ab /a1b*a3b, z01*z03/, ij(i,j) /i1.'New York', (i2,i3).a-b, i4.(4711,'San Jose'), (i5*i6).("O'Hare",4711)/;
display i, j, yr, ab, ij;
Parameter p(i) / i1 1, i2 = 2.5, i3 .5
   i4 -4e2
   (i5,i6) 7 /, q(i,j) /i1.'New York' 1, (i2*i4).a-b 3.5, i5.(4711,"O'Hare") 1e3/;
Parameters pa(i) 'first' /i1*i3 5/
           pb(yr) second /1998*2000 1.5, 2010*2030 2/;
Scalars s1 one /1/, s2 'two words' /2/
        s3  three; s3 = s1 + s2;
Table t1(i,j) 'continued by plus, blanks and comments'
* a comment within the table
       'New York'   a-b
  i1      1         2
  i2                3
  (i3,i4) 4
+      'San Jose'  4711   "O'Hare"
  i1     10         11
  i5                12      13
;
display p, q, pa, pb, s1, s2, s3, t1;
Table t2(yr,i) dense with ranges
              i1   i2   i3
  1998*2000   1    2    3
  2005             7      ;
display t2;
Table t3(i,*,*) stars
          cost.fix  cost.var  rev.fix
 i1         1         2         3
;
display t3;
Parameter disp(i,j); disp(i,j)$ij(i,j) = p(i)*ord(j); display disp;
Set tupl(i,j,yr) /i1.'New York'.(1998*2000), (i2.a-b, i3.4711).2005/; display tupl;
Scalar n; n = card(tupl) + card(ij); display n;
Set sub(i) 'defined by tuples' / #i /; display sub; Set m2(i,ab) / i1*i3:a1b*a3b /; display m2;
Parameter y2(yr); y2(yr) = yr.val - 1998; y2(yr)$(yr.val > 2005) = 0; display y2;
Parameter txt(j); txt(j) = card(j.te); display txt; display$(card(j) = 5) 'five', j;
positive variable x(i) / i1.l 3, i2.up 7, (i3,i4).fx 2 /; display x.l, x.up, x.lo;
scalar big /1e30/, small /1e-30/, neg /-0/; display big, small, neg;
$onDelim
table csv(i,*) delimited
dummy,first,second col
i1,1,2
i2,,3.5
i3,4
$offDelim
;
display csv;
