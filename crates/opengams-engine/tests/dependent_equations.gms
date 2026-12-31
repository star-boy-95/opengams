* A CGE model made up for tests, with quantities near 1e-6. The search of its
* third solve without the dependent equations once wrote outside an array.
$onEmpty
Sets i /s1*s10/, f /lab,cap,lnd/, act(i) /s1,s2,s3,s4,s6,s7,s9,s10/, im(i) /s2,s3,s4,s6,s10/, ex(i) /s3,s4,s6,s7/, fc(f,i); Alias(i,j); Alias(f,fz); Set ff(f); ff(f)=yes;
fc(f,i)=no; fc('lab',i)$(sameas(i,'s1') or sameas(i,'s2') or sameas(i,'s3') or sameas(i,'s4') or sameas(i,'s6') or sameas(i,'s7') or sameas(i,'s9') or sameas(i,'s10'))=yes; fc('cap',i)$(sameas(i,'s1') or sameas(i,'s3') or sameas(i,'s4') or sameas(i,'s6') or sameas(i,'s7'))=yes; fc('lnd',i)$(sameas(i,'s1') or sameas(i,'s3') or sameas(i,'s4') or sameas(i,'s6') or sameas(i,'s7') or sameas(i,'s9'))=yes;
option seed=246; Scalar SZ /1e-6/, sig /0.5/, EXR0, CPI0, YH0, mps, ty /0.1/, GS0, FS0, adj; Parameters X0(i),E0(i),M0(i),D0(i),Q0(i),FD0(f,i),WF0(f),WD0(f,i),PX0(i),PVA0(i),PD0(i),PM0(i),PE0(i),PQ0(i),pwm(i),pwe(i),
ica(i,j),tx(i),tm(i),al(f,i),ad(i),dl(i),aq(i),bt(i),QF(i),QG0(i),QI0(i),QH0(i),FS(f),cw(i),de(i),rho;
rho=(sig-1)/sig; EXR0=1; WF0(f)=1; WD0(f,i)=1; PD0(i)=1; PE0(i)$ex(i)=PD0(i)*1.05; PM0(i)$im(i)=PD0(i)*0.95; tx(i)=0.05; tm(i)$im(i)=0.1;
pwe(i)$ex(i)=PE0(i)/EXR0; pwm(i)$im(i)=PM0(i)/(1+tm(i))/EXR0; D0(i)$act(i)=SZ*uniform(2,5); E0(i)$ex(i)=SZ*uniform(0.3,1); M0(i)$im(i)=SZ*uniform(0.3,1); X0(i)=D0(i)+E0(i);
ica(i,j)$(act(i) and act(j) and uniform(0,1)<0.6)=uniform(0.02,0.4)/card(i)*0.6;
Q0(i)$act(i)=D0(i)+M0(i); PQ0(i)$act(i)=(PD0(i)*D0(i)+PM0(i)*M0(i))/Q0(i);
PX0(i)$act(i)=(PD0(i)*D0(i)+PE0(i)*E0(i))/X0(i); PVA0(i)$act(i)=PX0(i)*(1-tx(i))-sum(j,ica(j,i)*PQ0(j)); abort$(smin(act,PVA0(act))<=0.05) 'pva';
FD0(f,i)$fc(f,i)=uniform(0.3,1); FD0(f,i)$fc(f,i)=FD0(f,i)/sum(fz$fc(fz,i),FD0(fz,i)); FD0(f,i)$fc(f,i)=FD0(f,i)*PVA0(i)*X0(i)/WF0(f);
QF(i)=Q0(i)-sum(j,ica(i,j)*X0(j)); abort$(smin(act,QF(act))<=0) 'qf'; QG0(i)=0.2*QF(i); QH0(i)=0.6*QF(i); QI0(i)=QF(i)-QG0(i)-QH0(i);
YH0=sum((f,i),WF0(f)*FD0(f,i)); mps=1-sum(i,PQ0(i)*QH0(i))/(YH0*(1-ty)); bt(i)=PQ0(i)*QH0(i)/sum(j,PQ0(j)*QH0(j)); FS(f)=sum(i,FD0(f,i)); cw(i)=QH0(i)/sum(j,QH0(j)); CPI0=sum(i,cw(i)*PQ0(i));
FS0=sum(i,pwm(i)*M0(i)-pwe(i)*E0(i)); GS0=ty*YH0+sum(i,tx(i)*PX0(i)*X0(i)+tm(i)*pwm(i)*EXR0*M0(i))-sum(i,PQ0(i)*QG0(i));
al(f,i)$fc(f,i)=WF0(f)*FD0(f,i)**(1-rho)/sum(fz$fc(fz,i),WF0(fz)*FD0(fz,i)**(1-rho)); ad(i)$act(i)=X0(i)/sum(f$fc(f,i),al(f,i)*FD0(f,i)**rho)**(1/rho);
dl(i)$im(i)=PM0(i)*M0(i)**(1/sig)/(PM0(i)*M0(i)**(1/sig)+PD0(i)*D0(i)**(1/sig)); aq(i)$act(i)=Q0(i)/((dl(i)*M0(i)**rho)$im(i)+(1-dl(i))*D0(i)**rho)**(1/rho); de(i)$ex(i)=E0(i)/D0(i)/(PE0(i)/PD0(i))**2;
Variables X(i),E(i),M(i),D(i),Q(i),FD(f,i),WF(f),WD(f,i),PX(i),PVA(i),PD(i),PM(i),PE(i),PQ(i),QH(i),QI(i),QG(i),EXR,YH,IADJ,CPI,PREM(i),TFP(i); Variables WALRAS,FSAV,GSAV;
Equations q_X(i),q_FD(f,i),q_PX(i),q_Q(i),q_M(i),q_E(i),q_XD(i),q_PM(i),q_PE(i),q_PXD(i),q_PQ(i),q_YH,q_QH(i),q_QI(i),q_MK(i),q_GS,q_CA,q_CPI,q_SI,q_F(f);
q_X(i)$act(i).. X(i) =e= ad(i)*TFP(i)*sum(f$fc(f,i),al(f,i)*FD(f,i)**rho)**(1/rho);
q_FD(f,i)$fc(f,i).. WF(f)*WD(f,i) =e= PVA(i)*X(i)*al(f,i)*FD(f,i)**(rho-1)/sum(fz$fc(fz,i),al(fz,i)*FD(fz,i)**rho);
q_PX(i)$act(i).. PX(i)*(1-tx(i)) =e= PVA(i)+sum(j,ica(j,i)*PQ(j));
q_Q(i)$act(i).. Q(i)*1.0 =e= aq(i)*((dl(i)*M(i)**rho)$im(i)+(1-dl(i))*D(i)**rho)**(1/rho);
q_M(i)$im(i).. M(i) =e= D(i)*(PD(i)/PM(i)*dl(i)/(1-dl(i)))**sig;
q_E(i)$ex(i).. E(i) =e= de(i)*D(i)*sqr(PE(i)/PD(i));
q_XD(i)$act(i).. X(i) =e= D(i)+E(i);
q_PM(i)$im(i).. PM(i) =e= pwm(i)*(1+tm(i)+PREM(i))*EXR;
q_PE(i)$ex(i).. PE(i) =e= pwe(i)*EXR;
q_PXD(i)$act(i).. PX(i)*X(i) =e= PD(i)*D(i)+PE(i)*E(i);
q_PQ(i)$act(i).. PQ(i)*Q(i) =e= PD(i)*D(i)+PM(i)*M(i);
q_YH.. YH =e= sum((f,i),FD(f,i)*WF(f)*WD(f,i));
q_QH(i)$act(i).. PQ(i)*QH(i) =e= bt(i)*(1-mps)*(1-ty)*YH;
q_QI(i)$act(i).. QI(i) =e= IADJ*QI0(i);
q_MK(i)$act(i).. Q(i) =e= sum(j,ica(i,j)*X(j))+QH(i)+QI(i)+QG(i);
q_GS.. GSAV =e= ty*YH+sum(i,tx(i)*PX(i)*X(i)+tm(i)*pwm(i)*EXR*M(i)-PQ(i)*QG(i));
q_CA.. sum(i,pwm(i)*(1+PREM(i))*M(i)) =e= sum(i,pwe(i)*E(i)) + FSAV;
q_CPI.. CPI =e= sum(i,cw(i)*PQ(i));
q_SI.. mps*(1-ty)*YH+GSAV+EXR*FSAV =e= sum(i,PQ(i)*QI(i)) + WALRAS;
q_F(f)$ff(f).. sum(i,FD(f,i)) =e= FS(f);
Model mod1 /q_X,q_FD,q_PX,q_Q,q_M,q_E,q_XD,q_PM,q_PE,q_PXD,q_PQ,q_YH,q_QH,q_QI,q_MK,q_GS,q_CA,q_CPI,q_SI,q_F/;
X.l(i)=X0(i)*uniform(0.95,1.05); E.l(i)=E0(i)*uniform(0.95,1.05); M.l(i)=M0(i)*uniform(0.95,1.05); D.l(i)=D0(i)*uniform(0.95,1.05); Q.l(i)=Q0(i)*uniform(0.95,1.05); FD.l(f,i)=FD0(f,i)*uniform(0.95,1.05); PX.l(i)=PX0(i)*uniform(0.95,1.05); PVA.l(i)=PVA0(i)*uniform(0.95,1.05); PD.l(i)=PD0(i)*uniform(0.95,1.05); PM.l(i)=PM0(i)*uniform(0.95,1.05); PE.l(i)=PE0(i)*uniform(0.95,1.05); PQ.l(i)=PQ0(i)*uniform(0.95,1.05); QH.l(i)=QH0(i)*uniform(0.95,1.05); QI.l(i)=QI0(i)*uniform(0.95,1.05); WF.l(f)=WF0(f)*uniform(0.95,1.05); WD.l(f,i)=1; EXR.l=EXR0*uniform(0.95,1.05); YH.l=YH0*uniform(0.95,1.05); IADJ.l=1; GSAV.l=GS0; WALRAS.l=0;
X.fx(i)$(not act(i))=0; D.fx(i)$(not act(i))=0; Q.fx(i)$(not act(i))=0; QH.fx(i)$(not act(i))=0; QI.fx(i)$(not act(i))=0; M.fx(i)$(not im(i))=0; E.fx(i)$(not ex(i))=0; FD.fx(f,i)$(not fc(f,i))=0; QG.fx(i)=QG0(i); FSAV.fx=FS0; PREM.fx(i)=0; TFP.fx(i)=1; CPI.fx=CPI0; 
WD.fx(f,i)=1; mod1.holdfixed=1; option nlp=ipopt, reslim=12; Solve mod1 using nlp maximizing YH;
WD.lo('cap',i)$fc('cap',i)=1e-4; WD.up('cap',i)$fc('cap',i)=inf; WD.lo('cap',i)=1e-4; WD.up('cap',i)=inf; FD.fx('cap',i)=FD0('cap',i); WF.fx('cap')=WF0('cap');
mod1.holdfixed=1; option nlp=ipopt, reslim=12; Solve mod1 using nlp maximizing YH;
CPI.lo=-inf;CPI.up=inf; CPI.l=CPI0; EXR.fx=EXR0; FSAV.lo=-inf;FSAV.up=inf; FSAV.fx=FS0; EXR.lo=0.001;EXR.up=inf; CPI.lo=0.9*CPI0; CPI.up=1.1*CPI0; IADJ.l=1.1; mod1.holdfixed=1; option nlp=ipopt, reslim=12; Solve mod1 using nlp maximizing YH;
tm(i)=0; tx(i)$act(i)=0.08; mod1.holdfixed=1; option nlp=ipopt, reslim=12; Solve mod1 using nlp maximizing YH;
