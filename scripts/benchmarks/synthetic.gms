$title Synthetic three-year nonlinear sector network

* Each sector clears a flow and a price. The next sector's flow enters
* its price equation, with the last sector linked back to the first.
Sets i /s1*s4600/, yr /y1*y3/;
Free Variables x(i), p(i);
Equations flow(i), price(i);
Parameters carry(i), expectedX(i), expectedP(i), error(yr);
Scalar completed /0/;

flow(i).. x(i) + 0.1*sqr(p(i)) =e= carry(i) + 0.25 + 0.1*sqr(expectedP(i));
price(i).. p(i) + 0.2*x(i++1) =e= expectedP(i) + 0.2*(carry(i++1) + 0.25);
Model synthetic /flow, price/;
option cns = ipopt;

carry(i) = 1 + 0.01*mod(ord(i), 7);
x.l(i) = carry(i);
p.l(i) = 0.5;

loop(yr,
    expectedX(i) = 1 + 0.01*mod(ord(i), 7) + 0.25*ord(yr);
    expectedP(i) = 0.5 + 0.1*ord(yr) + 0.01*mod(ord(i), 5);

* Later years read the previous solution and move the starting flow
* halfway toward the new target, leaving work for the nonlinear solver.
    carry(i)$(ord(yr) > 1 and x.l(i) > 0) = x.l(i);
    x.l(i)$(ord(yr) > 1 and x.l(i) > 0) = x.l(i) + 0.125;

    solve synthetic using cns;
    abort$(synthetic.solvestat <> 1 or synthetic.modelstat <> 16)
        "Synthetic CNS year failed", yr;
    abort$(synthetic.numequ <> 9200 or synthetic.numvar <> 9200)
        "Synthetic CNS year has wrong dimensions", yr;

    error(yr) = smax(i, max(abs(x.l(i) - expectedX(i)), abs(p.l(i) - expectedP(i))));
    abort$(error(yr) > 1e-6) "Synthetic CNS year missed the known solution", yr;
    completed = completed + 1;
);
abort$(completed <> 3) "Synthetic CNS benchmark did not solve three years";
