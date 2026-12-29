//! Echo directives write during preprocessing, so an immediately following
//! include sees the new contents. Outputs are confined to work or scratch.
use super::{unquote, word};
use crate::Options;
use crate::error::{Diagnostic, Result};
use std::io::Write;
use std::path::PathBuf;

pub(super) struct Target<'a> {
    name: &'a str,
    path: PathBuf,
    append: bool,
    line: usize,
}
impl<'a> Target<'a> {
    pub fn parse(
        kind: &str,
        line: usize,
        rest: &'a str,
        opts: &Options,
        owned: Option<&std::path::Path>,
    ) -> Result<(Self, &'a str)> {
        let fail = |why| Diagnostic::lex(line, 1, why);
        if !opts.allow_file_io {
            return Err(fail(format!(
                "${kind} is disabled in restricted/Studio mode"
            )));
        }
        let block = kind.starts_with("on");
        let bad = || {
            fail(format!(
                "${kind} needs {}'> file' or '>> file'",
                if block { "" } else { "a text and " }
            ))
        };
        let (body, redirect) = if block {
            ("", rest)
        } else {
            let n = if rest.starts_with(['\'', '"']) && word(rest).1.starts_with('>') {
                rest.len() - word(rest).1.len()
            } else {
                rest.find('>').ok_or_else(bad)?
            };
            (unquote(&rest[..n]), &rest[n..])
        };
        let rest = redirect.strip_prefix('>').ok_or_else(bad)?;
        let append = rest.starts_with('>');
        let (name, _) = word(rest.strip_prefix('>').unwrap_or(rest));
        if name.is_empty() {
            return Err(bad());
        }
        let cwd = super::files::working_directory().map_err(|why| fail(why.to_string()))?;
        let path = cwd.join(name.replace('\\', "/"));
        let denied = || {
            fail(format!(
                "${kind} may only write below the working or scratch directory, not {name}"
            ))
        };
        let base = path.parent().and_then(|p| p.canonicalize().ok());
        let Some(base) = base else {
            if path
                .components()
                .any(|c| matches!(c, std::path::Component::ParentDir))
                || !path.starts_with(&cwd)
            {
                return Err(denied());
            }
            return Err(fail(format!(
                "Cannot write {name}: [Errno 2] No such file or directory: '{}'",
                path.display()
            )));
        };
        let scratch = opts
            .gams_args
            .as_ref()
            .and_then(|args| args.get("scrdir"))
            .and_then(|dir| cwd.join(dir).canonicalize().ok());
        let allowed = |path: &std::path::Path| {
            (path.starts_with(&cwd)
                || owned.is_some_and(|s| path.starts_with(s))
                || scratch.as_ref().is_some_and(|s| path.starts_with(s)))
                && super::files::permitted(path, opts)
        };
        if !allowed(&base) || path.is_symlink() && !path.canonicalize().is_ok_and(|p| allowed(&p)) {
            return Err(denied());
        }
        Ok((
            Self {
                name,
                path,
                line,
                append,
            },
            body,
        ))
    }
    pub fn write(&self, text: &str) -> Result<()> {
        // Python opens echo output in text mode with platform newlines.
        // Put output has its own newline policy.
        #[cfg(windows)]
        let text = text.replace('\n', "\r\n");
        std::fs::OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(!self.append)
            .append(self.append)
            .open(&self.path)
            .and_then(|mut f| f.write_all(text.as_bytes()))
            .map_err(|why| {
                Diagnostic::lex(self.line, 1, format!("Cannot write {}: {why}", self.name))
            })
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn redirect() {
        let opts = Options::default();
        let (target, text) =
            Target::parse("echo", 1, "'a > b' >> 'with space'", &opts, None).unwrap();
        assert_eq!(text, "a > b");
        assert_eq!(target.name, "with space");
        assert!(target.append);
        assert!(Target::parse("onecho", 2, "> ../outside", &opts, None).is_err());
    }
}
