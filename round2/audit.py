import glob,json,collections
for i in range(-1,134):
 try:a=json.load(open(f'list{i}.json'))
 except:continue
 if a.get('error'):print(i,a['error'][-160:]);continue
 c=a['counts'];s=a['solve_comparisons'];print(i,a['gams_solves'],a['og_solves'],str(a['og_error'])[:80],len(a['unparsed_lines']),c['numbers_compared'],c['numbers_not_compared'],[(k,v['different']) for k,v in a['by_category'].items() if v['different']],[(v['gams_mstat'],v['og_mstat'],v['gams_obj'],v['og_obj']) for v in s if v['obj_verdict']=='different' or v['og_mstat']!=v['gams_mstat']][:2])
