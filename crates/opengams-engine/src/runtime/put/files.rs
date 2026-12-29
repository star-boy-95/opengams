//! Put paths are selected at open and checked again at close. Paths used
//! by put_utility pass through the same checks as ordinary output.
use super::Runtime;
use crate::ast::Statement;
use crate::error::{Diagnostic, Result, quoted};
use crate::put::MAX_TEXT;
use crate::source::files;
use std::io::{self, Read};
use std::path::{Component, Path, PathBuf};

fn absolute(base: &Path, name: &str) -> PathBuf {
    // open_path applies abspath before realpath, so link/../file means file
    // in the original directory even if link itself points elsewhere.
    let mut result = PathBuf::new();
    for piece in base.join(name.replace('\\', "/")).components() {
        match piece {
            Component::CurDir => {}
            Component::ParentDir => {
                result.pop();
            }
            _ => result.push(piece.as_os_str()),
        }
    }
    result
}

impl Runtime<'_> {
    pub(super) fn put_path(&self, name: &str, scratch: bool, line: usize) -> Result<PathBuf> {
        if !self.options.allow_file_io {
            return Err(Diagnostic::eval(
                line,
                "put files are disabled in restricted/Studio mode",
            ));
        }
        let base = if scratch {
            self.source
                .scratch
                .directory(self.options.io_root.as_deref(), line)?
        } else {
            std::env::current_dir().map_err(|why| Diagnostic::eval(line, why.to_string()))?
        };
        self.check_target(name, &absolute(&base, name), line)
    }

    fn check_target(&self, name: &str, path: &Path, line: usize) -> Result<PathBuf> {
        let outside = || {
            Diagnostic::eval(
                line,
                format!(
                    "put file {} lies outside the working and scratch directories: pass --allow-exec to permit it",
                    quoted(name)
                ),
            )
        };
        // A dangling symlink must not count as a missing path component.
        let mut first = path;
        while let Err(e) = first.symlink_metadata() {
            if e.kind() != io::ErrorKind::NotFound {
                return Err(outside());
            }
            first = first.parent().ok_or_else(outside)?;
        }
        let real = first.canonicalize().map_err(|_| outside())?;
        let cwd = std::env::current_dir().map_err(|_| outside())?;
        let allowed = self.options.allow_exec
            || real.starts_with(cwd)
            || self
                .source
                .scratch
                .path()
                .is_some_and(|p| real.starts_with(p));
        if !allowed
            || self
                .options
                .io_root
                .as_ref()
                .is_some_and(|root| !real.starts_with(root))
        {
            return Err(outside());
        }
        let suffix = path.strip_prefix(first).map_err(|_| outside())?;
        if suffix.as_os_str().is_empty() {
            Ok(real)
        } else {
            Ok(real.join(suffix))
        }
    }

    pub(super) fn open_output(&mut self, key: &str, line: usize) -> Result<()> {
        let file = self.put.get(key, line)?;
        if file.target.is_some() {
            return Ok(());
        }
        let target = if file.path.is_empty() {
            PathBuf::new()
        } else {
            self.put_path(&file.path, file.attrs["pdir"] != 0, line)?
        };
        if let Some(f) = self.put.files.get_mut(key) {
            f.target = Some(target);
        }
        Ok(())
    }

    pub(super) fn close_output(&mut self, key: &str, line: usize) -> Result<()> {
        let Some(f) = self.put.files.get_mut(key) else {
            return Err(Diagnostic::eval(line, format!("Unknown put file '{key}'")));
        };
        let name = f.path.clone();
        let append = f.attrs["ap"] != 0;
        let content = f.finish(line)?;
        let Some(target) = f.target.take() else {
            return Err(Diagnostic::eval(
                line,
                format!("Put file '{key}' is not open"),
            ));
        };
        if target.as_os_str().is_empty() {
            self.log.extend(content.lines().map(String::from));
            return Ok(());
        }
        let path = self.check_target(&name, &target, line)?;
        let write = || -> io::Result<()> {
            let existing = match path.metadata() {
                Ok(m) if m.is_file() => true,
                Ok(m) if m.is_dir() => return Err(io::Error::other("Is a directory")),
                Ok(_) => return Err(io::Error::other("not a regular file")),
                Err(e) if e.kind() == io::ErrorKind::NotFound => false,
                Err(e) => return Err(e),
            };
            if append && existing {
                let mut bytes = read_bounded(&path, MAX_TEXT.saturating_sub(content.len()))?;
                bytes.extend_from_slice(content.as_bytes());
                files::atomic_write(&path, &bytes)
            } else {
                files::atomic_write(&path, content.as_bytes())
            }
        };
        write().map_err(|why| {
            let text = why.to_string();
            let reason = text.split(" (os error ").next().unwrap_or(&text);
            Diagnostic::eval(
                line,
                format!("Cannot write put file {}: {reason}", quoted(&name)),
            )
        })
    }

    pub(in crate::runtime) fn close_outputs(&mut self) -> Result<()> {
        for stmt in &self.program.statements {
            if let Statement::Files(_, specs) = stmt {
                for spec in specs {
                    if self
                        .put
                        .files
                        .get(&spec.name)
                        .is_some_and(|f| f.target.is_some())
                    {
                        self.close_output(&spec.name, self.put.last_line)?;
                    }
                }
            }
        }
        Ok(())
    }
}

fn read_bounded(path: &Path, limit: usize) -> io::Result<Vec<u8>> {
    let meta = path.metadata()?;
    if !meta.is_file() || meta.len() > limit as u64 {
        return Err(io::Error::other(
            "expected a regular file within the put size limit",
        ));
    }
    let file = std::fs::File::open(path)?;
    let mut bytes = Vec::new();
    file.take(limit as u64 + 1).read_to_end(&mut bytes)?;
    if bytes.len() > limit {
        return Err(io::Error::other("put file size limit"));
    }
    Ok(bytes)
}

pub(super) fn include(path: &Path, name: &str, line: usize) -> Result<String> {
    let base = Path::new(name)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or(name);
    let fail =
        |why: String| Diagnostic::eval(line, format!("Cannot include {}: {why}", quoted(base)));
    let bytes = read_bounded(path, MAX_TEXT).map_err(|why| {
        let text = why.to_string();
        if let Some(code) = why.raw_os_error() {
            let reason = text.split(" (os error ").next().unwrap_or(&text);
            fail(format!(
                "[Errno {code}] {reason}: {}",
                quoted(&path.to_string_lossy())
            ))
        } else {
            fail(text)
        }
    })?;
    String::from_utf8(bytes).map_err(|e| fail(e.to_string()))
}

#[cfg(all(test, not(target_family = "wasm")))]
mod tests {
    use crate::source::files::Scratch;
    use crate::{Job, run};
    use serde_json::Value;
    use std::path::Path;

    fn run_in(root: &Path, file: &str, body: &str) -> Value {
        let mut job = Job {
            source: format!("File f /'{file}'/; {body}"),
            ..Job::default()
        };
        // Use an absolute test directory without changing the process cwd.
        job.options.allow_exec = true;
        job.options.io_root = Some(root.to_owned());
        run(&job)
    }

    #[test]
    fn open_target_is_pinned_and_flushed_on_an_error() {
        let tmp = Scratch::default();
        let base = tmp.directory(None, 1).unwrap();
        let path = base.join("missing/../report.txt");
        let v = run_in(
            &base,
            path.to_str().unwrap(),
            "put f 'first'; putclose; f.ap=1; put f 'second'; f.pdir=1; abort 'stop';",
        );
        assert_eq!(v["error"]["message"], "Aborted: stop", "{v}");
        assert_eq!(
            std::fs::read_to_string(base.join("report.txt")).unwrap(),
            "first\nsecond\n"
        );
        let v = run_in(
            &base,
            "local.txt",
            "f.pdir=1; put f 'scratch'; f.pdir=0; putclose;",
        );
        assert!(v["state"].is_object(), "{v}");
        assert_eq!(std::fs::read_dir(&base).unwrap().count(), 1);
    }

    #[cfg(unix)]
    #[test]
    fn reject_external_and_dangling_links_before_put_or_include() {
        use std::os::unix::fs::symlink;
        let tmp = Scratch::default();
        let base = tmp.directory(None, 1).unwrap();
        let root = base.join("work");
        std::fs::create_dir(&root).unwrap();
        symlink(&base, root.join("link")).unwrap();
        symlink(base.join("absent"), root.join("dangling")).unwrap();
        for path in ["link/new.txt", "dangling"] {
            let path = root.join(path);
            let v = run_in(&root, path.to_str().unwrap(), "put f 'x';");
            assert!(
                v["error"]["message"]
                    .as_str()
                    .is_some_and(|s| s.contains("lies outside")),
                "{v}"
            );
        }
        let path = root.join("link/../inside.txt");
        let v = run_in(
            &root,
            path.to_str().unwrap(),
            &format!(
                "put f 'saved'; put_utility 'inc' / '{}/link/file.txt';",
                root.display()
            ),
        );
        assert!(
            v["error"]["message"]
                .as_str()
                .is_some_and(|s| s.contains("lies outside")),
            "{v}"
        );
        assert_eq!(
            std::fs::read_to_string(root.join("inside.txt")).unwrap(),
            "saved\n"
        );
        assert_eq!(std::fs::read_dir(&base).unwrap().count(), 1);
        assert!(root.join("dangling").is_symlink());
    }

    #[test]
    fn disabled_and_check_only_runs_do_not_materialize_output() {
        let tmp = Scratch::default();
        let base = tmp.directory(None, 1).unwrap();
        for check in [false, true] {
            let mut job = Job {
                source: format!("file f /'{}/a.txt'/; put f 'x';", base.display()),
                ..Job::default()
            };
            job.options.check_only = check;
            job.options.allow_file_io = check;
            job.options.allow_exec = true;
            job.options.io_root = Some(base.clone());
            let v = run(&job);
            assert_eq!(v["state"].is_object(), check, "{v}");
        }
        assert_eq!(std::fs::read_dir(&base).unwrap().count(), 0);
    }
}
