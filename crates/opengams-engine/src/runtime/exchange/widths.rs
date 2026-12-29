//! A load may fix an open set's width even when it brings no records.
//! Follow dependencies of empty sets without expanding a product or using
//! recursion. The live widths change only after every item validates.
use crate::gdx::FileResult;
use crate::runtime::Runtime;
use std::collections::{HashMap, VecDeque};

#[derive(Default)]
pub(super) struct Widths {
    changed: HashMap<String, usize>,
    children: HashMap<String, Vec<String>>,
}

impl Widths {
    pub(super) fn get(&self, rt: &Runtime<'_>, name: &str) -> usize {
        let root = rt.root(name);
        self.changed
            .get(root)
            .copied()
            .unwrap_or_else(|| rt.sets.get(root).map_or(1, |s| s.dim.max(1)))
    }

    pub(super) fn stage(&mut self, rt: &Runtime<'_>, name: &str, width: usize) -> FileResult<()> {
        if width == self.get(rt, name) {
            return Ok(());
        }
        if self.changed.is_empty() {
            for (child, set) in &rt.sets {
                // A nonempty set has the width of its first element.
                if set.elements.is_empty() {
                    for parent in &set.domain {
                        let parent = rt.root(parent);
                        if parent != "*" && parent != child {
                            self.children
                                .entry(parent.into())
                                .or_default()
                                .push(child.clone());
                        }
                    }
                }
            }
        }
        self.changed.insert(name.into(), width);
        let mut pending = VecDeque::from([name]);
        while let Some(parent) = pending.pop_front() {
            if let Some(children) = self.children.get(parent) {
                for child in children {
                    let width: usize = rt.sets[child].domain.iter().map(|d| self.get(rt, d)).sum();
                    if width > 20 {
                        return Err(format!("Set '{child}' has more than 20 index positions"));
                    }
                    if width != self.get(rt, child) {
                        self.changed.insert(child.clone(), width);
                        pending.push_back(child.as_str());
                    }
                }
            }
        }
        Ok(())
    }

    pub(super) fn apply(self, rt: &mut Runtime<'_>) {
        for (name, width) in self.changed {
            if let Some(set) = rt.sets.get_mut(&name) {
                set.dim = width;
            }
        }
    }
}

impl Runtime<'_> {
    /// Compile-time loads use a separate runtime for their prefix. Later
    /// entries and the final declarations pass both need the updated shape.
    pub(crate) fn resize_loaded_set(&mut self, name: &str, width: usize) -> FileResult<()> {
        let mut sizes = Widths::default();
        sizes.stage(self, name, width)?;
        sizes.apply(self);
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use crate::source::files::Scratch;
    use crate::{Job, Options, run};
    use serde_json::json;

    #[test]
    fn dimensions_flow_through_aliases_and_nested_empty_sets() {
        let tmp = Scratch::default();
        let root = tmp.directory(None, 1).unwrap();
        let path = root.join("widths.gdx");
        let execute = |text: &str| {
            run(&Job {
                source: text.replace("FILE", &path.to_string_lossy()),
                options: Options {
                    io_root: Some(root.clone()),
                    ..Default::default()
                },
            })
        };
        let v = execute("set ij(*,*); parameter p(*,*); execute_unload 'FILE',ij,p;");
        assert!(v["state"].is_object(), "{v}");
        for load in [
            "execute_load 'FILE',p,ij;",
            "execute_load 'FILE',ij; execute_load 'FILE',p;",
            "$gdxin 'FILE'\n$load p ij\n$gdxin",
        ] {
            let v = execute(&format!(
                "$onEmpty\nset ij; alias(ij,k); set sub(k) / /, t(sub) / /, wide(t,t) / /; parameter p(t);\n{load}\ndisplay sub,p,wide;"
            ));
            let d = &v["state"]["displays"];
            assert_eq!(d[0]["dim"], 2, "{v}");
            assert_eq!(d[1]["dim"], 2);
            assert_eq!(d[2]["dim"], 4);
        }
    }

    #[test]
    fn compile_clear_keeps_known_tuple_widths() {
        let v = run(&Job {
            source: "set i /a/, ij /a.b/;\n$clear i ij\ni('a')=yes;display i,ij;".into(),
            ..Job::default()
        });
        assert_eq!(v["state"]["displays"][0]["dim"], 1, "{v}");
        assert_eq!(v["state"]["displays"][1]["dim"], 2);
        assert_eq!(v["state"]["sets"]["ij"]["domain"], json!(["*", "*"]));
    }
}
