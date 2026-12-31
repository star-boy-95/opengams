//! File changes made by the engine itself, kept so that a job that turns
//! out to be unsupported can leave the model's folder as it was. The caller
//! may then run it elsewhere. The changes become final, and a restart is
//! ruled out, once a host request is made or a path cannot be put back.
//! Nothing is put back if another program has touched one of the files.
use super::files::Scratch;
use std::cell::RefCell;
use std::fs::{File, Metadata, OpenOptions, Permissions};
use std::io::{Error, ErrorKind, Read, Result, Seek, SeekFrom, Write as _, copy};
use std::path::{Path, PathBuf};
use std::time::SystemTime;

/// Larger copies would cost time and space that a run in Python does not.
const COPIES: u64 = 256 << 20;

/// Off unless the job asks for it with `true`.
#[derive(Debug, Default, serde::Deserialize)]
#[serde(from = "bool")]
pub struct Undo(RefCell<Option<Log>>);

impl From<bool> for Undo {
    fn from(on: bool) -> Self {
        Self(RefCell::new(on.then(Log::default)))
    }
}

/// How a statement writes its file. GDX files replace the directory entry.
/// Text files keep it, with its links, owner and access rights.
#[derive(Clone, Copy, Debug, PartialEq)]
pub(crate) enum Mode {
    Replace,
    Truncate,
    Append,
}

#[derive(Debug, Default)]
struct Log {
    folders: Vec<PathBuf>,
    files: Vec<Change>,
    copies: Scratch,
    size: u64,
}

#[derive(Debug)]
struct Change {
    path: PathBuf,
    before: Before,
    /// The file as this job left it.
    after: Option<Stamp>,
}

#[derive(Debug)]
enum Before {
    Missing,
    Content {
        copy: PathBuf,
        size: u64,
        time: SystemTime,
        permissions: Permissions,
        replaced: bool,
    },
    Shorter {
        size: u64,
        time: SystemTime,
    },
}

type Stamp = (u64, SystemTime, u64);

fn stamp(path: &Path) -> Result<Stamp> {
    let meta = path.symlink_metadata()?;
    #[cfg(unix)]
    let id = std::os::unix::fs::MetadataExt::ino(&meta);
    #[cfg(not(unix))]
    let id = 0;
    Ok((meta.len(), meta.modified()?, id))
}

/// One name for a file, also when a junction or another case leads to it.
fn real(path: &Path, mode: Mode) -> Option<(PathBuf, Option<Metadata>)> {
    match path.symlink_metadata() {
        Ok(meta) if meta.is_symlink() && mode == Mode::Replace => None,
        Ok(_) => {
            let real = path.canonicalize().ok()?;
            let meta = real.metadata().ok()?;
            Some((real, Some(meta)))
        }
        Err(e) if e.kind() == ErrorKind::NotFound => Some((
            path.parent()?.canonicalize().ok()?.join(path.file_name()?),
            None,
        )),
        Err(_) => None,
    }
}

impl Log {
    /// Record a file as it is now. None if it could not be put back.
    fn keep(&mut self, path: &Path, mode: Mode) -> Option<PathBuf> {
        let (path, meta) = real(path, mode)?;
        // A write through one name changes the file under all its names,
        // and a replacement takes one of them away.
        #[cfg(feature = "native")]
        let single = opengams_native::files::links(&path).ok() == Some(1);
        #[cfg(not(feature = "native"))]
        let single = false;
        if meta.is_some() && !single {
            return None;
        }
        if let Some(known) = self.files.iter_mut().find(|c| c.path == path) {
            if stamp(&path).ok() != known.after {
                return None;
            }
            match &mut known.before {
                // The next write also takes away the old part of the file.
                Before::Shorter { .. } if mode != Mode::Append => return None,
                Before::Content { replaced, .. } => *replaced |= mode == Mode::Replace,
                _ => {}
            }
            return Some(path);
        }
        let before = match meta {
            None => Before::Missing,
            Some(meta) if !meta.is_file() => return None,
            Some(meta) if mode == Mode::Append => Before::Shorter {
                size: meta.len(),
                time: meta.modified().ok()?,
            },
            Some(meta) => {
                self.size += meta.len();
                if self.size > COPIES {
                    return None;
                }
                let name = self.files.len().to_string();
                let to = self.copies.directory(None, 0).ok()?.join(name);
                let mut from = File::open(&path).ok()?.take(meta.len() + 1);
                if copy(&mut from, &mut File::create_new(&to).ok()?).ok()? != meta.len() {
                    return None;
                }
                Before::Content {
                    copy: to,
                    size: meta.len(),
                    time: meta.modified().ok()?,
                    permissions: meta.permissions(),
                    replaced: mode == Mode::Replace,
                }
            }
        };
        self.files.push(Change {
            path: path.clone(),
            before,
            after: None,
        });
        Some(path)
    }

    fn restore(self) -> Result<()> {
        let named = |path: &Path, e: Error| {
            Error::new(e.kind(), format!("cannot restore {}: {e}", path.display()))
        };
        let unchanged = |e: Error| Error::new(e.kind(), format!("{e}, so nothing was restored"));
        // Look at everything first, so that a foreign change leaves all
        // files as the program has written them.
        for c in &self.files {
            if c.after.is_none() || stamp(&c.path).ok() != c.after {
                return Err(unchanged(Error::other(format!(
                    "another program has changed {}",
                    c.path.display()
                ))));
            }
        }
        // Do not restore one file and then fail at the next.
        let parents = self
            .files
            .iter()
            .filter(|c| c.enters_folder())
            .map(|c| &c.path)
            .chain(&self.folders)
            .filter_map(|p| Some((p, p.parent()?)));
        let mut seen = std::collections::HashSet::new();
        for (path, parent) in parents {
            if seen.insert(parent) && parent.exists() {
                super::files::replaceable(parent).map_err(|e| unchanged(named(path, e)))?;
            }
        }
        for c in &self.files {
            c.check().map_err(|e| unchanged(named(&c.path, e)))?;
        }
        // The steps that need space on the disk come first.
        for c in &self.files {
            c.put_back().map_err(|e| named(&c.path, e))?;
        }
        for c in &self.files {
            if matches!(c.before, Before::Missing) {
                std::fs::remove_file(&c.path).map_err(|e| named(&c.path, e))?;
            }
        }
        for path in self.folders.iter().rev() {
            // Another program may use a new folder in the meantime.
            match std::fs::remove_dir(path) {
                Err(e)
                    if !matches!(e.kind(), ErrorKind::DirectoryNotEmpty | ErrorKind::NotFound) =>
                {
                    return Err(named(path, e));
                }
                _ => {}
            }
        }
        Ok(())
    }
}

impl Change {
    /// Whether restoring needs a new or removed entry in the file's folder.
    fn enters_folder(&self) -> bool {
        matches!(
            self.before,
            Before::Missing | Before::Content { replaced: true, .. }
        )
    }

    /// Whether it can be put back, without changing anything.
    fn check(&self) -> Result<()> {
        if let Before::Content { copy, size, .. } = &self.before
            && File::open(copy)?.metadata()?.len() != *size
        {
            return Err(ErrorKind::UnexpectedEof.into());
        }
        if !self.enters_folder() {
            OpenOptions::new().write(true).open(&self.path)?;
        } else if cfg!(windows) && self.path.metadata()?.permissions().readonly() {
            return Err(ErrorKind::PermissionDenied.into());
        }
        Ok(())
    }

    fn put_back(&self) -> Result<()> {
        match &self.before {
            Before::Missing => Ok(()),
            Before::Shorter { size, time } => {
                let file = OpenOptions::new().write(true).open(&self.path)?;
                file.set_len(*size)?;
                file.set_modified(*time)
            }
            Before::Content {
                copy: from,
                size,
                time,
                permissions,
                replaced: true,
            } => super::files::replace(&self.path, |file| {
                if copy(&mut File::open(from)?, file)? != *size {
                    return Err(ErrorKind::UnexpectedEof.into());
                }
                file.set_modified(*time)?;
                file.set_permissions(permissions.clone())?;
                file.sync_all()
            }),
            Before::Content {
                copy: from,
                size,
                time,
                ..
            } => {
                let mut old = File::open(from)?;
                if old.metadata()?.len() != *size {
                    return Err(ErrorKind::UnexpectedEof.into());
                }
                let mut file = OpenOptions::new().write(true).open(&self.path)?;
                let now = file.metadata()?.len();
                // Claim missing space before anything is overwritten.
                if now < *size {
                    old.seek(SeekFrom::Start(now))?;
                    file.seek(SeekFrom::Start(now))?;
                    if let Err(e) = copy(&mut old, &mut file).and_then(|_| file.sync_all()) {
                        let _ = file.set_len(now);
                        return Err(e);
                    }
                    old.rewind()?;
                    file.rewind()?;
                }
                copy(&mut old.take(now.min(*size)), &mut file)?;
                file.set_len(*size)?;
                file.set_modified(*time)
            }
        }
    }
}

impl Undo {
    /// The only way in which the engine writes a file of the user.
    pub(crate) fn write(&self, path: &Path, bytes: &[u8], mode: Mode) -> Result<()> {
        let _writing = super::files::Writing::start();
        let kept = match &mut *self.0.borrow_mut() {
            Some(log) => log.keep(path, mode),
            None => None,
        };
        if kept.is_none() {
            self.finish();
        }
        let mut done = write(path, bytes, mode);
        // The copies must not take the space that the program needs.
        if done
            .as_ref()
            .is_err_and(|e| e.kind() == ErrorKind::StorageFull)
            && self.finish()
        {
            done = write(path, bytes, mode);
        }
        if done.is_err() {
            self.finish();
        }
        if let (Some(log), Some(kept)) = (&mut *self.0.borrow_mut(), kept)
            && let Some(known) = log.files.iter_mut().find(|c| c.path == kept)
        {
            known.after = stamp(&kept).ok();
        }
        done
    }

    /// Call before creating a folder with its missing parents.
    pub(crate) fn keep_folder(&self, path: &Path) {
        if let Some(log) = &mut *self.0.borrow_mut() {
            let missing: Vec<_> = path.ancestors().take_while(|p| !p.exists()).collect();
            log.folders
                .extend(missing.into_iter().rev().map(PathBuf::from));
        }
    }

    /// From here on the changes stay. Whether they could be undone so far.
    pub(crate) fn finish(&self) -> bool {
        self.0.take().is_some()
    }

    /// Whether the changes so far can still be undone.
    pub(crate) fn possible(&self) -> bool {
        self.0.borrow().is_some()
    }

    /// Whether the folder is as before the job, so that it may run again.
    pub(crate) fn restore(&self) -> Result<bool> {
        match self.0.take() {
            Some(log) => log.restore().map(|()| true),
            None => Ok(false),
        }
    }
}

fn write(path: &Path, bytes: &[u8], mode: Mode) -> Result<()> {
    if mode == Mode::Replace {
        return super::files::replace(path, |file| file.write_all(bytes));
    }
    let mut file = OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(mode == Mode::Truncate)
        .append(mode == Mode::Append)
        .open(path)?;
    let size = file.metadata()?.len();
    file.write_all(bytes).inspect_err(|_| {
        let _ = file.set_len(size);
    })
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

    /// A folder with a.txt, whose content takes three bytes.
    fn folder() -> (Scratch, PathBuf) {
        let tmp = Scratch::default();
        let path = tmp.directory(None, 1).unwrap().join("a.txt");
        std::fs::write(&path, "old").unwrap();
        (tmp, path)
    }
    fn text(path: &Path) -> String {
        std::fs::read_to_string(path).unwrap()
    }
    const MODES: [Mode; 3] = [Mode::Replace, Mode::Truncate, Mode::Append];

    #[test]
    fn each_way_of_writing_is_put_back() {
        for mode in MODES {
            for new in ["", "x", "much longer"] {
                let (_tmp, path) = folder();
                let before = stamp(&path).unwrap();
                let undo = Undo::from(true);
                undo.write(&path, new.as_bytes(), mode).unwrap();
                undo.write(&path, b"again", mode).unwrap();
                let other = path.with_file_name("b.txt");
                undo.write(&other, b"new", mode).unwrap();
                assert!(undo.restore().unwrap());
                let after = stamp(&path).unwrap();
                assert_eq!((text(&path).as_str(), after.1), ("old", before.1));
                assert!(mode == Mode::Replace || after == before);
                assert_eq!(path.parent().unwrap().read_dir().unwrap().count(), 1);
            }
        }
    }

    #[test]
    fn a_change_by_another_program_stays_and_so_does_everything_else() {
        for mode in MODES {
            for name in ["a.txt", "b.txt"] {
                for remove in [false, true] {
                    let (_tmp, path) = folder();
                    let (b, touched) = (path.with_file_name("b.txt"), path.with_file_name(name));
                    let undo = Undo::from(true);
                    undo.write(&path, b"mine", mode).unwrap();
                    undo.write(&b, b"mine", mode).unwrap();
                    let left = [text(&path), text(&b)];
                    if remove {
                        std::fs::remove_file(&touched).unwrap();
                    } else {
                        std::fs::write(&touched, "foreign").unwrap();
                    }
                    let why = undo.restore().unwrap_err().to_string();
                    assert!(why.starts_with("another program has changed"), "{why}");
                    for (path, left) in [&path, &b].into_iter().zip(left) {
                        if *path != touched {
                            assert_eq!(text(path), left);
                        } else if remove {
                            assert!(!path.exists());
                        } else {
                            assert_eq!(text(path), "foreign");
                        }
                    }
                    // Also seen when this program writes the file again.
                    undo.write(&path, b"x", mode).unwrap();
                    assert!(!undo.restore().unwrap());
                }
            }
        }
    }

    #[test]
    fn nothing_is_restored_if_one_file_cannot_be() {
        for mode in MODES {
            for folder_only in [false, true] {
                let (_tmp, path) = folder();
                let sub = path.with_file_name("sub");
                std::fs::create_dir(&sub).unwrap();
                let second = sub.join("b.txt");
                std::fs::write(&second, "old").unwrap();
                let undo = Undo::from(true);
                for p in [&path, &second] {
                    undo.write(p, b"new", mode).unwrap();
                }
                let left = [text(&path), text(&second)];
                let locked = if folder_only { &sub } else { &second };
                let rights = locked.metadata().unwrap().permissions();
                let mut fixed = rights.clone();
                fixed.set_readonly(true);
                std::fs::set_permissions(locked, fixed).unwrap();
                let possible = if folder_only {
                    // Windows ignores the mark on folders, and root all.
                    mode != Mode::Replace || super::super::files::replaceable(&sub).is_ok()
                } else {
                    (cfg!(unix) && mode == Mode::Replace)
                        || OpenOptions::new().write(true).open(&second).is_ok()
                };
                let done = undo.restore();
                std::fs::set_permissions(locked, rights).unwrap();
                if possible {
                    assert!(done.unwrap());
                    assert_eq!([text(&path), text(&second)], ["old", "old"]);
                } else {
                    let why = done.unwrap_err().to_string();
                    assert!(why.ends_with("so nothing was restored"), "{why}");
                    assert_eq!([text(&path), text(&second)], left);
                }
            }
        }
    }

    #[test]
    fn a_foreign_change_between_two_writes_rules_out_a_restart() {
        for mode in MODES {
            let (_tmp, path) = folder();
            let undo = Undo::from(true);
            undo.write(&path, b"mine", mode).unwrap();
            std::fs::write(&path, "foreign").unwrap();
            undo.write(&path, b"mine", mode).unwrap();
            assert!(!undo.restore().unwrap());
        }
    }

    #[test]
    fn a_lost_copy_leaves_the_file_as_written() {
        for mode in [Mode::Replace, Mode::Truncate] {
            let (_tmp, path) = folder();
            let undo = Undo::from(true);
            undo.write(&path, b"x", mode).unwrap();
            let copies = undo
                .0
                .borrow()
                .as_ref()
                .unwrap()
                .copies
                .path()
                .unwrap()
                .join("0");
            std::fs::write(copies, "o").unwrap();
            let why = undo.restore().unwrap_err().to_string();
            assert!(why.starts_with("cannot restore"), "{why}");
            assert_eq!(text(&path), "x");
            assert_eq!(path.parent().unwrap().read_dir().unwrap().count(), 1);
        }
    }

    #[test]
    fn large_files_are_not_copied_unless_only_the_old_length_matters() {
        for mode in MODES {
            let (_tmp, path) = folder();
            let file = OpenOptions::new().write(true).open(&path).unwrap();
            file.set_len(COPIES + 1).unwrap();
            let undo = Undo::from(true);
            undo.write(&path, b"new", mode).unwrap();
            assert_eq!(undo.restore().unwrap(), mode == Mode::Append);
            let size = path.metadata().unwrap().len();
            assert_eq!(size, if mode == Mode::Append { COPIES + 1 } else { 3 });
        }
    }

    #[test]
    fn a_file_with_several_names_rules_out_a_restart() {
        for first in MODES {
            for second in MODES {
                for through_other in [false, true] {
                    let (_tmp, path) = folder();
                    let other = path.with_file_name("other");
                    std::fs::hard_link(&path, &other).unwrap();
                    let undo = Undo::from(true);
                    undo.write(&path, b"new", first).unwrap();
                    let next = if through_other { &other } else { &path };
                    undo.write(next, b"end", second).unwrap();
                    assert!(!undo.restore().unwrap());
                    assert!(text(next).ends_with("end"));
                    // As without the log, text reaches every name.
                    let whole = first != Mode::Replace && second != Mode::Replace;
                    assert_eq!(text(&path) == text(&other), whole);
                }
            }
        }
    }

    #[cfg(unix)]
    #[test]
    fn text_files_keep_links_and_access_rights() {
        use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};
        for mode in MODES {
            let (_tmp, path) = folder();
            let soft = path.with_file_name("soft");
            symlink(&path, &soft).unwrap();
            std::fs::set_permissions(&path, Permissions::from_mode(0o640)).unwrap();
            let undo = Undo::from(true);
            undo.write(&soft, b"changed", mode).unwrap();
            if mode == Mode::Replace {
                assert!(!undo.restore().unwrap());
                continue;
            }
            assert!(text(&path).ends_with("changed"));
            assert!(undo.restore().unwrap());
            assert!(soft.is_symlink());
            let meta = path.metadata().unwrap();
            assert_eq!(text(&path), "old");
            assert_eq!(meta.mode() & 0o777, 0o640);
            // Read-only text files are refused, as in Python.
            std::fs::set_permissions(&path, Permissions::from_mode(0o440)).unwrap();
            if OpenOptions::new().write(true).open(&path).is_err() {
                assert!(Undo::from(true).write(&path, b"x", mode).is_err());
                assert_eq!(text(&path), "old");
            }
        }
        let (_tmp, path) = folder();
        std::fs::set_permissions(&path, Permissions::from_mode(0o440)).unwrap();
        let undo = Undo::from(true);
        undo.write(&path, b"new", Mode::Replace).unwrap();
        assert!(undo.restore().unwrap());
        let mode = path.metadata().unwrap().permissions().mode();
        assert_eq!((text(&path).as_str(), mode & 0o777), ("old", 0o440));
    }
}
