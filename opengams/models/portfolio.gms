$title Markowitz Mean-Variance Portfolio Optimization (PORTFOLIO, NLP/QCP)

$ontext
Find portfolio weights w(i) minimizing portfolio variance subject to a
minimum target expected return and full investment (sum w = 1, no shorting).
Demonstrates Alias(i, j), quadratic objectives, and NLP solving.
$offtext

Sets
   i   assets / tech, energy, healthcare, bonds / ;

Alias (i, j) ;

Parameters
   ret(i)  expected annual return
     / tech        0.14
       energy      0.11
       healthcare  0.09
       bonds       0.04 / ;

Table cov(i,j)  return covariance matrix
                tech   energy  healthcare   bonds
   tech        0.060    0.015       0.010   0.002
   energy      0.015    0.045       0.008   0.001
   healthcare  0.010    0.008       0.025   0.003
   bonds       0.002    0.001       0.003   0.006 ;

Scalar target  minimum target annual return / 0.10 / ;

Positive Variables
   w(i)   portfolio allocation weight ;

Variable
   var    portfolio variance ;

w.l(i) = 0.25 ;

Equations
   obj         portfolio variance
   budget      weights sum to one
   minret      target expected return ;

obj ..     var =e= sum((i,j), w(i)*cov(i,j)*w(j)) ;
budget ..  sum(i, w(i)) =e= 1 ;
minret ..  sum(i, ret(i)*w(i)) =g= target ;

Model portfolio / all / ;

Solve portfolio using nlp minimizing var ;

Display w.l, var.l ;
