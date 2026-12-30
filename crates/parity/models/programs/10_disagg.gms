$title Regional disaggregation with mappings and a proportional rule
Set n 'nation accounts' /north,south/, c 'counties' /c01*c14/, s /agr,ind,ser/, map(n,c) 'assignment'
   /north.(c01*c06, c09), south.(c07,c08,c10*c13)/, un(c) 'not assigned';
Alias (s,s2);
un(c) = not sum(n, map(n,c)); display un;
map('south',un) = yes;
abort$(card(map) <> card(c)) 'mapping';
Table natl(n,s)
        agr  ind  ser
north    20   55  140
south    35   25   80;
Parameter emp(c,s) 'jobs', share(n,c,s), reg(c,s), gdp(c), lq(c,s) 'location quotient', dens(c);
emp(c,s) = floor(10 + 7*mod(ord(c)*ord(s),5) + ord(c)$(ord(s) = 2));
emp(c,'agr')$(ord(c) = 4 or ord(c) = 11) = 0;
Alias (c,c2); share(map(n,c),s) = emp(c,s)/sum(map(n,c2), emp(c2,s));
reg(c,s) = sum(map(n,c), natl(n,s)*share(map,s));
gdp(c) = sum(s, reg(c,s));
Parameter chk(n,s); chk(n,s) = round(sum(map(n,c), reg(c,s)) - natl(n,s), 8);
abort$sum((n,s), abs(chk(n,s))) chk;
lq(c,s)$gdp(c) = (reg(c,s)/gdp(c))/(sum(n, natl(n,s))/sum((n,s2), natl(n,s2)));
option lq:2:1:1; display share, reg, gdp, lq;
Parameter cum(c), rank(c), gini; Alias (c,cc);
rank(c) = 1 + sum(cc$(gdp(cc) < gdp(c) or (gdp(cc) = gdp(c) and ord(cc) < ord(c))), 1);
cum(c) = sum(cc$(rank(cc) <= rank(c)), gdp(cc))/sum(cc, gdp(cc));
gini = 1 - sum(c, (2*cum(c) - gdp(c)/sum(cc, gdp(cc)))/card(c));
display rank, cum, gini;
Set top(n,c) 'largest county of every group';
top(map(n,c)) = gdp(c) = smax(map(n,cc), gdp(cc)); display top;
Parameter tots(s), totc(c); option tots < reg, totc < reg; display tots, totc;
