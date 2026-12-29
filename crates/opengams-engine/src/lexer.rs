//! One token per lexeme. Both byte ranges (for slash data and tables) and
//! character columns (for diagnostics) refer to the preprocessed source.
use crate::error::{Diagnostic, Result, quoted};

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Kind {
    Name,
    Number,
    Text,
    Op,
    Stray,
    End,
}

#[derive(Clone, Debug)]
pub struct Token {
    pub kind: Kind,
    pub text: String,
    pub line: usize,
    pub col: usize,
    pub start: usize,
    pub end: usize,
}
impl Token {
    pub fn is(&self, s: &str) -> bool {
        matches!(self.kind, Kind::Name | Kind::Op) && self.text.eq_ignore_ascii_case(s)
    }
    pub fn describe(&self) -> String {
        match self.kind {
            Kind::End => "the end of the file".into(),
            Kind::Text => format!("the quoted string {}", quoted(&self.text)),
            _ => quoted(&self.text),
        }
    }
    pub fn error(&self, msg: impl Into<String>) -> Diagnostic {
        if self.kind == Kind::Stray {
            let msg = match self.text.as_str() {
                "'" | "\"" => "Unterminated string literal".to_owned(),
                _ => format!("Unexpected character {}", quoted(&self.text)),
            };
            Diagnostic::lex(self.line, self.col, msg)
        } else {
            Diagnostic::parse(self.line, self.col, msg)
        }
    }
    pub fn empty_declaration(&self) -> Diagnostic {
        self.error(format!(
            "Empty {} declaration: a name is missing",
            self.text
        ))
    }
    pub fn expected(&self, what: &str) -> Diagnostic {
        self.error(format!("expected {what} but found {}", self.describe()))
    }
}

const MULTI: &[&str] = &[
    "=e=", "=l=", "=g=", "=n=", "..", "**", "++", "--", "<=>", "->", "<>", "<=", ">=",
];

fn number_len(s: &[u8]) -> usize {
    let mut n = 0;
    while s.get(n).is_some_and(u8::is_ascii_digit) {
        n += 1;
    }
    if s.get(n) == Some(&b'.') && s.get(n + 1) != Some(&b'.') {
        n += 1;
        while s.get(n).is_some_and(u8::is_ascii_digit) {
            n += 1;
        }
    }
    if matches!(s.get(n), Some(b'e' | b'E')) {
        let start = n + 1 + usize::from(matches!(s.get(n + 1), Some(b'+' | b'-')));
        let mut end = start;
        while s.get(end).is_some_and(u8::is_ascii_digit) {
            end += 1;
        }
        if end > start {
            n = end;
        }
    }
    n
}

pub fn apostrophe(text: &str, at: usize) -> bool {
    if !text[..at].ends_with(|c: char| c.is_alphanumeric() || c == '_') {
        return false;
    }
    let rest = &text[at + 1..];
    let word = rest
        .split(|c: char| c.is_whitespace() || ",.;)".contains(c))
        .next()
        .unwrap_or_default();
    matches!(
        word.to_ascii_lowercase().as_str(),
        "s" | "t" | "re" | "ll" | "ve" | "d" | "m"
    )
}

fn string_len(text: &str, q: char) -> Option<usize> {
    let mut n = 1;
    while let Some(i) = text[n..].find(q) {
        n += i + 1;
        if !text[n..].starts_with(q) {
            return Some(n);
        }
        n += 1;
    }
    None
}

pub fn lex(source: &str) -> Result<Vec<Token>> {
    let mut tokens: Vec<Token> = Vec::new();
    let mut stack: Vec<usize> = Vec::new();
    let mut base = 0;
    let (mut line, mut col) = (1, 1);
    for (row, text) in source.split('\n').enumerate() {
        line = row + 1;
        col = 1;
        let mut i = 0;
        while let Some(ch) = text[i..].chars().next() {
            if matches!(ch, ' ' | '\t' | '\r') {
                i += 1;
                col += 1;
                continue;
            }
            if tokens.len() >= 4_000_000 {
                return Err(Diagnostic::gap(line, "Too many tokens in this program"));
            }
            let rest = &text[i..];
            let (kind, len, value) = if matches!(ch, '\'' | '"') {
                if !rest[1..].contains(ch) || ch == '\'' && apostrophe(text, i) {
                    (Kind::Stray, 1, ch.to_string())
                } else {
                    let len = string_len(rest, ch)
                        .ok_or_else(|| Diagnostic::lex(line, col, "Unterminated string literal"))?;
                    (
                        Kind::Text,
                        len,
                        rest[1..len - 1]
                            .replace(if ch == '\'' { "''" } else { "\"\"" }, &ch.to_string()),
                    )
                }
            } else if ch.is_ascii_digit()
                || (ch == '.' && rest.as_bytes().get(1).is_some_and(u8::is_ascii_digit))
            {
                let len = number_len(rest.as_bytes());
                (Kind::Number, len, rest[..len].into())
            } else if ch.is_alphabetic() || ch == '_' {
                let len = rest
                    .find(|c: char| !c.is_alphanumeric() && c != '_')
                    .unwrap_or(rest.len());
                (Kind::Name, len, rest[..len].into())
            } else if let Some(&op) = MULTI.iter().find(|op| {
                rest.get(..op.len())
                    .is_some_and(|s| s.eq_ignore_ascii_case(op))
            }) {
                (Kind::Op, op.len(), op.into())
            } else {
                let mut value = ch;
                if "([{".contains(ch) {
                    stack.push(tokens.len());
                } else if let Some(close) = ")]}".find(ch)
                    && let Some(&j) = stack.last()
                    && tokens[j].text.as_bytes().first() == b"([{".get(close)
                {
                    stack.pop();
                    tokens[j].text = "(".into();
                    value = ')';
                }
                let kind = if "+-*/^$()[]{},;:=<>.%|@#\\".contains(ch) {
                    Kind::Op
                } else {
                    Kind::Stray
                };
                (kind, ch.len_utf8(), value.to_string())
            };
            tokens.push(Token {
                kind,
                text: value,
                line,
                col,
                start: base + i,
                end: base + i + len,
            });
            col += rest[..len].chars().count();
            i += len;
        }
        base += text.len() + 1;
    }
    tokens.push(Token {
        kind: Kind::End,
        text: String::new(),
        line,
        col,
        start: source.len(),
        end: source.len(),
    });
    Ok(tokens)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn lexemes_and_positions() {
        let toks = lex("Ü[.3e-4]..\n  a =G= 'i''s';").unwrap();
        assert_eq!(
            toks.iter().map(|t| t.text.as_str()).collect::<Vec<_>>(),
            ["Ü", "(", ".3e-4", ")", "..", "a", "=g=", "i's", ";", ""]
        );
        assert_eq!((toks[1].col, toks[1].start), (2, 2));
        assert_eq!((toks[6].line, toks[6].col), (2, 5));
        assert_eq!(lex("1..i").unwrap()[1].text, "..");
    }
    #[test]
    fn stray_quotes_in_text() {
        let t = lex("p John's contribution 'share'\nq='unclosed").unwrap();
        assert_eq!(t[2].kind, Kind::Stray);
        assert_eq!(t[8].error("bad").kind, "LexError");
        assert!(lex("'abc''").is_err());
    }
}
