//! Fast paths for sparse domains. Only skip a tuple when the first test is
//! false there, or a zero factor provably makes a full replacement zero.
//! The record order must be the same as the original nested loops.
mod reduction;
mod scale;
mod segment;
use crate::arithmetic::Op;
use crate::ast::*;
use crate::index::Domain;
use crate::runtime::{Env, MAX_ASSIGNMENT_RECORDS, Runtime};
pub(crate) use segment::Segment;
use std::collections::BTreeMap;

pub(crate) struct Replacement {
    pub filter: Id,
    /// A complete sparse assignment writes implicit zeroes only within
    /// the current Cartesian product. None means a point update.
    pub outside: Option<BTreeMap<Key, f64>>,
}

pub struct Scan<'a> {
    prefix: Key,
    rows: Box<dyn Iterator<Item = &'a Key> + 'a>,
}

impl<'a> Scan<'a> {
    fn new<T>(records: &'a BTreeMap<Key, T>, prefix: Key) -> Self {
        let rows = Box::new(records.range(prefix.clone()..).map(|(key, _)| key));
        Self { prefix, rows }
    }
    pub fn tuples(self) -> impl Iterator<Item = &'a [Label]> {
        let prefix = self.prefix;
        self.rows
            .map_while(move |key| key.strip_prefix(prefix.as_slice()))
    }
}

fn rows<T>(map: &BTreeMap<Key, T>, prefix: Key) -> Box<dyn Iterator<Item = Label> + '_> {
    let n = prefix.len();
    Box::new(
        map.range(prefix.clone()..)
            .take_while(move |(k, _)| k.starts_with(&prefix))
            .filter_map(move |(k, _)| k.get(n).copied()),
    )
}

impl Domain {
    /// Identify an aggregate predicate that depends on one outer axis
    /// only. Restrict its inputs to numbers, sets and parameters so it
    /// cannot read a clock, change a random stream or expand a field.
    pub fn projection(&self, rt: &Runtime<'_>) -> Option<(&str, Id)> {
        let [id] = self.filters.as_slice() else {
            return None;
        };
        if self.axes.len() < 2 || !matches!(&rt.program.exprs[*id].expr,Expr::Call(n,_) if n=="sum")
        {
            return None;
        }
        let mut axis = None;
        let mut pending = vec![*id];
        while let Some(node) = pending.pop() {
            match &rt.program.exprs[node].expr {
                Expr::Number(_) | Expr::Text(_) => (),
                Expr::Tuple(ids) => pending.extend(ids.iter().copied()),
                Expr::Neg(a) | Expr::Not(a) => pending.push(*a),
                Expr::Binary(_, a, b) => pending.extend([*a, *b]),
                Expr::Call(n, args) if n == "sum" => pending.extend(args.iter().copied()),
                Expr::Ref(r)
                    if r.attr.is_empty()
                        && (rt.params.contains_key(&r.name) || rt.set(&r.name).is_some()) =>
                {
                    if let Some(name) = self.axes.iter().find(|k| **k == r.name) {
                        if axis.is_some_and(|a| a != name.as_str()) {
                            return None;
                        }
                        axis = Some(name.as_str());
                    }
                    pending.extend(r.args.iter().copied());
                }
                _ => return None,
            }
        }
        let axis = axis?;
        let set = rt.set(axis)?;
        (set.dim == 1 && set.elements.len() <= 100_000).then_some((axis, *id))
    }

    /// Intersect a single axis with one already constrained row or
    /// column. Stop at any predicate that could raise an error, since
    /// later filters must not short-circuit evaluation of earlier ones.
    pub fn axis_scan<'a>(
        &self,
        rt: &'a Runtime<'_>,
        pos: usize,
        env: &Env,
    ) -> Option<Box<dyn Iterator<Item = Label> + 'a>> {
        let axis = &self.axes[pos];
        let mut filters = self.filters.iter().copied();
        let mut later = Vec::new();
        while let Some(mut id) = later.pop().or_else(|| filters.next()) {
            loop {
                match rt.program.exprs[id].expr {
                    Expr::Binary(Op::And, a, b) => {
                        later.push(b);
                        id = a;
                    }
                    Expr::Binary(Op::When, a, b) => {
                        later.push(a);
                        id = b;
                    }
                    _ => break,
                }
            }
            let Expr::Ref(r) = &rt.program.exprs[id].expr else {
                return None;
            };
            if !plain(rt, r) {
                return None;
            }
            let names = r
                .args
                .iter()
                .map(|&id| match &rt.program.exprs[id].expr {
                    Expr::Ref(a) => Some(a.name.as_str()),
                    _ => None,
                })
                .collect::<Option<Vec<_>>>()?;
            // Only reorder checks that are pure membership or value
            // lookups with every argument bound to the declared domain.
            if !names.iter().all(|&name| env.contains_key(name)) {
                return None;
            }
            if !names.contains(&axis.as_str()) {
                continue;
            }
            let mut fixed = Vec::new();
            for name in &names {
                if name == axis {
                    continue;
                }
                if self.axes[pos + 1..].iter().any(|a| a == name) {
                    return None;
                }
                let &[label] = env.get(name)?.as_slice() else {
                    return None;
                };
                fixed.push(label);
            }
            if fixed.len() + 1 != names.len() {
                return None;
            }
            let free = names.iter().position(|&n| n == axis)?;
            let forward = free + 1 == names.len();
            if let Some(p) = rt.params.get(&r.name) {
                return if forward {
                    Some(rows(&p.values, fixed))
                } else {
                    p.reverse.remaining(&p.values, free, &fixed)
                };
            }
            let set = rt.set(&r.name)?;
            return if forward {
                Some(rows(&set.elements, fixed))
            } else {
                set.reverse.remaining(&set.elements, free, &fixed)
            };
        }
        None
    }

    pub fn scan<'a>(&self, rt: &'a Runtime<'_>, env: &Env) -> Option<Scan<'a>> {
        let mut id = *self.filters.first()?;
        loop {
            match rt.program.exprs[id].expr {
                Expr::Binary(Op::And, a, _) => id = a,
                Expr::Binary(Op::When, _, b) => id = b,
                _ => break,
            }
        }
        let mut finite = false;
        if let Expr::Binary(Op::Gt | Op::Lt | Op::Ne, a, b) = rt.program.exprs[id].expr
            && matches!(rt.program.exprs[b].expr,Expr::Number(x) if x==0.0)
        {
            finite = true;
            id = a;
        }
        let Expr::Ref(r) = &rt.program.exprs[id].expr else {
            return None;
        };
        let prefix = self.prefix(rt, r, env)?;
        if let Some(p) = rt.params.get(&r.name) {
            if finite && p.special {
                return None;
            }
            return Some(Scan::new(&p.values, prefix));
        }
        let s = rt.set(&r.name)?;
        Some(Scan::new(&s.elements, prefix))
    }

    fn prefix(&self, rt: &Runtime<'_>, r: &Reference, env: &Env) -> Option<Key> {
        let offset = r.args.len().checked_sub(self.axes.len())?;
        let mut prefix = Vec::with_capacity(offset);
        if r.args.is_empty() || !plain(rt, r) {
            return None;
        }
        for (i, &id) in r.args.iter().enumerate() {
            let Expr::Ref(a) = &rt.program.exprs[id].expr else {
                return None;
            };
            if i < offset {
                let &[key] = env.get(&a.name)?.as_slice() else {
                    return None;
                };
                prefix.push(key);
            } else if a.name != self.axes[i - offset] {
                return None;
            }
        }
        Some(prefix)
    }

    /// A positive count over two matching relations is a relational
    /// composition. Enumerate the pairs once, in outer domain order.
    /// Staging is important when an assignment also changes a relation.
    pub fn joined_pairs(
        &self,
        rt: &Runtime<'_>,
        env: &Env,
    ) -> Option<std::collections::BTreeSet<[Label; 2]>> {
        let [first, last] = self.axes.as_slice() else {
            return None;
        };
        let [condition] = self.filters.as_slice() else {
            return None;
        };
        let Expr::Call(op, args) = &rt.program.exprs[*condition].expr else {
            return None;
        };
        let [domain, body] = args.as_slice() else {
            return None;
        };
        if op != "sum" || !matches!(rt.program.exprs[*body].expr,Expr::Number(x) if x==1.) {
            return None;
        }
        let Expr::Binary(Op::When, a, b) = rt.program.exprs[*domain].expr else {
            return None;
        };
        let (Expr::Ref(left), Expr::Ref(right)) =
            (&rt.program.exprs[a].expr, &rt.program.exprs[b].expr)
        else {
            return None;
        };
        if !plain(rt, left) || !plain(rt, right) {
            return None;
        }
        let ([i, k], [l, j]) = (left.args.as_slice(), right.args.as_slice()) else {
            return None;
        };
        let index = |&id: &Id| match &rt.program.exprs[id].expr {
            Expr::Ref(r) => Some(r.name.as_str()),
            _ => None,
        };
        let middle = index(k)?;
        if index(i)? != first
            || index(j)? != last
            || index(l)? != middle
            || env.contains_key(middle)
            || self.axes.iter().any(|a| a == middle)
        {
            return None;
        }
        let (left, right) = (rt.set(&left.name)?, rt.set(&right.name)?);
        let (a, b, c) = (rt.set(first)?, rt.set(middle)?, rt.set(last)?);
        let mut pairs = std::collections::BTreeSet::new();
        let mut visits = 0;
        for key in left.elements.keys() {
            let &[i, k] = key.as_slice() else {
                return None;
            };
            if !a.elements.contains_key(&[i][..]) || !b.elements.contains_key(&[k][..]) {
                continue;
            }
            for j in rows(&right.elements, vec![k]) {
                visits += 1;
                if visits > 5_000_000 || pairs.len() > 1_000_000 {
                    return None;
                }
                if c.elements.contains_key(&[j][..]) {
                    pairs.insert([i, j]);
                }
            }
        }
        Some(pairs)
    }

    /// Treat a missing coefficient as an exact zero only when the
    /// other factor is a direct variable in a generated row (the same
    /// rule as Builder::product) or a known finite, valid data lookup.
    pub fn filter_sum(&mut self, rt: &Runtime<'_>, body: Id, env: &Env, equation: bool) {
        if !self.filters.is_empty() || self.axes.is_empty() {
            return;
        }
        if !equation && let Expr::Ref(r)=&rt.program.exprs[body].expr && plain(rt,r) && !r.args.is_empty()
            && r.args.iter().all(|&id|matches!(&rt.program.exprs[id].expr,Expr::Ref(x) if self.axes.contains(&x.name)||env.contains_key(&x.name))) {
            self.filters.push(body);
            return;
        }
        let Expr::Binary(Op::Mul, a, b) = rt.program.exprs[body].expr else {
            return;
        };
        for (factor, other) in [(a, b), (b, a)] {
            let (Expr::Ref(r), Expr::Ref(x)) = (
                &rt.program.exprs[factor].expr,
                &rt.program.exprs[other].expr,
            ) else {
                continue;
            };
            if !rt.params.contains_key(&r.name) || self.prefix(rt, r, env).is_none() {
                continue;
            }
            if equation
                && x.attr.is_empty()
                && rt.vars.contains_key(&x.name)
                && x.simple_indices(&rt.program.exprs)
            {
                self.filters.push(factor);
                return;
            }
            if !equation && rt.params.get(&x.name).is_some_and(|p|!p.special) && plain(rt,x)
                && x.args.iter().all(|&id|matches!(&rt.program.exprs[id].expr,Expr::Ref(d) if self.axes.contains(&d.name)||env.contains_key(&d.name))) {
                self.filters.push(factor);
                return;
            }
        }
    }

    /// The controlling sets are frozen, while the condition set can
    /// change in the body. A fresh range after each pass also sees new
    /// records that are later than the current tuple.
    pub fn live_guard<'a>(&self, rt: &'a Runtime<'_>, env: &Env) -> Option<&'a str> {
        let mut id = *self.filters.first()?;
        while let Expr::Binary(Op::And, a, _) = rt.program.exprs[id].expr {
            id = a;
        }
        let Expr::Ref(r) = &rt.program.exprs[id].expr else {
            return None;
        };
        rt.set(&r.name)?;
        if self.prefix(rt, r, env)?.is_empty() {
            Some(rt.root(&r.name))
        } else {
            None
        }
    }

    /// Omit implicit zeroes when replacing a complete parameter or updating
    /// a subset from the value already stored at each target key.
    pub fn replacement(
        &self,
        rt: &Runtime<'_>,
        target: &Reference,
        value: Id,
        env: &Env,
    ) -> Option<Replacement> {
        let parameter = rt.params.get(&target.name)?;
        if self.axes.len() != target.args.len()
            || !self.filters.is_empty()
            || !self.prefix(rt, target, env)?.is_empty()
        {
            return None;
        }
        let complete = parameter
            .domain
            .iter()
            .zip(&self.axes)
            .all(|(d, a)| rt.root(d) == rt.root(a));
        let factor = match rt.program.exprs[value].expr {
            Expr::Binary(Op::Mul | Op::When, a, b) => {
                let Expr::Ref(r) = &rt.program.exprs[b].expr else {
                    return None;
                };
                // The second operand is evaluated even at implicit zeroes.
                // Prove it is finite and every lookup is in-domain before
                // allowing a sparse walk to skip any such evaluation.
                let factor = rt.params.get(&r.name)?;
                if factor.special || !r.attr.is_empty() || r.args.len() != factor.domain.len() {
                    return None;
                }
                for (&arg, d) in r.args.iter().zip(&factor.domain) {
                    match &rt.program.exprs[arg].expr {
                        Expr::Ref(x)
                            if x.args.is_empty()
                                && x.attr.is_empty()
                                && self.axes.contains(&x.name)
                                && rt.set(&x.name)?.dim == 1
                                && segment::compatible(rt, &x.name, d, env) => {}
                        Expr::Text(t) => {
                            let k = rt.labels.find(t)?;
                            if rt.root(d) != "*" && !rt.set(d)?.elements.contains_key(&[k][..]) {
                                return None;
                            }
                        }
                        _ => return None,
                    }
                }
                a
            }
            Expr::Ref(_) => value,
            _ => return None,
        };
        let Expr::Ref(r) = &rt.program.exprs[factor].expr else {
            return None;
        };
        rt.params.get(&r.name)?;
        self.prefix(rt, r, env)?;
        // For a subset, both plain references must address the same
        // parameter in the same axis order. Absent records then stay
        // positive zero. Keep records outside the subset and preserve
        // the dense assignment's record limit.
        if !complete && (r.name != target.name || self.visits(rt, &[]) > MAX_ASSIGNMENT_RECORDS) {
            return None;
        }
        let outside = if complete {
            // A domain name stays the same when members are removed.
            // $onUni can also have populated keys outside that domain.
            let axes = self
                .axes
                .iter()
                .map(|name| rt.set(name))
                .collect::<Option<Vec<_>>>()?;
            Some(
                parameter
                    .values
                    .iter()
                    .filter(|(key, _)| {
                        key.len() != axes.len()
                            || key.iter().zip(&axes).any(|(label, set)| {
                                !set.elements.contains_key(std::slice::from_ref(label))
                            })
                    })
                    .map(|(key, &v)| (key.clone(), v))
                    .collect(),
            )
        } else {
            None
        };
        Some(Replacement {
            filter: factor,
            outside,
        })
    }
}

fn plain(rt: &Runtime<'_>, r: &Reference) -> bool {
    let domain = if let Some(p) = rt.params.get(&r.name) {
        &p.domain
    } else if let Some(s) = rt.set(&r.name) {
        &s.domain
    } else {
        return false;
    };
    r.attr.is_empty()
        && r.args.len() == domain.len()
        && r.args.iter().zip(domain).all(|(&id, d)| {
            matches!(&rt.program.exprs[id].expr,Expr::Ref(a)
            if a.args.is_empty() && a.attr.is_empty() && rt.set(&a.name).is_some_and(|s|s.dim==1)
            && segment::compatible(rt,&a.name,d,&Env::default()))
        })
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn only_a_repeated_read_only_reduction_is_shared() {
        let src = "set i/i1*i31/,j/j1*j21/,k/k1*k40/, a(j,k)/j2.k3,j9.k7/, s(i,j); s(i,j)$sum(k,a(j,k))=yes;scalar n;n=card(s);";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(out["state"]["params"]["n"]["records"][0][1], 62., "{out}");
        let src = "set i /i1*i31/,j /j1*j21/,k /k1*k40/, a(i,j,k)/i1.j2.k3,i2.j9.k7/, s(i,j); s(i,j)$sum(k,a(i,j,k))=yes; scalar n;n=card(s);";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(out["state"]["params"]["n"]["records"][0][1], 2., "{out}");
    }
    #[test]
    fn replacement_only_zeroes_keys_in_the_current_product() {
        for (src, want) in [
            (
                "set u /a,b,c/, i(u) /a,b,c/;
              parameter p(i) /a 1,b 2,c 3/, q(i) /a 10,c 30/;
              i('c')=no; p(i)=q(i);",
                json!([[["a"], 10.], [["c"], 3.]]),
            ),
            (
                "set i /a,b,c/; parameter p(i) /a 1,b 2/, q(i) /a 10/;
              \n$onUni\np('z')=99;\n$offUni\np(i)=q(i);",
                json!([[["a"], 10.], [["z"], 99.]]),
            ),
            (
                "set i /a,b,c/; alias(i,j);
              parameter p(i,i) /a.b eps,b.a 3,b.b 4,c.c 5/,q(i,i)/c.c 7/;
              i('b')=no; p(i,j)=q(i,j);",
                json!([
                    [["a", "b"], "EPS"],
                    [["b", "a"], 3.],
                    [["b", "b"], 4.],
                    [["c", "c"], 7.]
                ]),
            ),
            (
                "set i /a,b/; parameter p(i) /a 5,b 7/, q(i) /a 1/;
              i('a')=no; i('b')=no; p(i)=q(i);",
                json!([[["a"], 5.], [["b"], 7.]]),
            ),
        ] {
            let out = run(&Job {
                source: src.into(),
                ..Default::default()
            });
            assert_eq!(out["state"]["params"]["p"]["records"], want, "{out}");
        }
    }
    #[test]
    fn subset_walks_do_not_clear_the_rest_of_a_parameter() {
        let src = "set i /i1*i50/, j(i)/i1*i30/; parameter p(i),q(*); p(i)=4; q('i3')=2; p(j)=q(j); scalar t; t=sum(i,p(i));";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(out["state"]["params"]["t"]["records"][0][1], 82., "{out}");
    }
    #[test]
    fn subset_scaling_preserves_other_keys_and_distinguishes_eps_from_zero() {
        let out = run(&Job {
            source: "set i/i1*i8/,s(i)/i1*i3/; alias(i,j);
                     parameter p(i,i) /i1.i1 eps,i1.i2 4,i1.i3 eps,i2.i1 3,i8.i1 7/,
                               q(i,i) /i1.i1 -2,i2.i2 eps/;
                     p(s,j)=p(s,j)*q(j,j);"
                .into(),
            ..Default::default()
        });
        assert_eq!(
            out["state"]["params"]["p"]["records"],
            json!([
                [["i1", "i1"], "EPS"],
                [["i1", "i2"], "EPS"],
                [["i2", "i1"], -6.],
                [["i8", "i1"], 7.]
            ]),
            "{out}"
        );
    }

    #[test]
    fn repeated_indices_do_not_imply_a_pointwise_update() {
        let out = run(&Job {
            source: "set i/i1*i6/,s(i)/i1*i3/; alias(i,j);
                     parameter p(i,i) /i1.i1 3,i1.i5 9,i2.i4 1,i5.i1 7/,q(i)/i1 -2,i2 4/;
                     p(s,j)=p(s,s)*q(j);
                     p(s,s)=p(s,s)*q(s);"
                .into(),
            ..Default::default()
        });
        assert_eq!(
            out["state"]["params"]["p"]["records"],
            json!([[["i1", "i1"], 12.], [["i1", "i2"], 12.], [["i5", "i1"], 7.]]),
            "{out}"
        );
    }

    #[test]
    fn subset_scaling_cannot_skip_errors_at_missing_keys() {
        let out = run(&Job {
            source: "set i/i1*i6/,s(i)/i1*i3/; alias(i,j);
                     parameter p(i,i)/i4.i1 5/,q(i)/i3 inf/; p(s,j)=p(s,j)*q(j);"
                .into(),
            ..Default::default()
        });
        assert_eq!(
            out["error"]["message"], "Undefined multiplication of zero and infinity",
            "{out}"
        );
    }

    #[test]
    fn sparse_subset_filters_must_still_detect_bad_dimensions() {
        let src = "set i /i1*i50/, j /i1*i51/, r(i)/i1/; scalar n; n=sum(j,r(j));";
        let job = Job {
            source: src.into(),
            ..Default::default()
        };
        let out = run(&job);
        assert!(
            out["error"]["message"]
                .as_str()
                .is_some_and(|s| s.contains("GAMS error 171")),
            "{out}"
        );

        // The compiler now catches this before execution. Exercise the
        // reduction directly as well, so a sparse walk cannot hide i51.
        let source = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&source).unwrap();
        let mut rt = crate::runtime::Runtime::new(&program, &source, &job.options);
        rt.install_declarations().unwrap();
        let Some(crate::ast::Statement::Assign { value, .. }) = program.statements.last() else {
            panic!("expected an assignment")
        };
        let err = rt.eval(*value, &Default::default()).unwrap_err();
        assert!(err.message.contains("'i51' is not a member"), "{err:?}");
    }

    #[test]
    fn updates_removals_and_clears_are_visible_to_column_walks() {
        let src = "set i /i1*i200/; alias(i,j); parameter x(i,i), y(i); loop(i,x(i,i)=2; y(i)=sum(j$x(j,i),x(j,i)); x(i,i)=0; y(i)=y(i)+sum(j$x(j,i),1);); scalar s; s=sum(i,y(i));";
        let result = run(&Job {
            source: src.into(),
            ..Job::default()
        });
        assert_eq!(
            result["state"]["params"]["s"]["records"][0][1], 400.,
            "{result}"
        );
    }
    #[test]
    fn two_independent_join_filters_keep_program_order() {
        let src = "set i /a,b/,j /j1*j80/,k /k1*k80/,m(i,j) /a.j2,b.j34/,n(i,k) /a.k2,a.k3,b.k6/; parameter y(i); y(i)=sum((m(i,j),n(i,k)),ord(j)+ord(k));";
        let result = run(&Job {
            source: src.into(),
            ..Job::default()
        });
        assert_eq!(
            result["state"]["params"]["y"]["records"],
            json!([[["a"], 9.], [["b"], 40.]]),
            "{result}"
        );
    }
    #[test]
    fn bound_second_coordinate_selects_ordered_join_prefixes() {
        let src="set i /i1*i20/; alias(i,j,k,m); sets ab(i,j) /i1.i3,i2.i4,i3.i5,i4.i6/,ac(i,k) /i1.i7,i2.i8,i3.i9,i4.i10/,ad(i,m) /i1.i10,i3.i10,i4.i10,i2.i2/;
        parameter w(i) /i1 1e16,i3 -1e16,i4 1,i2 3/,x(m); x(m)=sum((ab(i,j),ac(i,k))$ad(i,m),w(i));";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(
            out["state"]["params"]["x"]["records"],
            json!([[["i2"], 3.0], [["i10"], 1.0]]),
            "{out}"
        );
    }
    #[test]
    fn conjuncts_can_constrain_independent_axes_without_masking_errors() {
        let src = "set i /i1*i100/, j /j1*j100/, k /k1*k10/, a(i,k) /i2.k3,i9.k3/, b(j,k) /j4.k3/; parameter y(k); y(k)=sum((i,j)$(a(i,k) and b(j,k)),ord(i)+ord(j));";
        let result = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(
            result["state"]["params"]["y"]["records"],
            json!([[["k3"], 19.]]),
            "{result}"
        );
        let result = run(&Job {
            source: src.replace("a(i,k) and b(j,k)", "a(i,k) and (1/0) and b(j,k)"),
            ..Default::default()
        });
        assert_eq!(result["error"]["kind"], "EvaluationError", "{result}");
    }
    #[test]
    fn large_sparse_walk_and_replacement() {
        let v=run(&Job{source:"set i /i1*i1000/; alias(i,j,k); parameter p(i,j,k)/i5.i6.i7 4/, q(i), x(i,j,k) /i1.i1.i1 8/; q(i)=sum((j,k)$p(i,j,k),p(i,j,k)); x(i,j,k)=p(i,j,k)*q(i); scalar t; t=sum((i,j,k)$x(i,j,k),1);".into(),..Job::default()});
        assert_eq!(
            v["state"]["params"]["x"]["records"],
            json!([[["i5", "i6", "i7"], 16.0]]),
            "{v}"
        );
        assert_eq!(v["state"]["params"]["t"]["records"], json!([[[], 1.0]]));
    }
    #[test]
    fn sparse_product_with_fixed_coordinates_checks_omitted_lookups() {
        let v=run(&Job{source:"set i /i1*i1000/; alias(i,j,k); parameter p(i,j,k)/i5.i6.i7 4,i1.i2.i3 8/,q(i,i)/i5.i9 3/; p(i,j,k)=p(i,j,k)*q(i,'i9');".into(),..Default::default()});
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([[["i5", "i6", "i7"], 12.0]]),
            "{v}"
        );
        let v=run(&Job{source:"set i /i1*i100/, j /a,b/; parameter p(i) /i5 4/, q(i,j)/i5.a 1/; p(i)=p(i)*q(i,'absent');".into(),..Default::default()});
        assert!(
            v["error"]["message"]
                .as_str()
                .is_some_and(|s| s.contains("Domain violation")),
            "{v}"
        );
    }
    #[test]
    fn reflexive_join_updates_are_staged_and_ordered() {
        let src = "set i /i1*i200/; alias(i,j,k); set edges(i,i) /i1.i3,i3.i5,i5.i6/; edges(i,j)$sum(edges(i,k)$edges(k,j),1)=yes;";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        let rows = &out["state"]["sets"]["edges"]["records"];
        assert_eq!(
            *rows,
            json!([
                [["i1", "i3"], ""],
                [["i1", "i5"], ""],
                [["i3", "i5"], ""],
                [["i3", "i6"], ""],
                [["i5", "i6"], ""]
            ]),
            "{out}"
        );
    }
    #[test]
    fn remaining_position_updates_in_both_indexes() {
        let src = "set i /i1*i30/;alias(i,j,k);parameter p(i,i,i) /i1.i2.i3 5/;scalar s;s=sum(i,p(i,'i2','i3'));loop(k$(ord(k)=3),loop(j$(ord(j)=2),s=s+sum(i,p(i,j,k)););loop(i$(ord(i)=1),s=s+sum(j,p(i,j,k));););p('i1','i2','i3')=0;loop(k$(ord(k)=3),loop(j$(ord(j)=2),s=s+sum(i,p(i,j,k));););";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(out["state"]["params"]["s"]["records"][0][1], 15., "{out}");
    }
    #[test]
    fn zero_factor_in_a_sum_cannot_suppress_an_error() {
        let src =
            "set i /i1*i30/; parameter p(i) /i1 2/,q(i) /i2 inf/; scalar s;s=sum(i,p(i)*q(i));";
        let result = run(&Job {
            source: src.into(),
            ..Job::default()
        });
        assert_eq!(
            result["error"]["message"], "Undefined multiplication of zero and infinity",
            "{result}"
        );
    }
    #[test]
    fn changing_a_guard_during_a_loop_is_visible() {
        let src = "set i /i1*i100/, m(i) /i2,i40/; scalar c /0/; loop(i$m(i), c=c+ord(i); m(i)=no;m('i14')=yes;m('i1')=yes;);";
        let result = run(&Job {
            source: src.into(),
            ..Job::default()
        });
        assert_eq!(
            result["state"]["params"]["c"]["records"][0][1], 56.,
            "{result}"
        );
    }
    #[test]
    fn sparse_terms_are_generated_in_column_order() {
        let src = "set i /i1*i500/, j /j1*j500/,k /k1*k250/; parameter p(i,j,k) /i2.j2.k8 3,i1.j3.k7 1/; variable x(i,j,k),z; equation e;e..z=e=sum((i,j,k),p(i,j,k)*x(i,j,k)); model m /all/; solve m using lp minimizing z;";
        let result = run(&Job {
            source: src.into(),
            options: crate::Options {
                check_only: true,
                ..Default::default()
            },
        });
        assert_eq!(
            result["solves"][0]["columns"],
            json!([
                ["z", []],
                ["x", ["i1", "j3", "k7"]],
                ["x", ["i2", "j2", "k8"]]
            ]),
            "{result}"
        );
    }

    #[test]
    fn zero_must_not_hide_nonfinite_values() {
        let v = run(&Job {
            source: "set i /i1*i100/; parameter p(i) /i2 1/, q(i) /i1 inf/, x(i); x(i)=p(i)*q(i);"
                .into(),
            ..Job::default()
        });
        assert_eq!(
            v["error"]["message"],
            "Undefined multiplication of zero and infinity"
        );
    }
}
