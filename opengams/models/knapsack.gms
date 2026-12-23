$title 0-1 Capital Budgeting / Knapsack Problem (KNAPSACK, MIP)

$ontext
Select a subset of candidate R&D projects to maximize net present value
subject to an investment budget and engineering headcount limit.
$offtext

Sets
   p   projects / proj1*proj6 / ;

Parameters
   npv(p)    net present value in millions
     / proj1   16
       proj2   22
       proj3   12
       proj4    8
       proj5   11
       proj6   19 /

   capex(p)  capital cost in millions
     / proj1    5
       proj2    7
       proj3    4
       proj4    3
       proj5    4
       proj6    6 /

   staff(p)  engineers required
     / proj1    3
       proj2    5
       proj3    2
       proj4    2
       proj5    3
       proj6    4 / ;

Scalars
   budget    available capital budget / 14 /
   maxstaff  available engineers      / 10 / ;

Binary Variables
   pick(p)   1 if project p is selected ;

Variable
   total_npv total net present value ;

Equations
   obj       objective value
   cap_lim   capital budget constraint
   eng_lim   engineering capacity constraint ;

obj ..      total_npv =e= sum(p, npv(p)*pick(p)) ;
cap_lim ..  sum(p, capex(p)*pick(p)) =l= budget ;
eng_lim ..  sum(p, staff(p)*pick(p)) =l= maxstaff ;

Model knapsack / all / ;

Solve knapsack using mip maximizing total_npv ;

Display pick.l, total_npv.l ;
