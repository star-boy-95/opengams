from run import *
import openpyxl,math,csv
w=openpyxl.load_workbook('SIGASUS/results.xlsx',data_only=True).active
rows=list(csv.reader(open('cells-SIGASUS.csv')))
for i,(_,ref,val,tag) in enumerate(rows):
 assert math.isclose(w.cell(i//2+2,i%2+2).value,0 if ref=='Eps' else float(ref),abs_tol=1e-9)
print(opengams.__file__,'SIGASUS 22 cells confirmed')
for p in [base/'GGM/MGET_v0_2_0.gms',next(base.glob('prosumage/**/DIETER.gms'))]:
 with tempfile.TemporaryDirectory(dir=base) as d:
  work=Path(d,'work');shutil.copytree(p.parent,work)
  for f in work.glob('*.gms'):f.write_text(re.sub(r'(?im)^\$call.*','',f.read_text(errors='replace')))
  print(p,opengams.__file__)
  try:opengams.run_gams((work/p.name).read_text().split('$INCLUDE report.gms')[0],base_dir=str(work),filename=p.name,allow_file_io=True,allow_exec=False)
  except Exception as e:print(repr(e)[:300])
