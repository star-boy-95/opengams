from pathlib import Path
import shutil,os,re
w=Path(os.environ["WORK"])/"timing"
w.mkdir(exist_ok=True)
for p in ["Cargo.toml","Cargo.lock"]:shutil.copy2(p,w/p)
for p in ["opengams-native","opengams-engine"]:shutil.copytree(Path("crates")/p,w/"crates"/p,dirs_exist_ok=True)
os.chdir(w/"crates/opengams-engine/src")
p=Path("proof/quadratic.rs")
s=p.read_text().replace('let mut budget = LIMIT;', '''let mut budget = LIMIT;
    eprintln!("TRACE begin {} {} {}",t.actions.len(),p.cols.len(),p.rows.len());''').replace('''    for ((r, &root), &tol)''','''    eprintln!("TRACE expanded {}",budget);
    for ((r, &root), &tol)''').replace('''let original = Poly::original(&r.expression, &mut budget)?;''','''let Some(original)=Poly::original(&r.expression,&mut budget) else{
 eprintln!("TRACE orig {} {} {} {:?}",r.line,r.expression.len(),budget,r.expression.iter().filter_map(|s|match s{Step::Function(n)=>Some(*n),Step::Extremum(_)=>Some("minmax"),Step::SmoothMin(_)=>Some("smooth"),Step::Binary(Op::Pow)=>Some("pow"),Step::Absent(_)=>Some("absent"),_=>None}).take(12).collect::<Vec<_>>());
 return None;};''').replace('''        if !original.agrees(&polys[root], p, x, tol)? {
            return Some(false);
        }''','''        let verdict=original.agrees(&polys[root],p,x,tol);
        if verdict!=Some(true){
          eprintln!("TRACE disagreement {} {} {:?} {}",r.line,r.expression.len(),verdict,budget);
          return verdict;
        }''').replace('''        Some(lost <= 1e-3 * tolerance && local <= tolerance)''','''        if lost>1e-3*tolerance||local>tolerance{
           eprintln!("TRACE lost={} finite={} local={} tiny={}",lost>1e-3*tolerance,lost.is_finite(),local>tolerance,tolerance<1e-6);
        }
        Some(lost <= 1e-3 * tolerance && local <= tolerance)''')
p.write_text(s)
p=Path('model.rs');p.write_text(p.read_text().replace('self.before = Some(self.snapshot());','self.before = Some(serde_json::Value::Null);'))
p=Path("proof/quadratic.rs")
s=p.read_text()
a=s.index("    fn original(");b=s.index("    fn agrees",a)
v=s[a:b].replace('for &op in ops {','for (i,&op) in ops.iter().enumerate(){').replace(' _ => return None,\n            };',' _ => {eprintln!("TRACE unmatched {i} {:?}",op);return None;},\n            };').replace('return None;','eprintln!("TRACE none {}",line!());return None;')
v=v.replace('let c = b.constant()?;', 'let c = b.constant().or_else(||{eprintln!("TRACE nonconstant {i} {:?}",op);None})?;').replace('a.times(&b, budget)?','a.times(&b, budget).or_else(||{eprintln!("TRACE times {i}");None})?').replace('a.times(&a, budget)?','a.times(&a, budget).or_else(||{eprintln!("TRACE square {i}");None})?')
s=s[:a]+v+s[b:];s=s.replace('.take(12).collect::<Vec<_>>()','.collect::<std::collections::BTreeSet<_>>()')
p.write_text(s)
