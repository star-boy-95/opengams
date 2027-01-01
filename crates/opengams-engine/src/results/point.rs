//! A savePoint file contains the generated columns and rows, in problem
//! order. Use the submitted bounds even if the program has since changed
//! them. The destination and save mode are chosen at collection time.
use super::{Diagnostic, LEVEL, LOWER, MARGINAL, Problem, Result, Runtime, Solve, UPPER};
use crate::gdx::{Dataset, Kind, Symbol, Value};
use crate::source::files;
use std::collections::BTreeMap;

impl Runtime<'_> {
    fn point_data(&self, problem: &Problem, line: usize) -> Result<Dataset> {
        let mut data = Dataset {
            labels: self.labels.spelling.clone(),
            ..Dataset::default()
        };
        let mut positions = BTreeMap::new();
        let columns = problem
            .cols
            .iter()
            .map(|c| (&c.name, &c.key, Some([c.lo, c.up])));
        let held = problem
            .held
            .iter()
            .flat_map(|(name, all)| all.iter().map(move |(key, &x)| (name, key, Some([x, x]))));
        let rows = problem.rows.iter().map(|r| (&r.name, &r.key, None));
        for (name, key, bounds) in columns.chain(held).chain(rows) {
            let field = self
                .field(name)
                .ok_or_else(|| Diagnostic::gap(line, "unknown solution symbol"))?;
            let at = positions.entry(name).or_insert_with(|| {
                let index = data.symbols.len();
                let kind = if field.equation {
                    Kind::Equation
                } else {
                    Kind::Variable
                };
                let mut symbol = Symbol::new(name, kind, vec!["*".into(); key.len()]);
                symbol.description.clone_from(&field.description);
                symbol.subtype.clone_from(&field.kind);
                data.symbols.push(symbol);
                index
            });
            let [lo, up] = bounds.unwrap_or_else(|| [field.get(LOWER, key), field.get(UPPER, key)]);
            data.symbols[*at].records.push((
                key.clone(),
                Value::Fields([field.get(LEVEL, key), field.get(MARGINAL, key), lo, up, 1.]),
            ));
        }
        Ok(data)
    }

    pub(super) fn save_point(
        &mut self,
        stmt: &Solve,
        problem: &Problem,
        sequence: f64,
    ) -> Result<()> {
        let mode = self
            .models
            .list
            .get(&stmt.name)
            .and_then(|model| model.options.get("savepoint"))
            .or_else(|| self.settings.get("savepoint"))
            .copied()
            .unwrap_or_default() as u8;
        if mode == 0 || self.check_only {
            return Ok(());
        }
        let suffix = if matches!(mode, 2 | 4) {
            format!("{sequence:.0}")
        } else {
            String::new()
        };
        let name = format!("{}_p{suffix}.gdx", stmt.name);
        if !self.options.allow_file_io {
            self.notice(format!("savePoint: {name} is not written, because files are disabled in restricted/Studio mode"));
            return Ok(());
        }
        let destination = if mode > 2 {
            self.source
                .scratch
                .directory(self.options.io_root.as_deref(), stmt.line)?
                .join(name)
                .to_string_lossy()
                .into_owned()
        } else {
            name
        };
        let data = self.point_data(problem, stmt.line)?;
        let bytes = self
            .encode_gdx(&data)
            .map_err(|why| Diagnostic::eval(stmt.line, why))?;
        files::output(&destination, self.options)
            .and_then(|path| {
                self.options
                    .undo
                    .write(&path, &bytes, crate::source::undo::Mode::Replace)
            })
            .map_err(|why| {
                Diagnostic::eval(
                    stmt.line,
                    format!("cannot write GDX file {destination}: {why}"),
                )
            })
    }
}

#[cfg(all(test, feature = "native"))]
mod tests {
    use crate::{Job, Options, run};
    use serde_json::json;

    const PROGRAM: &str =
        "scalar k /3/; variable x; equation e; e..x=e=k; model m/all/; option lp=simplex;";

    #[test]
    fn disabled_files_emit_a_notice_once_and_model_attributes_override_the_default() {
        let options = Options {
            allow_file_io: false,
            ..Default::default()
        };
        let result = run(&Job {
            source: format!(
                "{PROGRAM} option savepoint=1; solve m using lp min x; solve m using lp min x; m.savepoint=0; solve m using lp min x;"
            ),
            options,
        });
        assert_eq!(
            result["state"]["log"],
            json!([
                "savePoint: m_p.gdx is not written, because files are disabled in restricted/Studio mode"
            ]),
            "{result}"
        );
        assert_eq!(result["solves"].as_array().map(Vec::len), Some(3));
    }

    #[test]
    fn numbering_is_based_on_submission_but_mode_and_last_point_follow_collection() {
        let result = run(&Job {
            source: format!(
                "{PROGRAM}
                scalar h1,h2,r,tail,second;
                m.solvelink=3; option threadsasync=1;
                solve m using lp min x; h1=m.handle;
                k=5; solve m using lp min x; h2=m.handle;
                m.savepoint=4; r=readycollect(h2); r=handlecollect(h2);
                m.savepoint=3; r=readycollect(h1);r=handlecollect(h1);
                x.l=0; execute_loadpoint '%gams.scrdir%m_p2.gdx'; second=x.l;
                x.l=0; execute_loadpoint '%gams.scrdir%m_p.gdx'; tail=x.l;"
            ),
            ..Default::default()
        });
        assert_eq!(
            result["state"]["params"]["tail"]["records"][0][1], 3.,
            "{result}"
        );
        assert_eq!(result["state"]["params"]["second"]["records"][0][1], 5.);
        assert_eq!(result["solves"].as_array().map(Vec::len), Some(2));
    }

    #[test]
    fn recollection_writes_a_new_point_without_a_second_solve() {
        let result = run(&Job {
            source: format!(
                "{PROGRAM} scalar r,restored; m.solvelink=7;
                solve m using lp min x; m.savepoint=4; r=handleCollect(m.handle);
                x.l=0; execute_loadpoint '%gams.scrdir%m_p1.gdx'; restored=x.l;"
            ),
            ..Default::default()
        });
        assert_eq!(
            result["state"]["params"]["restored"]["records"][0][1], 3.,
            "{result}"
        );
        assert_eq!(result["solves"].as_array().map(Vec::len), Some(1));
    }
}
