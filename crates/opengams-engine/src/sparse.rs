//! Fast paths for sparse domains. Only skip a tuple when the first test is
//! false there, or a zero factor provably makes a full replacement zero.
//! The record order must be the same as the original nested loops.
use crate::arithmetic::Op;
use crate::ast::*;
use crate::index::Domain;
use crate::runtime::{Env, Runtime};
use std::collections::BTreeMap;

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
            while let Expr::Binary(Op::And, a, b) = rt.program.exprs[id].expr {
                later.push(b);
                id = a;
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
                let &[label] = env.get(*name)?.as_slice() else {
                    return None;
                };
                fixed.push(label);
            }
            if fixed.len() + 1 != names.len() {
                return None;
            }
            let forward = names.last() == Some(&axis.as_str());
            if !forward && names.len() != 2 {
                return None;
            }
            if let Some(p) = rt.params.get(&r.name) {
                return Some(if forward {
                    rows(&p.values, fixed)
                } else {
                    Box::new(p.reverse.column(&p.values, fixed[0]))
                });
            }
            let set = rt.set(&r.name)?;
            return Some(if forward {
                rows(&set.elements, fixed)
            } else {
                Box::new(set.reverse.column(&set.elements, fixed[0]))
            });
        }
        None
    }

    pub fn scan<'a>(&self, rt: &'a Runtime<'_>, env: &Env) -> Option<Scan<'a>> {
        let mut id = *self.filters.first()?;
        while let Expr::Binary(Op::And, a, _) = rt.program.exprs[id].expr {
            id = a;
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
            if finite && p.values.values().any(|v| !v.is_finite()) {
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

    /// The caller can clear a complete parameter and store just the nonzero
    /// replacements. No subsetting, shifts, attributes or computed operands.
    pub fn replacement(
        &self,
        rt: &Runtime<'_>,
        target: &Reference,
        value: Id,
        env: &Env,
    ) -> Option<Id> {
        if self.axes.len() != target.args.len()
            || !self.filters.is_empty()
            || !rt.params.contains_key(&target.name)
            || !self.prefix(rt, target, env)?.is_empty()
        {
            return None;
        }
        let factor = match rt.program.exprs[value].expr {
            Expr::Binary(Op::Mul | Op::When, a, b) => {
                let Expr::Ref(r) = &rt.program.exprs[b].expr else {
                    return None;
                };
                if !plain(rt, r)
                    || rt
                        .params
                        .get(&r.name)?
                        .values
                        .values()
                        .any(|v| !v.is_finite())
                {
                    return None;
                }
                for &arg in &r.args {
                    let Expr::Ref(x) = &rt.program.exprs[arg].expr else {
                        return None;
                    };
                    if !self.axes.contains(&x.name) {
                        return None;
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
        Some(factor)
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
            if a.args.is_empty() && a.attr.is_empty() && rt.root(&a.name)==rt.root(d)
            && rt.set(d).is_some_and(|s|s.dim==1))
        })
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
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
