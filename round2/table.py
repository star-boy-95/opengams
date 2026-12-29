from run import *
p=base/'mark/Table A2-2.gms';s=p.read_text()
for tag,alt in [('baseline',s),('symmetric',s.replace('NFX.FX("I1") = 0.25','NFX.FX("I1") = 0.5',1) if False else s.replace('NHX.FX("I1") = 0.5; NHD.FX("I1") = 0.; NFX.FX("I1") = 0.25','NHX.FX("I1") = 0.5; NHD.FX("I1") = 0.; NFX.FX("I1") = 0.5')),('free',s.replace('NHX.FX(I) = NHX.L(I); NFX.FX(I) = NFX.L(I);',''))]:
 run(p,alt,base/f'{tag}.json')
