//! A symbolic sum discovers columns in join order, while a numeric sum
//! always uses Cartesian order. The order also determines how a sum of
//! nonlinear terms is rounded. Only choose the axes here. Domain::walk
//! still performs every membership check and evaluates the body.
use super::{Step, vanished::Vanished};
use crate::arithmetic::Op;
use crate::ast::{Expr, Id, Key};
use crate::fields::{LEVEL, MARGINAL};
use crate::index::Domain;
use crate::runtime::{Env, Runtime};
use std::cell::RefCell;
use std::collections::{HashMap, HashSet};

/// Keep the order chosen when an equation is first compiled, even if
/// its head is empty then. Keys, numerical values, guards and variable
/// columns always belong to the current solve.
#[derive(Default)]
pub(crate) struct Orders(RefCell<HashMap<Id, Order>>);

impl Orders {
    pub(crate) fn invalidate(&mut self) {
        self.0.get_mut().clear();
    }
}

#[derive(Clone)]
struct Order {
    sparse: Vec<String>,
    dense: Vec<String>,
    finite: Vec<Id>,
}

#[derive(Default)]
pub(super) struct Planner {
    distinct: HashMap<String, Vec<usize>>,
    // The records and bindings stay fixed during a model generation.
    order: HashMap<Id, Vec<String>>,
    original: HashMap<Id, Vec<String>>,
    special: HashMap<(String, usize), bool>,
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
    /// Only multiplicative factors can drive a join. An additive
    /// factor is checked for nonfinite inputs but its summands cannot
    /// individually exclude a tuple.
    fn factors(
        &mut self,
        rt: &Runtime<'_>,
        axes: &[String],
        body: Id,
        atoms: &mut Vec<Atom>,
    ) -> Option<Vec<Id>> {
        let mut finite = Vec::new();
        let mut pending = vec![(body, true)];
        while let Some((id, driver)) = pending.pop() {
            match &rt.program.exprs[id].expr {
                Expr::Binary(Op::Mul, a, b) => pending.extend([(*b, driver), (*a, driver)]),
                Expr::Binary(Op::Div, a, b) if matches!(rt.program.exprs[*b].expr,Expr::Number(c) if c.abs()>1e-300) => {
                    pending.push((*a, driver))
                }
                Expr::Binary(Op::Add | Op::Sub, a, b) => pending.extend([(*b, false), (*a, false)]),
                Expr::Neg(a) => pending.push((*a, false)),
                Expr::Number(x) if x.is_finite() => {}
                Expr::Ref(r)
                    if rt.vars.contains_key(&r.name)
                        && matches!(r.attr.as_str(), "" | "l" | "m") =>
                {
                    finite.push(id)
                }
                Expr::Ref(r)
                    if r.attr.is_empty()
                        && (rt.set(&r.name).is_some() || rt.params.contains_key(&r.name)) =>
                {
                    if rt.params.contains_key(&r.name) {
                        finite.push(id);
                    }
                    if driver && let Some(atom) = self.atom(rt, axes, id) {
                        atoms.push(atom);
                    }
                }
                _ => return None,
            }
        }
        Some(finite)
    }

    fn has_special(&mut self, rt: &Runtime<'_>, id: Id) -> bool {
        let Expr::Ref(r) = &rt.program.exprs[id].expr else {
            return true;
        };
        if let Some(p) = rt.params.get(&r.name) {
            return p.special && p.values.values().any(|v| !v.is_finite());
        }
        let Some(field) = rt.vars.get(&r.name) else {
            return true;
        };
        let slot = if r.attr == "m" { MARGINAL } else { LEVEL };
        *self
            .special
            .entry((r.name.clone(), slot))
            .or_insert_with(|| {
                field.special(slot)
                    && (!field.defaults[slot].is_finite()
                        || field.values[slot].values().any(|v| !v.is_finite()))
            })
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

    /// Compile the solver walk before visiting the first row. The original
    /// equation, used by the verifier, chooses its own walk for this solve.
    /// No bindings or numerical values are cached across solves.
    pub(super) fn prepare(
        &mut self,
        rt: &Runtime<'_>,
        id: Id,
        name: &str,
        mut domain: Domain,
        body: Id,
    ) {
        if domain.axes.len() < 2 {
            return;
        }
        let sum = (name == "sum").then(|| domain.sum_body(rt, body));
        let current = self.compile(rt, &domain, sum);
        let mut saved = rt.symbolic_orders.0.borrow_mut();
        let initial = saved.entry(id).or_insert_with(|| current.clone());
        let generated = self.select(rt, initial);
        let written = if super::conditions::deferred(rt, &mut domain).is_empty() {
            self.select(rt, &current).to_vec()
        } else {
            // Moving arithmetic conditions inside the original term
            // prevents its factors from driving the outer join.
            let plan = self.compile(rt, &domain, None);
            self.select(rt, &plan).to_vec()
        };
        if written != generated {
            self.original.insert(id, written);
        }
        self.order.insert(id, generated.to_vec());
    }

    fn select<'a>(&mut self, rt: &Runtime<'_>, order: &'a Order) -> &'a [String] {
        if !order.dense.is_empty() && order.finite.iter().any(|&v| self.has_special(rt, v)) {
            &order.dense
        } else {
            &order.sparse
        }
    }

    pub(super) fn arrange(&self, id: Id, domain: &mut Domain) -> Option<Original> {
        let order = self.order.get(&id)?;
        if order.len() != domain.axes.len() || !order.iter().all(|v| domain.axes.contains(v)) {
            return None;
        }
        domain.axes.clone_from(order);
        self.original.get(&id).map(|axes| Original {
            axes: axes.clone(),
            terms: Vec::new(),
        })
    }

    fn compile(&mut self, rt: &Runtime<'_>, domain: &Domain, sum: Option<Id>) -> Order {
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
        let filters = atoms.len();
        let finite = sum
            .and_then(|body| self.factors(rt, axes, body, &mut atoms))
            .unwrap_or_else(|| {
                atoms.truncate(filters);
                Vec::new()
            });
        let sparse = Self::choose(rt, axes, &atoms);
        let dense = if filters == atoms.len() || finite.is_empty() {
            Vec::new()
        } else {
            Self::choose(rt, axes, &atoms[..filters])
        };
        if sparse == dense || dense.is_empty() {
            return Order {
                sparse,
                dense: Vec::new(),
                finite: Vec::new(),
            };
        }
        Order {
            sparse,
            dense,
            finite,
        }
    }

    fn choose(rt: &Runtime<'_>, axes: &[String], atoms: &[Atom]) -> Vec<String> {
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
            for atom in atoms {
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
        order
    }
}

/// Record the original form of each selected term and stably permute
/// the terms, never the columns. This shares the actual domain checks,
/// value reads, and evaluation of each term with the solver walk.
pub(super) struct Original {
    axes: Vec<String>,
    terms: Vec<(Key, Vec<Step>)>,
}

impl Original {
    pub(super) fn term(&mut self, scope: &Env, written: Vec<Step>) {
        let mut key = Vec::with_capacity(self.axes.len());
        for axis in &self.axes {
            if let Some(labels) = scope.get(axis) {
                key.extend_from_slice(labels);
            }
        }
        self.terms.push((key, written));
    }

    pub(super) fn finish(mut self, vanished: &mut Vanished, start: usize, end: usize, op: Step) {
        if self.terms.is_empty() {
            return;
        }
        self.terms.sort_by(|a, b| a.0.cmp(&b.0));
        let mut written = Vec::with_capacity(end - start);
        for (i, (_, term)) in self.terms.into_iter().enumerate() {
            written.extend(term);
            if i != 0 {
                written.push(op);
            }
        }
        vanished.replace(start, end, written);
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
    fn empty_heads_still_choose_the_initial_order_and_read_new_records() {
        let result = run(&Job {
            source: "set i /a,b,c/, j /r,s/, k /d/, active(k);
                parameter p(i,j); variable z,x(i,j); equations cost, cut(k);
                cost.. z=e=1;
                cut(k)$active(k).. sum((i,j),p(i,j)*(1-x(i,j)))=g=0;
                model m/all/;
                active(k)=no; p(i,j)=0; solve m using lp min z;
                active(k)=yes; p(i,j)=1; solve m using lp min z;"
                .into(),
            options: Options {
                check_only: true,
                ..Default::default()
            },
        });
        assert_eq!(
            result["solves"][0]["columns"],
            json!([["z", []]]),
            "{result}"
        );
        assert_eq!(
            result["solves"][1]["columns"],
            json!([
                ["z", []],
                ["x", ["a", "r"]],
                ["x", ["a", "s"]],
                ["x", ["b", "r"]],
                ["x", ["b", "s"]],
                ["x", ["c", "r"]],
                ["x", ["c", "s"]]
            ]),
            "{result}"
        );
    }

    #[test]
    #[cfg(feature = "native")]
    fn a_reused_solver_walk_never_replaces_the_fresh_original_check() {
        if !opengams_native::nonlinear::available() {
            return;
        }
        let out = run(&Job {
            source: "set i /i1*i3/; alias(i,j); parameter p(i,i); variables x(i,i), y;
                p('i3','i3')=1; x.fx(i,j)=1;
                x.fx('i1','i1')=1e160; x.fx('i2','i1')=-1e160;
                equation e; e.. y+sum((i,j)$p(j,i),x(i,j))=e=7;
                model m/e/; m.holdfixed=1; option cns=ipopt;
                solve m using cns; p(i,j)=1; solve m using cns;"
                .into(),
            ..Job::default()
        });
        let s = &out["solves"];
        assert_eq!(s[0]["model_status"], 16, "{out}");
        assert_eq!(s[0]["primal"], json!([6.]));
        // The reused column order gives y = 0. In the new verification
        // order two units are lost between the large cancelling terms.
        assert_eq!(s[1]["primal"], json!([0.]), "{out}");
        assert_eq!(s[1]["model_status"], 12, "{out}");
        assert_eq!(s[1]["solve_status"], 4, "{out}");
    }

    #[test]
    fn a_nested_relation_keeps_the_head_index_bound() {
        let out = run(&Job {
            source: "set i/a,b/,j/r,s/,arc(i,j)/a.r,b.s/; variables z,x(i,j);
                equations cost,fix(i);
                cost.. z=e=sum(i,sum(arc(i,j),x(i,j)));
                fix(i)..sum(arc(i,j),x(i,j))=e=ord(i);
                model m/all/; option lp=simplex; solve m using lp min z;"
                .into(),
            ..Job::default()
        });
        assert_eq!(out["solves"][0]["primal"], json!([3., 1., 2.]), "{out}");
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
