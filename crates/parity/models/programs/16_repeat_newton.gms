$title Numerical work: repeat, while, for, bisection, Newton, amortisation
Scalar x /3/, fx, dfx, it /0/, lo /0/, hi /10/, mid, pmt, bal, rate /0.045/, yr;
repeat
  fx = x**3 - 2*x - 5; dfx = 3*sqr(x) - 2; x = x - fx/dfx; it = it + 1;
until abs(fx) < 1e-12 or it > 50;
display x, it, fx;
while((hi - lo) > 1e-10, mid = (hi + lo)/2; if(mid**3 - 2*mid - 5 > 0, hi = mid; else lo = mid;););
display mid; abort$(abs(mid - x) > 1e-8) 'bisection and Newton differ';
pmt = 1000*rate/(1-(1+rate)**(-10)); bal = 1000;
Set y /y1*y12/; Parameter sched(y,*);
for(yr = 1 to 10,
  loop(y$(ord(y) = yr), sched(y,'interest') = bal*rate; sched(y,'principal') = pmt - bal*rate;
    bal = bal - sched(y,'principal'); sched(y,'balance') = bal; );
);
sched(y,'balance')$(abs(sched(y,'balance')) < 1e-8) = eps;
display pmt, sched;
for(yr = 10 downto 1 by 4, display yr;);
for(yr = 0 to 1 by 0.25, it = yr;); display it, yr;
Parameter fib(y); fib(y)$(ord(y) <= 2) = 1; loop(y$(ord(y) > 2), fib(y) = fib(y-1) + fib(y-2)); display fib;
Scalar g, i1, cnt /0/; g = 0;
loop(y, continue$(mod(ord(y),2) = 0); cnt = cnt + 1; if(ord(y) > 8, break); g = g + ord(y)); display g, cnt;
Parameter f(*); f('mod') = mod(-7,3); f('rnd') = round(2.5); f('rnd2') = round(-2.5); f('r3') = round(1.005,2); f('r-1') = round(1250,-2);
f('trunc') = trunc(-3.7); f('ceil') = ceil(-3.7); f('floor') = floor(-3.7); f('frac') = frac(-3.7); f('sign') = sign(-0.1);
f('pow') = power(-2,3); f('pow2') = 2**(-1); f('rpow') = power(-1.5,3); f('prec') = -2**2; f('prec2') = 2**3**2; f('div') = 7/2*3;
f('min') = min(3,-2,5); f('and') = (1 and 0) or not 0; f('rel') = (3 > 2) + (2 >= 2) + (1 <> 1); f('xor') = 1 xor 1;
f("fact") = fact(5); f('bin') = binomial(5,2); f('gam') = gamma(4.5); f('err') = errorf(0.5); f('at') = arctan2(1,-1); f('log2') = log2(10);
f('eps') = eps; f('epsadd') = eps + 0; f('eps*') = eps*3; f('infm') = 1/inf; f('nas') = na + inf;
option f:6; display f; option f:3:0:1; display f; option decimals=0; display f;
