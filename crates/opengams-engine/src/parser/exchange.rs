//! Parse GDX transfers and share the load list grammar with compile-time directives.
use super::*;

impl Parser<'_> {
    pub(super) fn exchange(&mut self) -> Result<Statement> {
        let token = self.next();
        let action = token.text["execute_".len()..].to_ascii_lowercase();
        let condition = self.condition()?;
        let filename = if self.peek().kind == Kind::Text {
            self.next().text
        } else {
            if action == "unload"
                && self.tokens[self.pos..]
                    .windows(2)
                    .take_while(|pair| {
                        pair[0].line == self.peek().line && !pair[0].is(",") && !pair[0].is(";")
                    })
                    .any(|pair| {
                        pair[0].text.ends_with('.') && (pair[1].is("gdx") || pair[1].is("ogdx"))
                    })
            {
                return Err(Diagnostic::parse(
                    token.line,
                    token.col,
                    r#"Put the filename in quotes, e.g. execute_unload "tax results.gdx", tax;"#,
                ));
            }
            String::new()
        };
        let mut items = Vec::new();
        loop {
            let comma = self.take(",");
            if !comma && (self.peek().kind != Kind::Name || self.keyword()) {
                break;
            }
            let mut item = self.load_item()?;
            if action == "unload" && item.suffix.is_empty() && self.take(".") {
                item.suffix = self.name()?.text.to_ascii_lowercase();
            }
            items.push(item);
        }
        self.take(";");
        Ok(Statement::Exchange(Exchange {
            line: token.line,
            action,
            filename,
            items,
            condition,
        }))
    }

    fn load_item(&mut self) -> Result<LoadItem> {
        let mut item = LoadItem::same(&self.name()?.text);
        (item.domain, item.implicit) = self.domain()?;
        if self.at("=") || self.at("<=") || self.at("<") {
            item.op = self.next().text;
            item.source = if self.take("*") {
                "*".into()
            } else {
                self.name()?.text
            };
            if self.take(".") {
                item.suffix = self.name()?.text.to_ascii_lowercase();
            }
        }
        Ok(item)
    }
}

pub(crate) fn load_items(
    source: &Source,
    text: &str,
    name: &str,
    line: usize,
) -> Result<Vec<LoadItem>> {
    let code = text.trim().trim_end_matches([';', ' ', '\t']);
    let mut p = Parser {
        functions: Default::default(),
        compile_time: None,
        source,
        tokens: lex(code)?,
        pos: 0,
        nesting: 0,
        peeled: 0,
        next_batch: 0,
        statement: 0,
        trial: false,
        program: Program::default(),
    };
    let mut items = Vec::new();
    while !p.end() {
        let pos = p.peek().start;
        let error = || {
            Diagnostic::lex(
                line,
                1,
                format!("Invalid symbol list for ${name}: {}", quoted(&code[pos..])),
            )
        };
        let mut item = p.load_item().map_err(|_| error())?;
        if p.take(".") {
            if !item.suffix.is_empty() {
                return Err(error());
            }
            item.suffix = p.name().map_err(|_| error())?.text.to_ascii_lowercase();
        }
        items.push(item);
        while p.take(",") {}
    }
    Ok(items)
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn projections() {
        let src = crate::source::preprocess(&crate::Job {
            source: "execute_load$1 'out' i<=j.dim2, k, p=x.l;".into(),
            ..Default::default()
        })
        .unwrap();
        let p = parse(&src).unwrap();
        let Statement::Exchange(e) = &p.statements[0] else {
            panic!()
        };
        assert!(e.condition.is_some());
        assert_eq!(e.items[0].op, "<=");
        assert_eq!(e.items[2].suffix, "l");
    }
}
