//! Line-oriented preprocessing, preserving an origin and lexical switches per line.
use crate::error::{Diagnostic, Result, quoted};
use crate::{Job, lexer};
use condition::{BRANCHES, Branch, Context};
use std::collections::{BTreeMap, HashMap};
use std::path::PathBuf;
pub(crate) mod call;
mod condition;
mod constants;
mod echo;
mod embedded;
mod exchange;
pub(crate) mod files;
mod macros;

mod modes;
pub mod undo;
pub(crate) use modes::Mode;
pub use modes::Modes;
const DIRECTIVES: &str = "set setlocal setglobal drop droplocal dropglobal eval evallocal evalglobal setddlist setenv dropenv setargs shift macro include batinclude libinclude if ifi ife ifthen ifthene iftheni elseif elseifi elseife else endif stop error exit abort label goto ontext offtext title stitle hidden double single eject lines stars remark show showfiles showmacros showvariables use999 maxgoto comment log funclibin eolcom inlinecom onecho onechos onechov offecho echo echon onput onputs onputv offput clear gdxin gdxout gdxload gdxloadall declareandload load loaddc loaddcm loaddcr loadm loadr unload call onembeddedcode onembeddedcodes onembeddedcodev offembeddedcode";
/// What to write in place of a directive that economists use.
fn instead(name: &str, rest: &str) -> &'static str {
    let file = rest.split_whitespace().next().unwrap_or_default();
    match name {
        "sysinclude" if file.to_ascii_lowercase().starts_with("mpsge") => {
            ". MPS/GE models are not supported: write the model as an MCP, with a zero profit, a market clearing and an income equation, each matched with its variable"
        }
        "sysinclude" | "libinclude" => {
            ". The include files of GAMS are not part of OpenGAMS: put a copy beside the program and use $batInclude"
        }
        "calltool" => ". Use executeTool, or embedded Python code, for what the tool computes",
        "encrypt" | "decrypt" | "compress" | "decompress" => ". Keep the file as plain text",
        _ => "",
    }
}
const REFUSED: &str = "calltool clearerror clearerrors compress decompress dollar encrypt escape expose gdxunload hiddencall hiddencalltool hide kill loadfiltered loadfilteredm loadfilteredr loadidx maxcol mincol offexpand offnestcom onexpand onnestcom phantom prefixpath protect purge save scratchfilename setcomps setnames slice splitoption sysinclude terminate use205 use225 version xsave";

// The native worker calls this before solver setup adds its own variables.
// Keep the original order for the case-insensitive fallback.
#[cfg(not(target_arch = "wasm32"))]
pub(crate) fn inherited_environment() -> &'static [(String, String)] {
    static ENV: std::sync::OnceLock<Vec<(String, String)>> = std::sync::OnceLock::new();
    ENV.get_or_init(|| {
        std::env::vars_os()
            .map(|(k, v)| {
                (
                    k.to_string_lossy().into_owned(),
                    v.to_string_lossy().into_owned(),
                )
            })
            .collect()
    })
}

#[cfg(target_arch = "wasm32")]
pub(crate) fn inherited_environment() -> &'static [(String, String)] {
    &[]
}

/// On Windows an environment variable has one name, whatever its case.
fn environment_name(name: &str) -> std::borrow::Cow<'_, str> {
    if cfg!(windows) {
        name.to_uppercase().into()
    } else {
        name.into()
    }
}

fn listed(list: &str, key: &str) -> bool {
    list.split_ascii_whitespace().any(|k| k == key)
}

#[derive(Debug)]
struct Input {
    name: Option<String>,
    parent: Option<(usize, usize)>,
}

#[derive(Default, Debug)]
pub struct Source {
    // Only the built-in stochastic library can be registered. No path is
    // resolved and no caller-provided code is loaded.
    pub(crate) libraries: std::collections::BTreeSet<String>,
    pub(crate) scratch: std::rc::Rc<files::Scratch>,
    // All directives and includes of a job share a stream. Runtime draws
    // use an independent generator with the same initial seed.
    random: std::cell::OnceCell<std::cell::RefCell<crate::random::Generator>>,
    pub(crate) aborted_no_error: bool,
    pub title: String,
    pub values_read: BTreeMap<String, Vec<String>>,
    pub(crate) blocks: BTreeMap<usize, crate::host::Block>,
    pub(crate) put_blocks: BTreeMap<usize, Vec<String>>,
    pub(crate) batches: Vec<exchange::Batch>,
    pub compress: Option<bool>,
    pub(crate) errorlevel: i32,
    pub(crate) env: BTreeMap<String, Option<String>>,
    pub text: String,
    pub log: Vec<String>,
    /// What the user should see of the log: not what commands print.
    pub(crate) messages: crate::log::Log,
    modes: Vec<Modes>,
    inputs: Vec<Input>,
    locations: Vec<(usize, usize)>,
    current: (usize, usize),
    /// Of the earlier programs: they come before those of the text.
    pub(crate) labels: crate::ast::Labels,
    pub(crate) acronyms: Vec<String>,
    pub(crate) earlier: std::collections::BTreeSet<String>,
}

impl Source {
    pub(crate) fn uniform(&self, a: f64, b: f64) -> f64 {
        let rng = self
            .random
            .get_or_init(|| std::cell::RefCell::new(crate::random::Generator::new(3141)));
        a + (b - a) * rng.borrow_mut().unit()
    }

    fn location(&self, mut err: Diagnostic, mut id: usize) -> Diagnostic {
        if !err.located
            && let Some(file) = self.inputs.get(id)
        {
            err.located = true;
            err.file.clone_from(&file.name);
            while let Some((parent, line)) = self.inputs[id].parent {
                err.chain.push((self.inputs[parent].name.clone(), line));
                id = parent;
            }
            err.chain.reverse();
        }
        err
    }
    pub fn locate(&self, mut err: Diagnostic) -> Diagnostic {
        if err.located || err.line == 0 {
            return err;
        }
        if let Some(&(id, n)) = self.locations.get(err.line.saturating_sub(1)) {
            err.line = n;
            return self.location(err, id);
        }
        err
    }
    pub(crate) fn origin(&self, line: usize) -> Option<(Option<&str>, usize, bool)> {
        let &(id, original) = self.locations.get(line.checked_sub(1)?)?;
        Some((self.inputs.get(id)?.name.as_deref(), original, id != 0))
    }

    /// Tell the user about a place in the program that is no error.
    pub(crate) fn warn(&self, what: Diagnostic) {
        let at = self.locate(what);
        let file = at.file.map(|name| name + ", ").unwrap_or_default();
        let text = format!("{file}line {}: {}", at.line, at.message);
        self.messages.warn(&text);
    }
    pub fn modes(&self, line: usize) -> Modes {
        self.modes
            .get(line.saturating_sub(1))
            .copied()
            .unwrap_or_default()
    }
    fn check_space(&self, line: usize, extra: usize) -> Result<()> {
        if self.locations.len() >= 4_000_000
            || self.text.len().saturating_add(extra) > 128 * 1024 * 1024
        {
            return Err(Diagnostic::gap(line, "expanded program limit"));
        }
        Ok(())
    }
    fn emit(&mut self, text: &str, modes: Modes) {
        if !self.modes.is_empty() {
            self.text.push('\n');
        }
        self.modes.push(modes);
        self.locations.push(self.current);
        self.text.push_str(text);
    }
}

type Vars = HashMap<String, String>;
#[derive(Default)]
struct Variables {
    scratch: std::rc::Rc<files::Scratch>,
    io_root: Option<PathBuf>,
    reads: Option<std::cell::RefCell<BTreeMap<String, Vec<String>>>>,
    local: Vars,
    scoped: Vars,
    global: Vars,
    env: HashMap<String, Option<String>>,
    env_folded: HashMap<String, Option<String>>,
    macros: HashMap<String, macros::Macro>,
    parents: Vec<Vars>,
    args: Option<Vec<String>>,
    path: PathBuf,
    primary: PathBuf,
    gams: Vars,
    io: bool,
    allow_exec: bool,
}
impl Variables {
    fn get(&self, name: &str) -> Option<&str> {
        self.local
            .get(name)
            .or_else(|| self.scoped.get(name))
            .or_else(|| self.parents.iter().rev().find_map(|scope| scope.get(name)))
            .or_else(|| self.global.get(name))
            .map(String::as_str)
    }
    /// Record what a program read of a variable that a caller can set.
    fn note(&self, key: &str, value: &str) {
        if let Some(reads) = &self.reads {
            let mut reads = reads.borrow_mut();
            let history = reads.entry(key.into()).or_default();
            if history.last().is_none_or(|last| last != value) {
                history.push(value.into());
            }
        }
    }
    fn set_environment(&mut self, name: &str, value: Option<String>) {
        let name = environment_name(name).into_owned();
        if self.env.get(&name) != Some(&value) {
            self.env_folded.insert(name.to_lowercase(), value.clone());
            self.env.insert(name, value);
        }
    }

    /// The exact name comes first, in the program and then in the process.
    /// Otherwise case is ignored as on Windows, and the last one set counts.
    /// Restricted jobs must not read the process environment.
    fn environment(&self, name: &str, line: usize) -> Result<Option<String>> {
        let own = environment_name(name);
        if let Some(value) = self.env.get(own.as_ref()) {
            return Ok(value.clone());
        }
        if !self.io {
            return Err(Diagnostic::lex(
                line,
                1,
                format!("%sysenv.{name}% is disabled in restricted/Studio mode"),
            ));
        }
        let inherited = inherited_environment();
        let matched = inherited
            .iter()
            .find(|(key, _)| environment_name(key) == own);
        if let Some((_, value)) = matched {
            return Ok(Some(value.clone()));
        }
        let folded = name.to_lowercase();
        if let Some(value) = self.env_folded.get(&folded) {
            return Ok(value.clone());
        }
        Ok(inherited
            .iter()
            .rfind(|(key, _)| key.to_lowercase() == folded)
            .map(|(_, value)| value.clone()))
    }

    fn expand(&self, text: &str, line: usize, flat: usize) -> Result<String> {
        let mut out = String::new();
        let mut tail = text;
        while let Some((head, rest)) = tail.split_once('%') {
            out.push_str(head);
            if let Some(args) = &self.args
                && rest.starts_with(|c: char| c.is_ascii_digit() || c == '*')
            {
                if let Some(rem) = rest.strip_prefix('*') {
                    out.push_str(&args.join(" "));
                    tail = rem;
                } else {
                    let n = rest.bytes().take_while(u8::is_ascii_digit).count();
                    if &rest[..n] == "0" {
                        out.push_str(&self.path.to_string_lossy());
                    } else if n < 6
                        && let Some(v) = rest[..n]
                            .parse::<usize>()
                            .ok()
                            .and_then(|i| i.checked_sub(1))
                            .and_then(|i| args.get(i))
                    {
                        out.push_str(v);
                    }
                    tail = &rest[n..];
                }
            } else if let Some((name, end)) = rest.split_once('%')
                && !name.is_empty()
                && name
                    .chars()
                    .all(|c| c.is_alphanumeric() || c == '_' || c == '.')
            {
                let key = name.to_lowercase();
                if let Some(value) = self.get(&key) {
                    if !self.local.contains_key(&key) {
                        self.note(&key, value);
                    }
                    out.push_str(value);
                } else if key == "gamsexe" && self.allow_exec {
                    // The opt-in host treats this as a nested model
                    // request. An explicit compile-time value wins.
                    out.push_str("gams");
                } else if let Some((family, k)) = key.split_once('.') {
                    let require = |key: &str| {
                        if !self.io {
                            Err(Diagnostic::lex(
                                line,
                                1,
                                format!("%{key}% is disabled in restricted/Studio mode"),
                            ))
                        } else {
                            Ok(())
                        }
                    };
                    let value = match (family, k) {
                        ("system", "line") => flat.to_string(),
                        ("system", "incline") => line.to_string(),
                        ("system", "dirsep") => "/".to_owned(),
                        ("system", "filesys") => "UNIX".to_owned(),
                        ("system", "nullfile") => "/dev/null".to_owned(),
                        ("system", "gamsrelease") => "55.2".to_owned(),
                        ("system", "fn" | "fp" | "fe" | "ifile" | "incname") => {
                            require(&key)?;
                            match k {
                                "fn" => self
                                    .primary
                                    .file_stem()
                                    .unwrap_or_default()
                                    .to_string_lossy()
                                    .into_owned(),
                                "fp" => self
                                    .primary
                                    .parent()
                                    .map_or_else(String::new, |p| format!("{}/", p.display())),
                                "fe" => self.primary.extension().map_or_else(String::new, |e| {
                                    format!(".{}", e.to_string_lossy())
                                }),
                                "incname" => self.path.to_string_lossy().into_owned(),
                                _ => self.primary.to_string_lossy().into_owned(),
                            }
                        }
                        ("system", _) => {
                            return Err(Diagnostic::lex(
                                line,
                                1,
                                format!("Unsupported system variable %{key}%"),
                            ));
                        }
                        ("sysenv", k) if !k.is_empty() && !k.contains('.') => {
                            let original = name.split_once('.').map_or(k, |(_, key)| key);
                            self.environment(original, line)?
                                .unwrap_or_else(|| format!("%{name}%"))
                        }
                        ("gams", "wdir" | "workdir" | "scrdir" | "sd" | "optdir") => {
                            let k = call::canonical(k);
                            let dir = if let Some(dir) = self.gams.get(k) {
                                std::env::current_dir().unwrap_or_default().join(dir)
                            } else {
                                require(&format!("gams.{k}"))?;
                                if k == "scrdir" {
                                    self.scratch.directory(self.io_root.as_deref(), line)?
                                } else {
                                    std::env::current_dir().unwrap_or_default()
                                }
                            };
                            let mut name = dir.to_string_lossy().into_owned();
                            if !name.ends_with('/') {
                                name.push('/');
                            }
                            name
                        }
                        ("gams", k) if let Some(value) = self.gams.get(call::canonical(k)) => {
                            self.note(&key, value);
                            value.clone()
                        }
                        ("gams", k)
                            if listed(
                                "docfile gdx jt restart save user1 user2 user3 user4 user5 lp mip rmip nlp dnlp cns mcp qcp miqcp rmiqcp minlp rminlp mpec rmpec emp",
                                call::canonical(k),
                            ) =>
                        {
                            String::new()
                        }
                        // The default values in the list of all options.
                        ("gams", "ide" | "ps" | "pagesize") => "0".into(),
                        ("gams", "pw" | "pagewidth") => "32767".into(),
                        ("gams", k) => {
                            return Err(Diagnostic::lex(
                                line,
                                1,
                                format!(
                                    "GAMS option %gams.{k}% is not set (pass it with --gams-arg {k}=value)"
                                ),
                            ));
                        }
                        _ => constants::expand(family, k, name, line)?,
                    };
                    out.push_str(&value);
                } else {
                    out.push('%');
                    out.push_str(name);
                    out.push('%');
                }
                tail = end;
            } else {
                out.push('%');
                tail = rest;
            }
            if out.len() > 320_000 {
                return Err(too_long(line));
            }
        }
        out.push_str(tail);
        if out != text && out.chars().count() > 80_000 {
            return Err(too_long(line));
        }
        Ok(out)
    }
}
pub(crate) fn format_number(value: f64) -> String {
    if value.is_nan() {
        return "UNDF".to_owned();
    }
    if value.is_infinite() {
        return if value > 0. { "+INF" } else { "-INF" }.to_owned();
    }
    if value.fract() == 0. && value.abs() < 1e15 {
        return (value as i64).to_string();
    }
    let sci = format!("{value:.14e}");
    let Some((mantissa, exponent)) = sci.split_once('e') else {
        return sci;
    };
    let exp = exponent.parse::<i32>().unwrap_or_default();
    if !(-4..15).contains(&exp) {
        let m = mantissa.trim_end_matches('0').trim_end_matches('.');
        format!("{m}e{exp:+03}")
    } else {
        let text = format!("{:.*}", (14 - exp) as usize, value);
        if text.contains('.') {
            text.trim_end_matches('0').trim_end_matches('.').into()
        } else {
            text
        }
    }
}

fn too_long(line: usize) -> Diagnostic {
    Diagnostic::lex(
        line,
        1,
        "Line exceeds 80000 characters after %variable% substitution",
    )
}

fn unquote(s: &str) -> &str {
    let s = s.trim();
    if s.len() > 1
        && matches!(s.as_bytes()[0], b'\'' | b'"')
        && s.as_bytes().last() == s.as_bytes().first()
    {
        &s[1..s.len() - 1]
    } else {
        s
    }
}
fn word(s: &str) -> (&str, &str) {
    let s = s.trim_start();
    let n = if s.starts_with(['\'', '"']) {
        s[1..]
            .find(s.as_bytes()[0] as char)
            .map_or(s.len(), |i| i + 2)
    } else {
        s.find(char::is_whitespace).unwrap_or(s.len())
    };
    (unquote(&s[..n]), s[n..].trim_start())
}

#[derive(Clone)]
struct Comments {
    marker: char,
    eol: String,
    open: String,
    close: String,
    inside: Option<usize>,
}
impl Default for Comments {
    fn default() -> Self {
        Self {
            marker: '*',
            eol: "!!".into(),
            open: "/*".into(),
            close: "*/".into(),
            inside: None,
        }
    }
}
impl Comments {
    fn line_comment(&self, text: &str) -> bool {
        text.chars()
            .next()
            .is_some_and(|c| c.eq_ignore_ascii_case(&self.marker))
    }

    fn strip(&mut self, text: &str, line: usize, modes: Modes) -> String {
        let inline = modes.has(Mode::Inline);
        let eol = modes.has(Mode::EolCom);
        if self.inside.is_none()
            && !(inline && text.contains(&self.open) || eol && text.contains(&self.eol))
        {
            return text.into();
        }
        let mut out = String::new();
        let mut quote = None;
        let mut i = 0;
        while let Some(c) = text[i..].chars().next() {
            if self.inside.is_some() {
                let end = if let Some(n) = text[i..].find(&self.close) {
                    self.inside = None;
                    i + n + self.close.len()
                } else {
                    text.len()
                };
                out.extend(std::iter::repeat_n(' ', text[i..end].chars().count()));
                i = end;
                continue;
            }
            if quote.is_some() {
                if quote == Some(c) {
                    quote = None;
                }
            } else if matches!(c, '\'' | '"')
                && text[i + 1..].contains(c)
                && !(c == '\'' && lexer::apostrophe(text, i))
            {
                quote = Some(c);
            } else if eol && text[i..].starts_with(&self.eol) {
                break;
            } else if inline && text[i..].starts_with(&self.open) {
                self.inside = Some(line);
                out.extend(std::iter::repeat_n(' ', self.open.chars().count()));
                i += self.open.len();
                continue;
            }
            out.push(c);
            i += c.len_utf8();
        }
        out
    }
}

fn switch(name: &str) -> Option<(Mode, bool)> {
    name.strip_prefix("on")
        .map(|x| (x, true))
        .or_else(|| name.strip_prefix("off").map(|x| (x, false)))
        .and_then(|(key, on)| Some((Mode::parse(key)?, on)))
}

fn directive(text: &str) -> Option<(String, &str, usize)> {
    let s = text.trim_start_matches([' ', '\t']);
    let col = text.len() - s.len() + 1;
    let rest = s.strip_prefix('$')?;
    let double = rest.starts_with('$');
    let after = rest.strip_prefix('$').unwrap_or(rest);
    let tail = after.trim_start();
    if !tail.as_bytes().first().is_some_and(u8::is_ascii_alphabetic) {
        return None;
    }
    let n = tail
        .find(|c: char| !(c.is_alphanumeric() || c == '_' || c == '.'))
        .unwrap_or(tail.len());
    let name = tail[..n].to_ascii_lowercase();
    let key = name.split('.').next()?;
    if col > 1
        && !double
        && (after.len() != tail.len()
            || tail[n..].starts_with('(')
            || !(listed(DIRECTIVES, key) || listed(REFUSED, key) || switch(key).is_some()))
    {
        return None;
    }
    Some((name, tail[n..].trim_start(), col))
}

struct Jump {
    position: usize,
    name: String,
    branches: Vec<usize>,
}
fn end_block(name: &str) -> Option<&'static str> {
    match name {
        "ontext" => Some("offtext"),
        "onecho" | "onechov" | "onechos" => Some("offecho"),
        "onembeddedcode" | "onembeddedcodes" | "onembeddedcodev" => Some("offembeddedcode"),
        "onput" | "onputs" | "onputv" => Some("offput"),
        _ => None,
    }
}

struct Frame {
    id: usize,
    path: PathBuf,
    lines: Vec<String>,
    pos: usize,
    block: Option<usize>,
    skip: bool,
    branches: Vec<Branch>,
    labels: std::cell::OnceCell<Vec<Jump>>,
    saved: Option<(Modes, Comments, Vars, Option<Vec<String>>)>,
    pending: Option<String>,
}
impl Frame {
    fn new(id: usize, path: PathBuf, source: &str) -> Result<Self> {
        if source.contains('\0') {
            return Err(Diagnostic::lex(
                1,
                1,
                "Source contains NUL characters: a file in UTF-16, perhaps? Save it as UTF-8",
            ));
        }
        let lines = source
            .replace("\r\n", "\n")
            .replace('\r', "\n")
            .split('\n')
            .map(str::to_owned)
            .collect();
        Ok(Self {
            id,
            path,
            lines,
            pos: 0,
            block: None,
            skip: false,
            branches: Vec::new(),
            labels: Default::default(),
            saved: None,
            pending: None,
        })
    }
    fn block_text(
        &mut self,
        opener: &str,
        end: &str,
        tag: &str,
        vars: &Variables,
        source: &mut Source,
        modes: Modes,
    ) -> Result<(Vec<String>, String)> {
        let start = self.pos;
        let wanted = if tag.is_empty() {
            end.to_owned()
        } else {
            format!("{end}.{tag}")
        };
        let mut lines = Vec::new();
        let mut bytes = 0;
        source.emit(if end == "offput" { "put;" } else { "" }, modes);
        while let Some(text) = self.lines.get(self.pos) {
            self.pos += 1;
            source.current.1 = self.pos;
            source.emit("", modes);
            let expand = |s: &str| {
                if opener.ends_with('v') || opener == "onput" {
                    Ok(s.to_owned())
                } else {
                    vars.expand(s, self.pos, source.locations.len())
                }
            };
            if let Some((name, rest, _)) = directive(text)
                && name == wanted
            {
                return Ok((
                    lines,
                    if end == "offembeddedcode" {
                        expand(rest)?
                    } else {
                        rest.to_owned()
                    },
                ));
            }
            let value = expand(text)?;
            bytes += value.len() + 1;
            if bytes > 128 * 1024 * 1024 || source.locations.len() > 4_000_000 {
                return Err(Diagnostic::gap(start, "expanded block limit"));
            }
            lines.push(value);
        }
        Err(Diagnostic::lex(
            start,
            1,
            format!("${opener} without matching ${wanted}"),
        ))
    }
    fn jump(&mut self, rest: &str, vars: &Variables, flat: usize) -> Result<()> {
        let target = word(rest).0.to_lowercase();
        let labels = self.labels.get_or_init(|| {
            let mut labels = Vec::new();
            let mut branches = Vec::new();
            let mut block = None;
            for (position, line) in self.lines.iter().enumerate() {
                let Some((directive, rest, _)) = directive(line) else {
                    continue;
                };
                let name = directive.split('.').next().unwrap_or_default();
                if let Some(end) = block {
                    if end == name {
                        block = None;
                    }
                    continue;
                }
                match name {
                    "label" => labels.push(Jump {
                        position,
                        name: rest.into(),
                        branches: branches.clone(),
                    }),
                    "ifthen" | "iftheni" | "ifthene" => branches.push(position + 1),
                    "endif" => {
                        branches.pop();
                    }
                    _ => {
                        block = end_block(name);
                    }
                }
            }
            labels
        });
        for candidate in labels {
            let expanded = vars.expand(&candidate.name, self.pos, flat)?;
            if word(&expanded).0.to_lowercase() != target {
                continue;
            }
            if !self
                .branches
                .iter()
                .take(candidate.branches.len())
                .map(|b| b.line)
                .eq(candidate.branches.iter().copied())
            {
                return Err(Diagnostic::lex(
                    self.pos,
                    1,
                    format!("$goto {target} jumps into a $ifthen block"),
                ));
            }
            self.branches.truncate(candidate.branches.len());
            self.pos = candidate.position;
            return Ok(());
        }
        Err(Diagnostic::lex(
            self.pos,
            1,
            format!("$goto label {} not found in this file", quoted(&target)),
        ))
    }
    fn active(&self) -> bool {
        self.branches.last().is_none_or(|b| b.active)
    }
    fn finish(&self, line: Option<usize>, open: &str) -> Result<()> {
        if let Some(line) = self.block {
            return Err(Diagnostic::lex(
                line,
                1,
                "$ontext without matching $offtext",
            ));
        }
        if let Some(line) = line {
            return Err(Diagnostic::lex(
                line,
                1,
                format!("Unclosed inline comment {}", quoted(open)),
            ));
        }
        if let Some(b) = self.branches.last() {
            let tag = if b.tag.is_empty() {
                String::new()
            } else {
                format!(".{}", b.tag)
            };
            return Err(Diagnostic::lex(
                b.line,
                1,
                format!("$ifthen{tag} without matching $endif{tag}"),
            ));
        }
        Ok(())
    }
}

impl Source {
    /// The same about something that GAMS or the program may mean otherwise.
    fn tell(&mut self, text: String) {
        self.log.push(text.clone());
        self.messages.keep(text, true);
    }
    fn say(&mut self, text: String) {
        self.log.push(text.clone());
        self.messages.push(text);
    }
}

pub fn preprocess(job: &Job) -> Result<Source> {
    let mut result = Source::default();
    read(job, &mut result)?;
    Ok(result)
}

/// After an error, `result` holds what came before it.
pub(crate) fn read(job: &Job, result: &mut Source) -> Result<()> {
    if let Some(dir) = &job.options.scratch {
        let dir = dir.canonicalize().map_err(|why| {
            Diagnostic::lex(0, 0, format!("The scratch directory cannot be used: {why}"))
        })?;
        result.scratch = files::Scratch::kept(dir).into();
    }
    if let Some(context) = &job.options.context {
        for label in &context.labels {
            result.labels.intern(label);
        }
        result.acronyms.clone_from(&context.acronyms);
        result.earlier = context.names();
    }
    result.inputs.push(Input {
        name: job.options.filename.clone(),
        parent: None,
    });
    process(job, result).map_err(|e| result.location(e, result.current.0))
}

fn process(job: &Job, result: &mut Source) -> Result<()> {
    let mut comments = Comments::default();
    let mut modes = Modes::default();
    let path = job
        .options
        .filename
        .as_ref()
        .map_or_else(PathBuf::new, |name| {
            let p = PathBuf::from(name);
            p.canonicalize()
                .unwrap_or_else(|_| std::env::current_dir().unwrap_or_default().join(p))
        });
    let mut vars = Variables {
        reads: (job.options.output != crate::Output::Full || job.options.cli_options.is_some())
            .then(Default::default),
        scratch: result.scratch.clone(),
        io_root: job.options.io_root.clone(),
        path: path.clone(),
        primary: path.clone(),
        io: job.options.allow_file_io,
        allow_exec: job.options.allow_exec,
        ..Variables::default()
    };
    if let Some(args) = &job.options.gams_args {
        for (k, v) in args {
            if let Some(key) = call::key(k) {
                if let Some((mode, on)) = call::mode(&key, v) {
                    modes.switch(mode, on);
                }
                vars.gams.insert(key, v.clone());
            }
            // The command line has checked its options and said which have no effect.
            if let Some(text) = call::notice(k, v)?.filter(|_| job.options.cli_options.is_none()) {
                result.tell(text);
            }
            if let Some(name) = k.strip_prefix("--") {
                vars.scoped.insert(name.to_ascii_lowercase(), v.clone());
            }
        }
    }
    let mut datafiles = exchange::DataFiles::default();
    let mut frames = vec![Frame::new(0, path, &job.source)?];
    let mut jumps = 0;
    let mut remaining = 128 * 1024 * 1024;
    'input: while let Some(frame) = frames.last_mut() {
        if frame.pos >= frame.lines.len() && frame.pending.is_none() {
            result.current = (frame.id, frame.pos);
            frame.finish(comments.inside, &comments.open)?;
            if let Some((old, outer, local, args)) = frame.saved.take() {
                if !modes.has(Mode::Global) {
                    modes = old;
                    comments = outer;
                }
                vars.local = local;
                vars.scoped = vars.parents.pop().unwrap_or_default();
                vars.args = args;
            }
            frames.pop();
            if let Some(parent) = frames.last() {
                vars.path.clone_from(&parent.path);
            }
            continue;
        }
        let pending = frame.pending.take();
        if pending.is_none() {
            frame.pos += 1;
        }
        let line = frame.pos;
        result.current = (frame.id, line);
        result.check_space(line, 0)?;
        let raw = pending.as_deref().unwrap_or(&frame.lines[line - 1]);
        let fail = |s: &str| Diagnostic::lex(line, 1, s);
        if frame.skip {
            frame.skip = false;
            result.emit("", modes);
            continue;
        }
        if frame.block.is_some() {
            if directive(raw).is_some_and(|(k, _, _)| k == "offtext") {
                frame.block = None;
            }
            result.emit("", modes);
            continue;
        }
        let open_before = comments.inside.is_some();
        if !open_before && comments.line_comment(raw) {
            result.emit("", modes);
            continue;
        }
        let branch = comments.inside.is_none()
            && directive(raw)
                .is_some_and(|(k, _, _)| listed(BRANCHES, k.split('.').next().unwrap_or_default()));
        if !frame.active() && !branch {
            result.emit("", modes);
            if let Some((name, _, _)) = directive(raw) {
                let (kind, tag) = name.split_once('.').unwrap_or((&name, ""));
                if let Some(end) = end_block(kind) {
                    let wanted = if tag.is_empty() {
                        end.to_owned()
                    } else {
                        format!("{end}.{tag}")
                    };
                    let mut found = false;
                    while let Some(text) = frame.lines.get(frame.pos) {
                        frame.pos += 1;
                        result.current.1 = frame.pos;
                        result.emit("", modes);
                        if directive(text).is_some_and(|(k, _, _)| k == wanted) {
                            found = true;
                            break;
                        }
                    }
                    if !found {
                        return Err(fail(&format!("${kind} without matching ${wanted}")));
                    }
                }
            }
            continue;
        }
        let mut text = if branch {
            raw.to_owned()
        } else {
            let stripped = comments.strip(raw, line, modes);
            if stripped.contains('%') {
                vars.expand(&stripped, line, result.locations.len() + 1)?
            } else {
                stripped
            }
        };
        // A variable in column one can disable a line. An opener on
        // that line must not comment out the following source.
        if !open_before && comments.line_comment(&text) {
            comments.inside = None;
            result.emit("", modes);
            continue;
        }
        let mut depth = 0;
        loop {
            depth += 1;
            if depth > 256 {
                return Err(Diagnostic::gap(line, "nested directive limit"));
            }
            let Some((name, rest, col)) = directive(&text) else {
                if text.contains(':') && frame.embedded(&text, result, &vars, modes)? {
                    continue 'input;
                }
                if modes.has(Mode::Macro) {
                    text = macros::expand(&vars.macros, text, &result.text, line)?;
                }
                result.emit(&text, modes);
                continue 'input;
            };
            let (kind, tag) = name.split_once('.').unwrap_or((&name, ""));
            let context = Context {
                vars: &vars,
                source: result,
                opts: &job.options,
                path: &frame.path,
                line,
            };
            if matches!(kind, "if" | "ifi" | "ife") {
                if !tag.is_empty() {
                    return Err(fail(&format!("Unsupported GAMS directive '${name}'")));
                }
                let (yes, tail) = context.test(rest, &kind[2..])?;
                if tail.trim().is_empty() {
                    frame.skip = !yes;
                }
                if !yes || tail.trim().is_empty() || comments.line_comment(tail.trim_start()) {
                    result.emit("", modes);
                    continue 'input;
                }
                text = format!("{}{}", " ".repeat(text.len() - tail.len()), tail);
                continue;
            }
            if listed(BRANCHES, kind) {
                let start = kind.starts_with("ifthen");
                let parent = frame.active();
                let mut tail = String::new();
                if start {
                    let mut b = Branch {
                        line,
                        tag: tag.to_owned(),
                        active: false,
                        taken: !parent,
                        has_else: false,
                    };
                    if parent {
                        let stripped = comments.strip(rest, line, modes);
                        let expanded = vars.expand(&stripped, line, result.locations.len() + 1)?;
                        let (yes, after) = context.test(&expanded, &kind[6..])?;
                        b.active = yes;
                        b.taken = yes;
                        if yes {
                            tail = after.into();
                        }
                    }
                    frame.branches.push(b);
                } else {
                    let Some(b) = frame.branches.last_mut() else {
                        return Err(fail(&format!("${name} without matching $ifthen")));
                    };
                    if b.tag != tag {
                        let suffix = if b.tag.is_empty() {
                            String::new()
                        } else {
                            format!(".{}", b.tag)
                        };
                        return Err(fail(&format!(
                            "${name} does not match $ifthen{suffix} opened in line {}",
                            b.line
                        )));
                    }
                    if kind == "endif" {
                        frame.branches.pop();
                        if frame.active() {
                            tail = vars.expand(
                                &comments.strip(rest, line, modes),
                                line,
                                result.locations.len() + 1,
                            )?;
                        }
                    } else {
                        if b.has_else {
                            // The first $else has already decided the block.
                            let what = fail(&format!("${name} after $else is never used"));
                            result.warn(result.location(what, frame.id));
                        }
                        b.has_else |= kind == "else";
                        b.active = false;
                        if !b.taken {
                            let expanded = vars.expand(
                                &comments.strip(rest, line, modes),
                                line,
                                result.locations.len() + 1,
                            )?;
                            let (yes, after) = if kind == "else" {
                                (true, expanded.as_str())
                            } else {
                                context.test(&expanded, &kind[6..])?
                            };
                            b.active = yes;
                            b.taken = yes;
                            if yes {
                                tail = after.into();
                            }
                        }
                    }
                }
                result.emit("", modes);
                if tail.trim().is_empty() {
                    continue 'input;
                }
                text = format!(
                    "{}{}",
                    " ".repeat(text.len().saturating_sub(tail.len())),
                    tail
                );
                continue;
            }
            let mut tail = "";
            match name.as_str() {
                "funclibin" => {
                    let (internal, rest) = word(rest);
                    let (external, rest) = word(rest);
                    if external.is_empty() {
                        return Err(fail(
                            "$funcLibIn needs an internal and an external library name",
                        ));
                    }
                    if !external.eq_ignore_ascii_case("stodclib") {
                        return Err(Diagnostic::new(
                            "NotSupportedError",
                            line,
                            0,
                            format!("Function library {} is not supported", quoted(external)),
                        ));
                    }
                    result.libraries.insert(internal.to_ascii_lowercase());
                    tail = rest;
                }
                "gdxin" | "gdxout" | "gdxload" | "gdxloadall" | "declareandload" | "load"
                | "loaddc" | "loadm" | "loadr" | "loaddcm" | "loaddcr" | "unload" | "clear" => {
                    let ctx = exchange::Directive {
                        line,
                        name: &name,
                        modes,
                        opts: &job.options,
                        parent: &frame.path,
                    };
                    tail = datafiles.directive(ctx, rest, result)?;
                }
                _ if matches!(
                    kind,
                    "onembeddedcode" | "onembeddedcodes" | "onembeddedcodev"
                ) =>
                {
                    if !job.options.allow_exec {
                        return Err(fail(&crate::host::external_disabled("$onembeddedcode")));
                    }
                    if !job.options.allow_file_io {
                        return Err(fail(
                            "$onembeddedcode is disabled in restricted/Studio mode",
                        ));
                    }
                    let flat = result.locations.len() + 1;
                    let (body, outputs) =
                        frame.block_text(kind, "offembeddedcode", tag, &vars, result, modes)?;
                    let outputs =
                        crate::parser::load_items(result, &outputs, "offembeddedcode", frame.pos)?;
                    let head = rest.split(':').next().unwrap_or("").trim();
                    let (language, arguments) = head.split_once(' ').unwrap_or((head, ""));
                    let block = crate::host::Block {
                        line: flat,
                        language: language.into(),
                        arguments: arguments.trim().into(),
                        body: body.join("\n"),
                        outputs,
                        compile: true,
                        pause: false,
                    };
                    let ctx = exchange::Directive {
                        line,
                        name: block.what(),
                        modes,
                        opts: &job.options,
                        parent: &frame.path,
                    };
                    exchange::embedded(&ctx, result, &block)?;
                    for (key, value) in &result.env {
                        vars.set_environment(key, value.clone());
                    }
                    continue 'input;
                }
                _ if kind == "offembeddedcode" => {
                    return Err(fail("$offembeddedcode without matching $onembeddedcode"));
                }
                _ if matches!(kind, "onecho" | "onechov" | "onechos") => {
                    let (target, _) =
                        echo::Target::parse(kind, line, rest, &job.options, vars.scratch.path())?;
                    let (lines, _) =
                        frame.block_text(kind, "offecho", tag, &vars, result, modes)?;
                    let mut text = lines.join("\n");
                    if !lines.is_empty() {
                        text.push('\n');
                    }
                    target.write(&text, frame.pos, &job.options.undo)?;
                    continue 'input;
                }
                "echo" | "echon" => {
                    let (target, body) =
                        echo::Target::parse(kind, line, rest, &job.options, vars.scratch.path())?;
                    if kind == "echo" {
                        target.write(&format!("{body}\n"), line, &job.options.undo)?;
                    } else {
                        target.write(body, line, &job.options.undo)?;
                    }
                }
                _ if matches!(kind, "onput" | "onputs" | "onputv") => {
                    if !job.options.allow_file_io {
                        return Err(fail(&format!(
                            "${kind} is disabled in restricted/Studio mode"
                        )));
                    }
                    if !matches!(rest.trim(), "" | ";") {
                        return Err(fail(&format!(
                            "Unexpected text after ${kind}: {}",
                            quoted(rest.trim())
                        )));
                    }
                    let flat = result.locations.len() + 1;
                    let (lines, end) =
                        frame.block_text(kind, "offput", tag, &vars, result, modes)?;
                    if !matches!(end.trim(), "" | ";") {
                        return Err(Diagnostic::lex(
                            frame.pos,
                            1,
                            format!("Unexpected text after $offput: {}", quoted(end.trim())),
                        ));
                    }
                    result.put_blocks.insert(flat, lines);
                    continue 'input;
                }
                _ if kind == "offecho" => return Err(fail("$offecho without matching $onecho")),
                _ if kind == "offput" => return Err(fail("$offput without matching $onput")),
                "log" => result.say(unquote(rest).into()),
                "macro" => {
                    let mut definition = rest.trim().to_owned();
                    let mut count = 1;
                    while definition.ends_with('\\') {
                        let Some(next) = frame.lines.get(frame.pos) else {
                            return Err(fail("$macro continuation at end of file"));
                        };
                        frame.pos += 1;
                        count += 1;
                        if comments.line_comment(next) {
                            return Err(Diagnostic::lex(
                                frame.pos,
                                1,
                                "The documentation does not say what a comment line inside a continued $macro does. Move it above the $macro, or begin the line with a space if it belongs to the macro",
                            ));
                        }
                        let part = comments.strip(next, frame.pos, modes);
                        let part = vars.expand(&part, frame.pos, result.locations.len() + 1)?;
                        definition.pop();
                        // Separate a continued header from its body. A continuation
                        // inside the body still concatenates the two fragments.
                        if count == 2
                            && definition.split_once('(').is_some_and(|(key, args)| {
                                !key.contains(char::is_whitespace)
                                    && args.strip_suffix(')').is_some_and(|a| !a.contains(')'))
                            })
                        {
                            definition.push(' ');
                        }
                        definition.push_str(part.trim());
                        if definition.len() > 320_000 {
                            return Err(too_long(line));
                        }
                    }
                    let (key, m) = macros::Macro::parse(&definition, line)?;
                    let normalized = key.to_lowercase();
                    // A directive can occur in an unfinished data block.
                    // Only a parsed declaration can establish a conflict.
                    if result
                        .text
                        .split(|c: char| !c.is_alphanumeric() && c != '_')
                        .any(|word| word.eq_ignore_ascii_case(key))
                        && crate::parser::prefix(result)
                            .is_ok_and(|program| program.names.contains_key(&normalized))
                    {
                        return Err(fail(&format!(
                            "Macro name {} is already used by a symbol",
                            quoted(key)
                        )));
                    }
                    if vars
                        .macros
                        .get(&normalized)
                        .is_some_and(|prior| prior != &m)
                        && !modes.has(Mode::MultiR)
                    {
                        return Err(fail(&format!(
                            "Macro {} is already defined (use $onmultir to redefine it)",
                            quoted(key)
                        )));
                    }
                    vars.macros.insert(normalized, m);
                    for i in 0..count {
                        result.current.1 = line + i;
                        result.emit("", modes);
                    }
                    continue 'input;
                }
                "title" => {
                    if result.title.is_empty() {
                        result.title = rest.trim_end().into();
                    }
                }
                "stitle" | "hidden" | "double" | "single" | "eject" | "lines" | "stars"
                | "remark" | "show" | "showfiles" | "showmacros" | "showvariables" | "use999"
                | "maxgoto" => {}
                _ if kind == "label" => tail = word(rest).1,
                _ if kind == "goto" => {
                    frame.jump(rest, &vars, result.locations.len() + 1)?;
                    jumps += 1;
                    if jumps > 100_000 {
                        return Err(fail("More than 100000 $goto jumps"));
                    }
                }
                "ontext" => frame.block = Some(line),
                "offtext" => return Err(fail("$offtext without matching $ontext")),
                "comment" => {
                    let (marker, end) = word(rest);
                    if marker.chars().count() != 1 {
                        return Err(fail("$comment needs one character"));
                    }
                    comments.marker = marker.chars().next().unwrap_or('*');
                    tail = end;
                }
                "eolcom" => {
                    let (marker, end) = word(rest);
                    if marker.is_empty() {
                        return Err(fail("$eolcom needs a comment marker"));
                    }
                    comments.eol = marker.into();
                    modes.switch(Mode::EolCom, true);
                    tail = end;
                }
                "inlinecom" => {
                    let (open, rest) = word(rest);
                    let (close, end) = word(rest);
                    if open.is_empty() || close.is_empty() {
                        return Err(fail("$inlinecom needs an opening and a closing marker"));
                    }
                    comments.open = open.into();
                    comments.close = close.into();
                    modes.switch(Mode::Inline, true);
                    tail = end;
                }
                "eval" | "evallocal" | "evalglobal" => {
                    let (key, argument) = word(rest);
                    if argument.is_empty()
                        || !key.starts_with(|c: char| c.is_ascii_alphabetic() || c == '_')
                        || key.contains(|c: char| !c.is_alphanumeric() && c != '_')
                    {
                        return Err(fail(&format!(
                            "${name} needs a variable name and an expression"
                        )));
                    }
                    let quoted_expr = argument.starts_with(['\'', '"']);
                    let (expr, after) = if quoted_expr {
                        word(argument)
                    } else {
                        (argument.trim(), "")
                    };
                    let (v, pos) = crate::parser::compile_value(expr, line, result, false)?;
                    if quoted_expr && !expr[pos..].trim().is_empty() {
                        return Err(fail(&format!(
                            "Invalid compile-time expression {}",
                            quoted(expr)
                        )));
                    }
                    tail = if after.is_empty() {
                        &expr[pos..]
                    } else {
                        after
                    };
                    let map = match name.as_str() {
                        "evallocal" => &mut vars.local,
                        "evalglobal" => &mut vars.global,
                        _ => &mut vars.scoped,
                    };
                    map.insert(key.to_lowercase(), format_number(v));
                }
                "set" | "setlocal" | "setglobal" | "drop" | "droplocal" | "dropglobal" => {
                    let (key, value) = word(rest);
                    if key.is_empty()
                        || !key.starts_with(|c: char| c.is_ascii_alphabetic() || c == '_')
                        || key.contains(|c: char| !c.is_alphanumeric() && c != '_')
                    {
                        return Err(fail("Directive needs a variable name"));
                    }
                    let map = if name.ends_with("local") {
                        &mut vars.local
                    } else if name.ends_with("global") {
                        &mut vars.global
                    } else {
                        &mut vars.scoped
                    };
                    if name.starts_with("drop") {
                        if map.remove(&key.to_lowercase()).is_none() && name == "drop" {
                            for outer in vars.parents.iter_mut().rev() {
                                if outer.remove(&key.to_lowercase()).is_some() {
                                    break;
                                }
                            }
                        }
                        tail = value;
                    } else {
                        map.insert(key.to_lowercase(), unquote(value).into());
                    }
                }
                "abort.noerror" => {
                    let msg = unquote(rest);
                    if !msg.is_empty() {
                        result.say(msg.into());
                    }
                    result.aborted_no_error = true;
                    result.emit("", modes);
                    break 'input;
                }
                "error" | "abort" => {
                    let mut msg = unquote(rest);
                    if msg.is_empty() {
                        msg = if name == "error" {
                            "compilation error"
                        } else {
                            "compilation aborted"
                        };
                    }
                    return Err(fail(&format!("${name}: {msg}")));
                }
                "exit" | "stop" => {
                    result.emit("", modes);
                    if name == "stop" {
                        return Ok(());
                    }
                    frame.pos = frame.lines.len();
                    frame.branches.clear();
                    continue 'input;
                }
                "setenv" | "dropenv" => {
                    let (key, value) = word(rest);
                    if key.is_empty() {
                        return Err(fail(if name == "setenv" {
                            "$setenv needs a variable name"
                        } else {
                            "Directive needs a variable name"
                        }));
                    }
                    if key.eq_ignore_ascii_case("gdxcompress") {
                        result.compress = Some(name == "setenv" && unquote(value) == "1");
                    }
                    let local = (name == "setenv").then(|| unquote(value).to_owned());
                    result
                        .env
                        .insert(environment_name(key).into_owned(), local.clone());
                    vars.set_environment(key, local);
                    if name == "dropenv" {
                        tail = value;
                    }
                }
                "setargs" | "shift" => {
                    let args = vars.args.as_mut().ok_or_else(|| {
                        fail(&format!(
                            "${name} is only possible in a file included with arguments"
                        ))
                    })?;
                    if name == "shift" {
                        if !args.is_empty() {
                            args.remove(0);
                        }
                        tail = rest;
                    } else {
                        for (n, key) in rest.split_whitespace().enumerate() {
                            if !key.starts_with(|c: char| c.is_ascii_alphabetic() || c == '_')
                                || key.contains(|c: char| !c.is_alphanumeric() && c != '_')
                            {
                                return Err(fail(&format!(
                                    "$setArgs: {} is not a name",
                                    quoted(key)
                                )));
                            }
                            vars.scoped.insert(
                                key.to_lowercase(),
                                args.get(n).cloned().unwrap_or_default(),
                            );
                        }
                    }
                }
                "include" | "batinclude" | "libinclude" if job.options.allow_file_io => {
                    let (mut arg, mut after) = word(rest);
                    if arg.ends_with(';')
                        && name == "include"
                        && files::find(arg, &frame.path, None, &job.options, false).is_none()
                    {
                        arg = &arg[..arg.len() - 1];
                    }
                    if arg.is_empty() {
                        return Err(fail(&format!("${name} directive missing filename")));
                    }
                    let lib = (name == "libinclude")
                        .then(|| vars.gams.get("libincdir").map_or("inclib", String::as_str));
                    let Some(path) = files::find(arg, &frame.path, lib, &job.options, false) else {
                        let hint = if name == "include" {
                            r#". Put filenames with spaces in double quotes, e.g. "tax rates.inc"."#
                        } else {
                            ""
                        };
                        return Err(fail(&format!("${name} file not found: {arg}{hint}")));
                    };
                    let mut args = Vec::new();
                    if name != "include" {
                        while !after.trim().is_empty() {
                            let (arg, t) = word(after);
                            args.push(arg.to_owned());
                            after = t;
                        }
                    }
                    if !modes.has(Mode::Recurse) && frames.iter().any(|f| f.path == path) {
                        return Err(fail(&format!("Circular ${name} detected: {arg}")));
                    }
                    if frames.len() >= 40 {
                        return Err(fail(&format!("${name} nested deeper than 40 files")));
                    }
                    let source = files::read(&path, line, &mut remaining)?;
                    if name == "include"
                        && !matches!(after.trim(), "" | ";")
                        && let Some(frame) = frames.last_mut()
                    {
                        frame.pending = Some(governed(after.trim(), line)?);
                    }
                    if vars.gams.contains_key("curdir") {
                        // Without the prefix that Windows adds to resolved paths.
                        let used = path.display().to_string();
                        let used = match used.strip_prefix(r"\\?\UNC\") {
                            Some(share) => format!(r"\\{share}"),
                            None => used.trim_start_matches(r"\\?\").to_string(),
                        };
                        result.say(format!("${name} {arg}: using {used}"));
                    }
                    let shown = files::working_directory()
                        .ok()
                        .and_then(|p| path.strip_prefix(p).ok())
                        .unwrap_or(&path);
                    let id = result.inputs.len();
                    result.inputs.push(Input {
                        name: Some(shown.to_string_lossy().into_owned()),
                        parent: Some(result.current),
                    });
                    result.current = (id, 1);
                    vars.path.clone_from(&path);
                    let mut child = Frame::new(id, path, &source)?;
                    child.saved = Some((
                        modes,
                        comments.clone(),
                        std::mem::take(&mut vars.local),
                        vars.args.replace(args),
                    ));
                    vars.parents.push(std::mem::take(&mut vars.scoped));
                    frames.push(child);
                    continue 'input;
                }
                "onwarning" => {
                    return Err(Diagnostic::parse(
                        line,
                        1,
                        "$onwarning is not supported: domain and compile errors are not downgraded to warnings",
                    ));
                }
                "call" | "call.checkerrorlevel" => {
                    if !job.options.allow_exec {
                        return Err(fail(&crate::host::external_disabled("$call")));
                    }
                    let mut cmd = rest.trim();
                    if cmd.starts_with(['\'', '"']) {
                        let (arg, t) = word(cmd);
                        if t.is_empty() || t.starts_with('$') {
                            cmd = arg;
                            tail = t;
                        }
                    }
                    if cmd.trim_start_matches(['=', ' ']).is_empty() {
                        return Err(fail("$call needs a command"));
                    }
                    let (status, output) = crate::host::command(
                        &job.options,
                        &result.env,
                        line,
                        "$call",
                        cmd,
                        !tag.is_empty() || modes.has(Mode::CheckErrorLevel),
                    )?;
                    result.errorlevel = status;
                    result.log.extend(output);
                    if let Some(hint) = crate::host::utility(status, cmd) {
                        result.say(hint.into());
                    }
                }
                "include" | "batinclude" | "libinclude" if !job.options.allow_file_io => {
                    return Err(fail(&format!(
                        "${name} is disabled in restricted/Studio mode"
                    )));
                }
                _ => {
                    if let Some((mode, on)) = switch(&name) {
                        if mode == Mode::DotL && on {
                            modes.switch(Mode::DotScale, false);
                        }
                        if mode == Mode::DotScale && on {
                            modes.switch(Mode::DotL, false);
                        }
                        if mode == Mode::MultiR {
                            modes.switch(Mode::Multi, on);
                        }
                        if mode == Mode::Multi {
                            modes.switch(Mode::MultiR, false);
                        }
                        modes.switch(mode, on);
                        tail = rest;
                    } else if listed(DIRECTIVES, name.split('.').next().unwrap_or_default()) {
                        return Err(Diagnostic::gap(
                            line,
                            format!("preprocessor directive ${name}"),
                        ));
                    } else {
                        return Err(Diagnostic::lex(
                            line,
                            col,
                            format!(
                                "Unsupported GAMS directive '${name}'{}",
                                instead(&name, rest)
                            ),
                        ));
                    }
                }
            }
            let tail = tail.trim();
            if matches!(tail, "" | ";") {
                result.emit("", modes);
                continue 'input;
            }
            let next = governed(tail, line)?;
            let column = if tail.starts_with('$') {
                text.len() - tail.len()
            } else {
                0
            };
            text = format!("{}{next}", " ".repeat(column));
        }
    }
    if let Some(reads) = vars.reads {
        result.values_read = reads.into_inner();
    }
    datafiles.finish(result, &job.options, result.current.1)
}

/// What follows a complete directive on its line: only another
/// directive, whose dollar sign may be missing.
fn governed(rest: &str, line: usize) -> Result<String> {
    if rest.starts_with('$') {
        return Ok(rest.to_owned());
    }
    let text = format!("${rest}");
    if directive(&text)
        .is_some_and(|(key, _, _)| listed(DIRECTIVES, &key) || switch(&key).is_some())
    {
        return Ok(text);
    }
    Err(Diagnostic::lex(
        line,
        1,
        format!("Unexpected text after directive: {}", quoted(rest)),
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    fn pp(text: &str) -> Result<Source> {
        preprocess(&Job {
            source: text.into(),
            ..Job::default()
        })
    }
    #[test]
    fn text_after_an_included_file_is_only_a_directive() {
        let run = |rest: &str| {
            pp(&format!(
                "$onEchoV > %gams.scrDir%rest.inc\nscalar q;\n$offEcho\n$include %gams.scrDir%rest.inc {rest}\n"
            ))
        };
        for rest in ["", ";", "$offListing", "offListing"] {
            assert!(run(rest).is_ok(), "{rest}");
        }
        let why = run("scalar x /5/;").err().unwrap();
        assert_eq!(
            why.message,
            "Unexpected text after directive: 'scalar x /5/;'"
        );
        assert_eq!((why.line, why.col), (4, 1));
    }

    #[test]
    fn command_placeholder_is_only_supplied_to_trusted_jobs() {
        assert_eq!(pp("%gamsexe%").unwrap().text.trim(), "%gamsexe%");
        let mut job = Job {
            source: "%GAMSEXE%".into(),
            ..Job::default()
        };
        job.options.allow_exec = true;
        assert_eq!(preprocess(&job).unwrap().text.trim(), "gams");
        job.source = "$setlocal gamsexe custom\n%gamsexe%".into();
        assert_eq!(preprocess(&job).unwrap().text.trim(), "custom");
    }

    #[test]
    fn a_substitution_in_column_one_can_start_a_comment() {
        let src = pp("$setglobal off '*'\n$oninline\n%off%$include missing.gms\n%off% /*\n a = 1 %off% 3;\n%off% */").unwrap();
        assert_eq!(src.text.trim(), "a = 1 * 3;");
        let src = pp("$comment !\n$setglobal off '!'\n%off%skip\nscalar x;").unwrap();
        assert_eq!(src.text.trim(), "scalar x;");
    }
    #[test]
    fn scratch_lives_through_execution_and_is_private_to_the_run() {
        let text = "$echo 'scalar x /2/;' > %gams.scrdir%data.inc\n$include %gams.scrdir%data.inc";
        let a = pp(text).unwrap();
        let b = pp(text).unwrap();
        assert!(a.text.contains("scalar x /2/;"));
        let path = a.scratch.path().unwrap().to_path_buf();
        assert_ne!(b.scratch.path().unwrap(), path);
        assert!(path.join("data.inc").is_file());
        drop(a);
        assert!(!path.exists());
        assert!(b.scratch.path().unwrap().join("data.inc").is_file());
        assert!(
            pp("$ifthen set skipped\n$log %gams.scrdir%\n$endif")
                .unwrap()
                .scratch
                .path()
                .is_none()
        );
    }
    #[test]
    fn jump_leaves_nested_branches_and_skips_block_labels() {
        let src = "$set n 0\n$label next\n$eval n %n%+1\nx%n%\n$ifthen not %n% == 2\n$goto next\n$endif\n$goto finish\n$ontext\n$label finish\n$offtext\ny\n$label finish\nz";
        let result = pp(src).unwrap();
        assert_eq!(
            result.text.split_whitespace().collect::<Vec<_>>(),
            ["x1", "x2", "z"]
        );
        assert!(pp("$goto inner\n$ifthen 1==1\n$label inner\n$endif").is_err());
    }
    #[test]
    fn compile_value_uses_only_declaration_data() {
        let s =
            pp("scalar a /2/; a=5; set i /a,b/;\n$eval n 10*a+card(i)\nscalar b /%n%/;").unwrap();
        assert!(s.text.ends_with("scalar b /22/;"));
        assert_eq!(format_number(1. / 3.), "0.333333333333333");
        assert_eq!(format_number(1e-5), "1e-05");
        assert_eq!(format_number(1e15), "1e+15");
    }
    #[test]
    fn positions_and_comments() {
        let p=pp("$title Test\r\n* hi\r$ontext\n ignored\n$offtext\n$oninline\n$eolcom !\na = /* b */ '!' ! c").unwrap();
        assert_eq!(p.title, "Test");
        assert_eq!(p.text.lines().nth(7), Some("a =         '!' "));
        assert_eq!(pp("x\n$ontext\n").unwrap_err().line, 2);
    }
    #[test]
    fn scope_and_modes() {
        let p = pp("$set a abc\n$setlocal a z\n$onundf\n%a%\n$droplocal a\n%a%").unwrap();
        assert!(p.text.ends_with("z\n\nabc"));
        assert!(!p.modes(1).has(Mode::Undf));
        assert!(p.modes(4).has(Mode::Undf));
        assert!(directive("  $ flag(i)").is_none());
    }
    #[test]
    fn skipping_suppresses_substitution_and_delimits_nested_branches() {
        let src=pp("$set a one\n$if not set a $abort missing\n$ifthen.x 1==0\n%system.unknown%\n$ifthen 1==1\n$abort\n$endif\n$elseifi.x ONE==%a%\nscalar yesno /1/;\n$else.x\n$abort\n$endif.x").unwrap();
        assert_eq!(src.text.trim(), "scalar yesno /1/;");
        let err = pp("$ifthen.bad 1==0\n$endif.different").unwrap_err();
        assert_eq!(
            err.message,
            "$endif.different does not match $ifthen.bad opened in line 1"
        );
        assert_eq!(err.line, 2);
    }
    #[test]
    fn domain_limits_and_embedded_data_errors_keep_the_include_chain() {
        use crate::{Job, Options, run};
        use serde_json::json;
        let root = std::env::temp_dir().join(format!("og-domain-origin-{}", std::process::id()));
        std::fs::create_dir(&root).unwrap();
        let child = root.join("child.inc");
        let job = Job {
            source: format!(
                "set i/i1*i2200/;alias(i,j,k);\n* 2\n$include '{}'",
                child.display()
            ),
            options: Options {
                filename: Some("main.gms".to_owned()),
                ..Default::default()
            },
        };
        let too_dense = "the indices run over 10648000000 tuples, more than the limit of 10000000000. Restrict them by a condition on a set or parameter, such as $p(i,j)";
        for (src, kind, line, message) in [
            (
                "* 1\n* 2\n* 3\n* 4\nscalar t; t=sum((i,j,k),1);",
                "unsupported",
                5,
                too_dense,
            ),
            (
                "* 1\n* 2\nparameter p(i,j,k);\np(i,j,k)=1;",
                "unsupported",
                4,
                too_dense,
            ),
            (
                "* 1\n* 2\n* 3\nparameter p(*) / (a 2,b 3) = /;",
                "error",
                4,
                "Missing number after '=' in data entry",
            ),
        ] {
            std::fs::write(&child, src).unwrap();
            let result = run(&job);
            let diagnostic = &result[kind];
            assert_eq!(diagnostic["message"], message, "{result}");
            assert_eq!(diagnostic["line"], line, "{result}");
            assert_eq!(diagnostic["file"], json!(child), "{result}");
            assert_eq!(diagnostic["chain"], json!([["main.gms", 3]]), "{result}");
        }
        std::fs::remove_file(child).unwrap();
        std::fs::remove_dir(root).unwrap();
    }

    #[test]
    fn includes_keep_origins_and_argument_scopes() {
        let root = std::env::temp_dir().join(format!("og-source-{}", std::process::id()));
        std::fs::create_dir(&root).unwrap();
        let file = root.join("Child.gms");
        std::fs::write(
            &file,
            "$setargs a b\n$setglobal total %a%+%b%\n$set a shadow\nscalar q;\nq=1/0;",
        )
        .unwrap();
        let path = root.join("child");
        let s = pp(&format!(
            "$set a parent\n$batinclude '{}' 2 3\n%total% %a%",
            path.display()
        ))
        .unwrap();
        assert!(s.text.ends_with("2+3 parent"));
        let err = s.locate(Diagnostic::eval(6, "x"));
        assert!(err.file.as_ref().unwrap().ends_with("Child.gms"));
        assert_eq!(err.line, 5);
        assert_eq!(err.chain, vec![(None, 2)]);
        std::fs::remove_file(file).unwrap();
        std::fs::remove_dir(root).unwrap();
    }
    #[test]
    fn directives_keep_the_origin_of_earlier_declaration_errors() {
        let err = pp(
            "set i /a/;\nparameter p(missing);\n$onechov > %gams.scrdir%probe.inc\n$eval n card(i)\n$offecho\n$include %gams.scrdir%probe.inc",
        )
        .unwrap_err();
        assert_eq!(err.message, "Unknown domain set 'missing'");
        assert_eq!((err.file, err.line, err.chain), (None, 2, vec![]));

        for (declaration, kind, message) in [
            (
                "alias(i,j); set j;",
                "EvaluationError",
                "'j' is already declared as alias, so it cannot be declared as set",
            ),
            (
                "scalar ;",
                "ParseError",
                "Empty scalar declaration: a name is missing",
            ),
        ] {
            let err = pp(&format!(
                "$onechov > %gams.scrdir%data.inc\nset i /a/;\n{declaration}\n$offecho\n$include %gams.scrdir%data.inc\n$eval n card(i)"
            ))
            .unwrap_err();
            assert_eq!(err.kind, kind);
            assert_eq!(err.message, message);
            assert!(err.file.as_ref().unwrap().ends_with("data.inc"));
            assert_eq!(err.line, 2);
            assert_eq!(err.chain, vec![(None, 5)]);
        }
    }
    #[test]
    fn code_after_ife_stays_in_its_original_column() {
        assert_eq!(pp("$ife 2+3=5 x=1;").unwrap().text, "           x=1;");
    }

    #[test]
    fn continuation_immediately_after_macro_arguments() {
        let v = crate::run(&Job {
            source: r"scalar a /3/, b;
$macro Twice(v, out)\
    out = v + v;
Twice(a,b)
abort$(b <> 6) 'wrong expansion';"
                .into(),
            ..Job::default()
        });
        assert!(v["state"].is_object(), "{v}");
    }

    #[test]
    fn stored_specials_and_comparisons() {
        let v = crate::run(&Job {
            source: r"$onundf
scalar a /na/, u /undf/;
abort$(1$a <> 1 or 1$u <> 1 or not eps or not inf or not (-inf)) 'missing record';
abort$(eps <> 0 or inf <= 5 or -inf >= 5) 'numeric comparison';
abort$(not (a = na) or not (u = undf) or a = u) 'special equality';"
                .into(),
            ..Job::default()
        });
        assert!(v["state"].is_object(), "{v}");
    }

    #[test]
    fn report_only_available_node_counts() {
        let v = crate::run(&Job {
            source: r"Set i /first, second/;
Parameter nodes(i) /first 17, second NA/, report(i);
report(i)$(nodes(i) <> NA) = nodes(i);
abort$(report('first') <> 17 or report('second') <> 0) 'unexpected report';
abort$(not rel_ne(17,NA) or not rel_eq(NA,NA) or rel_ne(NA,NA)) 'missing value';"
                .into(),
            ..Job::default()
        });
        assert!(v["state"].is_object(), "{v}");
    }

    #[test]
    fn ordering_missing_values() {
        for op in ["<", "<=", ">", ">="] {
            for expr in [format!("na {op} 5"), format!("5 {op} undf")] {
                let v = crate::run(&Job {
                    source: format!("$onundf\nScalar r; r = 1$({expr});"),
                    ..Job::default()
                });
                let message = v["error"]["message"].as_str().unwrap_or_default();
                assert!(
                    message.contains(&format!("Cannot order NA or UNDF with '{op}'"))
                        && message.contains("mapVal"),
                    "{v}"
                );
            }
        }
    }

    #[test]
    fn a_macro_cannot_shadow_a_declared_symbol() {
        let e = pp("scalar a /1/;\n$macro A 2\nscalar b; b=A;").unwrap_err();
        assert_eq!(e.line, 2);
        assert_eq!(e.message, "Macro name 'A' is already used by a symbol");
        assert!(pp("set i /A/;\n$macro a 4\nscalar v /a/;").is_ok());
    }

    #[test]
    fn compile_abort_keeps_names_and_log_but_skips_execution() {
        let v = crate::run(&Job{
            source: "$log start\nset i /a,b/; scalar x /2/; x=1/0;\n$ifthen 1==1\n$abort.noError 'dry run'\n$endif\nscalar later;".into(),
            ..Job::default()
        });
        let s = &v["state"];
        assert_eq!(s["names"], serde_json::json!({"i":"i","x":"x"}), "{v}");
        assert_eq!(s["log"], serde_json::json!(["start", "dry run"]));
        assert_eq!(s["labels"], serde_json::json!(["a", "b"]));
        assert_eq!(s["sets"], serde_json::json!({}));
        assert_eq!(s["params"], serde_json::json!({}));
        let v = crate::run(&Job {
            source: "scalar x /2/;\n$stop\nx=3;".into(),
            ..Job::default()
        });
        assert_eq!(v["state"]["params"]["x"]["records"][0][1], 2., "{v}");
    }

    #[test]
    fn restricted_substitutions_and_predicates_share_the_same_environment() {
        let restricted = |source: &str| {
            preprocess(&Job {
                source: source.into(),
                options: crate::Options {
                    allow_file_io: false,
                    ..Default::default()
                },
            })
        };
        for text in [
            "$abort %sysenv.JobVar%",
            "$set s %SYSENV.JobVar%\n$abort %s%",
            "$if setenv JobVar $abort",
        ] {
            let e = restricted(text).unwrap_err();
            assert_eq!(e.line, 1);
            assert_eq!(
                e.message,
                "%sysenv.JobVar% is disabled in restricted/Studio mode"
            );
        }
        let e = restricted("$abort %gams.workdir%").unwrap_err();
        assert_eq!(
            e.message,
            "%gams.wdir% is disabled in restricted/Studio mode"
        );
        let p=restricted("$setenv JobVar local\n$if setenv JobVar $log %sysenv.JobVar%\n$dropenv JobVar\n$if not setenv JobVar $log gone").unwrap();
        assert_eq!(p.log, ["local", "gone"]);
    }

    #[test]
    fn dotted_environment_names_are_left_alone() {
        let p = preprocess(&Job {
            source: "$setenv A.B changed\n$log %sysenv.A.B%".into(),
            ..Default::default()
        })
        .unwrap();
        assert_eq!(p.log, ["%sysenv.A.B%"]);
    }

    #[cfg(not(target_arch = "wasm32"))]
    #[test]
    fn the_process_environment_comes_after_the_program_and_exact_names_first() {
        let path = std::env::var("PATH").unwrap();
        let source =
            "$log %sysenv.PATH%\n$log %sysenv.PaTh%\n$if not setenv OgNone $log %sysenv.OgNone%
$setenv PAth mine\n$log %sysenv.PATH%\n$log %sysenv.paTH%\n$setenv PATH ours\n$log %sysenv.PATH%
$log %sysenv.PAth%\n$dropenv PATH\n$if not setenv PATH $log %sysenv.PATH%";
        let p = preprocess(&Job {
            source: source.into(),
            ..Default::default()
        })
        .unwrap();
        let (gone, dropped) = ("%sysenv.OgNone%", "%sysenv.PATH%");
        // On Windows PAth and PATH are one variable.
        let (exact, own) = if cfg!(windows) {
            ("mine", "ours")
        } else {
            (path.as_str(), "mine")
        };
        assert_eq!(
            p.log,
            [&path, &path, gone, exact, "mine", "ours", own, dropped]
        );
    }
}
