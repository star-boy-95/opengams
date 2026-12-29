from pathlib import Path
import shutil,os,re
w=Path(os.environ["WORK"])/"timing"
w.mkdir(exist_ok=True)
for p in ["Cargo.toml","Cargo.lock"]:shutil.copy2(p,w/p)
for p in ["opengams-native","opengams-engine"]:shutil.copytree(Path("crates")/p,w/"crates"/p,dirs_exist_ok=True)
os.chdir(w/"crates/opengams-engine/src")
with open("lib.rs","a") as f:f.write("""
struct Elapsed(&'static str,usize,std::time::Instant);
impl Drop for Elapsed{fn drop(&mut self){
 let d=self.2.elapsed().as_secs_f64();
 if d>=0.001{eprintln!("TIME {} {} {d:.6}",self.0,self.1);}
}}
""")
for p,areas in {
"lib.rs":[("pub fn run(","total","0")],
"source.rs":[("pub fn preprocess(","pp","0")],
"parser.rs":[("pub fn parse(","parse","source.text.len()")],
"source/exchange.rs":[("pub fn directive<","directive","ctx.line"),("pub(super) fn embedded(","host","ctx.line"),("    fn read(","read","self.ctx.line")],
"runtime.rs":[("pub(crate) fn install_declarations(","install","self.program.statements.len()"),("pub fn run(","run","0"),("fn execute(&mut self","execute","stmt.line()"),("pub fn snapshot(","snapshot","0")],
"check.rs":[("pub fn check<","check","0")],
"domains.rs":[("pub fn declare(","declare","item.line")],
"gdx/reader.rs":[("fn read_records(","gdx","0")],
"runtime/exchange.rs":[("fn import(","import","symbol.records.len()")],
"runtime/put.rs":[("fn put_statement(","put","p.line")],
}.items():
 path=Path(p)
 s=path.read_text()
 for needle,name,num in areas:
  i=s.find(needle)
  if i<0: print("missing",needle);continue
  start=s.index("{",i)+1
  s=s[:start]+f' let _elapsed=crate::Elapsed("{name}",{num},std::time::Instant::now());'+s[start:]
 path.write_text(s)
path=Path("runtime.rs")
s=path.read_text()
a=s.index('    fn assign(')
s=s[:a]+'''    fn shape(&self,id:Id,axes:&[Id])->String{
 let shape=|id|self.shape(id,axes);
 let parts=|args:&[Id]|args.iter().copied().map(shape).collect::<Vec<_>>().join(",");
 match &self.program.exprs[id].expr{
 Expr::Ref(r)=>self.refshape(r,axes),
 Expr::Number(x)=>if *x==0.{"0".into()}else if *x==1.{"1".into()}else{"n".into()},
 Expr::Text(_)=>"s".into(),Expr::Tuple(v)=>format!("({})",parts(v)),
 Expr::Not(id)=>format!("not {}",shape(*id)),Expr::Neg(id)=>format!("-{}",shape(*id)),
 Expr::Call(name,v)=>format!("{}({})",if matches!(name.as_str(),"sum"|"smin"|"smax"|"ord"|"card"|"sameas"|"prod"|"min"|"max"|"abs"){name}else{"call"},parts(v)),
 Expr::Binary(op,x,y)=>format!("({} {:?} {})",shape(*x),op,shape(*y))
 }}
 fn refshape(&self,r:&Reference,axes:&[Id])->String{
 if r.args.is_empty(){
  if let Some(n)=axes.iter().position(|&id|matches!(&self.program.exprs[id].expr,Expr::Ref(x) if x.name==r.name)){return format!("i{n}");}
 }
 let kind=if self.params.contains_key(&r.name){"P"}else if self.set(&r.name).is_some(){"S"}else if self.field(&r.name).is_some(){"F"}else{"?"};
 let a=if matches!(r.attr.as_str(),"l"|"lo"|"up"|"fx"|"m"|"val"|"ord"|"scale"){&r.attr}else{""};
 format!("{kind}.{a}({})",r.args.iter().map(|&id|self.shape(id,axes)).collect::<Vec<_>>().join(","))
 }
'''+s[a:]
s=s.replace('        let line = target.line;', '''        let line = target.line;
        if matches!(line,0|0|0|0|0|0|0|0|0|0|0|0){
        eprintln!("SHAPE {line}: {} $ {:?} = {}",self.refshape(target,&target.args),cond.map(|id|self.shape(id,&target.args)),self.shape(value,&target.args));
        }''')
path.write_text(s)
# Keep this timing copy out of the replay corpus. Time the execution
# before encoding large JSON observations, and print only phase numbers.
path=Path('lib.rs')
s=path.read_text().replace('Ok(()) => json!({"state":rt.snapshot(),"solves":rt.solves}),','Ok(()) => json!({"timed":true}),')
path.write_text(s)
path=Path('runtime.rs')
s=path.read_text().replace('let _elapsed=crate::Elapsed("execute",stmt.line(),std::time::Instant::now());','let _elapsed=crate::Elapsed("execute",stmt.line(),std::time::Instant::now()); if stmt.line()>=0{eprintln!("BEGIN {}",stmt.line());}')
s=s.replace('if matches!(line,0|0|0|0|0|0|0|0|0|0|0|0){','if matches!(line,0|0|0|0|0|0|0|0|0|0|0|0|0) || (line>0&&line<0){')
path.write_text(s)
path=Path('runtime/exchange.rs')
s=path.read_text()
a=s.index('            let (mut symbol, labels, strict, mut replace)')
s=s[:a]+'''            if let Input::File(file)=&input&&let Some(s)=file.symbol(&item.source)&&let Some(dim)=dim&&dim!=s.domain.len(){eprintln!("ARITY {} {:?} {} {} {:?} {:?}",line,kind,dim,s.domain.len(),self.params.get(&name).map(|p|(p.scalar,p.data,p.given,p.values.len())),self.field(&name).map(|p|(p.scalar,p.declared_domain,p.values[0].len())));}
'''+s[a:]
path.write_text(s)
path=Path('fields.rs')
s=path.read_text().replace('if let Some(bulk) = bulk::prepare(self, &plan, r, which, value) {','if let Some(bulk) = bulk::prepare(self, &plan, r, which, value) {eprintln!("BULK {}",r.line);')
path.write_text(s)
path=Path('model.rs')
s=path.read_text().replace('self.before = Some(self.snapshot());','eprintln!("PRESOLVE {} {} {} {}",stmt.line,self.params.values().map(|p|p.values.len()).sum::<usize>(),self.vars.values().map(|f| f.values.iter().map(|v|v.len()).sum::<usize>()).sum::<usize>(),self.sets.values().map(|s|s.elements.len()).sum::<usize>()); self.before = Some(serde_json::Value::Null);')
path.write_text(s)
path=Path('runtime.rs')
s=path.read_text().replace('if stmt.line()>=0','if stmt.line()>=0').replace('line>0&&line<0','line>0&&line<0||line>0&&line<0')
path.write_text(s)
path=Path('runtime.rs')
s=path.read_text().replace('line>0&&line<0','line>0&&line<0')
path.write_text(s)
path=Path('ast.rs')
s=path.read_text().replace('pub struct Expressions(Vec<Node>)','pub struct Expressions(pub Vec<Node>)')
path.write_text(s)
path=Path('runtime/exchange.rs')
s=path.read_text().replace('eprintln!("ARITY', '''{
use crate::ast::{Expr,Control};
fn visit(stmts:&[Statement],name:&str){
 for st in stmts{
 match st {
 Statement::Control(_, Control::If{branches,otherwise})=>{for (_,body) in branches{visit(body,name)} visit(otherwise,name)}
 Statement::Control(_,Control::Iterate(_,body))=>visit(body,name),
 Statement::Declare(items)=>for d in items{if d.name==name{eprintln!("DECL {} {}",d.line,d.domain.len());}},
 Statement::Assign{target,..} if target.name==name=>eprintln!("LHS {} {}",target.line,target.args.len()),
 _=>()
 }
 }
}
visit(&self.program.statements,&name);
let refs=self.program.exprs.0.iter().filter_map(|n|match &n.expr{Expr::Ref(r) if r.name==name=>Some((r.line,r.args.len(),!r.attr.is_empty())),_=>None}).take(10).collect::<Vec<_>>();
eprintln!("REFS {refs:?} point={point} count={}",items.len());
}
eprintln!("ARITY''')
path.write_text(s)
path=Path('lib.rs')
s=path.read_text().replace('out["state"] = rt.snapshot();','out["timed"] = Value::Bool(true);')
path.write_text(s)
path=Path('runtime.rs')
s=path.read_text().replace('line>0&&line<0','line>0&&line<0')
path.write_text(s)
