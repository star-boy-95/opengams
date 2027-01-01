//! Run options affect following statements, in the order written.
mod matching;
mod projection;

use super::Runtime;
use crate::ast::{Key, Setting};
use crate::error::{Diagnostic, Result, quoted};
use std::collections::BTreeMap;

pub(crate) fn limits(key: &str) -> Option<(bool, f64, f64)> {
    let inf = f64::INFINITY;
    Some(match key {
        "bratio" | "fddelta" | "optca" | "optcr" | "reslim" | "workfactor" | "workspace"
        | "profiletol" => (false, 0., inf),
        "domlim" | "fdopt" | "iterlim" | "limcol" | "limrow" | "nodlim" | "execseed" | "forlim"
        | "maxgenericfiles" | "profile" | "seed" | "work" => (true, 0., inf),
        "holdfixed" | "mcprholdfx" | "sysout" | "asyncsollst" | "checkerrorlevel" | "dualcheck"
        | "ecimplicitload" | "holdfixedasync" | "solslack" | "sparserun" | "strictsingleton" => {
            (true, 0., 1.)
        }
        "threads" | "threadsasync" | "reform" | "sys11" | "sys15" | "sys16" | "sys17" | "sys19"
        | "integer1" | "integer2" | "integer3" | "integer4" | "integer5" => (true, -inf, inf),
        "real1" | "real2" | "real3" | "real4" | "real5" => (false, -inf, inf),
        "requestmarginals" => (true, -1., 2.),
        "savepoint" => (true, 0., 4.),
        "solprint" => (true, 0., 2.),
        "solvelink" => (true, 0., 7.),
        "decimals" => (true, 0., 8.),
        "dispwidth" => (true, 10., 31.),
        _ => return None,
    })
}
fn numeric(key: &str, v: &Setting, line: usize) -> Result<f64> {
    let Some((whole, lo, hi)) = limits(key) else {
        return Err(Diagnostic::eval(
            line,
            format!("Unknown or unsupported option '{key}'"),
        ));
    };
    let (value, shown) = match v {
        Setting::Number(s) => (s.parse::<f64>().ok(), s.clone()),
        Setting::Text(s) => {
            let value = match (key, s.to_ascii_lowercase().as_str()) {
                ("solprint" | "sysout" | "ecimplicitload", "on") => Some(1.),
                ("solprint" | "sysout" | "ecimplicitload", "off") => Some(0.),
                ("solprint", "silent") => Some(2.),
                _ => None,
            };
            (value, quoted(s))
        }
        _ => (None, "True".into()),
    };
    let Some(x) = value.filter(|x| x.is_finite() && (!whole || x.fract() == 0.)) else {
        let kind = if whole { "integer" } else { "numeric" };
        return Err(Diagnostic::eval(
            line,
            format!("Option '{key}' requires a finite {kind} value, got {shown}"),
        ));
    };
    if x < lo || x > hi {
        let range = if hi.is_infinite() {
            "non-negative".into()
        } else {
            format!("between {lo} and {hi}")
        };
        return Err(Diagnostic::eval(
            line,
            format!("Option '{key}' must be {range}, got {shown}"),
        ));
    }
    Ok(x)
}

/// Two options that have only their default value here.
fn unsupported(key: &str, shown: &str, line: usize) -> Diagnostic {
    let (only, instead) = if key == "solveopt" {
        (
            "merge",
            "Set the .l and .m of what the solve leaves out to 0 yourself",
        )
    } else {
        ("0", "Set the upper bounds with x.up")
    };
    Diagnostic::eval(
        line,
        format!("Option {key} = {shown} is not supported, only {only}. {instead}"),
    )
}

/// The types of model, each with its own solver.
const SOLVED: &[&str] = &[
    "lp", "mip", "rmip", "nlp", "dnlp", "minlp", "qcp", "cns", "mcp", "miqcp", "rminlp", "rmiqcp",
    "mpec", "rmpec", "emp",
];

impl Runtime<'_> {
    /// The options of the command line hold as if the program began with
    /// them, or right after the data that the caller gave it. A program that
    /// goes on after another one has them already.
    pub(crate) fn call_options(&mut self, given: bool) -> Result<()> {
        let options = self.options;
        let Some(args) = options.gams_args.as_ref().filter(|_| {
            options
                .context
                .as_ref()
                .map_or(!given, |c| given && !c.goes_on())
        }) else {
            return Ok(());
        };
        let keys = |general| {
            args.iter().filter_map(move |(name, value)| {
                let key = crate::source::call::statement(name)?;
                ((key == "solver") == general).then_some((key, value))
            })
        };
        // The solver of a single type counts more than the general one.
        for general in [true, false] {
            for (key, value) in keys(general) {
                let value = value.trim();
                let value = if value.parse::<f64>().is_ok() {
                    Setting::Number(value.into())
                } else {
                    Setting::Text(value.into())
                };
                self.settings(0, &[(key, value)])?;
            }
        }
        Ok(())
    }

    /// The solver of the command line for one type of model. It is what
    /// `option lp = default` goes back to.
    fn called_solver(&self, kind: &str) -> Option<String> {
        let args = self.options.gams_args.as_ref()?;
        let choice = |wanted: &str| {
            args.iter()
                .filter(|(name, _)| {
                    crate::source::call::statement(name).is_some_and(|key| key == wanted)
                })
                .map(|(_, value)| value.trim().to_ascii_lowercase())
                .rfind(|value| value != "default")
        };
        choice(kind).or_else(|| {
            choice("solver").filter(|name| crate::model::selection::applies(name, kind))
        })
    }

    /// A general choice sets the solver of each type of model that the
    /// solver can handle, so the last statement counts.
    fn choose_solver(&mut self, key: &str, solver: &str) {
        for kind in SOLVED {
            let general = key == "solver"
                && (solver == "default" || crate::model::selection::applies(solver, kind));
            if key != *kind && !general {
                continue;
            }
            let name = if solver == "default" {
                self.called_solver(kind)
            } else {
                Some(solver.into())
            };
            match name {
                Some(name) => self.solver_names.insert((*kind).into(), name),
                None => self.solver_names.remove(*kind),
            };
        }
    }

    /// Refuse a solve that an unsupported option of the call would change.
    pub(crate) fn check_call(&self, p: &crate::generate::Problem, line: usize) -> Result<()> {
        for (key, allowed) in [("solveopt", ["merge", "1"]), ("intvarup", ["0", "0"])] {
            let Some(value) = crate::source::call::value(self.options, key) else {
                continue;
            };
            let concerned =
                key == "solveopt" || p.cols.iter().any(|x| x.integer && x.up == f64::INFINITY);
            if !p.options.contains_key(key)
                && concerned
                && !allowed.contains(&value.trim().to_ascii_lowercase().as_str())
            {
                return Err(unsupported(key, value, line));
            }
        }
        Ok(())
    }

    pub(super) fn settings(&mut self, line: usize, items: &[(String, Setting)]) -> Result<()> {
        for (key, value) in items {
            match value {
                Setting::Format(parts) => {
                    self.display_format(key, parts, line)?;
                    continue;
                }
                Setting::Project { op, source } => {
                    self.project(key, op, source, line)?;
                    continue;
                }
                Setting::Match(groups) => {
                    self.match_indices(key, groups, line)?;
                    continue;
                }
                _ => (),
            }
            match key.as_str() {
                "dmpopt" | "dmpsym" | "dmpusersym" | "eject" | "measure" | "memorystat"
                | "subsystems" => {}
                "clear" | "kill" => {
                    let Setting::Text(target) = value else {
                        return Err(Diagnostic::eval(
                            line,
                            format!(
                                "Option '{key}' requires a symbol target (e.g. option {key} = sym)"
                            ),
                        ));
                    };
                    self.clear_symbol(&target.to_ascii_lowercase(), key, line)?;
                }
                key if key == "solver" || SOLVED.contains(&key) => {
                    if let Setting::Text(solver) = value {
                        self.choose_solver(key, &solver.to_ascii_lowercase());
                    } else {
                        let shown = if let Setting::Number(s) = value {
                            s
                        } else {
                            "True"
                        };
                        return Err(Diagnostic::eval(
                            line,
                            format!("Option '{key}' requires the name of a solver, got {shown}"),
                        ));
                    }
                }
                "solveopt" | "intvarup" => {
                    let expected = if key == "solveopt" { "merge" } else { "0" };
                    let shown = match value {
                        Setting::Number(s) | Setting::Text(s) => s.as_str(),
                        _ => "True",
                    };
                    if shown != expected && !(key == "solveopt" && shown == "1") {
                        // The program may still change a choice of the
                        // call before a solve that it concerns.
                        if line == 0 {
                            continue;
                        }
                        return Err(unsupported(key, shown, line));
                    }
                    self.settings
                        .insert(key.clone(), f64::from(key == "solveopt"));
                }
                _ => {
                    let x = numeric(key, value, line)?;
                    if key == "seed" || key == "execseed" {
                        self.system.set("execseed", x, line)?;
                    }
                    if key == "profile" && x != 0. {
                        self.log
                            .push("option profile: execution profiles are not written".into());
                    }
                    self.settings.insert(key.clone(), x);
                }
            }
        }
        Ok(())
    }

    /// Replace the whole set after validation. The first key in the map
    /// is the first in label order, even after reordering coordinates.
    pub(super) fn replace_members(
        &mut self,
        name: &str,
        mut members: BTreeMap<Key, String>,
        inferred_dim: Option<usize>,
        line: usize,
    ) -> Result<()> {
        let set = self
            .sets
            .get_mut(name)
            .ok_or_else(|| Diagnostic::gap(line, "assignment to universe"))?;
        if set.singleton && members.len() > 1 {
            if self.settings.get("strictsingleton").copied() != Some(0.) {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "Multiple assignment to singleton set '{name}' not allowed (see option strictSingleton)"
                    ),
                ));
            }
            members = members.pop_first().into_iter().collect();
        }
        set.stated_dim = Some(set.dim.max(1));
        self.install_members(name, members, inferred_dim, line)
    }

    fn install_members(
        &mut self,
        name: &str,
        members: BTreeMap<Key, String>,
        inferred_dim: Option<usize>,
        line: usize,
    ) -> Result<()> {
        let width = inferred_dim.or_else(|| members.keys().next().map(Vec::len));
        self.size_for_keys(name, width, line)?;
        let set = self
            .sets
            .get_mut(name)
            .ok_or_else(|| Diagnostic::gap(line, "assignment to universe"))?;
        if let Some(dim) = inferred_dim {
            set.infer_dimension(dim);
        }
        set.replace(members);
        Ok(())
    }

    fn clear_symbol(&mut self, target: &str, op: &str, line: usize) -> Result<()> {
        let (name, attr) = target.split_once('.').unwrap_or((target, ""));
        if attr.is_empty() {
            if let Some(p) = self.params.get_mut(name) {
                p.clear();
                p.given = true;
                return Ok(());
            }
            let root = self.root(name).to_owned();
            if self.sets.contains_key(&root) {
                return self.install_members(&root, BTreeMap::new(), None, line);
            }
        }
        let Some(f) = self.vars.get_mut(name).or_else(|| self.eqs.get_mut(name)) else {
            return Err(Diagnostic::eval(
                line,
                format!("Cannot {op} undeclared symbol '{name}'"),
            ));
        };
        if attr.is_empty() {
            for n in 0..5 {
                f.clear(n);
            }
        } else if let Some(n) = f.which(name, attr, line)? {
            f.clear(n);
        } else {
            return Err(Diagnostic::eval(
                line,
                format!("Cannot {op} attribute '.{attr}' of '{name}'"),
            ));
        }
        Ok(())
    }
    fn display_format(&mut self, key: &str, parts: &[u32], line: usize) -> Result<()> {
        let name = self.root(key);
        let Some((_, domain)) = self.meta(name) else {
            return Err(Diagnostic::eval(
                line,
                format!("Unknown or unsupported option '{key}'"),
            ));
        };
        if !matches!(parts.len(), 1 | 3) {
            return Err(Diagnostic::eval(
                line,
                format!("option {name}: a display format is {name}:d or {name}:d:r:c"),
            ));
        }
        if parts[0] > 8 {
            return Err(Diagnostic::eval(
                line,
                format!(
                    "Option {name}: the number of decimals must be between 0 and 8, got {}",
                    parts[0]
                ),
            ));
        }
        if let [dec, rows, cols] = parts {
            let dim = self
                .set(name)
                .map_or_else(|| self.dimension(domain), |s| s.dim.max(1));
            let total = u64::from(*rows) + u64::from(*cols);
            if *rows > 0 && total > dim as u64 {
                return Err(Diagnostic::eval(
                    line,
                    format!(
                        "option {name}:{dec}:{rows}:{cols} asks for {total} index positions, but '{name}' has {dim}"
                    ),
                ));
            }
        }
        let format = self.formats.entry(name.to_owned()).or_default();
        if parts.len() == 1 && !format.is_empty() {
            format[0] = parts[0];
        } else {
            *format = parts.to_owned();
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn clear_and_format() {
        let src = "set i /a,b/; variable x(i); x.lo(i)=2; x.l(i)=3; option kill=x.lo x:4:1:0, dispwidth=16; display x.lo,x.l;";
        let out = crate::run(&crate::Job {
            source: src.into(),
            ..Default::default()
        });
        let d = &out["state"]["displays"];
        assert_eq!(d[0]["data"], serde_json::json!([]), "{out}");
        assert_eq!(d[1]["decimals"], 4);
        assert_eq!(d[1]["layout"], serde_json::json!([1, 0]));
        assert_eq!(d[0]["width"], 16);
    }
}
