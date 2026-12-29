import json,urllib.request as u,pathlib
for repo in 'gunthecl/prosumage paopis/REMES-EU chauenstein/COALMOD-World_v2.0 iDesignRES/GGM datejada/SIGASUS sina-04/GAMS-Optimization-Portfolio'.split():
 p=pathlib.Path(repo.split('/')[1]+'.json')
 try:
  if not p.exists():p.write_bytes(u.urlopen('https://api.github.com/repos/'+repo+'/git/trees/HEAD?recursive=1',timeout=25).read())
  a=json.loads(p.read_bytes());print(repo,a['sha'],[i['path'] for i in a['tree'] if i['path'].lower().endswith(('.lst','.gms','.gdx','.xlsx','.csv'))][:15],flush=True)
 except Exception as e:print(e)
