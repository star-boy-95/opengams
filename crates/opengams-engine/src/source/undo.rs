//! File changes made by the engine itself, kept so that a job that turns
//! out to be unsupported can leave the model's folder as it was. The caller
//! may then run it elsewhere. A request to the host ends this: what a
//! command did cannot be taken back, so nothing before it is either.
use super::files::Scratch;
use std::cell::RefCell;
use std::collections::HashSet;
use std::io::{ErrorKind, Result};
use std::path::{Path, PathBuf};

/// Off unless the job asks for it with `true`.
#[derive(Debug, Default, serde::Deserialize)]
#[serde(from = "bool")]
pub struct Undo(RefCell<Option<Log>>);

impl From<bool> for Undo {
    fn from(on: bool) -> Self {
        Self(RefCell::new(on.then(Log::default)))
    }
}

#[derive(Debug, Default)]
struct Log {
    seen: HashSet<PathBuf>,
    changes: Vec<Change>,
    copies: Scratch,
}

#[derive(Debug)]
enum Change {
    File(PathBuf),
    Folder(PathBuf),
    Content { path: PathBuf, copy: PathBuf },
}

impl Log {
    /// Record a path as it is now. False if it could not be put back.
    fn keep(&mut self, path: &Path) -> bool {
        if !self.seen.insert(path.to_owned()) {
            return true;
        }
        let change = match path.symlink_metadata() {
            Err(e) if e.kind() == ErrorKind::NotFound => Change::File(path.to_owned()),
            Ok(meta) if meta.is_file() => {
                let Ok(folder) = self.copies.directory(None, 0) else {
                    return false;
                };
                let copy = folder.join(self.changes.len().to_string());
                if std::fs::copy(path, &copy).is_err() {
                    return false;
                }
                if let (Ok(time), Ok(file)) = (
                    meta.modified(),
                    std::fs::File::options().write(true).open(&copy),
                ) {
                    let _ = file.set_modified(time);
                }
                Change::Content {
                    path: path.to_owned(),
                    copy,
                }
            }
            _ => return false,
        };
        self.changes.push(change);
        true
    }

    fn restore(self) -> Result<()> {
        let gone = |done: Result<()>| match done {
            Err(e) if e.kind() == ErrorKind::NotFound => Ok(()),
            other => other,
        };
        for change in self.changes.iter().rev() {
            match change {
                Change::File(path) => gone(std::fs::remove_file(path))?,
                // Another program may have used a new folder in the meantime.
                Change::Folder(path) => match std::fs::remove_dir(path) {
                    Err(e) if e.kind() == ErrorKind::DirectoryNotEmpty => {}
                    done => gone(done)?,
                },
                Change::Content { path, copy } => {
                    std::fs::copy(copy, path)?;
                    if let (Ok(time), Ok(file)) = (
                        copy.metadata().and_then(|m| m.modified()),
                        std::fs::File::options().write(true).open(path),
                    ) {
                        let _ = file.set_modified(time);
                    }
                }
            }
        }
        Ok(())
    }
}

impl Undo {
    /// Call before each write. A path that could not be put back, such as a
    /// link that a new file replaces, makes all changes final instead.
    pub(crate) fn keep(&self, path: &Path) {
        let mut log = self.0.borrow_mut();
        if log.as_mut().is_some_and(|log| !log.keep(path)) {
            *log = None;
        }
    }

    /// Call before creating a folder with its missing parents.
    pub(crate) fn keep_folder(&self, path: &Path) {
        if let Some(log) = &mut *self.0.borrow_mut() {
            let missing: Vec<_> = path.ancestors().take_while(|p| !p.exists()).collect();
            log.changes
                .extend(missing.iter().rev().map(|p| Change::Folder((*p).into())));
        }
    }

    /// From here on the changes stay.
    pub(crate) fn finish(&self) {
        *self.0.borrow_mut() = None;
    }

    /// Whether the folder is as before the job, so that it may run again.
    pub(crate) fn restore(&self) -> Result<bool> {
        match self.0.take() {
            Some(log) => log.restore().map(|()| true),
            None => Ok(false),
        }
    }
}

#[cfg(all(test, not(target_family = "wasm")))]
mod tests {
    use super::*;
    use crate::{Job, Options, host::Host, run};
    use serde_json::{Value, json};
    use std::rc::Rc;

    #[derive(Debug)]
    struct Shell;
    impl Host for Shell {
        fn invoke(
            &self,
            _: &Value,
            _: &dyn Fn(&str, bool) -> Value,
        ) -> std::result::Result<Value, String> {
            Ok(json!({"code":0,"output":""}))
        }
    }

    fn attempt(root: &Path, commands: &str, end: &str) -> Value {
        let file = |name: &str| root.join(name).display().to_string();
        let source = format!(
            "scalar a /1/; file f /'{}'/; f.ap=1; put f 'more'; putclose; put f 'again'; putclose;\n\
             {commands} execute_unload '{}',a; {end}",
            file("old.txt"),
            file("new/deep/a.gdx"),
        );
        run(&Job {
            source,
            options: Options {
                allow_exec: true,
                host: Some(Rc::new(Shell)),
                undo: true.into(),
                ..Options::default()
            },
        })
    }

    #[test]
    fn only_a_gap_before_the_first_command_restores_the_folder() {
        let gap = "execseed=1e21;";
        for (commands, end, restart) in [
            ("", gap, true),
            ("execute 'x';", gap, false),
            ("", "", false),
            ("", "abort 'stop';", false),
        ] {
            let tmp = Scratch::default();
            let root = tmp.directory(None, 1).unwrap();
            let old = root.join("old.txt");
            std::fs::write(&old, "before\n").unwrap();
            let time = old.metadata().unwrap().modified().unwrap();
            let out = attempt(&root, commands, end);
            assert_eq!(out["restart"] == true, restart, "{out}");
            assert_eq!(out["unsupported"].is_object(), end == gap, "{out}");
            assert_eq!(root.join("new/deep/a.gdx").exists(), !restart);
            assert_eq!(root.join("new").exists(), !restart);
            let text = std::fs::read_to_string(&old).unwrap();
            assert_eq!(text == "before\n", restart, "{text}");
            if restart {
                assert_eq!(old.metadata().unwrap().modified().unwrap(), time);
            }
        }
    }

    #[cfg(unix)]
    #[test]
    fn a_replaced_link_rules_out_a_restart() {
        let tmp = Scratch::default();
        let root = tmp.directory(None, 1).unwrap();
        std::fs::write(root.join("old.txt"), "before\n").unwrap();
        std::fs::create_dir_all(root.join("new/deep")).unwrap();
        std::os::unix::fs::symlink(root.join("old.txt"), root.join("new/deep/a.gdx")).unwrap();
        let out = attempt(&root, "", "execseed=1e21;");
        assert!(out["unsupported"].is_object() && out.get("restart").is_none());
    }
}
