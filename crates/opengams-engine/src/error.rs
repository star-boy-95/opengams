//! Diagnostics use the line in the expanded program until mapped to an input file.
use serde::Serialize;

pub type Result<T> = std::result::Result<T, Diagnostic>;

#[derive(Clone, Debug, Serialize)]
pub struct Diagnostic {
    pub kind: &'static str,
    pub message: String,
    pub line: usize,
    pub col: usize,
    pub file: Option<String>,
    pub chain: Vec<(Option<String>, usize)>,
    // The main file may be unnamed, so a missing filename cannot tell us
    // whether an expanded line has already been mapped to its input.
    #[serde(skip)]
    pub(crate) located: bool,
    /// A gap that a solve cannot answer with a status: a solver, library
    /// or model type is not there at all, and another engine may have it.
    #[serde(skip)]
    pub(crate) missing: bool,
    /// The value is not known, but either truth value is possible. The other
    /// side of a logical operator may still settle the result.
    #[serde(skip)]
    pub(crate) undecided: bool,
}

impl Diagnostic {
    pub fn new(kind: &'static str, line: usize, col: usize, message: impl Into<String>) -> Self {
        Self {
            kind,
            message: message.into(),
            line,
            col,
            file: None,
            chain: Vec::new(),
            located: false,
            missing: false,
            undecided: false,
        }
    }
    pub fn lex(line: usize, col: usize, message: impl Into<String>) -> Self {
        Self::new("LexError", line, col, message)
    }
    pub fn parse(line: usize, col: usize, message: impl Into<String>) -> Self {
        Self::new("ParseError", line, col, message)
    }
    pub fn eval(line: usize, message: impl Into<String>) -> Self {
        Self::new("EvaluationError", line, 0, message)
    }
    /// Missing engine support, distinct from a language-level NotSupportedError.
    pub fn gap(line: usize, message: impl Into<String>) -> Self {
        Self::new("Unsupported", line, 0, message)
    }
    pub(crate) fn missing(line: usize, message: impl Into<String>) -> Self {
        Self {
            missing: true,
            ..Self::gap(line, message)
        }
    }
}

/// The answer of a solver or check, or None if it could not decide. That
/// is an outcome of the solve and never ends the program.
#[cfg(feature = "native")]
pub(crate) fn decided<T>(answer: Result<T>) -> Result<Option<T>> {
    match answer {
        Err(e) if e.kind == "Unsupported" && !e.missing => Ok(None),
        answer => answer.map(Some),
    }
}

// Quote in the same style as diagnostics from the reference.
pub fn quoted(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::new();
    out.push(quote);
    for c in text.chars() {
        match c {
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote || c == '\\' => {
                out.push('\\');
                out.push(c);
            }
            _ => out.push(c),
        }
    }
    out.push(quote);
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn quoting() {
        assert_eq!(quoted("x'y"), "\"x'y\"");
        assert_eq!(quoted("x\n"), "'x\\n'");
    }
}
