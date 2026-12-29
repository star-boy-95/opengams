import pathlib,json,urllib.request as u,urllib.parse,hashlib
for repo in 'datejada/SIGASUS iDesignRES/GGM gunthecl/prosumage chauenstein/COALMOD-World_v2.0'.split():
 r=repo.split('/')[1];a=json.load(open(r+'.json'))
 for i in a['tree']:
  p=i['path'];f=pathlib.Path(r,p)
  if r=='prosumage' and '/Modified_MCP/' not in p:continue
  if f.exists() or '..' in f.parts or p.startswith('/') or not (p.endswith(('.gms','.inc','.csv','README.md','LICENSE','Reference_a.gdx','4_0_results.gdx','4_0_var.gdx','Spain.gdx','4_0_inputs.gdx','Spain.xlsx','results.gdx','results.xlsx','high_demand.xlsx','Output_CMW_v2-0.xlsx','LICENSE.txt','read_data.txt','input_data.txt','export_xls.txt','calibration.txt','Data_input.gdx','time_series.gdx'))):continue
  try:
   data=u.urlopen('https://raw.githubusercontent.com/'+repo+'/'+a['sha']+'/'+urllib.parse.quote(p),timeout=60).read()
   assert hashlib.sha1(b'blob %d\0'%len(data)+data).hexdigest()==i['sha']
   f.parent.mkdir(parents=True,exist_ok=True);f.write_bytes(data)
  except Exception as e:print(p,e)
