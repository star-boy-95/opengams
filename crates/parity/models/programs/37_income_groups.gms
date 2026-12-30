$title Tax incidence: brackets, Gini, poverty lines and a reform by bisection
Set q /q1*q10/, b brackets /b1*b4/; Alias(q,qq); Parameter y(q), lim(b) /b1 0, b2 10, b3 30, b4 70/, rate(b) /b2 .15, b3 .30, b4 .45/, tax(q), net(q), etr(q), lor(q); Scalar rev, g0, g1, target, lo /0/, hi /3/, mid, n /0/;
y(q) = round(8*exp(0.28*(ord(q)-1)), 2);
tax(q) = sum(b, rate(b)*max(0, min(y(q), lim(b+1)$(ord(b) < card(b)) + inf$(ord(b) = card(b))) - lim(b)));
net(q) = y(q) - tax(q); etr(q) = 100*tax(q)/y(q); rev = sum(q, tax(q)); option etr:1, tax:2; display y, tax, net, etr, rev;
lor(q) = sum(qq$(ord(qq) <= ord(q)), y(qq))/sum(qq, y(qq)); g0 = 1 - sum(q, lor(q) + lor(q-1))/card(q); lor(q) = sum(qq$(ord(qq) <= ord(q)), net(qq))/sum(qq, net(qq)); g1 = 1 - sum(q, lor(q) + lor(q-1))/card(q); display g0, g1, lor;
abort$(g1 > g0) 'the tax is regressive', g0, g1;
target = rev*1.2;
while(hi - lo > 1e-9, mid = (lo + hi)/2; n = n + 1; rev = sum(q, mid*sum(b, rate(b)*max(0, min(y(q), lim(b+1) + inf$(b.last)) - lim(b)))); if(rev > target, hi = mid; else lo = mid;); break$(n > 100); );
display mid, n, rev; Set poor(q), rich(q), middle(q); poor(q) = net(q) < 0.6*sum(qq, net(qq))/card(qq); rich(q)$(net(q) > 2*sum(qq, net(qq))/card(qq)) = yes; middle(q) = not (poor(q) + rich(q)); display poor, rich, middle;
Parameter hc(*); hc('poor') = 100*card(poor)/card(q); hc('gap') = sum(poor, 1 - net(poor)/(0.6*sum(qq, net(qq))/card(qq)))/card(q); hc('p90p10') = net('q9')/net('q1'); display hc;
