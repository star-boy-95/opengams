//! Numeric sums with independent set filters, for example
//! sum((i,j)$(a(u,i) and b(v,j)), x(i,j,t)). Each filter supplies
//! one ordered row. Resolve the parameter and its subscripts once,
//! then fill only the changing positions of a single lookup key.
use super::{Domain, MAX_VISITS};
use crate::arithmetic::{self, Op};
use crate::ast::{Expr, Id, Key, Label, Reference};
use crate::error::Result;
use crate::runtime::{Env, Runtime};
use crate::store::{Parameter, Set};

struct Axis {
    slot: usize,
    labels: Vec<Label>,
}

fn reduce(
    axes: &[Axis],
    key: &mut [Label],
    source: &Parameter,
    mut total: f64,
    line: usize,
) -> Result<f64> {
    let Some((axis, rest)) = axes.split_first() else {
        return arithmetic::binary(Op::Add, total, source.get(key), line);
    };
    for &label in &axis.labels {
        key[axis.slot] = label;
        total = reduce(rest, key, source, total, line)?;
    }
    Ok(total)
}

impl Domain {
    /// Return the fixed labels and the (axis, key position) pairs to fill
    /// during the walk. Prove membership for *every* lookup, even for
    /// filters that could be short-circuited by an earlier predicate.
    fn projected_key(
        &self,
        rt: &Runtime<'_>,
        env: &Env,
        r: &Reference,
        domain: &[String],
    ) -> Option<(Key, Vec<(usize, usize)>)> {
        if !r.attr.is_empty() || r.args.len() != domain.len() {
            return None;
        }
        let mut key = Key::with_capacity(domain.len());
        let mut free = Vec::new();
        for (&id, d) in r.args.iter().zip(domain) {
            let Expr::Ref(arg) = &rt.program.exprs[id].expr else {
                return None;
            };
            if !arg.args.is_empty() || !arg.attr.is_empty() {
                return None;
            }
            let root = rt.root(d);
            if let Some(axis) = self.axes.iter().position(|a| a == &arg.name) {
                if root != "*" && root != rt.root(&arg.name) {
                    return None;
                }
                free.push((axis, key.len()));
                key.push(0);
            } else {
                let &[label] = env.get(&arg.name)?.as_slice() else {
                    return None;
                };
                if root != "*" {
                    let set = rt.set(d)?;
                    if set.dim != 1 || !set.elements.contains_key(&[label][..]) {
                        return None;
                    }
                }
                key.push(label);
            }
        }
        Some((key, free))
    }

    /// Each axis needs exactly one membership test with all earlier
    /// coordinates fixed. Check the entire condition before reading rows.
    fn mapped_rows<'a>(&self, rt: &'a Runtime<'_>, env: &Env) -> Option<Vec<(&'a Set, Key)>> {
        let mut rows = vec![None; self.axes.len()];
        let mut pending = self.filters.clone();
        while let Some(id) = pending.pop() {
            let guard = match &rt.program.exprs[id].expr {
                Expr::Binary(Op::And, a, b) => {
                    pending.extend([*b, *a]);
                    continue;
                }
                Expr::Ref(r) => r,
                _ => return None,
            };
            let relation = rt.set(&guard.name)?;
            if relation.dim != guard.args.len() {
                return None;
            }
            let (mut prefix, free) = self.projected_key(rt, env, guard, &relation.domain)?;
            let &[(axis, pos)] = free.as_slice() else {
                return None;
            };
            if pos + 1 != prefix.len() {
                return None;
            }
            prefix.pop();
            if rows[axis].replace((relation, prefix)).is_some() {
                return None;
            }
        }
        rows.into_iter().collect()
    }

    pub(super) fn mapped_sum(
        &self,
        rt: &Runtime<'_>,
        body: Id,
        env: &Env,
        line: usize,
    ) -> Option<Result<f64>> {
        if self.filters.is_empty() || !self.implied.is_empty() || self.axes.is_empty() {
            return None;
        }
        let Expr::Ref(r) = &rt.program.exprs[body].expr else {
            return None;
        };
        let source = rt.params.get(&r.name)?;
        let mut size = 1_usize;
        for axis in &self.axes {
            let set = rt.set(axis)?;
            if set.dim != 1 {
                return None;
            }
            size = size.saturating_mul(set.elements.len());
        }
        if !(17..=MAX_VISITS).contains(&size) {
            return None;
        }
        let (mut key, free) = self.projected_key(rt, env, r, &source.domain)?;
        if free.len() != self.axes.len() {
            return None;
        }
        let mut slots = vec![None; self.axes.len()];
        for (axis, slot) in free {
            if slots[axis].replace(slot).is_some() {
                return None;
            }
        }
        // Keep domain order regardless of predicate or subscript order.
        let rows = self.mapped_rows(rt, env)?;
        let mut axes = Vec::with_capacity(rows.len());
        for ((name, slot), (relation, prefix)) in self.axes.iter().zip(slots).zip(rows) {
            let set = rt.set(name)?;
            let mut labels = Vec::new();
            for (key, _) in relation.elements.range(prefix.clone()..) {
                let Some(tail) = key.strip_prefix(prefix.as_slice()) else {
                    break;
                };
                let &[label] = tail else {
                    return None;
                };
                // A controlling set can shrink after the relation is
                // installed. Only its current members participate.
                if set.elements.contains_key(tail) {
                    labels.push(label);
                }
            }
            if labels.is_empty() {
                return Some(Ok(0.));
            }
            axes.push(Axis {
                slot: slot?,
                labels,
            });
        }
        Some(reduce(&axes, &mut key, source, 0., line))
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::{Value, json};

    fn sample(source: &str) -> Value {
        run(&Job {
            source: source.into(),
            ..Job::default()
        })
    }

    #[test]
    fn sums_follow_domain_order_and_preserve_extended_arithmetic() {
        let v = sample(
            "set g /a,b/, i /i1*i10/, t /c,d/; alias(g,h); alias(i,j);
             set part(g,i) /a.i3,a.i1,b.i2/;
             parameter x(t,j,i) /c.i1.i1 1e16, c.i3.i1 1, c.i1.i3 -1e16,
                  d.i1.i1 eps, d.i2.i1 inf, d.i2.i3 -inf, d.i3.i2 na/, y(t,g,h);
             y(t,g,h)=sum((i,j)$(part(h,j) and part(g,i)), x(t,j,i));",
        );
        // (1e16 + 1) - 1e16 is zero. Following the order of either
        // the guards or the source key would instead leave a one.
        assert_eq!(
            v["state"]["params"]["y"]["records"],
            json!([[["d", "a", "a"], "EPS"], [["d", "b", "a"], "NA"]]),
            "{v}"
        );
    }

    #[test]
    fn overlapping_rows_read_the_old_values_until_assignment_commits() {
        let v = sample(
            "set i /i1*i12/; alias(i,j,k,l);
             set arc(i,j) /i1.i2,i2.i1,i3.i1/;
             parameter p(i,j) /i1.i1 2,i2.i2 5/;
             p(i,j)=sum((k,l)$(arc(i,k) and arc(j,l)),p(k,l));",
        );
        assert_eq!(
            v["state"]["params"]["p"]["records"],
            json!([
                [["i1", "i1"], 5.],
                [["i2", "i2"], 2.],
                [["i2", "i3"], 2.],
                [["i3", "i2"], 2.],
                [["i3", "i3"], 2.]
            ]),
            "{v}"
        );
    }

    #[test]
    fn wildcard_rows_are_intersected_with_current_control_sets() {
        let v = sample(
            "set i /i1*i32/, keep(*) /i1,i2,other/, active(i) /i1*i32/;
             parameter p(*) /i1 1,i2 2,other 10/; scalar a,b;
             a=sum(active$keep(active),p(active));
             active('i1')=no; b=sum(active$keep(active),p(active));",
        );
        let p = &v["state"]["params"];
        assert_eq!(p["a"]["records"], json!([[[], 3.]]), "{v}");
        assert_eq!(p["b"]["records"], json!([[[], 2.]]), "{v}");
    }

    #[test]
    fn invalid_filters_and_body_lookups_still_fail_at_the_original_line() {
        let setup = "set i /i1*i8/,j /j1*j8/,s(i) /i1/, a(i) /i1,i2/, b(j) /j1/, bad(s) /i1/;
                   parameter x(s,j) /i1.j1 1/, v(i,j) /i1.j1 1/; scalar z;\n";
        for expr in [
            "z=sum((i,j)$(bad(i) and b(j)),v(i,j));",
            "z=sum((i,j)$(a(i) and b(j)),x(i,j));",
            "z=sum((i,j)$(a(i) and (1/0) and b(j)),v(i,j));",
        ] {
            let v = sample(&format!("{setup}{expr}"));
            assert_eq!(v["error"]["line"], 3, "{v}");
            assert_eq!(v["error"]["kind"], "EvaluationError", "{v}");
        }
        let v = sample(&format!(
            "{setup}z=sum((i,j)$(s(i) and bad(i) and b(j)),x(i,j));"
        ));
        assert_eq!(
            v["state"]["params"]["z"]["records"],
            json!([[[], 1.]]),
            "{v}"
        );
    }

    #[test]
    fn overflow_in_a_partial_sum_is_an_error() {
        let v = sample(
            "set i /i1*i20/, a(i) /i1,i2/; parameter p(i); scalar s;
             p(i)=9e299 * 1e8;
             s=sum(i$a(i),p(i));",
        );
        assert_eq!(v["error"]["line"], 3, "{v}");
        assert!(
            v["error"]["message"]
                .as_str()
                .is_some_and(|s| s.contains("Overflow")),
            "{v}"
        );
    }
}
