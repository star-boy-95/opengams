//! `ifthen` with variables in its condition. Generation takes the branch
//! that holds at a point, so that the solvers see an ordinary model. The
//! caller compares the choices at the result with those of the model.
use super::conditions::{self, Predicate};
use super::{Builder, Column, Env, Expr, Id, Problem, Result, Runtime, Step};
use crate::arithmetic::{binary, flag, join, truth};
use crate::ast::Key;
use crate::error::Diagnostic;
use std::collections::HashMap;

/// Levels by variable and key. Others start from the program's levels.
pub(crate) type Point = HashMap<(String, Key), f64>;

#[derive(Default)]
pub(crate) struct Branches {
    pub(super) point: Point,
    /// The conditions in the order of generation.
    pub chosen: Vec<bool>,
    /// Whether a condition is so close to its switch that the other branch
    /// holds within the usual tolerances.
    pub close: bool,
    /// Whether a condition has another value at the point if it is computed
    /// in the order in which it is written, as in an assignment.
    pub contradicted: bool,
    /// The type of the model if it cannot have such conditions.
    pub(super) refused: Option<String>,
    /// Columns of the conditions and of both branches in the present row.
    pub(super) columns: Vec<usize>,
}

impl Builder<'_> {
    pub(super) fn ifthen(
        &mut self,
        rt: &Runtime<'_>,
        args: &[Id],
        env: &Env,
        ops: &mut Vec<Step>,
    ) -> Result<()> {
        let line = rt.program.exprs[args[0]].line;
        if let Some(kind) = &self.branches.refused {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "ifthen with variables in its condition needs the model type DNLP, not {kind}. For other types use min, max or abs, or a binary variable, where possible"
                ),
            ));
        }
        let start = ops.len();
        if self.checking_omitted {
            // Within 0*(...) only the data must have values.
            for &arg in args {
                self.expr(rt, arg, env, ops)?;
                self.truncate(ops, start);
            }
            ops.push(Step::Column(0));
            return Ok(());
        }
        let seen = self.branches.columns.len();
        let mut value = self.holds(rt, args[0], env, ops)?;
        let held = !self.zero_term && self.branches.columns.len() == seen;
        if held || !self.branches.point.is_empty() {
            // Generation collects constant factors, which can round otherwise.
            // Nothing checks the branch later if all variables are held.
            let outer = rt
                .levels
                .replace(Some(std::mem::take(&mut self.branches.point)));
            let written = rt.eval(args[0], env);
            self.branches.point = rt.levels.replace(outer).unwrap_or_default();
            if let Ok(x) = written {
                self.branches.contradicted |= !held && truth(x) != value;
                value = truth(x);
            }
        }
        let (branch, other) = if value {
            (args[1], args[2])
        } else {
            (args[2], args[1])
        };
        self.branches.chosen.push(value);
        let (count, close) = (self.branches.chosen.len(), self.branches.close);
        // The other branch belongs to the model, too, with its columns
        // and its errors in the data.
        self.expr(rt, other, env, ops)?;
        self.register(&ops[start..]);
        self.truncate(ops, start);
        self.branches.chosen.truncate(count);
        self.branches.close = close;
        self.expr(rt, branch, env, ops)?;
        self.register(&ops[start..]);
        Ok(())
    }

    fn register(&mut self, ops: &[Step]) {
        if !self.zero_term {
            self.branches
                .columns
                .extend(ops.iter().filter_map(|step| match step {
                    Step::Column(j) => Some(*j),
                    _ => None,
                }));
        }
    }

    fn holds(&mut self, rt: &Runtime<'_>, id: Id, env: &Env, ops: &mut Vec<Step>) -> Result<bool> {
        if !self.varying[id] {
            return self.decision(rt, id, env, ops);
        }
        let node = &rt.program.exprs[id];
        if let Expr::Chain(chain) = &node.expr
            && chain.logical()
        {
            let mut left = self.holds(rt, chain.first, env, ops).map(flag);
            for link in &chain.links {
                if left.as_ref().is_err_and(|why| !why.undecided) {
                    break;
                }
                let right = self.holds(rt, link.right, env, ops).map(flag);
                left = join(link.op, left, right, link.line);
            }
            return left.map(truth);
        }
        match conditions::predicate(&node.expr) {
            Some(Predicate::Not(a)) => Ok(!self.holds(rt, a, env, ops)?),
            Some(Predicate::Logical(op, a, b)) => {
                let a = self.holds(rt, a, env, ops).map(flag);
                if a.as_ref().is_err_and(|why| !why.undecided) {
                    return a.map(truth);
                }
                let b = self.holds(rt, b, env, ops).map(flag);
                join(op, a, b, node.line).map(truth)
            }
            Some(Predicate::Compare(op, a, b)) => {
                let a = self.at_point(rt, a, env, ops)?;
                let b = self.at_point(rt, b, env, ops)?;
                self.branches.close |= (a - b).abs() <= 1e-6 * a.abs().max(b.abs()).max(1.);
                Ok(truth(binary(op, a, b, node.line)?))
            }
            None => {
                let x = self.at_point(rt, id, env, ops)?;
                self.branches.close |= x.abs() <= 1e-6;
                Ok(truth(x))
            }
        }
    }

    fn at_point(
        &mut self,
        rt: &Runtime<'_>,
        id: Id,
        env: &Env,
        ops: &mut Vec<Step>,
    ) -> Result<f64> {
        if !self.varying[id] {
            return self.numeric(rt, id, env);
        }
        let start = ops.len();
        self.expr(rt, id, env, ops)?;
        self.register(&ops[start..]);
        let steps: Vec<_> = ops[start..]
            .iter()
            .map(|step| match step {
                Step::Column(j) => Step::Number(self.p.cols[*j].initial),
                step => *step,
            })
            .collect();
        self.truncate(ops, start);
        crate::algebra::activity::value(&steps, &[], rt.program.exprs[id].line)
    }

    /// Keep the columns that only a condition or an unused branch has.
    pub(super) fn finish_branches(&mut self) {
        let mut columns = std::mem::take(&mut self.branches.columns);
        if !columns.is_empty() {
            columns.sort_unstable();
            columns.dedup();
            self.p.branches.push((self.p.rows.len(), columns));
        }
    }
}

impl Problem {
    /// The levels of a result as a point for the next generation.
    pub(crate) fn point(&self, levels: &[f64]) -> Point {
        self.cols
            .iter()
            .zip(levels)
            .map(|(Column { name, key, .. }, &x)| ((name.clone(), key.clone()), x))
            .collect()
    }
}
