//! Domain filters prepared once for a walk. They have the short-circuit
//! rules of `Runtime::domain_guard`, which still decides every filter and
//! every lookup that cannot be resolved in advance.
use super::reads::Read;
use super::value::Value;
use super::{Env, Expr, Id, Op, Result, Runtime, truth};

pub(super) enum Guard<'a> {
    Read(Box<Read<'a>>, Id),
    All(Vec<Guard<'a>>),
    Value(Box<Value<'a>>),
    Plain(Id),
}

impl<'a> Guard<'a> {
    pub(super) fn prepare(rt: &'a Runtime<'_>, id: Id) -> Self {
        match &rt.program.exprs[id].expr {
            Expr::Ref(r) => match Read::resolve(rt, r) {
                Some(read) => Self::Read(Box::new(read), id),
                None => Self::Plain(id),
            },
            Expr::Chain(chain) if chain.links.first().is_some_and(|s| s.op == Op::And) => {
                Self::All(chain.operands().map(|id| Self::prepare(rt, id)).collect())
            }
            &Expr::Binary(Op::And, first, second) | &Expr::Binary(Op::When, second, first) => {
                Self::All(vec![Self::prepare(rt, first), Self::prepare(rt, second)])
            }
            _ => Value::compile(rt, id, 0).map_or(Self::Plain(id), |v| Self::Value(Box::new(v))),
        }
    }

    pub(super) fn holds(&mut self, rt: &'a Runtime<'_>, env: &Env) -> Result<bool> {
        match self {
            Self::Read(read, id) => match read.value(rt, env) {
                Some(x) => Ok(truth(x)),
                None => rt.domain_guard(*id, env),
            },
            Self::All(parts) => {
                for part in parts {
                    if !part.holds(rt, env)? {
                        return Ok(false);
                    }
                }
                Ok(true)
            }
            Self::Value(value) => value.evaluate(rt, env).map(truth),
            Self::Plain(id) => rt.domain_guard(*id, env),
        }
    }
}
