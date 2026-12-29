//! Line-oriented preprocessing, preserving an origin and lexical switches per line.
use crate::error::{Diagnostic, Result, quoted};
use crate::{Job, lexer};
use std::collections::HashMap;

const SWITCHES: &str = "checkerrorlevel delim digit dollar dotl dotscale ecimplicitload embedded empty end eolcom eps epstozero externalinput externaloutput filtered global idcprotect implicitassign include inline listing local log macro margin multi multir order recurse strictsingleton suffixalgebravars suffixdlvars symlist symxref troll uellist uelxref undf uni upper verbatim warning";
const ENABLED: &str = "ecimplicitload empty filtered idcprotect include listing local log macro order strictsingleton suffixalgebravars symlist";
const DIRECTIVES: &str = "set setlocal setglobal drop droplocal dropglobal eval evallocal evalglobal setddlist setenv dropenv setargs shift macro include batinclude libinclude if ifi ife ifthen ifthene iftheni elseif elseifi elseife else endif stop error exit abort label goto ontext offtext title stitle hidden double single eject lines stars remark show showfiles showmacros showvariables use999 maxgoto comment log funclibin eolcom inlinecom onecho onechos onechov offecho echo echon onput onputs onputv offput clear gdxin gdxout gdxload load loaddc loaddcm loaddcr loadm loadr unload call onembeddedcode onembeddedcodes onembeddedcodev offembeddedcode";
const REFUSED: &str = "calltool clearerror clearerrors compress decompress dollar encrypt escape expose gdxloadall gdxunload hiddencall hiddencalltool hide kill loadfiltered loadfilteredm loadfilteredr loadidx maxcol mincol offexpand offnestcom onexpand onnestcom phantom prefixpath protect purge save scratchfilename setcomps setnames slice splitoption sysinclude terminate use205 use225 version xsave";

fn listed(list: &str, key: &str) -> bool {
    list.split_ascii_whitespace().any(|k| k == key)
}

#[derive(Clone, Copy, Debug)]
pub struct Modes(u64);

impl Modes {
    fn mask(name: &str) -> u64 {
        SWITCHES
            .split_ascii_whitespace()
            .position(|k| k == name)
            .map_or(0, |i| 1u64 << i)
    }
    pub fn enabled(self, name: &str) -> bool {
        self.0 & Self::mask(name) != 0
    }
    fn switch(&mut self, name: &str, value: bool) {
        let bit = Self::mask(name);
        if value {
            self.0 |= bit;
        } else {
            self.0 &= !bit;
        }
    }
}

impl Default for Modes {
    fn default() -> Self {
        Self(ENABLED.split_ascii_whitespace().map(Self::mask).sum())
    }
}

#[derive(Default, Debug)]
pub struct Source {
    pub title: String,
    pub text: String,
    pub log: Vec<String>,
    modes: Vec<Modes>,
}

impl Source {
    pub fn modes(&self, line: usize) -> Modes {
        self.modes
            .get(line.saturating_sub(1))
            .copied()
            .unwrap_or_default()
    }
    fn emit(&mut self, text: &str, modes: Modes) {
        if !self.modes.is_empty() {
            self.text.push('\n');
        }
        self.modes.push(modes);
        self.text.push_str(text);
    }
}

type Vars = HashMap<String, String>;
#[derive(Default)]
struct Variables {
    local: Vars,
    scoped: Vars,
    global: Vars,
}
impl Variables {
    fn get(&self, name: &str) -> Option<&str> {
        self.local
            .get(name)
            .or_else(|| self.scoped.get(name))
            .or_else(|| self.global.get(name))
            .map(String::as_str)
    }
    fn expand(&self, text: &str, line: usize) -> Result<String> {
        let mut out = String::new();
        let mut tail = text;
        while let Some((head, rest)) = tail.split_once('%') {
            out.push_str(head);
            if let Some((name, end)) = rest.split_once('%')
                && !name.is_empty()
                && name
                    .chars()
                    .all(|c| c.is_alphanumeric() || c == '_' || c == '.')
            {
                let key = name.to_lowercase();
                if let Some(value) = self.get(&key) {
                    out.push_str(value);
                } else if key == "system.line" || key == "system.incline" {
                    out.push_str(&line.to_string());
                } else if key.contains('.') {
                    return Err(Diagnostic::gap(
                        line,
                        format!("compile-time variable %{name}%"),
                    ));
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
fn format_number(value: f64) -> String {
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
    fn strip(&mut self, text: &str, line: usize, modes: Modes) -> String {
        let inline = modes.enabled("inline");
        let eol = modes.enabled("eolcom");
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

fn switch(name: &str) -> Option<(&str, bool)> {
    name.strip_prefix("on")
        .map(|x| (x, true))
        .or_else(|| name.strip_prefix("off").map(|x| (x, false)))
        .filter(|(k, _)| listed(SWITCHES, k))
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

pub fn preprocess(job: &Job) -> Result<Source> {
    if job.source.contains('\0') {
        return Err(Diagnostic::lex(
            1,
            1,
            "Source contains NUL characters: a file in UTF-16, perhaps? Save it as UTF-8",
        ));
    }
    let mut result = Source::default();
    let mut comments = Comments::default();
    let mut modes = Modes::default();
    let mut vars = Variables::default();
    if let Some(args) = &job.options.gams_args {
        for (k, v) in args {
            if k.eq_ignore_ascii_case("digit") {
                modes.switch("digit", v.eq_ignore_ascii_case("on"));
            }
            if let Some(name) = k.strip_prefix("--") {
                vars.scoped.insert(name.to_ascii_lowercase(), v.clone());
            }
        }
    }
    let mut block = None;
    let source = job.source.replace("\r\n", "\n").replace('\r', "\n");
    for (n, raw) in source.split('\n').enumerate() {
        let line = n + 1;
        if block.is_some() {
            if directive(raw).is_some_and(|(k, _, _)| k == "offtext") {
                block = None;
            }
            result.emit("", modes);
            continue;
        }
        if comments.inside.is_none()
            && raw
                .chars()
                .next()
                .is_some_and(|c| c.eq_ignore_ascii_case(&comments.marker))
        {
            result.emit("", modes);
            continue;
        }
        let text = comments.strip(raw, line, modes);
        let text = if text.contains('%') {
            vars.expand(&text, line)?
        } else {
            text
        };
        let Some((name, rest, col)) = directive(&text) else {
            result.emit(&text, modes);
            continue;
        };
        let fail = |s: &str| Diagnostic::lex(line, 1, s);
        let mut tail = "";
        match name.as_str() {
            "title" => {
                if result.title.is_empty() {
                    result.title = rest.trim_end().into();
                }
            }
            "stitle" | "hidden" | "double" | "single" | "eject" | "lines" | "stars" | "remark"
            | "show" | "showfiles" | "showmacros" | "showvariables" | "use999" | "maxgoto" => {}
            "ontext" => block = Some(line),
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
                modes.switch("eolcom", true);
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
                modes.switch("inline", true);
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
                let (v, pos) = crate::parser::compile_value(expr, line, &result)?;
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
                    map.remove(&key.to_lowercase());
                    tail = value;
                } else {
                    map.insert(key.to_lowercase(), unquote(value).into());
                }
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
                break;
            }
            "onwarning" => {
                return Err(Diagnostic::parse(
                    line,
                    1,
                    "$onwarning is not supported: domain and compile errors are not downgraded to warnings",
                ));
            }
            "call" | "call.checkerrorlevel" if !job.options.allow_exec => {
                return Err(fail(
                    "$call runs external code and is disabled by default: pass --allow-exec (allow_exec=True) to permit it. It is never available in Studio",
                ));
            }
            "include" | "batinclude" | "libinclude" if !job.options.allow_file_io => {
                return Err(fail(&format!(
                    "${name} is disabled in restricted/Studio mode"
                )));
            }
            _ => {
                if let Some((mode, on)) = switch(&name) {
                    if mode == "dotl" && on {
                        modes.switch("dotscale", false);
                    }
                    if mode == "dotscale" && on {
                        modes.switch("dotl", false);
                    }
                    if mode == "multir" {
                        modes.switch("multi", on);
                    }
                    if mode == "multi" {
                        modes.switch("multir", false);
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
                        format!("Unsupported GAMS directive '${name}'"),
                    ));
                }
            }
        }
        if !matches!(tail.trim(), "" | ";") {
            return Err(Diagnostic::gap(
                line,
                format!("additional text after ${name}"),
            ));
        }
        result.emit("", modes);
    }
    if let Some(line) = block {
        return Err(Diagnostic::lex(
            line,
            1,
            "$ontext without matching $offtext",
        ));
    }
    if let Some(line) = comments.inside {
        return Err(Diagnostic::lex(
            line,
            1,
            format!("Unclosed inline comment {}", quoted(&comments.open)),
        ));
    }
    Ok(result)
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
        assert!(!p.modes(1).enabled("undf"));
        assert!(p.modes(4).enabled("undf"));
        assert!(directive("  $ flag(i)").is_none());
    }
}
