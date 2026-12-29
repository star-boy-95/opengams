from run import *
for p in sorted(Path('mark').resolve().glob('*.gms'))+[base/'SIGASUS/SIGASUS.gms']:
 if p.stem=='mkt shr':continue
 s=p.read_text(errors='replace')
 out=base/('sim-'+p.stem+'.json')
 if out.exists():continue
 run(p,s,out)
 if 'execute runs external code' in out.read_text():
  out.rename(base/('raw-'+p.stem+'.json'))
  run(p,re.split(r'(?im)^execute_unload\b',s)[0],out)
