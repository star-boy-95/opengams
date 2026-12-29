//! Numeric sums with a single parameter as their body. Resolve the parameter
//! and its subscripts once. Walk its existing index or, for independent
//! membership tests, fill one lookup key from the selected rows.
use super::{Domain, MAX_VISITS};
use crate::arithmetic::{self, Op};
use crate::ast::{Expr, Id, Key, Label, Reference};
use crate::error::{Diagnostic, Result};
use crate::runtime::{Env, Runtime};
use crate::store::{Parameter, Set};

/// An unfiltered sum can consume the stored values directly when the
/// free axes form the ordered suffix of the key. A missing record adds
/// positive zero, including when the accumulated value is EPS.
fn indexed_sum(
    source: &Parameter,
    controls: &[&Set],
    mut key: Key,
    free: &[(usize, usize)],
    line: usize,
) -> Option<Result<f64>> {
    let start = key.len().checked_sub(controls.len())?;
    if free
        .iter()
        .enumerate()
        .all(|(i, &slot)| slot == (i, start + i))
    {
        key.truncate(start);
        let mut records = source
            .values
            .range(key.clone()..)
            .take_while(|(k, _)| k.starts_with(&key));
        return Some(records.try_fold(0., |total, (k, &value)| {
            let tail = &k[start..];
            if tail.len() != controls.len() {
                return Err(Diagnostic::gap(line, "sparse index arity"));
            }
            if controls
                .iter()
                .zip(tail)
                .all(|(set, &label)| set.elements.contains_key(&[label][..]))
            {
                arithmetic::binary(Op::Add, total, value, line)
            } else {
                Ok(total)
            }
        }));
    }

    // A single non-final axis can use the same secondary index as
    // filtered column walks. Its labels are in control-set order.
    let ([set], &[(0, slot)]) = (controls, free) else {
        return None;
    };
    let mut fixed = key.clone();
    fixed.remove(slot);
    let mut labels = source.reverse.remaining(&source.values, slot, &fixed)?;
    Some(labels.try_fold(0., |total, label| {
        if !set.elements.contains_key(&[label][..]) {
            return Ok(total);
        }
        key[slot] = label;
        arithmetic::binary(Op::Add, total, source.get(&key), line)
    }))
}

/// For example, each filter in sum((i,j)$(a(u,i) and b(v,j)), x(i,j,t))
/// supplies an ordered list of labels for one slot of the parameter key.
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

    pub(super) fn parameter_sum(
        &self,
        rt: &Runtime<'_>,
        body: Id,
        env: &Env,
        line: usize,
    ) -> Option<Result<f64>> {
        if !self.implied.is_empty() || self.axes.is_empty() {
            return None;
        }
        let Expr::Ref(r) = &rt.program.exprs[body].expr else {
            return None;
        };
        let source = rt.params.get(&r.name)?;
        let mut size = 1_usize;
        let mut controls = Vec::with_capacity(self.axes.len());
        for axis in &self.axes {
            let set = rt.set(axis)?;
            if set.dim != 1 {
                return None;
            }
            size = size.saturating_mul(set.elements.len());
            controls.push(set);
        }
        if size <= 16 || size > MAX_VISITS && self.filters.is_empty() {
            return None;
        }
        let (mut key, free) = self.projected_key(rt, env, r, &source.domain)?;
        if free.len() != self.axes.len() {
            return None;
        }
        if self.filters.is_empty() {
            return indexed_sum(source, &controls, key, &free, line);
        }
        let mut slots = vec![None; self.axes.len()];
        for (axis, slot) in free {
            if slots[axis].replace(slot).is_some() {
                return None;
            }
        }
        // Keep domain order regardless of predicate or subscript order.
        let rows = self.mapped_rows(rt, env)?;
        // A sparse walk may be much smaller than the Cartesian product.
        // Keep the general walk's visit limit, including its refusals.
        if size > MAX_VISITS && self.visits(rt, &self.segments(rt, env)) > MAX_VISITS {
            return None;
        }
        let mut axes = Vec::with_capacity(rows.len());
        for ((set, slot), (relation, prefix)) in controls.into_iter().zip(slots).zip(rows) {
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
        // With the free slots in control order, matching records in the
        // parameter have exactly the order of the nested loops. If there
        // are fewer records than combinations, visit only stored values.
        let combinations = axes
            .iter()
            .fold(1usize, |n, a| n.saturating_mul(a.labels.len()));
        if source.values.len() < combinations && axes.is_sorted_by_key(|a| a.slot) {
            let mut selected = source.values.iter().filter(|(record, _)| {
                if record.len() != key.len() {
                    return false;
                }
                for axis in &axes {
                    key[axis.slot] = record[axis.slot];
                }
                // Compare the remaining (fixed) positions as well, even
                // when they are interleaved with the reduction indices.
                *record == &key
                    && axes
                        .iter()
                        .all(|axis| axis.labels.binary_search(&record[axis.slot]).is_ok())
            });
            return Some(selected.try_fold(0., |total, (_, &value)| {
                arithmetic::binary(Op::Add, total, value, line)
            }));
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
    fn ordered_ranges_exclude_other_keys_and_do_not_reorder_transposes() {
        let v = sample(
            "set i /i1*i24/, g /a,b/; alias(i,j);
             parameter x(g,i,*) /a.i1.i1 1e16, a.i1.i2 1, a.i2.i1 -1e16,
                  a.i3.other 99, b.i4.i1 eps/, forward(g), swapped(g);
             forward(g)=sum((i,j),x(g,i,j));
             swapped(g)=sum((j,i),x(g,i,j));",
        );
        let p = &v["state"]["params"];
        assert_eq!(p["forward"]["records"], json!([[["b"], "EPS"]]), "{v}");
        assert_eq!(
            p["swapped"]["records"],
            json!([[["a"], 1.], [["b"], "EPS"]]),
            "{v}"
        );
    }

    #[test]
    fn column_sums_see_point_updates_and_clears() {
        let v = sample(
            "set i /i1*i24/,g /a,b/; alias(i,j);
             parameter x(g,i,j) /a.i1.i1 1, a.i3.i1 2, b.i8.i5 eps/,
                  first(g,j), second(g,j), last(g,j);
             first(g,j)=sum(i,x(g,i,j));
             x('b','i8','i5')=0; x('a','i4','i2')=4;
             second(g,j)=sum(i,x(g,i,j));
             option clear=x; last(g,j)=sum(i,x(g,i,j));",
        );
        let p = &v["state"]["params"];
        assert_eq!(
            p["first"]["records"],
            json!([[["a", "i1"], 3.], [["b", "i5"], "EPS"]]),
            "{v}"
        );
        assert_eq!(
            p["second"]["records"],
            json!([[["a", "i1"], 3.], [["a", "i2"], 4.]]),
            "{v}"
        );
        assert_eq!(p["last"]["records"], json!([]), "{v}");
    }

    #[test]
    fn fixed_coordinate_outside_its_domain_cannot_be_skipped() {
        let v = sample(
            "set i /i1*i24/, g /a,b/, sub(g) /a/; parameter x(sub,i) /a.i1 2/, y(g);
             y(g)=sum(i,x(g,i));",
        );
        assert_eq!(v["error"]["line"], 2, "{v}");
        assert!(
            v["error"]["message"].as_str().is_some_and(
                |s| s.contains("declared over 'sub', but 'g' is used here (GAMS error 171)")
            ),
            "{v}"
        );
    }

    #[test]
    fn sparse_rows_preserve_the_general_walk_budget() {
        let source = "set i /n1*n400/,active(i) /n1*n3/;alias(i,j,k);
                      parameter x(i,i,i) /n1.n1.n1 7,n399.n3.n4 -5/;scalar total;
                      total=sum((i,j,k)$(active(i) and active(j) and active(k)),x(i,j,k));";
        let v = sample(source);
        assert_eq!(
            v["state"]["params"]["total"]["records"],
            json!([[[], 7.]]),
            "{v}"
        );
        let v = sample(&source.replace("/n1*n3/", "/n1*n400/"));
        assert_eq!(
            v["unsupported"]["message"], "dense domain exceeds the visit limit",
            "{v}"
        );
    }

    #[test]
    fn sparse_intersection_respects_both_masks_and_interleaved_fixed_positions() {
        let v = sample(
            "set i /i1*i30/, a(i) /i1*i20/, b(i) /i2*i30/, g /u,v/; alias(i,j);
             parameter x(i,g,j) /i1.u.i2 1e16, i1.u.i3 1, i2.u.i2 -1e16,
                  i1.u.i1 7, i30.u.i2 9, i1.v.i2 eps/, y(g), z(g);
             y(g)=sum((i,j)$(a(i) and b(j)),x(i,g,j));
             z(g)=sum((j,i)$(a(i) and b(j)),x(i,g,j));",
        );
        let p = &v["state"]["params"];
        assert_eq!(p["y"]["records"], json!([[["v"], "EPS"]]), "{v}");
        assert_eq!(
            p["z"]["records"],
            json!([[["u"], 1.], [["v"], "EPS"]]),
            "{v}"
        );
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
        // Even a preceding filter that rules out every offending row
        // does not change the declared domain of the index.
        let v = sample(&format!(
            "{setup}z=sum((i,j)$(s(i) and bad(i) and b(j)),x(i,j));"
        ));
        assert_eq!(v["error"]["line"], 3, "{v}");
        assert!(
            v["error"]["message"]
                .as_str()
                .is_some_and(|s| s.contains("GAMS error 171")),
            "{v}"
        );
        let v = sample(&format!("{setup}z=sum((s,j)$(bad(s) and b(j)),x(s,j));"));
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
