$ontext
  $batInclude report.gms symbol domain label
$offtext
$if not declared repsum parameter repsum(*,*);
$setLocal who %3
repsum('%who%',%2) = %1(%2);
repsum('%who%','total') = sum(%2, %1(%2));
$shift
$log second argument after shift is %1
