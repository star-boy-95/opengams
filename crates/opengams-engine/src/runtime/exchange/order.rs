//! Schedule the stores of a single load. A set is ready only after its
//! explicit records and every column that supplies it have been read.
//! Edges use set identities so aliases cannot evade a dependency.
use crate::ast::LoadItem;
use crate::gdx::FileResult;
use crate::runtime::Runtime;
use std::collections::{HashMap, HashSet};

pub(crate) struct Step {
    pub item: usize,
    pub fill: Option<String>,
}
#[derive(Default)]
struct Group {
    direct: Vec<usize>,
    fills: Vec<usize>,
    parents: Vec<String>,
    other_domains: Vec<Vec<String>>,
}
impl Runtime<'_> {
    pub(crate) fn load_domains<'a>(
        &'a self,
        item: &'a LoadItem,
        name: &str,
    ) -> (&'a [String], &'a [usize]) {
        if item.domain.is_empty() {
            (
                self.meta(name).map_or(&[], |(_, d)| d),
                self.implicit.get(name).map_or(&[], Vec::as_slice),
            )
        } else {
            (&item.domain, &item.implicit)
        }
    }
    pub(crate) fn load_order(&self, items: &[LoadItem], compile: bool) -> FileResult<Vec<Step>> {
        let mut groups = HashMap::<String, Group>::new();
        let mut pending = Vec::new();
        let mut fill_any = false;
        for (index, item) in items.iter().enumerate() {
            let name = self.root(&item.target.to_ascii_lowercase()).to_owned();
            let group = groups.entry(name.clone()).or_default();
            if group.direct.is_empty() {
                pending.push((name.clone(), String::new(), false));
            }
            group.direct.push(index);
            if !compile {
                continue;
            }
            let (over, indices) = self.load_domains(item, &name);
            let mut seen = HashSet::new();
            let fills = indices
                .iter()
                .filter_map(|&n| over.get(n))
                .map(|d| self.root(d).to_owned())
                .filter(|d| seen.insert(d.clone()))
                .collect::<Vec<_>>();
            if fills.is_empty() {
                continue;
            }
            fill_any = true;
            group.parents.extend(fills.iter().cloned());
            let declared = self.meta(&name).map_or(&[][..], |(_, d)| d);
            let others = declared
                .iter()
                .chain(over)
                .map(|d| self.root(d))
                .filter(|&d| !seen.contains(d))
                .map(str::to_owned)
                .collect::<Vec<_>>();
            for set in fills {
                let target = groups.entry(set).or_default();
                if target.fills.last() != Some(&index) {
                    target.fills.push(index);
                    target.other_domains.push(others.clone());
                }
            }
        }
        let mut state = HashMap::new();
        let mut out = Vec::new();
        pending.reverse();
        while let Some((name, child, finish)) = pending.pop() {
            if finish {
                if let Some(g) = groups.get(&name) {
                    out.extend(g.direct.iter().map(|&item| Step { item, fill: None }));
                    out.extend(g.fills.iter().map(|&item| Step {
                        item,
                        fill: Some(name.clone()),
                    }));
                }
                state.insert(name, true);
                continue;
            }
            if let Some(&done) = state.get(&name) {
                if fill_any && !done && groups.contains_key(&child) {
                    return Err(format!(
                        "the labels of the sets '{name}' and '{child}' would depend on each other: load them one by one"
                    ));
                }
                continue;
            }
            state.insert(name.clone(), false);
            pending.push((name.clone(), String::new(), true));
            let mut add = |deps: &[String]| {
                pending.extend(
                    deps.iter()
                        .rev()
                        .map(|d| (self.root(d).to_owned(), name.clone(), false)),
                )
            };
            if let Some(g) = groups.get(&name) {
                for deps in &g.other_domains {
                    add(deps);
                }
                add(&g.parents);
            }
            if let Some((_, domain)) = self.meta(&name) {
                add(domain);
            }
        }
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use crate::{
        Options,
        ast::{LoadItem, Program},
        runtime::Runtime,
        source::Source,
    };
    #[test]
    fn collectors_precede_all_dependents() {
        let (p, s, o) = (Program::default(), Source::default(), Options::default());
        let mut rt = Runtime::new(&p, &s, &o);
        rt.params.entry("dependent".into()).or_default().domain = vec!["s".into()];
        let items = ["dependent", "first", "second"].map(|name| {
            let mut item = LoadItem::same(name);
            if name != "dependent" {
                item.domain = vec!["s".into()];
                item.implicit = vec![0];
            }
            item
        });
        let result = rt
            .load_order(&items, true)
            .unwrap()
            .into_iter()
            .map(|s| (s.item, s.fill.is_some()))
            .collect::<Vec<_>>();
        assert_eq!(
            result,
            [(1, true), (2, true), (0, false), (1, false), (2, false)]
        );
    }
}
