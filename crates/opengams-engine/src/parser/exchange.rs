use super::*;

impl Parser<'_> {
    pub(super) fn exchange(&mut self) -> Result<Statement> {
        let token = self.next();
        let action = token.text["execute_".len()..].to_ascii_lowercase();
        let condition = self.condition()?;
        let filename = if self.peek().kind == Kind::Text {
            self.next().text
        } else {
            String::new()
        };
        let mut items = Vec::new();
        loop {
            let comma = self.take(",");
            if !comma && (self.peek().kind != Kind::Name || self.keyword()) {
                break;
            }
            items.push(self.load_item()?);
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
