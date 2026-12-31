//! Text files keep title, header and body cursors separately. The title
//! and header of a page freeze at its first body write.
mod number;
use crate::ast::FileSpec;
use crate::error::{Diagnostic, Result};
use std::collections::BTreeMap;

pub(crate) const MAX_TEXT: usize = 128 * 1024 * 1024;
const TITLE: usize = 0;
const HEADER: usize = 1;
pub(crate) const WINDOW: usize = 2;
const ATTRS: &[(&str, usize, usize, usize)] = &[
    ("ap", 0, 0, 1),
    ("bm", 0, 0, 1000),
    ("case", 0, 0, 2),
    ("lcase", 0, 0, 2),
    ("lj", 2, 1, 3),
    ("lm", 0, 0, 1000),
    ("lw", 12, 0, 32767),
    ("nd", 2, 0, 20),
    ("nj", 1, 1, 3),
    ("nr", 1, 0, 4),
    ("nw", 12, 0, 32767),
    ("pc", 2, 0, 8),
    ("pdir", 0, 0, 32767),
    ("ps", 60, 1, 1000000),
    ("pw", 32767, 1, 32767),
    ("sj", 1, 1, 3),
    ("sw", 12, 0, 32767),
    ("tf", 2, 0, 6),
    ("tj", 2, 1, 3),
    ("tm", 0, 0, 1000),
    ("tw", 0, 0, 32767),
];
fn cursor(attr: &str) -> Option<(usize, &str)> {
    let (area, key) = if let Some(s) = attr.strip_prefix("tl") {
        (TITLE, s)
    } else if let Some(s) = attr.strip_prefix("hd") {
        (HEADER, s)
    } else {
        (WINDOW, attr)
    };
    matches!(key, "cc" | "cr" | "ll").then_some((area, key))
}

#[derive(Default)]
pub(crate) struct Books {
    pub files: BTreeMap<String, Output>,
    pub current: String,
    pub gdxin: String,
    pub gdxout: String,
    pub last_line: usize,
}
/// The files and their settings between two programs, when all are closed.
#[derive(Debug, Default, serde::Serialize, serde::Deserialize)]
pub(crate) struct Note {
    files: BTreeMap<String, FileNote>,
    current: String,
    gdxin: String,
    gdxout: String,
}
#[derive(Debug, serde::Serialize, serde::Deserialize)]
struct FileNote {
    path: String,
    attrs: BTreeMap<String, usize>,
    tolerance: f64,
    count: usize,
}
impl Note {
    pub fn names(&self) -> impl Iterator<Item = &String> {
        self.files.keys()
    }
}

impl Books {
    pub fn note(&self) -> Note {
        let files = self.files.iter().map(|(name, f)| {
            let note = FileNote {
                path: f.path.clone(),
                attrs: f.attrs.iter().map(|(&k, &v)| (k.into(), v)).collect(),
                tolerance: f.tolerance,
                count: f.count,
            };
            (name.clone(), note)
        });
        Note {
            files: files.collect(),
            current: self.current.clone(),
            gdxin: self.gdxin.clone(),
            gdxout: self.gdxout.clone(),
        }
    }
    pub fn resume(&mut self, note: &Note) -> Result<()> {
        for (name, f) in &note.files {
            let mut out = Output::new(name, &f.path);
            for (key, value) in &mut out.attrs {
                if let Some(&old) = f.attrs.get(*key) {
                    *value = old;
                }
            }
            out.tolerance = f.tolerance;
            out.count = f.count;
            self.files.insert(name.clone(), out);
        }
        self.current.clone_from(&note.current);
        self.gdxin.clone_from(&note.gdxin);
        self.gdxout.clone_from(&note.gdxout);
        Ok(())
    }
    pub fn declare(&mut self, spec: &FileSpec) {
        self.files
            .entry(spec.name.clone())
            .or_insert_with(|| Output::new(&spec.name, &spec.path));
    }
    pub fn is_file(&self, name: &str) -> bool {
        name == "file" || self.files.contains_key(name)
    }
    pub fn get(&self, key: &str, line: usize) -> Result<&Output> {
        let name = if matches!(key, "" | "file") {
            &self.current
        } else {
            key
        };
        if name.is_empty() {
            return Err(Diagnostic::eval(line, "There is no current put file"));
        }
        self.files
            .get(name)
            .ok_or_else(|| Diagnostic::eval(line, format!("Unknown put file '{name}'")))
    }
    pub fn select(&mut self, name: &str, line: usize) -> Result<String> {
        self.current = self.get(name, line)?.name.clone();
        Ok(self.current.clone())
    }
    pub fn set(&mut self, name: &str, attr: &str, value: f64, line: usize) -> Result<()> {
        let key = self.get(name, line)?.name.clone();
        self.files
            .get_mut(&key)
            .ok_or_else(|| Diagnostic::eval(line, "There is no current put file"))?
            .set(attr, value, line)
    }
}

fn fit(text: String, width: usize, side: usize) -> String {
    let gap = width.saturating_sub(text.chars().count());
    let left = match side {
        2 => 0,
        3 => gap / 2,
        _ => gap,
    };
    if gap == 0 {
        return text;
    }
    format!("{}{}{}", " ".repeat(left), text, " ".repeat(gap - left))
}

#[derive(Clone)]
pub(crate) enum Piece {
    Text(String),
    Page {
        width: usize,
        side: usize,
        quoted: bool,
    },
}
impl Piece {
    fn rendered(&self, page: usize) -> String {
        match self {
            Piece::Text(s) => s.clone(),
            Piece::Page {
                width,
                side,
                quoted,
            } => {
                if *quoted {
                    format!("\"{page}\"")
                } else {
                    fit(page.to_string(), *width, *side)
                }
            }
        }
    }
}

#[derive(Clone)]
struct Run {
    row: usize,
    start: usize,
    end: usize,
    pieces: Vec<Piece>,
    later: Vec<std::ops::Range<usize>>,
}
#[derive(Clone)]
struct Area {
    lines: Vec<String>,
    row: usize,
    col: usize,
    runs: Vec<Run>,
    frozen: Option<(usize, usize)>,
    bytes: usize,
}
impl Default for Area {
    fn default() -> Self {
        Self {
            lines: Vec::new(),
            row: 1,
            col: 1,
            runs: Vec::new(),
            frozen: None,
            bytes: 0,
        }
    }
}
impl Area {
    fn cut(&mut self, last: usize) {
        for s in self.lines.iter().skip(last) {
            self.bytes -= s.len();
        }
        self.lines.truncate(last);
        self.runs.retain(|run| run.row <= last);
        if self.row > last {
            self.row = last + 1;
            self.col = 1;
        }
    }
    fn write(&mut self, piece: Piece, page: usize, limit: usize) -> bool {
        let text = piece.rendered(page);
        let start = self.col - 1;
        let end = start + text.chars().count();
        if end > limit {
            return false;
        }
        let line = &mut self.lines[self.row - 1];
        self.bytes -= line.len();
        if line.is_ascii() && text.is_ascii() {
            if line.len() < start {
                line.extend(std::iter::repeat_n(' ', start - line.len()));
            }
            line.replace_range(start..end.min(line.len()), &text);
        } else {
            let mut chars: Vec<_> = line.chars().collect();
            chars.resize(end.max(chars.len()), ' ');
            for (dst, c) in chars[start..end].iter_mut().zip(text.chars()) {
                *dst = c;
            }
            *line = chars.into_iter().collect();
        }
        self.bytes += line.len();
        self.col = end + 1;
        for run in &mut self.runs {
            if run.row == self.row && start < run.end && end > run.start {
                run.later.push(start..end);
            }
        }
        self.runs
            .retain(|r| !r.later.iter().any(|a| a.start <= r.start && a.end >= r.end));
        if let Some(run) = self
            .runs
            .last_mut()
            .filter(|r| r.row == self.row && r.end == start)
        {
            run.pieces.push(piece);
            run.end = end;
        } else if matches!(piece, Piece::Page { .. }) {
            self.runs.push(Run {
                row: self.row,
                start,
                end,
                pieces: vec![piece],
                later: Vec::new(),
            });
        }
        true
    }
    fn render(&self, page: usize) -> Vec<String> {
        let mut lines = self.lines.clone();
        for run in &self.runs {
            let out = run
                .pieces
                .iter()
                .map(|p| p.rendered(page))
                .collect::<String>();
            let current = &mut lines[run.row - 1];
            let mut chars: Vec<_> = current.chars().collect();
            chars.resize(chars.len().max(run.start + out.chars().count()), ' ');
            for (n, c) in out
                .chars()
                .chain(std::iter::repeat(' '))
                .take((run.end - run.start).max(out.chars().count()))
                .enumerate()
            {
                let at = run.start + n;
                if at < chars.len()
                    && (at < run.end || chars[at] == ' ')
                    && !run.later.iter().any(|range| range.contains(&at))
                {
                    chars[at] = c;
                }
            }
            *current = chars.into_iter().collect();
        }
        lines
    }
}

pub(crate) enum Action {
    Break,
    Column(usize),
    Row(usize),
    Write(Piece),
}
pub(crate) enum OutputValue {
    Text(String),
    Number(f64),
    Page,
}
#[derive(Clone)]
pub(crate) struct Output {
    pub name: String,
    pub path: String,
    // Selected on first use. Later changes to .pdir apply after putclose.
    pub target: Option<std::path::PathBuf>,
    pub attrs: BTreeMap<&'static str, usize>,
    tolerance: f64,
    areas: [Area; 3],
    top: Option<Vec<String>>,
    pages: String,
    count: usize,
}
impl Output {
    pub fn new(name: &str, path: &str) -> Self {
        Self {
            name: name.into(),
            path: path.into(),
            target: None,
            attrs: ATTRS
                .iter()
                .map(|&(key, default, _, _)| (key, default))
                .collect(),
            tolerance: 1e-10,
            areas: Default::default(),
            top: None,
            pages: String::new(),
            count: 0,
        }
    }
    pub fn scratch(template: Option<&Self>) -> Self {
        let mut f = Self::new("put_utility", "");
        if let Some(src) = template {
            f.name.clone_from(&src.name);
            f.attrs.clone_from(&src.attrs);
            f.tolerance = src.tolerance;
            f.count = src.count;
            f.attrs.insert("ps", 1000000);
            if f.delimiter().is_none() {
                f.attrs.insert("pc", 2);
            }
        }
        f
    }
    pub fn argument(&self) -> String {
        self.areas[WINDOW].lines.join("\n")
    }
    pub fn freeze(&mut self, on: bool) {
        for a in &mut self.areas {
            a.frozen = on.then_some((a.row, a.col));
        }
    }
    fn paged(&self) -> bool {
        matches!(self.attrs["pc"], 0 | 1 | 3)
    }
    fn delimiter(&self) -> Option<&'static str> {
        match self.attrs["pc"] {
            4 | 8 => Some(" "),
            5 => Some(","),
            6 => Some("\t"),
            _ => None,
        }
    }
    fn window(&self) -> isize {
        self.attrs["ps"] as isize
            - self.areas[TITLE].lines.len() as isize
            - self.areas[HEADER].lines.len() as isize
    }
    pub fn get(&self, attr: &str, line: usize) -> Result<f64> {
        if let Some((id, part)) = cursor(attr) {
            let area = &self.areas[id];
            let (row, col) = area.frozen.unwrap_or((area.row, area.col));
            return Ok(match part {
                "ll" => area.lines.len(),
                "cc" => col,
                _ => row,
            } as f64);
        }
        Ok(match attr {
            "lp" => self.count as f64,
            "ws" => self.window() as f64,
            "errors" => 0.,
            "nz" => self.tolerance,
            _ => *self.attrs.get(attr).ok_or_else(|| {
                Diagnostic::eval(line, format!("Put file attribute .{attr} is not supported"))
            })? as f64,
        })
    }
    fn set(&mut self, attr: &str, mut x: f64, line: usize) -> Result<()> {
        if attr == "pw" && x > 32767. {
            x = 32767.;
        }
        let invalid = || {
            Diagnostic::eval(
                line,
                format!("Invalid value {x:?} for put file attribute .{attr}"),
            )
        };
        let whole = |lo: usize, hi: usize| {
            let n = x.round_ties_even();
            if !n.is_finite() || n < lo as f64 || n > hi as f64 {
                Err(invalid())
            } else {
                Ok(n as usize)
            }
        };
        if let Some((id, part)) = cursor(attr) {
            let area = &mut self.areas[id];
            match part {
                "ll" => area.cut(whole(0, 1000000)?),
                "cc" => area.col = whole(1, self.attrs["pw"])?,
                _ => area.row = whole(1, 1000000)?,
            }
        } else if attr == "lp" {
            self.count = whole(0, 1000000)?;
        } else if attr == "nz" {
            if x.is_nan() || x < 0. {
                return Err(invalid());
            }
            self.tolerance = x;
        } else if let Some(&(key, _, low, high)) = ATTRS.iter().find(|t| t.0 == attr) {
            let n = whole(low, high)?;
            if key == "pw"
                && self
                    .areas
                    .iter()
                    .flat_map(|a| a.lines.iter())
                    .any(|s| s.chars().count() > n)
            {
                return Err(Diagnostic::eval(
                    line,
                    format!("Put page width {n} is narrower than text already written"),
                ));
            }
            if key == "ps"
                && self.paged()
                && self.areas.iter().map(|a| a.lines.len()).sum::<usize>() > n
            {
                return Err(Diagnostic::eval(
                    line,
                    format!("Put page size {n} is shorter than the current page"),
                ));
            }
            self.attrs.insert(key, n);
        } else {
            return Err(Diagnostic::eval(
                line,
                format!("Put file attribute .{attr} cannot be set"),
            ));
        }
        Ok(())
    }

    pub fn format(
        &self,
        value: OutputValue,
        attr: &str,
        width: Option<usize>,
        decimals: Option<usize>,
        justify: &str,
        line: usize,
    ) -> Result<Piece> {
        let a = &self.attrs;
        let delimited = self.delimiter().is_some();
        let (default, align) = match value {
            OutputValue::Number(_) => (a["nw"], a["nj"]),
            _ if attr == "tl" => (a["lw"], a["lj"]),
            _ if attr == "set" => (a["sw"], a["sj"]),
            _ => (a["tw"], a["tj"]),
        };
        let width = if delimited {
            0
        } else {
            width.unwrap_or(default)
        };
        let side = match justify {
            "<" => 2,
            ">" => 1,
            "<>" => 3,
            _ => align,
        };
        let quoted = delimited && a["pc"] != 8;
        let text = match value {
            OutputValue::Page => {
                return Ok(Piece::Page {
                    width,
                    side,
                    quoted,
                });
            }
            OutputValue::Number(number) => {
                let digits = decimals.unwrap_or(a["nd"]);
                if digits > 20 {
                    return Err(Diagnostic::eval(
                        line,
                        format!("Invalid put number of decimals {digits}"),
                    ));
                }
                number::format(number, width, digits, a["nr"], self.tolerance)
            }
            OutputValue::Text(mut text) => {
                if attr == "tl" {
                    match a["lcase"] {
                        1 => text = text.to_lowercase(),
                        2 => text = text.to_uppercase(),
                        _ => {}
                    }
                }
                if quoted {
                    format!("\"{}\"", text.replace('"', "\"\""))
                } else if width > 0 {
                    text.chars().take(width).collect()
                } else {
                    text
                }
            }
        };
        Ok(Piece::Text(fit(text, width, side)))
    }
    fn overflow(&self, line: usize) -> Diagnostic {
        Diagnostic::eval(
            line,
            format!(
                "Put line overflow in file '{}': .pw is {}",
                self.name, self.attrs["pw"]
            ),
        )
    }
    fn reach(&mut self, area: usize, line: usize) -> Result<()> {
        if area == WINDOW {
            if self.paged() {
                let size = self.window();
                if size < 1 {
                    return Err(Diagnostic::eval(
                        line,
                        "Put title and header leave no room on the page",
                    ));
                }
                let size = size as usize;
                if self.areas[area].row > size {
                    let row = self.areas[area].row - size;
                    let col = self.areas[area].col;
                    self.page(line)?;
                    self.areas[area].row = row.min(size);
                    self.areas[area].col = col;
                }
            }
            if self.top.is_none() {
                let top: Vec<_> = [TITLE, HEADER]
                    .into_iter()
                    .flat_map(|i| self.areas[i].render(self.count + 1))
                    .collect();
                if top.iter().any(|s| s.chars().count() > self.attrs["pw"]) {
                    return Err(self.overflow(line));
                }
                self.top = Some(top);
            }
        }
        let a = &mut self.areas[area];
        if a.row > 1_000_000 || a.bytes > MAX_TEXT {
            return Err(Diagnostic::gap(line, "put area limit"));
        }
        if a.lines.len() < a.row {
            a.lines.resize(a.row, String::new());
        }
        Ok(())
    }
    fn write(&mut self, area: usize, piece: Piece, line: usize) -> Result<()> {
        let piece = match (self.attrs["case"], piece) {
            (1, Piece::Text(s)) => Piece::Text(s.to_uppercase()),
            (2, Piece::Text(s)) => Piece::Text(s.to_lowercase()),
            (_, p) => p,
        };
        self.reach(area, line)?;
        let page = self.count + 1;
        let piece = if area == WINDOW {
            Piece::Text(piece.rendered(page))
        } else {
            piece
        };
        if !self.areas[area].write(piece, page, self.attrs["pw"]) {
            return Err(self.overflow(line));
        }
        Ok(())
    }
    pub fn act(&mut self, kind: &str, action: Action, line: usize) -> Result<()> {
        let area = match kind {
            "puttl" => TITLE,
            "puthd" => HEADER,
            _ => WINDOW,
        };
        match action {
            Action::Break => {
                self.reach(area, line)?;
                self.areas[area].row += 1;
                self.areas[area].col = 1;
            }
            Action::Column(_) | Action::Row(_) if self.delimiter().is_some() => {
                let ch = if matches!(action, Action::Column(_)) {
                    '@'
                } else {
                    '#'
                };
                return Err(Diagnostic::eval(
                    line,
                    format!("'{ch}' is not supported in a delimited put file"),
                ));
            }
            Action::Column(pos) => {
                if pos > self.attrs["pw"] {
                    return Err(Diagnostic::eval(
                        line,
                        format!("Put column {pos} is beyond the page width"),
                    ));
                }
                self.areas[area].col = pos;
            }
            Action::Row(pos) => {
                if area == WINDOW && self.paged() && pos as isize > self.window() {
                    return Err(Diagnostic::eval(
                        line,
                        format!("Put row {pos} is beyond the page size"),
                    ));
                }
                self.areas[area].row = pos;
            }
            Action::Write(piece) => {
                if let Some(delimiter) = self.delimiter()
                    && self.areas[area].col > 1
                {
                    self.write(area, Piece::Text(delimiter.into()), line)?;
                }
                self.write(area, piece, line)?;
            }
        }
        Ok(())
    }
    pub fn block(&mut self, lines: &[String], line: usize) -> Result<()> {
        for value in lines {
            if value.is_empty() {
                self.reach(WINDOW, line)?;
            } else {
                self.write(WINDOW, Piece::Text(value.clone()), line)?;
            }
            self.areas[WINDOW].row += 1;
            self.areas[WINDOW].col = 1;
        }
        Ok(())
    }
    pub fn include(&mut self, text: &str, line: usize) -> Result<()> {
        if self.areas[WINDOW].col > 1 {
            self.areas[WINDOW].row += 1;
            self.areas[WINDOW].col = 1;
        }
        for value in text.lines() {
            self.write(WINDOW, Piece::Text(value.into()), line)?;
            self.areas[WINDOW].row += 1;
            self.areas[WINDOW].col = 1;
        }
        Ok(())
    }
    pub fn clear(&mut self) {
        self.areas[TITLE] = Area::default();
        self.areas[HEADER] = Area::default();
    }
    pub fn page(&mut self, line: usize) -> Result<()> {
        let top = self.top.take().unwrap_or_default();
        let mut window = std::mem::take(&mut self.areas[WINDOW]);
        self.areas[WINDOW].frozen = window.frozen;
        if window.lines.is_empty() {
            return Ok(());
        }
        let total = top.len() + window.lines.len();
        if self.paged() && total > self.attrs["ps"] {
            return Err(Diagnostic::eval(
                line,
                format!("Put page of file '{}' overflows .ps", self.name),
            ));
        }
        let pc = self.attrs["pc"];
        let tail = if pc == 0 {
            self.attrs["ps"] - total + self.attrs["bm"]
        } else {
            0
        };
        let margin = " ".repeat(self.attrs["lm"]);
        let blank = |n| std::iter::repeat_n(String::new(), n);
        for (i, s) in blank(self.attrs["tm"])
            .chain(top)
            .chain(window.lines.drain(..))
            .chain(blank(tail))
            .enumerate()
        {
            if self.pages.len() > MAX_TEXT {
                return Err(Diagnostic::gap(line, "put file size limit"));
            }
            let mut field = if s.is_empty() {
                s
            } else {
                format!("{margin}{s}")
            };
            if pc == 1 {
                field.insert(0, if i == 0 { '1' } else { ' ' });
            }
            if pc == 3 && self.count != 0 && i == 0 {
                field.insert(0, '\u{c}');
            }
            if pc == 7 {
                let extra = self.attrs["pw"].saturating_sub(field.chars().count());
                self.pages.push_str(&field);
                self.pages.extend(std::iter::repeat_n(' ', extra));
            } else {
                self.pages.push_str(field.trim_end_matches(' '));
            }
            self.pages.push('\n');
        }
        self.count += 1;
        Ok(())
    }
    /// The file as it would be if it were closed now.
    pub fn text(&self, line: usize) -> Result<String> {
        self.clone().finish(line)
    }
    pub fn finish(&mut self, line: usize) -> Result<String> {
        self.page(line)?;
        self.count = 0;
        self.areas = Default::default();
        Ok(std::mem::take(&mut self.pages))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn header_reappears_with_its_page_number() {
        let mut f = Output::new("f", "");
        let item = |s: &str| Action::Write(Piece::Text(s.into()));
        f.act("puttl", item("Page "), 1).unwrap();
        f.act(
            "puttl",
            Action::Write(Piece::Page {
                width: 0,
                side: 1,
                quoted: false,
            }),
            1,
        )
        .unwrap();
        f.act("put", item("hello"), 1).unwrap();
        f.page(1).unwrap();
        f.act("put", Action::Column(3), 1).unwrap();
        f.act("put", item("δοκιμή"), 1).unwrap();
        f.act("put", Action::Column(4), 1).unwrap();
        f.act("put", item("O"), 1).unwrap();
        assert_eq!(f.finish(1).unwrap(), "Page 1\nhello\nPage 2\n  δOκιμή\n");
    }
}
