//! Runtime sections are opaque to the GAMS lexer. Keep one source line
//! per input line so errors raised inside them retain their include chain.
use super::{Frame, Modes, Source, Variables};
use crate::error::{Diagnostic, Result};
use crate::host::Block;

fn word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

fn header(text: &str) -> Option<(usize, &str, bool)> {
    let folded = text.to_ascii_lowercase();
    for (pos, _) in folded.match_indices("embeddedcode") {
        let start = if folded[..pos].ends_with("continue") {
            pos - 8
        } else {
            pos
        };
        if folded[..start].chars().next_back().is_some_and(word) {
            continue;
        }
        let mut tail = &folded[pos + "embeddedcode".len()..];
        let verbatim = tail.starts_with('v');
        if tail.starts_with(['v', 's']) {
            tail = &tail[1..];
        }
        if tail.starts_with(word) {
            continue;
        }
        if let Some(tag) = tail.strip_prefix('.') {
            tail = tag.trim_start_matches(word);
        }
        let from = text.len() - tail.len();
        if let Some(end) = tail.find([':', ';', '\'', '"'])
            && tail.as_bytes()[end] == b':'
        {
            return Some((start, text[from..from + end].trim(), verbatim));
        }
    }
    None
}

fn closing(text: &str) -> Option<(bool, usize)> {
    let folded = text.to_ascii_lowercase();
    let s = folded.trim_start();
    let pause = s.starts_with("pause");
    let mut tail = s.strip_prefix(if pause {
        "pauseembeddedcode"
    } else {
        "endembeddedcode"
    })?;
    if tail.starts_with(['v', 's']) {
        tail = &tail[1..];
    }
    if let Some(tag) = tail.strip_prefix('.') {
        tail = tag.trim_start_matches(word);
    }
    (tail.is_empty() || tail.starts_with(';') || tail.starts_with(char::is_whitespace))
        .then_some((pause, text.len() - tail.len()))
}

impl Frame {
    pub(super) fn embedded(
        &mut self,
        text: &str,
        source: &mut Source,
        vars: &Variables,
        modes: Modes,
    ) -> Result<bool> {
        let Some((pos, head, verbatim)) = header(text) else {
            return Ok(false);
        };
        let start = self.pos;
        let (language, arguments) = head.split_once(' ').unwrap_or((head, ""));
        let line = source.locations.len() + 1;
        source.emit(&format!("{}embeddedCode;", &text[..pos]), modes);
        let mut body = String::new();
        while let Some(text) = self.lines.get(self.pos) {
            self.pos += 1;
            source.current.1 = self.pos;
            let number = source.locations.len() + 1;
            if let Some((pause, from)) = closing(text) {
                let end = vars.expand(&text[from..], self.pos, number)?;
                let (names, tail) = end.split_at(end.find(';').unwrap_or(end.len()));
                let what = if pause {
                    "pauseEmbeddedCode"
                } else {
                    "endEmbeddedCode"
                };
                let outputs = crate::parser::load_items(source, names, what, self.pos)?;
                source.blocks.insert(
                    line,
                    Block {
                        line,
                        language: language.into(),
                        arguments: arguments.into(),
                        body,
                        outputs,
                        pause,
                        compile: false,
                    },
                );
                source.emit(&format!("{}{tail}", " ".repeat(from + names.len())), modes);
                return Ok(true);
            }
            if self.pos > start + 1 {
                body.push('\n');
            }
            if verbatim {
                body.push_str(text);
            } else {
                body.push_str(&vars.expand(text, self.pos, number)?);
            }
            if body.len() > 128 * 1024 * 1024 || number > 4_000_000 {
                return Err(Diagnostic::gap(start, "expanded block limit"));
            }
            source.emit("", modes);
        }
        Err(Diagnostic::lex(
            start,
            1,
            "embeddedCode without matching endEmbeddedCode",
        ))
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn recognize_headers() {
        assert_eq!(
            header("loop(i, EmbeddedCodeV.tag Python arg:"),
            Some((8, "Python arg", true))
        );
        assert_eq!(header("continueEmbeddedCode:"), Some((0, "", false)));
        assert!(header("fieldembeddedcode:").is_none());
        assert_eq!(closing("  endEmbeddedCode p;").unwrap().1, 17);
    }
}
