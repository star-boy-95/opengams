$title Mixed statements that appear in old teaching programs
$offUpper
$offSymXRef offSymList
OPTIONS LIMROW=0, LIMCOL=0;
OPTION RESLIM = 100; OPTION ITERLIM=10000;
SETS  T  TIME PERIODS  /1970*1974/
      TB(T) BASE /1970/   I  SECTORS / AGRIC, OIL "with, comma", NONTRADE /;
ALIAS(I,J) ;
SCALARS  GR  growth  / 1.03 /   R discount /.1/ ;
PARAMETER  DELTA(T) discount factor, POP(T);
DELTA(T) = 1/(1+R)**(ORD(T)-1) ;  POP(TB) = 10; LOOP(T, POP(T+1) = POP(T)*GR );
TABLE  A(I,J)  coefficients
           AGRIC   OIL   NONTRADE
AGRIC       .1     .0      .15
OIL         .05    .02     .1
NONTRADE    .2     .1      .05
TABLE B(I,T) demand
           1970  1971  1972 1973  1974
AGRIC       10    11    12   13    14
OIL          5     5     6    6     7
NONTRADE    20    22    24   26    28 ;
POSITIVE VARIABLES X(I,T) , M(I,T)
VARIABLE   W   welfare
EQUATIONS  MB(I,T) material balance
           OBJ
           CAPA(T)  capacity ;
MB(I,T).. X(I,T) + M(I,T) =G= SUM(J, A(I,J)*X(J,T)) + B(I,T) ;
CAPA(T)..  SUM(I, X(I,T)) =L= 5.5*POP(T);
OBJ..     W =E= SUM((I,T), DELTA(T)*(X(I,T) + 3*M(I,T)$(NOT SAMEAS(I,'NONTRADE')))) ; M.FX('NONTRADE',T) = 0;
MODEL  OLD "an old model" / ALL / ;  SOLVE OLD MINIMIZING W USING LP ;
PARAMETER  REPORT(*,I,T) ; REPORT("OUTPUT",I,T) = X.L(I,T) ; REPORT("IMPORT",I,T) = M.L(I,T); REPORT("PRICE",I,T) = MB.M(I,T)/DELTA(T);
OPTION REPORT:2:1:1 ; DISPLAY REPORT, W.L, OLD.MODELSTAT ;
DISPLAY "SHADOW PRICES", CAPA.M; DISPLAY$(OLD.MODELSTAT EQ 1) A ;
