$title Capacitated Facility Location Problem (FACILITY, MIP)

$ontext
Decide which regional warehouses to open (binary) and how much demand
to ship from each opened warehouse to customer zones (continuous) to
minimize fixed opening costs plus variable shipping costs.
$offtext

Sets
   w   candidate warehouses / north, south, east, west /
   c   customer zones       / c1*c4 / ;

Parameters
   fixcost(w)  annual fixed opening cost
     / north  400
       south  500
       east   300
       west   350 /

   cap(w)      warehouse capacity
     / north  100
       south  120
       east    80
       west    90 /

   dem(c)      customer demand
     / c1      40
       c2      55
       c3      35
       c4      50 / ;

Table shipcost(w,c)  unit shipping cost
            c1   c2   c3   c4
   north     4    6    9    5
   south     5    4    7    6
   east      6    3    4    8
   west      8    5    3    4 ;

Binary Variable    open(w)    1 if warehouse w is opened ;
Positive Variable  ship(w,c)  units shipped from w to c ;
Variable           z          total annual cost ;

Equations
   obj         minimize fixed plus shipping costs
   demand(c)   satisfy customer demand
   capacity(w) link shipments to open warehouses ;

obj ..         z =e= sum(w, fixcost(w)*open(w)) + sum((w,c), shipcost(w,c)*ship(w,c)) ;
demand(c) ..   sum(w, ship(w,c)) =g= dem(c) ;
capacity(w) .. sum(c, ship(w,c)) =l= cap(w)*open(w) ;

Model facility / all / ;

Solve facility using mip minimizing z ;

Display open.l, ship.l, z.l ;
