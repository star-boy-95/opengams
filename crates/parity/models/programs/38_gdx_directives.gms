$title Compile-time GDX, implicit sets, projections and domain filters
Set o(*), d(*), od(o,d) ; Parameter flow(o<,d<) / a.x 1, a.y 2, b.y 3, c.z 4 /; Scalar tot; tot = sum((o,d), flow(o,d)); display o, d, flow, tot;
$gdxOut flows.gdx
$unload flow o d
$gdxOut
Set o2, d2(*); Parameter f2(o2<,d2); 
$gdxIn flows.gdx
$loadDC d2=d f2=flow
$gdxIn
display o2, d2, f2;
Set sub /a, c/; Parameter f3(sub,d2);
$gdxIn flows.gdx
$load f3=flow
$gdxIn
display f3; Set proj(o2); option proj < f2; display proj; Parameter byd(d2); option byd < f2; display byd;
execute_unload 'back.gdx', f2=flow, o2=o, tot; Parameter f4(o2,d2); execute_load 'back.gdx', f4=flow; f4(o2,d2) = f4(o2,d2) - f2(o2,d2); Scalar zero; zero = card(f4); display zero;
