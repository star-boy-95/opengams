$title Cobb-Douglas Utility Maximization (COBB_DOUGLAS, NLP)

$ontext
Classic microeconomic consumer optimization: maximize Cobb-Douglas log-utility
sum_g alpha(g)*log(q(g)) subject to a linear budget constraint.
Analytical solution: q*(g) = alpha(g) * income / price(g).
$offtext

Sets
   g   goods / food, housing, leisure / ;

Parameters
   alpha(g)  expenditure share elasticity
     / food     0.30
       housing  0.50
       leisure  0.20 /

   price(g)  unit market price
     / food      5
       housing  20
       leisure  10 / ;

Scalar income  consumer budget / 1000 / ;

Positive Variable q(g)  consumption quantity ;
Variable          u     log utility ;

q.lo(g) = 0.1 ;
q.l(g)  = 10 ;

Equations
   util    Cobb-Douglas log utility
   budget  consumer budget constraint ;

util ..    u =e= sum(g, alpha(g)*log(q(g))) ;
budget ..  sum(g, price(g)*q(g)) =l= income ;

Model consumer / all / ;

Solve consumer using nlp maximizing u ;

Display q.l, u.l ;
