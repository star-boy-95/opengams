//! Auglag evaluates postfix rows directly. Test whether collection changed
//! only the order of affine operations between nonlinear functions. Each
//! pair of calls receives the same symbolic column only after proving the
//! operator and all arguments identical. This also handles nonsmooth calls
//! whose derivatives cannot be used to establish identity.
use crate::algebra::Step;
use crate::arithmetic::Op;
use crate::{proof, tape::enclosure};

struct Argument {
    ops: Vec<Step>,
    scalar: bool,
}

impl Argument {
    fn one(step: Step) -> Self {
        Self {
            ops: vec![step],
            scalar: matches!(step, Step::Number(_)),
        }
    }

    fn same(&self, other: &Self, budget: &mut usize) -> Option<bool> {
        *budget = budget.checked_sub(self.ops.len() + other.ops.len())?;
        if self.ops == other.ops {
            return Some(true);
        }
        let mut diff = self.ops.clone();
        diff.extend_from_slice(&other.ops);
        diff.push(Step::Binary(Op::Sub));
        Some(proof::exactly_zero(&diff))
    }
}

struct Call {
    op: Step,
    args: Vec<Argument>,
}

struct Symbols {
    cols: usize,
    calls: Vec<Call>,
    budget: usize,
}

impl Symbols {
    fn call(&mut self, op: Step, args: Vec<Argument>) -> Option<Argument> {
        'next: for (i, call) in self.calls.iter().enumerate() {
            self.budget = self.budget.checked_sub(1)?;
            if call.op != op {
                continue;
            }
            for (a, b) in call.args.iter().zip(&args) {
                if !a.same(b, &mut self.budget)? {
                    continue 'next;
                }
            }
            return Some(Argument::one(Step::Column(self.cols + i)));
        }
        let j = self.cols.checked_add(self.calls.len())?;
        self.calls.push(Call { op, args });
        Some(Argument::one(Step::Column(j)))
    }

    fn parse(&mut self, ops: &[Step]) -> Option<Argument> {
        let mut stack: Vec<Argument> = Vec::new();
        for &op in ops {
            let n = match op {
                Step::Number(x) if x.is_finite() => 0,
                Step::Column(j) if j < self.cols => 0,
                Step::Number(_) | Step::Absent(_) | Step::Column(_) => return None,
                Step::Function(_) | Step::Neg => 1,
                Step::Binary(_) | Step::Extremum(_) => 2,
                Step::SmoothMin(_) => 3,
            };
            if n == 0 {
                stack.push(Argument::one(op));
                continue;
            }
            let mut args = stack.split_off(stack.len().checked_sub(n)?);
            let affine = match op {
                Step::Neg | Step::Binary(Op::Add | Op::Sub) => true,
                Step::Binary(Op::Mul) => args[0].scalar || args[1].scalar,
                Step::Binary(Op::Div) => args[1].scalar,
                Step::Binary(Op::Pow | Op::SignPow) => {
                    matches!(args[1].ops.as_slice(), [Step::Number(1.)])
                }
                _ => false,
            };
            if affine {
                let mut value = args.remove(0);
                if let Some(b) = args.pop() {
                    value.scalar &= b.scalar;
                    value.ops.extend(b.ops);
                }
                value.ops.push(op);
                stack.push(value);
                continue;
            }
            if args.iter().all(|a| a.scalar) {
                let mut constant = Vec::new();
                for a in &args {
                    constant.extend_from_slice(&a.ops);
                }
                constant.push(op);
                self.budget = self.budget.checked_sub(constant.len())?;
                if let Some([a, b]) = enclosure::original(&constant, &[])
                    && a == b
                {
                    stack.push(Argument::one(Step::Number(a)));
                    continue;
                }
            }
            stack.push(self.call(op, args)?);
        }
        if stack.len() != 1 {
            return None;
        }
        stack.pop()
    }
}

pub(super) fn identical(cols: usize, original: &[Step], folded: &[Step]) -> bool {
    if original.len() + folded.len() > 8192 {
        return false;
    }
    let mut symbols = Symbols {
        cols,
        calls: Vec::new(),
        budget: 100_000,
    };
    let (Some(a), Some(b)) = (symbols.parse(original), symbols.parse(folded)) else {
        return false;
    };
    a.same(&b, &mut symbols.budget) == Some(true)
}

#[cfg(test)]
mod tests {
    use super::*;
    use Step::*;

    #[test]
    fn kink_arguments_must_agree_exactly() {
        let source = [
            Number(0.),
            Column(0),
            Column(1),
            Binary(Op::Sub),
            Extremum(false),
        ];
        let mut folded = [
            Number(0.),
            Column(0),
            Number(-1.),
            Column(1),
            Binary(Op::Mul),
            Binary(Op::Add),
            Extremum(false),
        ];
        assert!(identical(2, &source, &folded));
        folded[2] = Number(-1. + f64::EPSILON);
        assert!(!identical(2, &source, &folded));
        folded[2] = Number(-1.);
        folded[6] = Extremum(true);
        assert!(!identical(2, &source, &folded));
    }

    #[test]
    fn keep_the_original_constant_inside_each_call() {
        let source = [
            Column(0),
            Number(2.),
            Number(3.),
            Number(0.1),
            SmoothMin(true),
            Binary(Op::Sub),
            Function("sqr"),
        ];
        let mut folded = [Column(0), Number(2.), Binary(Op::Sub), Function("sqr")];
        assert!(identical(1, &source, &folded));
        folded[1] = Number(3.);
        assert!(!identical(1, &source, &folded));
    }
}
