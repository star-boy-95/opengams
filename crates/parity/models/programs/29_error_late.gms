$title A run that ends in abort after useful results
Set i /1*5/; Parameter a(i), b(i); a(i) = ord(i); b(i) = 1/a(i); display a, b;
Variable x(i), z; Equation e(i), o; e(i).. x(i) =e= a(i); o.. z =e= sum(i, x(i)); Model m /all/; solve m using lp min z; display x.l;
a(i) = a(i) - 3; b(i)$a(i) = 1/a(i); display b;
if(sum(i, a(i)) = 0, display 'zero sum'; elseif card(a) = 4, display 'four'; else display 'other');
abort$(z.l > 14) 'The total is too large', z.l, a, x.l;
display 'never shown';
