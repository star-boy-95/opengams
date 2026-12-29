from run import *
for p in [*base.glob('mark/Fig[46]*gms'),base/'mark/Table A2-2.gms',base/'SIGASUS/SIGASUS.gms']:
 s=p.read_text(errors='replace');short=re.split(r'(?im)^execute_unload\b',s)[0]
 if 'RESULTS1ax RESULTS1b' in s:
  run(p,s,base/('check-'+p.stem+'.json'))
  short=short.replace('RESULTS1ax RESULTS1b','RESULTS1ax, RESULTS1b')
 run(p,short,base/('checksim-'+p.stem+'.json'))
