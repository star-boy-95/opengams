//! Expand independent relation controls in equation heads in label order.
//! Bind a tuple, its nested subsets and its indices together, then evaluate
//! the original row condition in the completed frame.
use super::{Diagnostic, Domain, Env, Equation, Expr, HashSet, Id, Op, Result, Runtime};
use crate::sparse::Segment;
use crate::store::Set;
use std::ops::Range;

struct Binding<'a> {
    name: &'a str,
    set: &'a Set,
    positions: Range<usize>,
    implied: bool,
}

struct Block<'a> {
    driver: Binding<'a>,
    members: Vec<Binding<'a>>,
}

// In arc(active(i),j), each arc record gives the pair arc, the subset
// active, and the two indices i,j. Only the latter control nested sums.
fn binding<'a>(
    rt: &'a Runtime<'_>,
    id: Id,
    names: &mut HashSet<&'a str>,
    axes: &mut Vec<&'a Set>,
    members: &mut Vec<Binding<'a>>,
) -> Option<Binding<'a>> {
    let Expr::Ref(r) = &rt.program.exprs[id].expr else {
        return None;
    };
    if !r.attr.is_empty() || !names.insert(&r.name) {
        return None;
    }
    let set = rt.set(&r.name)?;
    let start = axes.len();
    let implied = !r.args.is_empty();
    if implied {
        if rt.models.list.contains_key(&r.name) || rt.field(&r.name).is_some() {
            return None;
        }
        for &arg in &r.args {
            let item = binding(rt, arg, names, axes, members)?;
            members.push(item);
        }
        // The general walk may test membership on absent tuples. Prove
        // every such lookup valid, even if a parent has lost members.
        // Leave open and multidimensional declarations to set_key.
        if set.domain.len() != axes.len() - start {
            return None;
        }
        for (domain, active) in set.domain.iter().zip(&axes[start..]) {
            if rt.root(domain) == "*" {
                continue;
            }
            let parent = rt.set(domain)?;
            if parent.dim != 1
                || !std::ptr::eq(parent, *active)
                    && (active.elements.len() > parent.elements.len()
                        || !active.elements.keys().all(|key| parent.contains(key)))
            {
                return None;
            }
        }
    } else {
        axes.push(set);
    }
    if set.dim != axes.len() - start {
        return None;
    }
    Some(Binding {
        name: &r.name,
        set,
        positions: start..axes.len(),
        implied,
    })
}

// A simple guard may let Domain::axis_scan drive a plain control
// from a parameter or relation once all its other indices are bound.
// Preserve that opportunity even when no segment was chosen for it.
fn can_restrict(rt: &Runtime<'_>, id: Id, axis: &str, later: &[String]) -> bool {
    match &rt.program.exprs[id].expr {
        Expr::Binary(Op::And | Op::When, a, b) => {
            can_restrict(rt, *a, axis, later) || can_restrict(rt, *b, axis, later)
        }
        Expr::Ref(r) if r.attr.is_empty() => {
            let mut found = false;
            for &arg in &r.args {
                let Expr::Ref(index) = &rt.program.exprs[arg].expr else {
                    return false;
                };
                if later.contains(&index.name) {
                    return false;
                }
                found |= index.name == axis;
            }
            found
        }
        _ => false,
    }
}

fn blocks<'a>(
    rt: &'a Runtime<'_>,
    eq: &Equation,
    condition: Option<Id>,
    plan: &Domain,
) -> Option<Vec<Block<'a>>> {
    // Without its condition in one piece, the row needs the general walk.
    if condition != eq.condition
        || eq.head.args.len() < 2
        || plan.filters.len() <= usize::from(condition.is_some())
    {
        return None;
    }
    let mut names = HashSet::new();
    let mut groups = Vec::new();
    let segments = plan.segments(rt, &Env::new());
    let mut start = 0;
    let mut count = 1_usize;
    for &arg in &eq.head.args {
        let mut members = Vec::new();
        let driver = binding(rt, arg, &mut names, &mut Vec::new(), &mut members)?;
        // Use the same drivers as the general walk. Leave joins, fixed
        // prefixes, and tighter plans from the row guard alone.
        match (driver.implied, segments.get(start)?.as_ref()) {
            (false, None) => {
                if let Some(id) = condition
                    && can_restrict(rt, id, driver.name, &plan.axes[start + 1..])
                {
                    return None;
                }
            }
            (
                true,
                Some(Segment::Rows {
                    set,
                    prefix,
                    width,
                    restrict: None,
                }),
            ) if std::ptr::eq(driver.set, *set)
                && prefix.is_empty()
                && *width == driver.set.dim => {}
            _ => return None,
        }
        start += driver.set.dim;
        count = count.saturating_mul(driver.set.elements.len());
        groups.push(Block { driver, members });
    }
    // Stay below the general walker's visit limit.
    (16..=1_000_000).contains(&count).then_some(groups)
}

fn expand(
    groups: &[Block<'_>],
    frame: &mut Env,
    visit: &mut dyn FnMut(&Env) -> Result<()>,
) -> Result<()> {
    let Some((group, rest)) = groups.split_first() else {
        return visit(frame);
    };
    'tuple: for key in group.driver.set.elements.keys() {
        if key.len() != group.driver.set.dim {
            return Err(Diagnostic::gap(1, "inconsistent relation arity"));
        }
        for part in &group.members {
            let slice = &key[part.positions.clone()];
            if !part.set.contains(slice) {
                continue 'tuple;
            }
            if let Some(slot) = frame.get_mut(part.name) {
                slot.clear();
                slot.extend_from_slice(slice);
            }
        }
        if let Some(slot) = frame.get_mut(group.driver.name) {
            slot.clone_from(key);
        }
        expand(rest, frame, visit)?;
    }
    Ok(())
}

pub(super) fn walk(
    rt: &Runtime<'_>,
    eq: &Equation,
    condition: Option<Id>,
    plan: &Domain,
    visit: &mut dyn FnMut(&Env) -> Result<()>,
) -> Result<()> {
    let Some(groups) = blocks(rt, eq, condition, plan) else {
        return plan.walk(rt, &Env::new(), visit);
    };
    let mut frame = Env::new();
    for group in &groups {
        for b in group.members.iter().chain([&group.driver]) {
            frame.bind(b.name, Vec::with_capacity(b.set.dim), b.implied);
        }
    }
    let mut guard = condition.and_then(|id| super::reads::Guard::resolve(rt, id));
    expand(&groups, &mut frame, &mut |env| {
        if let Some(id) = condition {
            let take = match guard.as_mut() {
                Some(g) => g.test(rt, env)?,
                None => rt.domain_guard(id, env)?,
            };
            if !take {
                return Ok(());
            }
        }
        visit(env)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Job, parser, source};

    #[test]
    fn nested_and_plain_indices_have_the_same_values_and_control_status() {
        let job = Job {
            source: "set i /n1*n10/, a(i) /n1,n3,n5,n7/, t(i) /n8,n1,n5,n6/,
                r(i,i) /n3.n6,n7.n2,n2.n4,n9.n1,n1.n4,n3.n8/;
                alias(i,j,k); variables x(i,i,i); equations e(i,i,i),f(i,i,i);
                e(r(a(i),j),t(k))$(ord(k)<>ord(j)).. x(r,t)=e=1;
                f(r(i,j),k).. x(i,j,k)=e=2; model m/all/;"
                .into(),
            ..Default::default()
        };
        let src = source::preprocess(&job).unwrap();
        let program = parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.run().unwrap();
        for name in ["e", "f"] {
            let eq = rt.models.definitions[name];
            let mut domain =
                Domain::build(&rt, &eq.head.args, &Env::new(), false, eq.head.line).unwrap();
            domain.filters.extend(eq.condition);
            assert!(blocks(&rt, eq, eq.condition, &domain).is_some());
            let tuples = |fast| {
                let mut result = Vec::new();
                let mut record = |env: &Env| {
                    result.push(
                        ["i", "j", "k", "r", "a", "t"]
                            .map(|n| (env.get(n).cloned(), env.controls(n))),
                    );
                    Ok(())
                };
                if fast {
                    walk(&rt, eq, eq.condition, &domain, &mut record)
                } else {
                    domain.walk(&rt, &Env::new(), &mut record)
                }
                .unwrap();
                result
            };
            let expected = tuples(false);
            assert!(!expected.is_empty());
            assert_eq!(tuples(true), expected);
        }
    }

    #[test]
    fn guarded_sums_preserve_eps_addition_order_and_numeric_gate_errors() {
        let job = Job {
            source: "set i /n1*n10/, a(i) /n1*n4/, t(i) /n1*n4/; alias(i,j,k);
                parameter p(i,i,i,*) /n1.n1.n1.q eps,
                    n2.n1.n2.q 1, n2.n7.n2.q -1,
                    n3.n1.n3.q 1e16, n3.n3.n3.q 1, n3.n4.n3.q -1e16,
                    n4.n1.n4.q 1e16, n4.n2.n4.q -1e16, n4.n3.n4.q 1/;
                variables x(i,i); equations e(i,i), f(i,i);
                e(a(i),t(j))$(sum(k,p(i,k,j,'q'))$(ord(i)=ord(j))).. x(i,j)=e=1;
                f(a(i),t(j))$(sum(k,p(i,k,j,'q'))$(0 and 1/0)).. x(i,j)=e=1;
                model m/all/;"
                .into(),
            ..Default::default()
        };
        let src = source::preprocess(&job).unwrap();
        let program = parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.run().unwrap();
        let rows = |name: &str| {
            let eq = rt.models.definitions[name];
            let mut domain = Domain::build(&rt, &eq.head.args, &Env::new(), false, eq.head.line)?;
            domain.filters.extend(eq.condition);
            assert!(blocks(&rt, eq, eq.condition, &domain).is_some());
            assert!(super::super::reads::Guard::resolve(&rt, eq.condition.unwrap()).is_some());
            let mut result = Vec::new();
            walk(&rt, eq, eq.condition, &domain, &mut |env| {
                result.push(rt.labels.key(env.get("i").unwrap()).join("."));
                Ok(())
            })?;
            Ok::<_, Diagnostic>(result)
        };
        assert_eq!(rows("e").unwrap(), ["n1", "n4"]);
        assert_eq!(rows("f").unwrap_err().message, "Division by zero");
    }

    #[test]
    fn a_plain_index_can_still_take_its_labels_from_a_guard() {
        let job = Job {
            source: "set i /n1*n100/, t(i) /n1,n4/; alias(i,j);
                parameter p(i) /n3 1, n5 1/; variables x(i,i); equations e(i,i);
                e(i,t(j))$(p(i) and ord(j)>1).. x(i,j)=e=1; model m/all/;"
                .into(),
            ..Default::default()
        };
        let src = source::preprocess(&job).unwrap();
        let program = parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.run().unwrap();
        let eq = rt.models.definitions["e"];
        let mut domain =
            Domain::build(&rt, &eq.head.args, &Env::new(), false, eq.head.line).unwrap();
        domain.filters.extend(eq.condition);
        assert!(blocks(&rt, eq, eq.condition, &domain).is_none());
        let mut n = 0;
        walk(&rt, eq, eq.condition, &domain, &mut |_| {
            n += 1;
            Ok(())
        })
        .unwrap();
        assert_eq!(n, 2);
    }

    #[test]
    fn a_controlled_subset_filter_uses_its_own_records_after_parent_removal() {
        let job = Job {
            source: "set i /n1*n10/, parent(i) /n1*n10/, s(parent) /n1*n10/,
                a(parent) /n1*n4/, t(i) /n1*n6/; alias(i,j);
                variables x(i,i); equations e(i,i);
                e(a(s),t(j))$0.. x(s,j)=e=1; model m/all/; parent('n5')=no;"
                .into(),
            ..Default::default()
        };
        let src = source::preprocess(&job).unwrap();
        let program = parser::parse(&src).unwrap();
        let mut rt = Runtime::new(&program, &src, &job.options);
        rt.run().unwrap();
        let eq = rt.models.definitions["e"];
        let mut domain =
            Domain::build(&rt, &eq.head.args, &Env::new(), false, eq.head.line).unwrap();
        domain.filters.extend(eq.condition);
        assert!(blocks(&rt, eq, eq.condition, &domain).is_none());
        walk(&rt, eq, eq.condition, &domain, &mut |_| {
            panic!("unexpected row")
        })
        .unwrap();
        // The condition rejected all rows. Without it the four members
        // of a intersect the ten members of s, crossed with six in t.
        let open = Domain::build(&rt, &eq.head.args, &Env::new(), false, eq.head.line).unwrap();
        let mut count = 0;
        walk(&rt, eq, eq.condition, &open, &mut |_| {
            count += 1;
            Ok(())
        })
        .unwrap();
        assert_eq!(count, 24);
    }
}
