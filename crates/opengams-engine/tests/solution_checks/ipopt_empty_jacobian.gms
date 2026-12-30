* A row without variables.
variable x;
x.lo = 0;
x.up = 1;
equation c;
c.. 0 =l= 1;
model m /all/;
option nlp = ipopt;
solve m using nlp minimizing x;
