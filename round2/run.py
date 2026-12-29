import opengams,sys,os,signal,tempfile,shutil,json,re,traceback
from pathlib import Path
base=Path.cwd()
sys.path.insert(0,str(base/'tool'))
import compare
def run(p,s,out):
 print(p,opengams.__file__,flush=True)
 with tempfile.TemporaryDirectory(dir=base) as d:
  try:
   os.chdir(d);f=Path(d,p.name);f.write_text(s);signal.alarm(300)
   if p.with_suffix('.lst').exists():
    a=compare.parse_gams_lst(p.with_suffix('.lst'))
    compare._worker_run(str(f),None,False,{},'og.json','og.lst')
    b=json.load(open('og.json'));r=compare.compare_listing_with_og(a,b);r.pop('og_elapsed_s',None)
    if Path('og.lst').exists():shutil.copy('og.lst',out.with_suffix('.txt'))
    print(r['counts'],r['og_error'])
   else:
    c=opengams.run_gams(s,base_dir=d,filename=p.name,allow_file_io=True,allow_exec=False)
    r={'messages':[str(x.result.message) for x in c.solves],'solves':[[x.result.model_status.value,x.result.solve_status.value,x.problem.num_eqs,x.problem.num_vars] for x in c.solves]}
    print(len(c.solves),list(c.params))
    for k,v in c.params.items():
     if re.match('result|summary|report|tests',k,re.I):r[k]=[[list(i),float(n)] for i,n in v.values.items()]
   out.write_text(json.dumps(r,indent=1,default=str))
  except Exception as e:
   print(type(e),str(e)[:280]);out.write_text(json.dumps({'error':traceback.format_exc()}))
  finally:signal.alarm(0);os.chdir(base)
if __name__=='__main__':
 for a in sys.argv[1:]:
  p=Path(a).resolve();s=p.read_text(errors='replace')
  run(p,s,base/(p.stem+'.json' if p.parent.name=='mark' else 'out-'+p.stem+'.json'))
