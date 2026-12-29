from pathlib import Path
import shutil,os,re
w=Path(os.environ["WORK"])/"timing"
w.mkdir(exist_ok=True)
for p in ["Cargo.toml","Cargo.lock"]:shutil.copy2(p,w/p)
for p in ["opengams-native","opengams-engine"]:shutil.copytree(Path("crates")/p,w/"crates"/p,dirs_exist_ok=True)
os.chdir(w/"crates/opengams-engine/src")
p=Path("generate.rs");s=p.read_text()
a=s.index("    b.p.validate(rt, s)?;")
s=s[:a]+'''    if let Some(path)=std::env::var_os("OG_PRIVATE_INSPECT"){
        let mut used=vec![vec![];b.p.cols.len()];
        for (i,r) in b.p.rows.iter().enumerate(){
            for step in &r.expression{
                if let Step::Column(j)=step {
                    if used[*j].last()!=Some(&i){used[*j].push(i);}
                }
            }
        }
        let cols=b.p.cols.iter().map(|c|(&c.name,rt.labels.key(&c.key),c.lo==c.up)).collect::<Vec<_>>();
        let rows=b.p.rows.iter().map(|r|(&r.name,rt.labels.key(&r.key),r.line,r.affine.is_some(),r.expression.len())).collect::<Vec<_>>();
        let _=std::fs::write(path,serde_json::to_string(&(cols,rows,used)).unwrap());
        return Err(Diagnostic::gap(s.line,"inspection complete"));
    }
''' +s[a:]
p.write_text(s)
