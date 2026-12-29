import json,collections
rows=json.load(open('corpus/r.json'))
for r in rows:
 ds=[d for d in r['d'] if not d.endswith('order only')]
 if ds: print(r['f'],len(ds),str(ds[:3])[:500])
for kind in (None,'qcp','nlp'):
 items=[x for x in rows if not kind or kind in x['types']]
 print(kind,len(items),collections.Counter((x['a'],x['b']) for x in items))
 timed=[x for x in items if x['a']==x['b']=='ok' and x['sa'] and x['sb']]
 print(len(timed),sum(x['sa'] for x in timed),sum(x['sb'] for x in timed))
print(collections.Counter(d.split(')')[0].split(',')[-1] for x in rows for d in x['d'] if d.endswith("order only")).most_common(10))
