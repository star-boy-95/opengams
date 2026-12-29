from pathlib import Path
import os,json,re
w=Path(os.environ["WORK"])/'private'
engine=Path('crates/opengams-engine/src')
literals=set(re.findall(r'"([^"\n]{4,})"', ' '.join(x.read_text() for x in engine.rglob("*.rs"))))
for p in sorted(w.glob('manage/*/observed.json')):
 j=json.loads(p.read_bytes());e=j.get('error',j.get('unsupported',{}));m=e.get("message","");print(p.parent.name,e.get("line"),e.get("kind"),m if m in literals else ' '.join(w if w.lower() in 'error missing syntax unexpected token input expected variable table set parameter equation embedded code open failed file cannot no such file or directory cannot find record(s) unsupported invalid unknown python command module value not is declared declaration previous was data already has use without matching include found notsupportederror function argument attribute wrong arguments index labels operator dimensional runtime loop range put include alias multiple of symbol extended option unknown at load directives special control reference time expression comma name number unknown duplicate labels code to for domain the protected direct call scalar assignment statement block nested type'.split() or re.fullmatch('[A-Za-z]+Error',w) else '…' for w in m.replace(':',' ').split())[:146],len(m))
