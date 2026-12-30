$title Machines with acronyms, unordered and multi-column tables
Acronyms monday, tuesday, future, future2 'later still';
Sets mach /m1*m4/, col /day, kind, rate/;
Table job(mach,col)
      day       kind      rate
 m1   monday    future    1.5
 m2   tuesday             2
 m3   monday    future2   0.25
 m4                       4 ;
Parameter n(*), load(mach); Scalar what /tuesday/;
n('monday') = sum(mach$(job(mach,'day') = monday), 1);
n('same') = sum(mach$(job(mach,'day') = what), job(mach,'rate'));
n('unset') = sum(mach$(job(mach,'day') = 0), 1);
load(mach) = job(mach,'rate')*(1 + 0.5$(job(mach,'kind') = future) + 2$(job(mach,'kind') = future2));
display job, n, load, what;
job('m4','day') = tuesday; job(mach,'day')$(job(mach,'day') = monday) = tuesday;
n('tuesday') = sum(mach$(job(mach,'day') = tuesday), 1); display n, job;
Set d /d1,d2/; Table wide(mach,d,*) 'two row labels'
            a   b
 m1.d1      1   2
 m1.d2          3
 (m2,m3).d1 5
 m4.(d1,d2)     7
 +          c    d
 m1.d1      10
 m4.d2          20 ;
display wide;
Table hdr(mach,d,col) 'two levels of columns'
        d1.day  d2.day  d1.rate  d2.rate
 m1     1       2       3
 m2                              9 ;
display hdr;
option hdr:0:1:2; display hdr;
option wide:0:2:1; display wide;
File f /acr.txt/; put f; loop(mach, put mach.tl:4, job(mach,'day'):10 /); putclose;
Parameter cp(mach); cp(mach) = job(mach,'day'); display cp;
abort$(cp('m1') <> tuesday) 'acronym copy';
