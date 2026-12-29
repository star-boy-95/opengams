import urllib.request as u,json
for repo,path in [('iDesignRES/GGM','MGET_v0_2_0.lst'),('gunthecl/prosumage','Code/Prosumage_Opt/Dieter_Module/Modified_MCP/DIETER.lst')]:
 r=repo.split('/')[1];sha=json.load(open(r+'.json'))['sha']
 url='https://raw.githubusercontent.com/'+repo+'/'+sha+'/'+path
 try:
  with u.urlopen(u.Request(url,headers={'Range':'bytes=0-190000'}),timeout=40) as f:
   b=f.read(190001);print(r,len(b));open(r+'/start.lst.part','wb').write(b)
 except Exception as e:print(e)
