//! Resolve function aliases during parsing. The declaration leaves no
//! library handle to consult when an expression is evaluated.
use super::{Diagnostic, Parser, Result, Statement, quoted};

impl Parser<'_> {
    pub(super) fn function_declarations(&mut self) -> Result<Statement> {
        let line = self.next().line;
        while !self.end() && !self.at(";") && !self.keyword() {
            if self.take(",") {
                continue;
            }
            let alias = self.declare_name()?;
            self.description()?;
            self.expect("/")?;
            let library = self.name()?;
            self.expect(".")?;
            let function = self.name()?;
            self.expect("/")?;
            if !self
                .source
                .libraries
                .contains(&library.text.to_ascii_lowercase())
            {
                return Err(library.error(format!(
                    "Function library {} is not known ($funcLibIn)",
                    quoted(&library.text)
                )));
            }
            let name = function.text.to_ascii_lowercase();
            if !matches!(name.as_str(), "pdfnormal" | "cdfnormal" | "icdfnormal") {
                return Err(Diagnostic::new(
                    "NotSupportedError",
                    function.line,
                    0,
                    format!(
                        "Function {} of the library stodclib is not supported",
                        quoted(&function.text)
                    ),
                ));
            }
            self.program.names.remove(&alias);
            self.functions.insert(alias, format!("stodclib.{name}"));
        }
        self.take(";");
        Ok(Statement::Functions(line))
    }
}

#[cfg(test)]
mod tests {
    use crate::{Job, run};
    use serde_json::json;
    fn execute(source: &str) -> serde_json::Value {
        run(&Job {
            source: source.into(),
            options: Default::default(),
        })
    }
    #[test]
    #[cfg(all(feature = "native", unix))]
    fn normal_functions_bind_case_insensitively_in_a_list() {
        let v = execute(
            "$funcLibIn s StoDcLib\nFunctions pdf / S.pdfNormal /,\n dist 'probability' / s.cdfNormal / inv /s.icdfNormal/;\n Scalars a,b,c; a=PDF(1,1,0.1); b=dist(1.2,1,0.1); c=inv(b,1,0.1);",
        );
        for (name, expected) in [
            ("a", 3.989422804014327),
            ("b", 0.9772498680518207),
            ("c", 1.1999999999999997),
        ] {
            assert_eq!(
                v["state"]["params"][name]["records"][0][1],
                json!(expected),
                "{v}"
            );
        }
    }

    #[test]
    fn function_keywords_are_ordinary_data_names_elsewhere() {
        let v = execute(
            "set i /a/, function /b/; parameters p(i)\n functions(i) /a 1/; functions(i)=2;",
        );
        assert_eq!(
            v["state"]["params"]["functions"]["records"][0][1],
            json!(2.),
            "{v}"
        );
    }

    #[test]
    fn refusals_preserve_the_offending_line_and_kind() {
        for (source, kind, line, fragment) in [
            ("$funcLibIn s", "LexError", 1, "internal and an external"),
            (
                "$funcLibIn s other",
                "NotSupportedError",
                1,
                "library 'other'",
            ),
            ("function f / s.pdfNormal /;", "ParseError", 1, "not known"),
            (
                "$funcLibIn s stodclib\nfunction f / s.pdfOther /;",
                "NotSupportedError",
                2,
                "'pdfOther'",
            ),
            (
                "$funcLibIn s stodclib\nfunction f / s.pdfNormal /; scalar a;\na=f(0,1,-1);",
                "EvaluationError",
                3,
                "sigma must be non-negative",
            ),
            (
                "$funcLibIn s stodclib\nfunction f / s.cdfNormal /; scalar a;\na=f(0,1,0);",
                "EvaluationError",
                3,
                "sigma is zero",
            ),
            (
                "$funcLibIn s stodclib\nfunction f / s.icdfNormal /; scalar a;\na=f(1,0,1);",
                "EvaluationError",
                3,
                "p must be in the range",
            ),
            (
                "$funcLibIn s stodclib\nfunction f / s.pdfNormal /; scalar a;\na=f(0,1);",
                "EvaluationError",
                3,
                "expects 3 argument",
            ),
        ] {
            let v = execute(source);
            assert_eq!(v["error"]["kind"], kind, "{source} {v}");
            assert_eq!(v["error"]["line"], line, "{source} {v}");
            assert!(
                v["error"]["message"].as_str().unwrap().contains(fragment),
                "{source} {v}"
            );
        }
    }
    #[test]
    fn quantiles_cover_central_and_both_tail_approximations() {
        let v = execute(
            "$funcLibIn d stodclib\nfunction q / d.icdfnormal /; scalar a,b,c,d,e; a=q(0.25,0,1); b=q(0.01,0,1); c=q(1e-200,0,1); d=q(1e-8,0,1); e=q(0.5,2,0);",
        );
        for (name, expected) in [
            ("a", -0.6744897501960817),
            ("b", -2.3263478740408408),
            ("c", -30.205594179579634),
            ("d", -5.61200124417479),
            ("e", 2.),
        ] {
            assert_eq!(
                v["state"]["params"][name]["records"][0][1],
                json!(expected),
                "{v}"
            );
        }
    }
}
