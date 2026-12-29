//! An ordered, duplicate-rejecting JSON tree. Keep number tokens until
//! the schema distinguishes an integer label from a numeric value.
//! String decoding, including UTF-16 escapes, is delegated to serde_json.
use crate::error::quoted;
use crate::gdx::FileResult;
use std::collections::HashSet;

#[derive(Debug)]
pub(super) enum Json {
    Object(Vec<(String, Json)>),
    Array(Vec<Json>),
    Text(String),
    Number(String),
    Bool(bool),
    Null,
}

impl Json {
    pub fn get(&self, key: &str) -> Option<&Self> {
        if let Self::Object(items) = self {
            items.iter().find(|(k, _)| k == key).map(|(_, v)| v)
        } else {
            None
        }
    }
    pub fn object(&self, where_: &str) -> FileResult<&[(String, Self)]> {
        if let Self::Object(items) = self {
            Ok(items)
        } else {
            Err(format!("{where_} must be an object"))
        }
    }
    pub fn array(&self, where_: &str) -> FileResult<&[Json]> {
        if let Self::Array(v) = self {
            Ok(v)
        } else {
            Err(format!("{where_} must be a list"))
        }
    }
    pub fn string(&self, where_: &str) -> FileResult<&str> {
        if let Self::Text(s) = self {
            Ok(s)
        } else {
            Err(format!("{where_} must be a string"))
        }
    }
    pub fn show(&self) -> String {
        match self {
            Self::Text(s) => quoted(s),
            Self::Number(n) => n.clone(),
            Self::Bool(b) => if *b { "True" } else { "False" }.into(),
            Self::Null => "None".into(),
            Self::Object(v) => format!(
                "{{{}}}",
                v.iter()
                    .map(|(k, v)| format!("{}: {}", quoted(k), v.show()))
                    .collect::<Vec<_>>()
                    .join(", ")
            ),
            Self::Array(v) => format!(
                "[{}]",
                v.iter().map(Self::show).collect::<Vec<_>>().join(", ")
            ),
        }
    }
}

struct Parser<'s> {
    text: &'s str,
    pos: usize,
    remaining: usize,
    // Length of the decoded, single-line JSON prefix. Used in diagnostics
    // for a half-surrogate in an otherwise valid string.
    decoded: usize,
}
impl Parser<'_> {
    fn error(&self, why: &str) -> String {
        let prefix = &self.text[..self.pos];
        let line = 1 + prefix.as_bytes().iter().filter(|&&b| b == b'\n').count();
        let col = 1 + prefix.rsplit('\n').next().unwrap_or("").chars().count();
        let offset = prefix.chars().count();
        format!("invalid JSON: {why}: line {line} column {col} (char {offset})")
    }
    fn byte(&self) -> Option<u8> {
        self.text.as_bytes().get(self.pos).copied()
    }
    fn consume(&mut self, byte: u8) -> bool {
        if self.byte() == Some(byte) {
            self.pos += 1;
            self.decoded += if matches!(byte, b':' | b',') { 2 } else { 1 };
            true
        } else {
            false
        }
    }
    fn spaces(&mut self) {
        while matches!(self.byte(), Some(b' ' | b'\n' | b'\r' | b'\t')) {
            self.pos += 1;
        }
    }
    fn string(&mut self) -> FileResult<String> {
        let rest = &self.text[self.pos..];
        let mut reader = serde_json::Deserializer::from_str(rest).into_iter::<String>();
        if let Some(Ok(s)) = reader.next() {
            self.pos += reader.byte_offset();
            self.decoded += 2 + s
                .chars()
                .map(|c| match c {
                    '\n' | '\t' | '\r' | '\x08' | '\x0c' | '"' | '\\' => 2,
                    '\x00'..='\x1f' => 6,
                    _ => 1,
                })
                .sum::<usize>();
            return Ok(s);
        }
        let bytes = rest.as_bytes();
        let mut i = 1;
        while i < bytes.len() && bytes[i] != b'"' {
            if bytes[i] == b'\\' {
                if bytes.get(i + 1) == Some(&b'u')
                    && let Some(s) = rest.get(i + 2..i + 6)
                    && let Ok(code) = u16::from_str_radix(s, 16)
                    && (0xd800..=0xdfff).contains(&code)
                {
                    let pos = self.decoded + rest[..i].chars().count();
                    return Err(format!(
                        "invalid JSON: 'utf-8' codec can't encode character '\\u{code:04x}' in position {pos}: surrogates not allowed"
                    ));
                }
                i += 1;
            }
            i += 1;
        }
        Err(self.error("Unterminated string starting at"))
    }
    fn digits(&mut self) -> bool {
        let start = self.pos;
        while self.byte().is_some_and(|b| b.is_ascii_digit()) {
            self.pos += 1;
        }
        self.pos > start
    }
    fn number(&mut self) -> FileResult<Json> {
        let start = self.pos;
        if self.byte() == Some(b'-') {
            self.pos += 1;
        }
        if self.byte() == Some(b'0') {
            self.pos += 1;
        } else if !self.digits() {
            return Err(self.error("Expecting value"));
        }
        if self.byte() == Some(b'.') {
            self.pos += 1;
            if !self.digits() {
                return Err(self.error("Expecting value"));
            }
        }
        if matches!(self.byte(), Some(b'e' | b'E')) {
            self.pos += 1;
            if matches!(self.byte(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            if !self.digits() {
                return Err(self.error("Expecting value"));
            }
        }
        let raw = &self.text[start..self.pos];
        self.decoded += raw.len();
        Ok(Json::Number(raw.to_owned()))
    }
    fn value(&mut self, depth: usize) -> FileResult<Json> {
        self.spaces();
        if depth > 96 {
            let kind = if self.byte() == Some(b'[') {
                "an array"
            } else {
                "a JSON object"
            };
            return Err(format!(
                "invalid JSON: maximum recursion depth exceeded while decoding {kind} from a unicode string"
            ));
        }
        self.remaining = self
            .remaining
            .checked_sub(1)
            .ok_or("too many OGDX entries")?;
        if self.consume(b'{') {
            let mut items = Vec::new();
            let mut seen = HashSet::new();
            self.spaces();
            if !self.consume(b'}') {
                loop {
                    self.spaces();
                    if self.byte() != Some(b'"') {
                        return Err(self.error("Expecting property name enclosed in double quotes"));
                    }
                    let key = self.string()?;
                    if !seen.insert(key.clone()) {
                        return Err(format!("{} is given twice in one object", quoted(&key)));
                    }
                    self.spaces();
                    if !self.consume(b':') {
                        return Err(self.error("Expecting ':' delimiter"));
                    }
                    items.push((key, self.value(depth + 1)?));
                    self.spaces();
                    if self.consume(b'}') {
                        break;
                    }
                    if !self.consume(b',') {
                        return Err(self.error("Expecting ',' delimiter"));
                    }
                }
            }
            return Ok(Json::Object(items));
        }
        if self.consume(b'[') {
            let mut items = Vec::new();
            self.spaces();
            if !self.consume(b']') {
                loop {
                    items.push(self.value(depth + 1)?);
                    self.spaces();
                    if self.consume(b']') {
                        break;
                    }
                    if !self.consume(b',') {
                        return Err(self.error("Expecting ',' delimiter"));
                    }
                }
            }
            return Ok(Json::Array(items));
        }
        if self.byte() == Some(b'"') {
            return self.string().map(Json::Text);
        }
        for word in ["true", "false", "null", "Infinity", "-Infinity", "NaN"] {
            if self.text[self.pos..].starts_with(word) {
                self.pos += word.len();
                self.decoded += word.len();
                return Ok(match word {
                    "true" => Json::Bool(true),
                    "false" => Json::Bool(false),
                    "null" => Json::Null,
                    "Infinity" => Json::Text("+INF".into()),
                    "-Infinity" => Json::Text("-INF".into()),
                    _ => Json::Text(word.into()),
                });
            }
        }
        self.number()
    }
}
pub(super) fn parse(text: &str) -> FileResult<Json> {
    let mut p = Parser {
        text: text.trim_start_matches('\u{feff}'),
        pos: 0,
        remaining: 8_000_000,
        decoded: 0,
    };
    let root = p.value(0)?;
    p.spaces();
    if p.pos != p.text.len() {
        return Err(p.error("Extra data"));
    }
    Ok(root)
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exact_names_and_occurrences() {
        let a = parse(r#"{"Z":"\ud83c\udf31","b":[true,18446744073709551616]}"#).unwrap();
        assert_eq!(a.object("").unwrap()[0].0, "Z");
        assert_eq!(a.get("Z").unwrap().string("").unwrap(), "🌱");
        assert_eq!(a.get("b").unwrap().show(), "[True, 18446744073709551616]");
        assert_eq!(
            parse(r#"{"a":1,"\u0061":2}"#).unwrap_err(),
            "'a' is given twice in one object"
        );
    }
    #[test]
    fn damaged_data_are_bounded() {
        for raw in [
            "[",
            "01",
            "[1,]",
            "[,,,]",
            "-",
            "[1.2e+]",
            "{}{}",
            r#"{"a":"\ud800"}"#,
            &"[".repeat(20000),
            &"{\"x\":".repeat(20000),
        ] {
            assert!(parse(raw).is_err());
        }
    }
}
