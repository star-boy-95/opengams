$title Multi-Period Production and Inventory Planning (PRODUCTION, LP)

$ontext
Demonstrates GAMS lead/lag set indexing (t-1) and dollar conditionals
(ord(t) = 1) for multi-period production scheduling with holding costs.
$offtext

Sets
   t   planning periods / q1*q4 / ;

Parameters
   dem(t)    quarterly demand
     / q1  100
       q2  180
       q3  240
       q4  140 /

   pcost(t)  unit production cost
     / q1  20
       q2  22
       q3  25
       q4  21 / ;

Scalars
   maxprod   quarterly production capacity / 180 /
   hcost     unit inventory holding cost   /   3 /
   init_inv  initial inventory             /  20 /
   end_inv   required ending inventory     /  10 / ;

Positive Variables
   prod(t)   units produced in period t
   inv(t)    ending inventory in period t ;

Variable
   totcost   total production and holding cost ;

prod.up(t) = maxprod ;
inv.lo('q4') = end_inv ;

Equations
   obj         total cost
   bal(t)      inventory balance across periods ;

obj ..     totcost =e= sum(t, pcost(t)*prod(t) + hcost*inv(t)) ;

bal(t) ..  inv(t) =e= init_inv$(ord(t) = 1) + inv(t-1)$(ord(t) > 1) + prod(t) - dem(t) ;

Model production / all / ;

Solve production using lp minimizing totcost ;

Display prod.l, inv.l, totcost.l ;
