$title Block syntax with $onEnd, macros, dotL and multi-data
$onEnd
Set i /1*5/; Scalar s /0/, k; Alias (i,j);
loop i do s = s + ord(i); endloop;
if s > 10 then display 'large', s; else display 'small'; endif;
while s > 0 do s = s - 4; endwhile;
for k = 1 to 3 do s = s + k; endfor;
repeat s = s - 1; until s < 0;
display s;
$offEnd
$onMulti
Set i /6, 7/; Parameter p(i) /1 1, 2 2/; Parameter p /2 5, 7 9/; Scalar s /8/; display i, p, s;
$offMulti
$onDotL
Variable x(i), z; Equation e; e.. z =e= sum(i, x(i)); x.l(i) = ord(i); Scalar t; t = sum(i, x(i)) + z; display t;
$offDotL
$onEps
Table w(i,j)
    1  2
 1  0  1
 2  3  0 ;
$offEps
Scalar cw; cw = card(w); display w, cw;
$onEmpty
Set none(i) / /; Parameter pn(i) / /; display none, pn;
$offEmpty
$onOrder
$set dim 3
Set big /1*%dim%/, sq(big,big); sq(big,big) = yes; display sq; Scalar n; n = card(sq);
$maxGoTo 10
$onSymXref onSymList
$stars ****
Singleton Set last(i); last(i) = i.last; p(last) = 100; display p, n;
abort.noError$(n = 3) 'finished early';
display 'not reached';
