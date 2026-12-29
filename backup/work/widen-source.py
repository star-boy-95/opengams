from pathlib import Path
p=Path("source.rs")
s=Path(__file__).with_name("source-prev.rs").read_text()
s=s.replace("use std::collections::HashMap;", """use std::collections::HashMap;
use std::path::PathBuf;
use condition::{BRANCHES, Branch, Context};
mod condition;
pub(crate) mod files;""")
s=s.replace("#[derive(Default, Debug)]\npub struct Source",'''#[derive(Debug)]
struct Input {
    name: Option<String>,
    parent: Option<(usize, usize)>,
}

#[derive(Default, Debug)]
pub struct Source''')
s=s.replace("    modes: Vec<Modes>,","""    modes: Vec<Modes>,
    inputs: Vec<Input>,
    locations: Vec<(usize,usize)>,
    current: (usize,usize),""")
s=s.replace("        self.modes.push(modes);","""        self.modes.push(modes);
        self.locations.push(self.current);""")
s=s.replace("    pub fn modes(&self,",'''    fn location(&self,mut err:Diagnostic,mut id:usize)->Diagnostic{
        if let Some(file)=self.inputs.get(id){
            err.file.clone_from(&file.name);
            while let Some((parent,line))=self.inputs[id].parent {
                err.chain.push((self.inputs[parent].name.clone(),line));
                id=parent;
            }
            err.chain.reverse();
        }
        err
    }
    pub fn locate(&self,mut err:Diagnostic)->Diagnostic{
        if let Some(&(id,n))=self.locations.get(err.line.saturating_sub(1)){
            err.line=n;
            return self.location(err,id);
        }
        err
    }
    pub fn modes(&self,''')
s=s.replace("    global: Vars,","""    global: Vars,
    env: Vars,
    parents: Vec<Vars>,
    args: Option<Vec<String>>,
    path: PathBuf,
    primary: PathBuf,
    gams: Vars,
    io: bool,""")
s=s.replace(".or_else(|| self.global.get(name))", """.or_else(|| self.parents.iter().rev().find_map(|scope|scope.get(name)))
            .or_else(|| self.global.get(name))""")
s=s.replace("fn expand(&self, text: &str, line: usize)", "fn expand(&self, text: &str, line: usize, flat:usize)")
s=s.replace("            if let Some((name, end)) = rest.split_once('%')",'''            if let Some(args)=&self.args && rest.starts_with(|c:char|c.is_ascii_digit()||c=='*'){
                if let Some(rem)=rest.strip_prefix('*'){
                    out.push_str(&args.join(" "));
                    tail=rem;
                }else{
                    let n=rest.bytes().take_while(u8::is_ascii_digit).count();
                    if &rest[..n]=="0"{out.push_str(&self.path.to_string_lossy());}
                    else if n<6 && let Some(v)=rest[..n].parse::<usize>().ok().and_then(|i|i.checked_sub(1)).and_then(|i|args.get(i)){
                        out.push_str(v);
                    }
                    tail=&rest[n..];
                }
            }else if let Some((name, end)) = rest.split_once('%')''')
s=s.replace('''                } else if key == "system.line" || key == "system.incline" {
                    out.push_str(&line.to_string());
                } else if key.contains('.') {
                    return Err(Diagnostic::gap(
                        line,
                        format!("compile-time variable %{name}%"),
                    ));
''','''                } else if let Some((family,k))=key.split_once('.') {
                    let require=||if !self.io{Err(Diagnostic::lex(line,1,format!("%{key}% is disabled in restricted/Studio mode")))}else{Ok(())};
                    let value=match (family,k){
                        ("system","line")=>flat.to_string(),
                        ("system","incline")=>line.to_string(),
                        ("system","dirsep")=>"/".to_owned(),
                        ("system","filesys")=>"UNIX".to_owned(),
                        ("system","nullfile")=>"/dev/null".to_owned(),
                        ("system","gamsrelease")=>"55.2".to_owned(),
                        ("system","fn"|"fp"|"fe"|"ifile"|"incname")=>{
                            require()?;
                            match k {
                                "fn"=>self.primary.file_stem().unwrap_or_default().to_string_lossy().into_owned(),
                                "fp"=>self.primary.parent().map_or_else(String::new,|p|format!("{}/",p.display())),
                                "fe"=>self.primary.extension().map_or_else(String::new,|e|format!(".{}",e.to_string_lossy())),
                                "incname"=>self.path.to_string_lossy().into_owned(),
                                _=>self.primary.to_string_lossy().into_owned(),
                            }
                        }
                        ("system",_)=>return Err(Diagnostic::lex(line,1,format!("Unsupported system variable %{key}%"))),
                        ("sysenv",k)=>self.env.get(k).cloned().unwrap_or_else(||format!("%{name}%")),
                        ("gams","wdir"|"workdir"|"scrdir"|"optdir")=>{
                            require()?;
                            let mut cwd=std::env::current_dir().unwrap_or_default();
                            if let Some(dir)=self.gams.get(k){cwd.push(dir);}
                            format!("{}/",cwd.display())
                        }
                        ("gams",k) if self.gams.contains_key(k)=>self.gams[k].clone(),
                        ("gams",_)=>return Err(Diagnostic::gap(line,format!("compile-time variable %{name}%"))),
                        ("system","")=>String::new(),
                        _=>format!("%{name}%"),
                    };
                    out.push_str(&value);
'''.replace('                        ("system","")=>String::new(),\n',''))
s=s.replace('struct Comments {','#[derive(Clone)]\nstruct Comments {')
a=s.index("pub fn preprocess(")
b=s.index('            "title" =>',a)
s=s[:a]+Path(__file__).with_name("source-head").read_text()+s[b:]
a=s.index('            "exit" | "stop"')
b=s.index('            "onwarning"',a)
s=s[:a]+Path(__file__).with_name("source-extra").read_text()+s[b:]
a=s.index('        if !matches!(tail.trim()')
b=s.index('#[cfg(test)]',a)
s=s[:a]+Path(__file__).with_name("source-end").read_text()+s[b:]
s=s.replace('compile_value(expr, line, &result)','compile_value(expr, line, result)')
s=s.replace('                    map.remove(&key.to_lowercase());','''                    if map.remove(&key.to_lowercase()).is_none() && name=="drop" {
                        for outer in vars.parents.iter_mut().rev(){
                            if outer.remove(&key.to_lowercase()).is_some(){break;}
                        }
                    }''')
p.write_text(s)
