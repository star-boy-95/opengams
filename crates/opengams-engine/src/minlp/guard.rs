//! Confirm that the expressions used for directions and levels agree
//! with the ones used for proof, including branch operands of min/max.
use super::{Form, Search, TOL, domain::Span, point};
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::generate::residual::ulp;
use crate::rational::Q;
use crate::tape::{Program, compile::Action, kernel::Kernel};
use num_traits::{Signed, ToPrimitive};

enum Visit {
    Node(usize),
    Emit(Step),
}

/// Expand one scheduled root in the solver's actual coefficients. This
/// is iterative because a long sum or a shared subgraph need not be a
/// small tree. The budget counts repeated visits as well as output size.
fn expression(graph: &Program, root: usize, budget: &mut usize) -> Option<Vec<Step>> {
    use Step::{Binary, Column, Extremum, Function, Number};
    use Visit::*;
    let mut pending = vec![Node(root)];
    let mut out = Vec::new();
    while let Some(task) = pending.pop() {
        *budget = budget.checked_sub(1)?;
        let i = match task {
            Emit(step) => {
                out.push(step);
                continue;
            }
            Node(i) => i,
        };
        match *graph.actions.get(i)? {
            Action::Input => out.push(Column(i)),
            Action::Constant(c) => out.push(Number(c)),
            Action::Sum {
                constant,
                start,
                end,
            } => {
                let terms = graph.terms.get(start..end)?;
                if terms.len().saturating_mul(4).saturating_add(pending.len()) > *budget {
                    return None;
                }
                out.push(Number(constant));
                for &(j, c) in terms {
                    pending.extend([
                        Emit(Binary(Op::Add)),
                        Emit(Binary(Op::Mul)),
                        Emit(Number(c)),
                        Node(j),
                    ]);
                }
            }
            Action::Apply(kernel, left, right) => {
                use Kernel::*;
                let operation = match kernel {
                    Mul => Binary(Op::Mul),
                    Div => Binary(Op::Div),
                    Pow | FixedPow(_) => Binary(Op::Pow),
                    Max | Min => Extremum(kernel == Min),
                    Abs => Function("abs"),
                    Square => Function("sqr"),
                    Sqrt => Function("sqrt"),
                    Exp => Function("exp"),
                    Log => Function("log"),
                    Log2 => Function("log2"),
                    Log10 => Function("log10"),
                    Entropy => Function("entropy"),
                    Cosh => Function("cosh"),
                    Sin => Function("sin"),
                    Cos => Function("cos"),
                    _ => return None,
                };
                pending.push(Emit(operation));
                if let FixedPow(p) = kernel {
                    pending.push(Emit(Number(p)));
                } else if let Some(j) = right {
                    pending.push(Node(j));
                }
                pending.push(Node(left));
            }
        }
    }
    Some(out)
}

// Exact addition is commutative. Compilation can reverse the order
// of a sum or move all affine terms to one end. Match every nonlinear
// summand once, keeping the order of its operands intact.
fn same(written: &Form, mut other: Form, tolerance: f64, budget: &mut usize) -> Option<()> {
    // A constant subexpression can round when it is folded. Allow at
    // most four ulps of the resulting bias, and never more than the
    // shared guard allows for a lost term. No slope gets this allowance.
    if written.line.b != other.line.b {
        let room = (4. * ulp(written.line.b.to_f64()?)).min(1e-3 * tolerance);
        if (&written.line.b - &other.line.b).abs() > Q::from_float(room)? {
            return None;
        }
    }
    if written.line.a != other.line.a
        || written.quad != other.quad
        || written.atoms.len() != other.atoms.len()
    {
        return None;
    }
    if written.atoms == other.atoms {
        return Some(());
    }
    for atom in &written.atoms {
        *budget = budget.checked_sub(other.atoms.len())?;
        let i = other.atoms.iter().position(|v| atom == v)?;
        other.atoms.swap_remove(i);
    }
    Some(())
}

impl Search<'_> {
    /// A large fixed product can change the low digits of an affine
    /// offset when it is folded. Directly prove a contradiction in
    /// *both* balances, before using any nonlinear relaxation.
    pub(super) fn empty_balance(&self, bounds: &[Span]) -> bool {
        if !self.p.cols.iter().any(|v| v.lo == v.up) {
            return false;
        }
        let mut budget = 100_000;
        let rows = self
            .p
            .rows
            .iter()
            .zip(&self.forms)
            .filter(|(r, _)| r.sense != "n");
        for ((r, f), &root) in rows.zip(&self.graph.roots) {
            if self.remaining() == 0. {
                break;
            }
            let (Some(a), Some(f)) = (&r.affine, f) else {
                continue;
            };
            if !f.affine()
                || !a
                    .terms
                    .keys()
                    .any(|&j| self.p.cols[j].lo == self.p.cols[j].up)
            {
                continue;
            }
            // At the best endpoint no continuous variable can move to
            // reduce the violation. Elsewhere the directional allowance
            // is at most the distance back to that endpoint, measured
            // in row units, or the scaled absolute tolerance.
            let norm = a.terms.values().fold(0f64, |v, c| v.max(c.abs()));
            let tol = (norm.min(1.) * TOL).next_up();
            let Ok(source) = f.range(bounds) else {
                continue;
            };
            let below = r.sense != "l" && source.hi < -tol;
            let above = r.sense != "g" && source.lo > tol;
            if !below && !above {
                continue;
            }
            let Some(steps) = expression(&self.graph, root, &mut budget) else {
                continue;
            };
            let mut excludes = |ops: &[Step]| {
                let Some(other) = Form::parse(ops, &self.p.cols, &mut budget) else {
                    return false;
                };
                other.affine()
                    && f.line.a == other.line.a
                    && other
                        .range(bounds)
                        .is_ok_and(|v| below && v.hi < -tol || above && v.lo > tol)
            };
            if excludes(&steps) && (r.folded.is_empty() || excludes(&r.folded)) {
                return true;
            }
        }
        false
    }

    /// A single polynomial equality defining an unbounded objective
    /// leaves an independent affine column free to move forever. Check
    /// the complete identity first, including its constant. Requiring
    /// polynomial syntax rules out a hidden pole in a cancelled term.
    pub(super) fn improving_ray(&self) -> Option<()> {
        let def = self.definition.as_ref()?;
        if self.p.rows.len() != 1 || self.graph.rows() != 1 {
            return None;
        }
        let row = &self.p.rows[def.row];
        let f = self.forms[def.row].as_ref()?;
        let goal = f.line.a.get(&0)?;
        let direction = f.line.a.iter().any(|(&j, c)| {
            let v = &self.p.cols[j];
            if j == 0 || v.integer || f.nonlinear_in(j) {
                return false;
            }
            // z = -(a*x + rest) / goal. The sign of a/goal
            // determines which end of x can improve sign*z.
            let toward_upper = (c.is_positive() == goal.is_positive()) == (self.sign > 0.);
            if toward_upper {
                v.up == f64::INFINITY
            } else {
                v.lo == f64::NEG_INFINITY
            }
        });
        if !direction {
            return None;
        }
        let polynomial = |ops: &[Step]| {
            ops.iter().all(|op| {
                matches!(
                    op,
                    Step::Number(_)
                        | Step::Column(_)
                        | Step::Neg
                        | Step::Function("sqr")
                        | Step::Binary(Op::Add | Op::Sub | Op::Mul)
                )
            })
        };
        let mut budget = 100_000;
        let ops = expression(&self.graph, *self.graph.roots.first()?, &mut budget)?;
        if !polynomial(&row.expression) || !polynomial(&row.folded) || !polynomial(&ops) {
            return None;
        }
        for steps in [row.folded.as_slice(), ops.as_slice()] {
            same(
                f,
                Form::parse(steps, &self.p.cols, &mut budget)?,
                0.,
                &mut budget,
            )?;
        }
        Some(())
    }

    /// A fallback for operations outside the shared quadratic check.
    /// Require exact equality of every variable coefficient and of the
    /// entire tree of non-polynomial factors in all three representations.
    fn compare_forms(&self, tolerances: &[f64]) -> Option<bool> {
        let mut budget = 100_000;
        let mut roots = self.graph.roots.iter().zip(tolerances);
        for (row, form) in self.p.rows.iter().zip(&self.forms) {
            if row.sense == "n" {
                continue;
            }
            let written = form.as_ref()?;
            let (&root, &tol) = roots.next()?;
            let ops = expression(&self.graph, root, &mut budget)?;
            same(
                written,
                Form::parse(&ops, &self.p.cols, &mut budget)?,
                tol,
                &mut budget,
            )?;
            if !row.folded.is_empty() && row.expression != row.folded {
                same(
                    written,
                    Form::parse(&row.folded, &self.p.cols, &mut budget)?,
                    tol,
                    &mut budget,
                )?;
            }
        }
        roots.next().is_none().then_some(true)
    }

    pub(super) fn confirmed(&mut self, primal: &[f64]) -> Option<bool> {
        let start: Vec<_> = self
            .p
            .cols
            .iter()
            .map(|v| {
                let x = if v.initial == 0. { 1. } else { v.initial };
                x.max(v.lo).min(v.up)
            })
            .collect();
        let x = if primal.is_empty() { &start } else { primal };
        // The same room as at the acceptance of the point.
        let rounded = primal.first().and_then(|z| self.last_digits(self.sign * z));
        let mut tolerances = Vec::with_capacity(self.graph.rows());
        for (i, r) in self.p.rows.iter().enumerate() {
            if r.sense == "n" {
                continue;
            }
            if r.affine.is_none() && !point::agrees(r, &start) {
                return Some(false);
            }
            let norm = r.affine.as_ref().map_or(1., |line| {
                line.terms.values().fold(0f64, |v, c| v.max(c.abs()))
            });
            let tolerance = if norm > 0. && norm < 1. {
                TOL * norm
            } else {
                TOL
            };
            tolerances.push(match rounded {
                Some((row, room)) if row == i => tolerance.max(room),
                _ => tolerance,
            });
        }
        use crate::proof::quadratic::{Claim, unchanged};
        // Lost terms count over the whole box. Ordinary rounding of the
        // compiled coefficients matters there only if they are the proof.
        let claim = Claim::Minimum(&tolerances);
        unchanged(self.p, &mut self.graph, x, claim).or_else(|| self.compare_forms(&tolerances))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::generate::Column;

    #[test]
    fn small_rounding_of_bias_never_excuses_a_changed_operand() {
        use Step::{Binary, Column as X, Extremum, Number};
        let columns = [Column {
            name: String::new(),
            key: vec![],
            lo: 0.,
            up: f64::INFINITY,
            integer: true,
            initial: 0.,
        }];
        let form = |a, b| {
            Form::parse(
                &[
                    X(0),
                    Number(2.),
                    X(0),
                    Number(a),
                    Binary(Op::Mul),
                    Binary(Op::Add),
                    Extremum(false),
                    Number(b),
                    Binary(Op::Add),
                ],
                &columns,
                &mut 100,
            )
            .unwrap()
        };
        let written = form(0.5, 1.);
        assert!(same(&written, form(0.5, 1f64.next_up()), TOL, &mut 100).is_some());
        assert!(same(&written, form(0.5f64.next_up(), 1.), TOL, &mut 100).is_none());
        assert!(same(&written, form(0.5, 1. + 1e-8), TOL, &mut 100).is_none());
        let huge = form(0.5, 1e16);
        assert!(same(&huge, form(0.5, 1e16f64.next_up()), TOL, &mut 100).is_none());
    }
}
