$title Classic Stigler Diet Problem (DIET, LP)

$ontext
Minimize the daily cost of a diet while satisfying minimum and maximum
nutritional requirements across calories, protein, and calcium.
$offtext

Sets
   f   foods      / oatmeal, chicken, eggs, milk, pie, beans /
   n   nutrients  / energy, protein, calcium / ;

Parameters
   cost(f)  cost per serving in dollars
     / oatmeal  0.30
       chicken  2.40
       eggs     1.30
       milk     0.90
       pie      2.00
       beans    1.90 /

   fmax(f)  maximum daily servings
     / oatmeal  4
       chicken  3
       eggs     2
       milk     8
       pie      2
       beans    2 /

   nmin(n)  minimum daily nutrient requirement
     / energy   2000
       protein    55
       calcium   800 / ;

Table nutr(f,n)  nutrients per serving
              energy   protein   calcium
   oatmeal       110         4         2
   chicken       205        32        12
   eggs          160        13        54
   milk          160         8       285
   pie           420         4        22
   beans         260        14        80 ;

Variables
   buy(f)   servings of food f to buy
   total    total daily diet cost ;

Positive Variable buy ;

buy.up(f) = fmax(f) ;

Equations
   obj        total diet cost
   req(n)     minimum nutritional requirements ;

obj ..       total =e= sum(f, cost(f)*buy(f)) ;
req(n) ..    sum(f, nutr(f,n)*buy(f)) =g= nmin(n) ;

Model diet / all / ;

Solve diet using lp minimizing total ;

Display buy.l, total.l ;
