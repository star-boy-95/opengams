//! A compile-time unload sees declarations and earlier compile loads.
//! A symbol can be declared before its records are available to the
//! scanner, even if the runtime can already represent those records.
use super::{Diagnostic, LoadItem, Options, Result, Runtime, Source, Statement, files, quoted};
use crate::ast::SymbolKind;
use crate::source::Mode;
use std::collections::HashSet;

pub(super) fn destination(
    name: &str,
    source: &Source,
    opts: &Options,
    line: usize,
) -> Result<String> {
    let denied = || {
        Diagnostic::lex(
            line,
            1,
            format!("$gdxout may only write below the working or scratch directory, not {name}"),
        )
    };
    let cwd = std::env::current_dir().map_err(|_| denied())?;
    let path = files::absolute(&cwd, name);
    let allowed = |real: &std::path::Path| {
        if let Some(root) = &opts.io_root {
            return real.starts_with(root);
        }
        real.starts_with(&cwd)
            || source.scratch.path().is_some_and(|p| real.starts_with(p))
            || opts
                .gams_args
                .as_ref()
                .and_then(|args| args.get("scrdir"))
                .and_then(|dir| cwd.join(dir).canonicalize().ok())
                .is_some_and(|dir| real.starts_with(dir))
    };
    // The writer renames a temporary file over the selected directory
    // entry. Check both the parent and any existing symlink destination.
    let parent = path
        .parent()
        .and_then(files::resolve_target)
        .ok_or_else(denied)?;
    if !opts.allow_file_io
        || !allowed(&parent)
        || !files::resolve_target(&path).as_deref().is_some_and(allowed)
    {
        return Err(denied());
    }
    parent
        .join(path.file_name().ok_or_else(denied)?)
        .into_os_string()
        .into_string()
        .map_err(|_| denied())
}

fn unavailable(rt: &Runtime<'_>) -> HashSet<String> {
    let mut unknown = HashSet::new();
    for stmt in &rt.program.statements {
        match stmt {
            Statement::Declare(items) => {
                for d in items {
                    let Some(data) = &d.data else { continue };
                    let modes = rt.source.modes(d.line);
                    let replace = modes.has(Mode::MultiR);
                    if replace || d.kind == SymbolKind::Param && !modes.has(Mode::Multi) {
                        unknown.remove(&d.name);
                    }
                    // The scanner can collect the labels from variable
                    // data but it does not install initial field values.
                    if d.kind == SymbolKind::Var && !(replace && data.is_empty()) {
                        unknown.insert(d.name.clone());
                    }
                    // An acronym from a data statement is a placeholder
                    // at this phase. A file load already resolves its ID.
                    if (d.kind == SymbolKind::Param
                        || d.kind == SymbolKind::Set && d.subtype == "table")
                        && !rt.program.acronyms.is_empty()
                        && data.iter().any(|r| {
                            let id = (r.value / 1e301).round_ties_even();
                            id >= 1.
                                && id <= rt.program.acronyms.len() as f64
                                && r.value == 1e301 * id
                        })
                    {
                        unknown.insert(d.name.clone());
                        for &position in &d.implicit {
                            if let Some(parent) = d.domain.get(position) {
                                unknown.insert(parent.clone());
                            }
                        }
                    }
                }
            }
            Statement::Compile(_, id) => {
                for entry in &rt.source.batches[*id].entries {
                    if entry.replace {
                        unknown.remove(&entry.name);
                    }
                }
            }
            _ => {}
        }
    }
    unknown
}

pub(super) fn check(rt: &Runtime<'_>, items: &[LoadItem]) -> std::result::Result<(), String> {
    let unknown = unavailable(rt);
    let names;
    let items = if items.is_empty() {
        names = rt.symbols_in_order(true);
        names.as_slice()
    } else {
        items
    };
    for item in items {
        let name = item.target.to_ascii_lowercase();
        let root = rt.root(&name);
        if rt.meta(root).is_none() {
            return Err(format!("$unload: {} is not declared", quoted(&item.target)));
        }
        if unknown.contains(root) {
            return Err(format!(
                "The content of {} is not known at compile time",
                quoted(&rt.spelling(root))
            ));
        }
    }
    Ok(())
}

#[cfg(all(test, not(target_family = "wasm")))]
mod tests {
    use crate::source::files::Scratch;
    use crate::{Job, Options, run};

    #[test]
    fn unload_validates_symbols_in_order_and_clear_restores_known_content() {
        let tmp = Scratch::default();
        let root = tmp.directory(None, 1).unwrap();
        let path = root.join("out.gdx");
        let execute = |prep: &str, names: &str| {
            run(&Job {
                source: format!(
                    "acronym red,blue; parameter P(*) /a blue/;\n{prep}\n$gdxout {}\n$unload {names}\n$gdxout",
                    path.display()
                ),
                options: Options {
                    io_root: Some(root.clone()),
                    ..Default::default()
                },
            })
        };
        let v = execute("", "missing p");
        assert_eq!(
            v["error"]["message"],
            format!("$unload: 'missing' is not declared ({})", path.display())
        );
        for names in ["p missing", ""] {
            let v = execute("$onMulti\nparameter p(*) /a 1/;", names);
            assert_eq!(
                v["error"]["message"],
                format!(
                    "The content of 'P' is not known at compile time ({})",
                    path.display()
                )
            );
        }
        assert!(!path.exists());
        let v = execute("$clear p", "p");
        assert!(v["state"].is_object(), "{v}");
        assert!(path.is_file());
    }

    #[cfg(unix)]
    #[test]
    fn compile_outputs_check_existing_ancestors_before_creating_directories() {
        let tmp = Scratch::default();
        let root = tmp.directory(None, 1).unwrap();
        let work = root.join("work");
        std::fs::create_dir(&work).unwrap();
        std::os::unix::fs::symlink(&root, work.join("link")).unwrap();
        let path = work.join("link/new/out.gdx");
        let v = run(&Job {
            source: format!("$gdxout {}\n$gdxout", path.display()),
            options: Options {
                io_root: Some(work),
                allow_exec: true,
                ..Default::default()
            },
        });
        assert_eq!(v["error"]["line"], 1, "{v}");
        assert!(!root.join("new").exists());
    }

    #[test]
    fn compile_unload_does_not_create_a_missing_output_directory() {
        let tmp = Scratch::default();
        let root = tmp.directory(None, 1).unwrap();
        let path = root.join("missing/data.gdx");
        let v = run(&Job {
            source: format!(
                "parameter p /1/;\n$gdxout {}\n$unload p p\n$gdxout",
                path.display()
            ),
            options: Options {
                io_root: Some(root.clone()),
                ..Default::default()
            },
        });
        assert_eq!(v["error"]["line"], 4, "{v}");
        assert!(
            v["error"]["message"]
                .as_str()
                .unwrap()
                .starts_with("cannot write GDX file")
        );
        assert!(!root.join("missing").exists());
    }
}
