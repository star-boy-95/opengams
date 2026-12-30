$title LES demand system calibration and least squares by hand, matrix algebra in loops
Set o obs /1*15/, k regressors /const,price,inc/; Alias (k,kk,kkk);
option seed=77;
Parameter X(o,k), y(o), beta0(k) /const 2, price -0.7, inc 0.5/, XX(k,kk), Xy(k), inv(k,kk), b(k), e(o), se(k), tstat(k);
X(o,'const') = 1; X(o,'price') = 1 + 0.1*mod(7*ord(o),11); X(o,'inc') = 3 + 0.2*mod(5*ord(o),13);
y(o) = sum(k, beta0(k)*X(o,k)) + 0.05*(mod(3*ord(o),5) - 2);
XX(k,kk) = sum(o, X(o,k)*X(o,kk)); Xy(k) = sum(o, X(o,k)*y(o)); display XX, Xy;
inv(k,k) = 1; Scalar piv, s2, r2; Parameter w(k,kk), col(k); w(k,kk) = XX(k,kk);
loop(kkk, piv = w(kkk,kkk); w(kkk,kk) = w(kkk,kk)/piv; inv(kkk,kk) = inv(kkk,kk)/piv; col(k) = w(k,kkk)$(not sameas(k,kkk));
   w(k,kk) = w(k,kk) - col(k)*w(kkk,kk); inv(k,kk) = inv(k,kk) - col(k)*inv(kkk,kk););
b(k) = sum(kk, inv(k,kk)*Xy(kk)); e(o) = y(o) - sum(k, X(o,k)*b(k)); s2 = sum(o, sqr(e(o)))/(card(o)-card(k));
se(k) = sqrt(s2*inv(k,k)); tstat(k) = b(k)/se(k); r2 = 1 - sum(o, sqr(e(o)))/sum(o, sqr(y(o) - sum(o.local, y(o))/card(o)));
option b:5, se:5; display b, se, tstat, r2;
Variable bv(k), ssr; Equation def; def.. ssr =e= sum(o, sqr(y(o) - sum(k, X(o,k)*bv(k)))); Model ls /def/;
solve ls using nlp minimizing ssr; Parameter cmp(k,*); cmp(k,'ols') = b(k); cmp(k,'nlp') = bv.l(k); cmp(k,'d') = round(b(k) - bv.l(k), 6); display cmp;
abort$sum(k, abs(cmp(k,'d'))) 'different', cmp;
Parameter boot(o); boot(o) = uniformInt(1,card(o)); display boot; Scalar u1, n1; u1 = uniform(0,1); n1 = normal(0,1); display u1, n1;
