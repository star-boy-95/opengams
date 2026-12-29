from run import *
from opengams.gdx.excel import run_gdxxrw
p=next(base.glob('COAL*/0*.gms'))
with tempfile.TemporaryDirectory(dir=base) as d:
 work=Path(d,'work');shutil.copytree(p.parent,work);os.chdir(work)
 print(opengams.__file__)
 signal.alarm(300)
 print(run_gdxxrw('gdxxrw Input_Data/Input_data_v2-0_BY2015_high_demand.xlsx o=input_data.gdx @input_data.txt',str(work)))
 f=next(work.glob('2*.gms'));f.write_text(re.sub(r'(?im)^\$call.*','',f.read_text(errors='replace')))
 f=next(work.glob("4*.gms"));f.write_text(f.read_text().replace("$batinclude 7-1","* 7-1"))
 c=opengams.run_gams(Path(p.name).read_text(errors='replace').replace('$include 7-2','* 7-2'),filename=p.name,base_dir=str(work),allow_file_io=True,allow_exec=False)
 print([(x.result.message,x.result.model_status,x.result.solve_status,x.problem.num_eqs,x.problem.num_vars) for x in c.solves])
