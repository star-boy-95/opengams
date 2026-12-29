//! A symbolic sum discovers columns in join order, while a numeric sum
//! always uses Cartesian order. The order also determines how a sum of
//! nonlinear terms is rounded. Only choose the axes here. Domain::walk
//! still performs every membership check and evaluates the body.
use crate::arithmetic::Op;
use crate::ast::{Expr, Id, Key};
use crate::index::Domain;
use crate::runtime::Runtime;
use std::collections::{HashMap, HashSet};

#[derive(Default)]
pub(super) struct Planner {
    distinct: HashMap<String, Vec<usize>>,
    // The records and bindings stay fixed during a model generation.
    order: HashMap<Id, Vec<String>>,
}

struct Atom {
    records: usize,
    parts: Vec<(Option<usize>, usize)>,
}

fn distinct<'a>(n: usize, keys: impl Iterator<Item = &'a Key>) -> Vec<usize> {
    let mut counts = vec![HashSet::new(); n];
    for key in keys {
        for (seen, &label) in counts.iter_mut().zip(key) {
            seen.insert(label);
        }
    }
    counts.iter().map(|labels| labels.len().max(1)).collect()
}

impl Planner {
    /// A finite parameter factor can determine the join order even if
    /// other filters prevent the simple sparse scan in filter_sum.
    fn factors(&mut self, rt: &Runtime<'_>, axes: &[String], body: Id, atoms: &mut Vec<Atom>) {
        let start = atoms.len();
        let mut pending = vec![body];
        while let Some(id) = pending.pop() {
            match &rt.program.exprs[id].expr {
                Expr::Binary(Op::Mul, a, b) => pending.extend([*b, *a]),
                Expr::Binary(Op::Div, a, b) if matches!(rt.program.exprs[*b].expr,Expr::Number(c) if c.abs()>1e-300) => {
                    pending.push(*a)
                }
                Expr::Number(x) if x.is_finite() => {}
                Expr::Ref(r)
                    if rt.vars.contains_key(&r.name)
                        && matches!(r.attr.as_str(), "" | "l" | "m") => {}
                Expr::Ref(r)
                    if r.attr.is_empty()
                        && (rt.set(&r.name).is_some()
                            || rt.params.get(&r.name).is_some_and(|p| !p.special)) =>
                {
                    if let Some(atom) = self.atom(rt, axes, id) {
                        atoms.push(atom);
                    }
                }
                _ => {
                    atoms.truncate(start);
                    return;
                }
            }
        }
    }

    fn atom(&mut self, rt: &Runtime<'_>, axes: &[String], id: Id) -> Option<Atom> {
        let expr = |id| &rt.program.exprs[id].expr;
        let (args, count, widths) = match expr(id) {
            Expr::Ref(r) if r.attr.is_empty() && !r.args.is_empty() => {
                let name = &r.name;
                let n = r.args.len();
                let (count, widths) = if let Some(p) = rt.params.get(name) {
                    if n != p.domain.len() {
                        return None;
                    }
                    (
                        p.values.len(),
                        self.distinct
                            .entry(name.clone())
                            .or_insert_with(|| distinct(n, p.values.keys())),
                    )
                } else {
                    let s = rt.set(name)?;
                    if n != s.dim {
                        return None;
                    }
                    (
                        s.elements.len(),
                        self.distinct
                            .entry(name.clone())
                            .or_insert_with(|| distinct(n, s.elements.keys())),
                    )
                };
                (&r.args, count, widths.as_slice())
            }
            Expr::Call(name, args) if name == "sameas" && args.len() == 2 => {
                let count = rt.labels.spelling.len();
                (args, count, &[count.max(1); 2][..])
            }
            _ => return None,
        };
        let mut parts = Vec::with_capacity(args.len());
        for (&arg, &width) in args.iter().zip(widths) {
            let axis = match expr(arg) {
                Expr::Ref(r) if r.args.is_empty() && r.attr.is_empty() => {
                    axes.iter().position(|name| name == &r.name)
                }
                Expr::Text(_) => None,
                _ => return None,
            };
            parts.push((axis, width));
        }
        Some(Atom {
            records: count,
            parts,
        })
    }

    pub(super) fn arrange(
        &mut self,
        rt: &Runtime<'_>,
        id: Id,
        domain: &mut Domain,
        sum: Option<Id>,
    ) {
        if domain.axes.len() < 2 {
            return;
        }
        if let Some(order) = self.order.get(&id) {
            domain.axes.clone_from(order);
            return;
        }
        let axes = &domain.axes;
        let mut pending = domain.filters.iter().rev().copied().collect::<Vec<_>>();
        let mut atoms = Vec::new();
        while let Some(mut item) = pending.pop() {
            if let Expr::Binary(op, a, b) = rt.program.exprs[item].expr {
                if op == Op::And {
                    pending.extend([b, a]);
                    continue;
                }
                if let Expr::Number(c) = rt.program.exprs[b].expr
                    && (op == Op::Gt && c >= 0.
                        || op == Op::Lt && c <= 0.
                        || op == Op::Ne && c == 0.)
                {
                    item = a;
                }
            }
            if let Some(atom) = self.atom(rt, axes, item) {
                atoms.push(atom);
            }
        }
        if let Some(body) = sum {
            self.factors(rt, axes, body, &mut atoms);
        }
        let sizes = axes
            .iter()
            .map(|k| rt.set(k).map_or(usize::MAX, |s| s.elements.len()))
            .collect::<Vec<_>>();
        let mut waiting = vec![true; axes.len()];
        let mut order = Vec::with_capacity(axes.len());
        while let Some((axis, &size)) = sizes
            .iter()
            .enumerate()
            .filter(|(i, _)| waiting[*i])
            .min_by_key(|(_, n)| *n)
        {
            // Building the first index must save at least half the work.
            // Compare subsequent indexes at their full estimated cost.
            let mut cutoff = size as f64 * 0.5;
            let mut chosen = vec![axis];
            for atom in &atoms {
                let mut cost = atom.records as f64;
                let mut fresh = Vec::new();
                for &(part, width) in &atom.parts {
                    if let Some(i) = part
                        && waiting[i]
                    {
                        if !fresh.contains(&i) {
                            fresh.push(i);
                        }
                    } else {
                        cost /= width as f64;
                    }
                }
                if !fresh.is_empty() {
                    let cost = cost.powf(1. / fresh.len() as f64);
                    if cost < cutoff {
                        cutoff = cost;
                        chosen = fresh;
                    }
                }
            }
            for i in chosen {
                waiting[i] = false;
                order.push(axes[i].clone());
            }
        }
        domain.axes.clone_from(&order);
        self.order.insert(id, order);
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, Options, run};
    use serde_json::json;

    fn columns(source: &str) -> serde_json::Value {
        run(&Job {
            source: source.into(),
            options: Options {
                check_only: true,
                ..Options::default()
            },
        })["solves"][0]["columns"]
            .take()
    }
    #[test]
    fn short_axis_first_with_stable_ties() {
        let result = columns(
            "set i /a,b,c/,j /d,e/; variables z,x(i,j); equation cost; cost..z=e=sum((i,j),sqr(x(i,j))); model m /all/; solve m using nlp minimizing z;",
        );
        assert_eq!(
            result,
            json!([
                ["z", []],
                ["x", ["a", "d"]],
                ["x", ["b", "d"]],
                ["x", ["c", "d"]],
                ["x", ["a", "e"]],
                ["x", ["b", "e"]],
                ["x", ["c", "e"]]
            ])
        );
    }
    #[test]
    fn cheaper_relation_fixes_the_order_of_its_indices() {
        let result = columns(
            "set i /a,b,c,d,e/,j /p,q,r,s/, ok(i,j) /a.r, b.p/; variables z,x(i,j); equation cost; cost..z=e=sum((j,i)$ok(i,j),x(i,j)); model m /all/; solve m using lp minimizing z;",
        );
        assert_eq!(
            result,
            json!([["z", []], ["x", ["a", "r"]], ["x", ["b", "p"]]])
        );
    }

    #[test]
    fn coefficient_can_drive_a_sum_guarded_by_a_field() {
        let result = columns(
            "set i /a,b,c,d,e/,j /p,q,r,s/; parameter v(i,j) /a.r 1,b.p 2/; variables z,x(i,j); x.m(i,j)=1; equation cost; cost..z=e=sum((j,i)$x.m(i,j),x(i,j)*v(i,j)); model m /all/; solve m using lp minimizing z;",
        );
        assert_eq!(
            result,
            json!([["z", []], ["x", ["a", "r"]], ["x", ["b", "p"]]])
        );
    }
}
