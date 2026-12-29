//! A filtered domain often consists of several independent relations,
//! e.g. arc(i,j) and active(t). Drive consecutive axes from each relation
//! in label order. Avoid forming the product of all base sets first.
use crate::arithmetic::Op;
use crate::ast::{Expr, Id, Label, Reference};
use crate::index::Domain;
use crate::runtime::{Env, Runtime};
use crate::source::Mode;
use crate::store::Set;

pub(crate) enum Segment<'a> {
    Rows {
        set: &'a Set,
        prefix: Vec<&'a str>,
        width: usize,
        // A later relation can constrain the first free column with a
        // key that is already bound by the caller of this reduction.
        restrict: Option<(&'a Set, Label)>,
    },
    Same(&'a str),
    Literal(Label),
}
impl Segment<'_> {
    pub fn width(&self) -> usize {
        match self {
            Self::Rows { width, .. } => *width,
            Self::Same(_) | Self::Literal(_) => 1,
        }
    }
    pub fn size(&self) -> usize {
        match self {
            Self::Rows { set, .. } => set.elements.len(),
            Self::Same(_) | Self::Literal(_) => 1,
        }
    }
}

fn leaf<'a>(rt: &'a Runtime<'_>, id: Id) -> Option<&'a Reference> {
    let Expr::Ref(r) = &rt.program.exprs[id].expr else {
        return None;
    };
    if !r.attr.is_empty() {
        return None;
    }
    if r.args.is_empty() {
        return (rt.set(&r.name)?.dim == 1).then_some(r);
    }
    // The inner membership remains a filter and is checked at the leaf.
    if r.args.len() == 1 {
        return leaf(rt, r.args[0]);
    }
    None
}

// Bypassing the lookup must not suppress a domain violation. A subset
// need not have the same declaration name as its parent. In that case
// test actual membership once when building the plan.
pub(super) fn compatible(rt: &Runtime<'_>, arg: &str, domain: &str, env: &Env) -> bool {
    if rt.root(domain) == "*" || rt.root(arg) == rt.root(domain) {
        return true;
    }
    let Some(parent) = rt.set(domain) else {
        return false;
    };
    if parent.dim != 1 {
        return false;
    }
    if let Some(key) = env.get(arg) {
        return parent.elements.contains_key(key);
    }
    rt.set(arg).is_some_and(|s| {
        s.elements.len() <= parent.elements.len()
            && s.elements.keys().all(|k| parent.elements.contains_key(k))
    })
}

impl Domain {
    /// For a plain relation already eligible for a scan, a guard such as
    /// arc(i,j)$(sameas(i,u)$sameas(j,v)) can leave at most one tuple.
    /// Walk that candidate through the usual membership and filter checks.
    pub(crate) fn bound_relation<'a>(
        &self,
        rt: &'a Runtime<'_>,
        env: &Env,
    ) -> Option<Vec<Option<Segment<'a>>>> {
        let [first, guards @ ..] = self.filters.as_slice() else {
            return None;
        };
        let Expr::Ref(r) = &rt.program.exprs[*first].expr else {
            return None;
        };
        if guards.is_empty() || r.args.len() != self.axes.len() || rt.set(&r.name).is_none() {
            return None;
        }
        // Other expressions could fail or bind another implied index
        // before a later equality excludes the row.
        let mut pending = guards.to_vec();
        while let Some(id) = pending.pop() {
            match &rt.program.exprs[id].expr {
                Expr::Call(name, _) if name == "sameas" => {}
                Expr::Binary(Op::And | Op::When, a, b) => pending.extend([*a, *b]),
                _ => return None,
            }
        }
        let plan = self.segments(rt, env);
        // The relation itself can be rebound to the current tuple by
        // accepts(), shadowing an implied binding from an outer scope.
        plan.iter()
            .all(|p| matches!(p, Some(Segment::Same(other)) if *other != r.name))
            .then_some(plan)
    }

    // A literal equality can skip entire tuples. Restrict this plan to
    // total direct lookups and equalities, including implied bindings
    // which accepts() resolves before checking the first filter.
    fn literal_filters(&self, rt: &Runtime<'_>, env: &Env) -> bool {
        let bound = |id: Id| {
            let Expr::Ref(r) = &rt.program.exprs[id].expr else {
                return false;
            };
            r.args.is_empty()
                && r.attr.is_empty()
                && rt.set(&r.name).is_some_and(|s| {
                    s.dim == 1
                        && (self.axes.contains(&r.name)
                            || env.controls(&r.name)
                                && env.get(&r.name).is_some_and(|k| s.elements.contains_key(k)))
                })
        };
        self.filters
            .iter()
            .all(|&id| match &rt.program.exprs[id].expr {
                Expr::Call(n, args) if n == "sameas" && args.len() == 2 => args
                    .iter()
                    .all(|&a| matches!(rt.program.exprs[a].expr, Expr::Text(_)) || bound(a)),
                Expr::Ref(r) => {
                    !r.args.is_empty()
                        && rt.set(&r.name).is_some_and(|s| s.dim == r.args.len())
                        && super::plain(rt, r)
                        && r.args.iter().all(|&a| bound(a))
                }
                _ => false,
            })
    }

    pub(crate) fn segments<'a>(&self, rt: &'a Runtime<'_>, env: &Env) -> Vec<Option<Segment<'a>>> {
        let mut plan: Vec<Option<Segment<'a>>> = (0..self.axes.len()).map(|_| None).collect();
        let pos = |n: &str| self.axes.iter().position(|axis| axis == n);
        let mut filters = self.filters.iter().copied();
        let mut later = Vec::new();
        while let Some((id, predicate)) =
            later.pop().or_else(|| filters.next().map(|id| (id, true)))
        {
            let node = &rt.program.exprs[id].expr;
            match *node {
                Expr::Binary(Op::And, a, b) if predicate => {
                    later.push((b, true));
                    later.push((a, true));
                    continue;
                }
                Expr::Binary(Op::When, a, b) => {
                    // Both operands are evaluated numerically here, so
                    // a nested 'and' has no short-circuit semantics.
                    later.push((a, false));
                    later.push((b, false));
                    continue;
                }
                _ => {}
            }
            if let Expr::Call(name, args) = node
                && name == "sameas"
                && args.len() == 2
            {
                let pair = (
                    &rt.program.exprs[args[0]].expr,
                    &rt.program.exprs[args[1]].expr,
                );
                if let (Expr::Text(text), Expr::Ref(index)) | (Expr::Ref(index), Expr::Text(text)) =
                    pair
                {
                    let (Some(slot), Some(label)) = (pos(&index.name), rt.labels.find(text)) else {
                        break;
                    };
                    if text != text.trim_end()
                        || self.visits(rt, &[]) > crate::index::MAX_VISITS
                        || !self.literal_filters(rt, env)
                    {
                        break;
                    }
                    // A stored label is trimmed. The raw comparison text
                    // must match it without adding or trimming a label.
                    plan[slot].get_or_insert(Segment::Literal(label));
                    continue;
                }
                let (Expr::Ref(a), Expr::Ref(b)) = pair else {
                    break;
                };
                if [a, b].iter().any(|r| {
                    !r.attr.is_empty()
                        || !r.args.is_empty()
                        || !rt.set(&r.name).is_some_and(|s| s.dim == 1)
                }) {
                    break;
                }
                let (j, other) = match (pos(&a.name), pos(&b.name)) {
                    (Some(i), Some(j)) if i < j => (j, &a.name),
                    (Some(i), Some(j)) if i > j => (i, &b.name),
                    (Some(i), None) if env.contains_key(&b.name) => (i, &b.name),
                    (None, Some(j)) if env.contains_key(&a.name) => (j, &a.name),
                    _ => break,
                };
                plan[j] = Some(Segment::Same(other));
                continue;
            }
            let Expr::Ref(r) = node else {
                break;
            };
            let Some(set) = rt.set(&r.name) else {
                break;
            };
            if !r.attr.is_empty()
                || r.args.len() != set.dim
                || !set.domain.is_empty() && r.args.len() != set.domain.len()
            {
                break;
            }
            let Some(args) = r
                .args
                .iter()
                .map(|&id| leaf(rt, id).map(|a| a.name.as_str()))
                .collect::<Option<Vec<_>>>()
            else {
                break;
            };
            if !rt.source.modes(r.line).has(Mode::Uni)
                && !args
                    .iter()
                    .zip(&set.domain)
                    .all(|(&arg, d)| compatible(rt, arg, d, env))
            {
                break;
            }
            // In (ab(i,j),ac(i,k))$ad(i,outer), ad determines the
            // candidate prefixes of ab. Its reverse index has the same
            // UEL order as the first axis. Do this only for a plain,
            // domain-checked lookup within the safe predicate prefix.
            if let [axis,outer] = args.as_slice()
                && pos(outer).is_none()
                && let Some(&[fixed])=env.get(outer).map(Vec::as_slice)
                && let Some(start)=pos(axis)
                && let Some(Segment::Rows{restrict,width,..})=&mut plan[start]
                && *width>1 && restrict.is_none()
                && r.args.iter().all(|&id|matches!(&rt.program.exprs[id].expr,Expr::Ref(arg) if arg.args.is_empty()))
            {
                *restrict=Some((set,fixed));
                continue;
            }
            let offset = args
                .iter()
                .take_while(|&&n| pos(n).is_none() && env.get(n).is_some_and(|k| k.len() == 1))
                .count();
            let free = &args[offset..];
            let Some(start) = free.first().and_then(|n| pos(n)) else {
                continue;
            };
            if !free
                .iter()
                .enumerate()
                .all(|(i, n)| pos(n) == Some(start + i))
            {
                continue;
            }
            if plan[start].as_ref().is_none_or(|old| {
                old.width() < free.len()
                    || old.width() == free.len() && old.size() > set.elements.len()
            }) {
                plan[start] = Some(Segment::Rows {
                    set,
                    prefix: args[..offset].to_vec(),
                    width: free.len(),
                    restrict: None,
                });
            }
        }
        plan
    }
    /// Size bound for the actual nested walk, including any disjoint
    /// blocks that can be traversed as a single ordered relation.
    pub(crate) fn visits(&self, rt: &Runtime<'_>, plan: &[Option<Segment<'_>>]) -> usize {
        let (mut count, mut pos) = (1usize, 0);
        while let Some(axis) = self.axes.get(pos) {
            if let Some(Some(s)) = plan.get(pos) {
                pos += s.width();
                count = count.saturating_mul(s.size());
            } else {
                count = count.saturating_mul(rt.set(axis).map_or(0, |s| s.elements.len()));
                pos += 1;
            }
        }
        count
    }
    pub(crate) fn bind_tuple(
        &self,
        rt: &Runtime<'_>,
        pos: usize,
        tuple: &[Label],
        frame: &mut Env,
    ) -> bool {
        for (axis, &x) in self.axes[pos..].iter().zip(tuple) {
            if !rt
                .set(axis)
                .is_some_and(|s| s.elements.contains_key(&[x][..]))
            {
                return false;
            }
            let Some(slot) = frame.get_mut(axis) else {
                return false;
            };
            slot.clear();
            slot.push(x);
        }
        true
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    #[test]
    fn disjoint_filters_keep_axis_order_and_support_nested_subsets() {
        let src = "set i/i1*i100/,a(i)/i2,i4/, t(i)/i3/,link(i,i)/i4.i3,i2.i4,i1.i5/;alias(i,j,k);parameter p(i,i,i);p(link(a(i),j),t(k))=ord(i)+ord(j)+ord(k);scalar n; n=sum((i,sameas(i,j)),1);";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(
            out["state"]["params"]["p"]["records"],
            json!([[["i2", "i4", "i3"], 9.], [["i4", "i3", "i3"], 10.]]),
            "{out}"
        );
        assert_eq!(out["state"]["params"]["n"]["records"], json!([[[], 100.]]));
    }
    #[test]
    fn a_sparse_product_can_exceed_the_dense_limit() {
        let src = "set i /i1*i200/,arc(i,i,i) /i1.i1.i3,i2.i4.i1/,t(i)/i1/;alias(i,j,k,l);scalar n;n=sum((arc(i,j,k),t(l)),ord(i));";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert_eq!(
            out["state"]["params"]["n"]["records"],
            json!([[[], 3.]]),
            "{out}"
        );
    }
    #[test]
    fn invalid_membership_is_not_masked_by_a_later_filter() {
        let src = "set i/i1*i10/,t(i)/i3/,bad(t)/i3/,a(i)/i8/;alias(i,j);scalar n;n=sum((bad(i),a(j)),1);";
        let out = run(&Job {
            source: src.into(),
            ..Default::default()
        });
        assert!(
            out["error"]["message"]
                .as_str()
                .is_some_and(|e| e.contains("Domain violation")),
            "{out}"
        );
    }
}
