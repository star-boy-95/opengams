from run import *
from opengams.gdx.exchange import open_data
for repo,pattern,lic in [('iDesignRES/GGM','MGET*.gms','MIT'),('chauenstein/COALMOD-World_v2.0','0*.gms','MIT'),('gunthecl/prosumage','**/DIETER.gms','No root license established'),('datejada/SIGASUS','SIGASUS.gms','MIT')]:
 name=repo.split('/')[1];p=next((base/name).glob(pattern))
 (base/name/'SOURCE.md').write_text('https://github.com/'+repo+'/tree/'+json.load(open(name+'.json'))['sha']+'\n'+lic+'\n')
 if name=='SIGASUS':continue
 for f in p.parent.rglob('*.gdx'):
  if 'results' in f.name or '_var' in f.name:
   a=open_data(str(f)).load_all()
   print(f,opengams.__file__,len(a),sum(len(v.records) for v in a.values()),[(k,v.kind,len(v.records)) for k,v in list(a.items())[:6]])
 for edit in ([True] if name!='COALMOD-World_v2.0' else []):
  with tempfile.TemporaryDirectory(dir=base) as d:
   try:
    work=Path(d,'work');shutil.copytree(p.parent,work);os.chdir(work)
    print(name,edit,opengams.__file__)
    if name=='prosumage':
     f=Path('dataload.gms');f.write_text(re.sub(r'(?im)^[$]call.*','',f.read_text(errors='replace')))
    if name=='GGM':
     f=Path('load_input_from_Excel_v0_2_0.gms');f.write_text(re.sub(r'(?im)^\$call.*','',f.read_text().split('%Verify%')[0]))
     Path('cases/Spain_case').rename('cases/spain_case')
     f=Path(p.name);f.write_text(f.read_text().replace('$INCLUDE load_input_from_Excel_v0_2_0.gms','').split('$INCLUDE report.gms')[0])
    signal.alarm(300)
    c=opengams.run_gams(Path(p.name).read_text(errors='replace'),filename=p.name,base_dir=str(work),allow_file_io=True,allow_exec=False)
    print([(x.result.message,x.result.objective_value) for x in c.solves])
   except Exception as e:print(str(e)[:500])
   finally:os.chdir(base);signal.alarm(0)
