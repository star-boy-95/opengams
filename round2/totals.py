from pathlib import Path
import json,csv,collections
C=collections.Counter
def load(p):return json.loads(Path(p).read_text())
ls=[];xl=[];l=C();x=C();m=C();statuses=C();sims=0
for i in range(1,133):
 f=Path(f'list{i}.json')
 if not f.exists():continue
 a=load(f);c=C(a['counts']);s=a['solve_comparisons'];assert not a['unparsed_lines']
 c['different']-=a['by_category']['display']['extra_in_og']
 assert c['total_gams_numbers']==c['numbers_compared']+c['numbers_not_compared']
 assert c['numbers_compared']==sum(c[k] for k in ('equal_exact','equal_close','eps_vs_zero','different'))
 l.update(c)
 for k in ('eq_marginal','var_marginal'):m.update(a['by_category'][k])
 p=Path(open('collect.log').read().splitlines()[i-1]);src=Path(*p.parts[:2]);url,lic,*_= (src/'SOURCE.md').read_text().splitlines()
 lic={'GNU GENERAL PUBLIC LICENSE':'GPL-3.0','BSD 2-Clause License':'BSD-2','None found':'—'}.get(lic,lic)
 g=s[0];sz=g['gams_size'];st=[]
 for z in s:
  for k in ('mstat','sstat'):statuses[z['gams_'+k]==z['og_'+k]]+=1
  st.append(f"{z['gams_mstat']}/{z['gams_sstat']}→{z['og_mstat']}/{z['og_sstat']}")
 why={2:'same 24, levels differ',3:'same 3184, levels differ',4:'both infeasible, objective NA',5:'5358.2 vs 5189.2, no prices',6:'516.8507 vs 515.1155',7:'515.6123 vs 512.0006',8:'same 515.255, levels differ',9:'621.843 vs 621.8763',10:'715.1155, no prices',11:'no incumbent vs 2115.1155',12:'same 515.0918 rounded',15:'source changed, 5 fewer rows',16:'same 2487 and 2019, levels differ',33:'failed iterate, see below',35:'4000, local status',37:'8, local status',114:'3 alternative prices'}.get(i,'match incl. EPS/close')
 ls.append(f"|{i}|[{src.name} · {p.relative_to(src).with_suffix('')}]({url}) {url[-40:-30]} · {lic}|{g['type']} {sz['eq']}×{sz['var']} ×{len(s)}|{a['gams_version']} {g['gams_solver']}|{', '.join(dict.fromkeys(st))}|{c['numbers_compared']}/{c['total_gams_numbers']}|{c['equal_exact']}/{c['equal_close']}/{c['eps_vs_zero']}/{c['different']}|{why}|")
for p in sorted(Path('.').glob('cells-*.csv')):
 n=p.stem[6:];a=load('sim-'+n+'.json')
 if 'error' in a or n.startswith('Table'):a=load('checksim-'+n+'.json')
 c=C(row[-1] for row in csv.reader(p.open()));x.update(c);s=a['solves']
 if n!='SIGASUS':sims+=len(s)
 size='; '.join(dict.fromkeys(f'{e}×{v}' for _,_,e,v in s))
 tag='repaired DISPLAY' if n.startswith(('Fig4','Fig6')) else 'export omitted' if Path('raw-'+n+'.json').exists() else 'as supplied'
 xl.append(f"|{n}|{len(s)} × {size}|{c.total()}|{c['tight']}|{c['close']}|{c['diff']}|{tag}|")
print(len(ls),l,m,statuses,len(xl),sims,x)
Path('listing-table.md').write_text('\n'.join(ls));Path('workbook-table.md').write_text('\n'.join(xl))
