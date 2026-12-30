* CGE in single units. Python: 16 Solved, "variables counted in units of their size". Rust: 12 Error Unknown, solver status 4.
Set i /s1,s2,s3,s4/, f /lab,cap,land/, sc /base, small, large/; Alias (i,j), (f,ff);
Table fd(f,i) factor use
                 s1           s2           s3           s4
lab        55000000                  39000000             
cap         2000000     18000000     16000000     57000000
land       51000000     29000000                  26000000 ;
Table io(i,j) intermediate
                 s1           s2           s3           s4
s1         22000000     18000000     14000000     23000000
s4         22000000      8000000                  14000000 ;
Parameter va0(i), z0(i), c0(i), a(i,j), sh(f,i), b(i), th(i), en(f), tx(i), tf(f,i), g(i), tfp(i), d(f,i), rho;
va0(i) = sum(f, fd(f,i)); z0(i) = va0(i) + sum(j, io(j,i));
c0(i) = z0(i) - sum(j, io(i,j));
a(i,j) = io(i,j)/z0(j); en(f) = sum(i, fd(f,i)); th(i) = c0(i)/sum(j, c0(j)); tx(i) = 0; tf(f,i) = 0; g(i) = 0; tfp(i) = 1;
rho = -4;
sh(f,i)$fd(f,i) = fd(f,i)**(1-rho)/sum(ff$fd(ff,i), fd(ff,i)**(1-rho));
b(i) = va0(i)/sum(f$fd(f,i), sh(f,i)*fd(f,i)**rho)**(1/rho);
Positive Variables Z(i), X(f,i), C(i), P(i), PV(i), W(f), Y;
Equations ez(i), ex(f,i), ep(i), ec(i), em(i), ef(f), ey, eo;
ez(i).. Z(i)*va0(i)/z0(i) =e= tfp(i)*b(i)*sum(f$fd(f,i), sh(f,i)*X(f,i)**rho)**(1/rho);
ex(f,i)$fd(f,i).. X(f,i) =e= Z(i)*va0(i)/z0(i)*(PV(i)*sh(f,i)*(tfp(i)*b(i))**rho/(W(f)*(1+tf(f,i))))**(1/(1-rho));
ep(i).. P(i)*(1-tx(i)) =e= PV(i)*va0(i)/z0(i) + sum(j, a(j,i)*P(j));
ec(i).. P(i)*C(i) =e= th(i)*(Y - sum(j, P(j)*g(j)));
em(i).. Z(i) =e= C(i) + g(i) + sum(j, a(i,j)*Z(j));
ef(f)$(ord(f) > 1).. sum(i$fd(f,i), X(f,i)) =e= en(f);
ey.. Y =e= sum(f, W(f)*en(f)) + sum(i, tx(i)*P(i)*Z(i)) + sum((f,i)$fd(f,i), tf(f,i)*W(f)*X(f,i));
Z.l(i) = z0(i); X.l(f,i) = fd(f,i); C.l(i) = c0(i); P.l(i) = 1; Y.l = sum(f, en(f)); W.fx('lab') = 1;
Model m /ez, ex, ep, ec, em, ef, ey/;
loop(sc,
  solve m using cns;
);
