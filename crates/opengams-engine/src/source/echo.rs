//! Echo directives write during preprocessing, so an immediately following
//! include sees the new contents. Outputs are confined to work or scratch.
use super::undo::Undo;
use super::{unquote, word};
use crate::Options;
use crate::error::{Diagnostic, Result, quoted};
use std::io::Write;
use std::path::PathBuf;

pub(super) struct Target<'a> {
    name: &'a str,
    path: PathBuf,
    append: bool,
    parent_error: Option<std::io::Error>,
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
        // Check confinement at the opener. An unavailable directory is an
        // I/O error at the write, after reading the complete echo block.
        let parent = path.parent().ok_or_else(denied)?;
        let base = parent.canonicalize();
        let inside = match &base {
            Ok(dir) => allowed(dir),
            Err(_) => {
                !parent
                    .components()
                    .any(|c| matches!(c, std::path::Component::ParentDir))
                    && parent
                        .ancestors()
                        .skip(1)
                        .find_map(|p| p.canonicalize().ok())
                        .is_some_and(|p| allowed(&p))
            }
        };
        if !inside || path.is_symlink() && !path.canonicalize().is_ok_and(|p| allowed(&p)) {
            return Err(denied());
        }
        Ok((
            Self {
                name,
                path,
                parent_error: base.err(),
                append,
            },
            body,
        ))
    }
    pub fn write(self, text: &str, line: usize, undo: &Undo) -> Result<()> {
        // Python opens echo output in text mode with platform newlines.
        // Put output has its own newline policy.
        #[cfg(windows)]
        let text = text.replace('\n', "\r\n");
        match self.parent_error {
            Some(why) => Err(why),
            None => {
                // Echo follows a link to the file behind it.
                undo.keep(&self.path.canonicalize().unwrap_or(self.path.clone()));
                std::fs::OpenOptions::new()
                    .create(true)
                    .write(true)
                    .truncate(!self.append)
                    .append(self.append)
                    .open(&self.path)
                    .and_then(|mut f| f.write_all(text.as_bytes()))
            }
        }
        .map_err(|why| {
            let mut reason = why.to_string();
            if let Some(errno) = why.raw_os_error() {
                let message = reason.split(" (os error ").next().unwrap_or(&reason);
                let file = quoted(&self.path.to_string_lossy());
                reason = format!("[Errno {errno}] {message}: {file}");
            }
            Diagnostic::lex(line, 1, format!("Cannot write {}: {reason}", self.name))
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

    #[test]
    fn write_errors_follow_the_block_but_confinement_precedes_it() {
        let failure = |source: &str| {
            crate::source::preprocess(&crate::Job {
                source: source.into(),
                ..Default::default()
            })
            .unwrap_err()
        };
        let block = "$onecho > %gams.scrdir%missing/out\ntext";
        assert!(failure(block).message.contains("without matching $offecho"));
        let err = failure(&format!("{block}\n$offecho"));
        assert_eq!((err.line, err.col), (3, 1));
        assert!(err.message.contains("Cannot write"));
        assert!(err.message.contains("missing/out"));
        let err = failure("$onecho > ../outside\ntext");
        assert_eq!(err.line, 1);
        assert!(err.message.contains("may only write below"));
        assert_eq!(failure("$echo test > %gams.scrdir%missing/out").line, 1);
    }
}
