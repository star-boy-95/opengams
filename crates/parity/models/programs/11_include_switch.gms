$title Switches, includes and batincludes
$setGlobal scen high
$set scale 2.5
$ifThenI %scen%==HIGH
$  set g 0.04
$elseIfI %scen%==low
$  set g 0.01
$else
$  abort unknown scenario
$endIf
Set i goods /food, energy, other/;
$batInclude params.inc "of demand"
Parameter q(i) /food 10, energy 5, other 20/, p(i); p(i) = 1;
q(i) = q(i)*(1+%g%)**scale;
$batInclude report.gms q i quantities
p('energy') = 1.5;
Parameter q2(i); q2(i) = q(i)*p(i)**(-elas(i));
$batInclude report.gms q2 i shocked
display repsum, scale;
$ifE 4=4 display 'four letters';
$if exist nofile.inc $abort should not exist
$if exist params.inc display 'found the include file';
$if defined q2 display q2;
$if not declared zzz scalar zzz /3/; display zzz;
$iftheni.outer "%scen%" == "high"
$ifthen.inner %g% == 0.04
scalar inner /1/;
$else.inner
scalar inner /2/;
$endif.inner
$endif.outer
display inner;
$eval n ceil(7/2)
set h /h1*h%n%/; display h;
$macro ces(a,b,s) ((&a)**(&s) + (&b)**(&s))**(1/(&s))
$macro share(x,i) x(i)/sum(&&i&_,x(&&i&_))
scalar m1; m1 = round((3**0.5 + 4**0.5)**2, 6); display m1;
$onText
nothing of this counts: $include nofile.inc
$offText
$onEolCom
q(i) = 2*q(i); !! doubled
$offEolCom
$inlineCom { }
q(i) = q(i) { half } / 2;
$echo set u /u1*u3/; > made.inc
$include made.inc
display u, q;
$onEchoV > made2.inc
$set zz 7
scalar from_echo /%zz%/;
$offEcho
$include made2.inc
display from_echo;
$label again
$if set done $goto fin
$set done 1
$goto again
$label fin
scalar last; last = %done%; display last, '%system.fn%', "%scen%";
