//! Parse file declarations, put items and per-field formatting expressions.
use super::*;

impl Parser<'_> {
    pub(super) fn file_declaration(&mut self) -> Result<Statement> {
        let kw = self.next();
        let mut files = Vec::new();
        while !self.end() && !self.at(";") && (files.is_empty() || !self.keyword()) {
            if self.take(",") {
                continue;
            }
            let line = self.peek().line;
            let name = self.declare_name()?;
            let description = self.description()?;
            let path = if self.take("/") {
                let start = self.prev().end;
                // Unquoted Windows paths may contain a slash in the expansion
                // of a directory prefix. A blank separates the closing slash.
                let raw = self
                    .source
                    .text
                    .get(start..)
                    .unwrap_or_default()
                    .lines()
                    .next()
                    .unwrap_or("");
                let piece = raw
                    .trim_start()
                    .split_ascii_whitespace()
                    .next()
                    .unwrap_or_default();
                let extended = raw.starts_with([' ', '\t'])
                    && piece.contains('\\')
                    && !piece.contains([';', ',', '\'', '"'])
                    && raw.trim_start()[piece.len()..]
                        .trim_start()
                        .starts_with('/');
                let min = if extended {
                    start + raw.len() - raw.trim_start().len() + piece.len()
                } else {
                    start
                };
                while !self.end() && (!self.at("/") || self.peek().start < min) {
                    self.next();
                }
                if self.end() {
                    return Err(Diagnostic::parse(line, 0, "Unterminated /.../ block"));
                }
                let end = self.next().start;
                if !self.end()
                    && !self.at(";")
                    && !self.at(",")
                    && self.prev().line == self.peek().line
                {
                    return Err(Diagnostic::parse(
                        line,
                        0,
                        "Quote a file name that contains '/'",
                    ));
                }
                let s = self.source.text[start..end].trim();
                if s.len() >= 2
                    && s.starts_with(['\'', '"'])
                    && s.as_bytes().last() == s.as_bytes().first()
                {
                    s[1..s.len() - 1].into()
                } else {
                    s.into()
                }
            } else {
                format!("{name}.put")
            };
            self.program.files.insert(name.clone());
            files.push(FileSpec {
                line,
                name,
                description,
                path,
            });
        }
        self.take(";");
        if files.is_empty() {
            return Err(kw.empty_declaration());
        }
        Ok(Statement::Files(kw.line, files))
    }
    /// The line scanner sees each slash in an unquoted, expanded path
    /// as a data delimiter. The parser needs the entire path for I/O.
    /// Keep these spellings separate so directory names never introduce
    /// runtime symbols or shadow functions.
    pub(super) fn file_spellings(
        &mut self,
        start: usize,
        files: &[FileSpec],
        extra: &mut BTreeMap<String, String>,
    ) {
        if !files
            .iter()
            .any(|f| f.path.contains('/') && f.path.contains('\\'))
        {
            return;
        }
        let items = &self.tokens[start + 1..self.pos];
        let mut data = false;
        let mut name = true;
        let mut scanned = BTreeMap::new();
        for token in items {
            if token.is("/") {
                if data || !name {
                    data = !data;
                    name = !data;
                }
            } else if !data {
                if token.is(",") {
                    name = true;
                } else if name && token.kind == Kind::Name && !listed(DECLARATIONS, &token.text) {
                    scanned
                        .entry(token.text.to_ascii_lowercase())
                        .or_insert(&token.text);
                    name = false;
                }
            }
        }
        for file in files {
            if !scanned.contains_key(&file.name) {
                self.program.names.remove(&file.name);
            }
        }
        for (key, text) in scanned {
            if !self.program.names.contains_key(&key) {
                extra.entry(key).or_insert_with(|| text.clone());
            }
        }
    }

    fn at_file(&self) -> bool {
        self.peek().kind == Kind::Name
            && self
                .program
                .files
                .contains(&self.peek().text.to_ascii_lowercase())
            && !self
                .tokens
                .get(self.pos + 1)
                .is_some_and(|t| t.is(".") || t.is("("))
    }
    pub(super) fn put(&mut self) -> Result<Statement> {
        let kw = self.next();
        let action = match kw.text.to_ascii_lowercase().as_str() {
            "puttitle" => "puttl",
            "putheader" => "puthd",
            "putfmcl" => "putclear",
            "put_utilities" => "put_utility",
            s => s,
        }
        .to_owned();
        let mut stmt = Put {
            line: kw.line,
            action,
            conditions: self.conditions()?,
            groups: Vec::new(),
            utility: None,
        };
        if stmt.action == "put_utility" {
            let file = if self.at_file() {
                self.next().text.to_ascii_lowercase()
            } else {
                String::new()
            };
            stmt.groups.push((file, Vec::new()));
            self.take(",");
            stmt.utility = Some(self.expr(10, 0)?);
            self.expect("/")?;
        }
        while !self.end() && !self.at(";") && !self.at(")") {
            if self.take(",") {
                continue;
            }
            if self.keyword()
                && !(self.at("file") && self.tokens.get(self.pos + 1).is_some_and(|t| t.is(".")))
            {
                break;
            }
            if self.at_file() {
                if stmt.utility.is_some() {
                    return Err(kw.error("put_utility takes its file before the command"));
                }
                stmt.groups
                    .push((self.next().text.to_ascii_lowercase(), Vec::new()));
                continue;
            }
            if stmt.groups.is_empty() {
                stmt.groups.push(Default::default());
            }
            let item = if self.take("/") {
                PutItem::Newline
            } else if self.take("@") {
                PutItem::At(self.expr(10, 0)?)
            } else if self.take("#") {
                PutItem::Row(self.expr(10, 0)?)
            } else {
                let expr = self.expr(10, 0)?;
                let (mut width, mut decimals, mut justify) = (None, None, String::new());
                if self.take(":") {
                    if self.at(">") || self.at("<") || self.at("<>") {
                        justify = self.next().text;
                    }
                    width = self.put_format()?;
                    if self.take(":") {
                        decimals = self.put_format()?;
                    }
                }
                PutItem::Value {
                    expr,
                    width,
                    decimals,
                    justify,
                }
            };
            if let Some((_, items)) = stmt.groups.last_mut() {
                items.push(item);
            }
        }
        self.take(";");
        Ok(Statement::Put(stmt))
    }
    fn put_format(&mut self) -> Result<Option<Id>> {
        let t = self.peek();
        if t.kind == Kind::Number
            || self.at("(")
            || t.kind == Kind::Name && t.start == self.prev().end
        {
            self.primary(0).map(Some)
        } else {
            Ok(None)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn file_paths_and_scanner_names_are_independent() {
        for (path, expected) in [
            (
                r"/One/Two/Three/Four/Five/\f.inc",
                vec!["batch", "five", "one", "scen", "three"],
            ),
            (r"a/b/c/\out.txt", vec!["b", "out", "scen"]),
            (r"'/One/Two/Three/\f.inc'", vec!["batch", "scen"]),
        ] {
            let src = crate::source::preprocess(&crate::Job {
                source: format!("File scen / {path} /, batch;"),
                ..Default::default()
            })
            .unwrap();
            let p = parse(&src).unwrap();
            assert_eq!(
                p.names.keys().map(String::as_str).collect::<Vec<_>>(),
                expected
            );
            let Statement::Files(_, files) = &p.statements[0] else {
                panic!()
            };
            assert_eq!(files[0].path, path.trim_matches('\''));
            assert_eq!(files[1].name, "batch");
        }
    }

    #[test]
    fn file_groups_cursor_and_formats() {
        let src = crate::source::preprocess(&crate::Job {
            source: "File f /'data/a.txt'/, g; put f 'a' 2:<>(2+3):0 / @4 #2 g 'b';".into(),
            ..Default::default()
        })
        .unwrap();
        let p = parse(&src).unwrap();
        let Statement::Files(_, files) = &p.statements[0] else {
            panic!()
        };
        assert_eq!(files[0].path, "data/a.txt");
        let Statement::Put(stmt) = &p.statements[1] else {
            panic!()
        };
        assert_eq!(stmt.groups.len(), 2);
        assert!(matches!(
            stmt.groups[0].1[1],
            PutItem::Value {
                width: Some(_),
                decimals: Some(_),
                ..
            }
        ));
    }
}
