//! Match a flat record key to its declared sets. A tuple-valued set
//! consumes several labels. Assignments and equation blocks resolve
//! their columns once, while an individual read checks in one pass.
use super::{Diagnostic, Label, Mode, Result, Runtime, quoted};

enum Violation<'a> {
    Missing(&'a str),
    Outside(&'a str, &'a [Label]),
    Short,
}

impl Violation<'_> {
    fn diagnostic(&self, rt: &Runtime<'_>, name: &str, line: usize) -> Diagnostic {
        match self {
            Self::Missing(d) => {
                Diagnostic::eval(line, format!("Unknown domain set '{d}' for '{name}'"))
            }
            Self::Short => Diagnostic::gap(line, format!("inconsistent dimension of '{name}'")),
            Self::Outside(d, part) => {
                let label = quoted(&rt.labels.key(part).join("."));
                Diagnostic::eval(
                    line,
                    format!("Domain violation for '{name}': {label} is not a member of set '{d}'"),
                )
            }
        }
    }
}

impl Runtime<'_> {
    /// Return the width along with successful membership. If a column is
    /// invalid, the caller can still give an arity error priority.
    fn checked_width<'a>(
        &self,
        domain: &'a [String],
        key: &'a [Label],
        line: usize,
    ) -> std::result::Result<usize, Violation<'a>> {
        if domain.is_empty() {
            return Ok(0);
        }
        if self.source.modes(line).has(Mode::Uni) {
            return Ok(self.dimension(domain));
        }
        let mut start = 0;
        for d in domain {
            let root = self.root(d);
            if root == "*" {
                start += 1;
                continue;
            }
            let set = self.sets.get(root).ok_or(Violation::Missing(d))?;
            let end = start + set.dim.max(1);
            let part = key.get(start..end).ok_or(Violation::Short)?;
            if !set.contains(part) {
                return Err(Violation::Outside(d, part));
            }
            start = end;
        }
        Ok(start)
    }

    /// A projection drops a record outside a set but still reports an
    /// unknown domain or an inconsistent tuple dimension.
    pub(crate) fn projection_member(
        &self,
        name: &str,
        domain: &[String],
        key: &[Label],
        line: usize,
    ) -> Result<bool> {
        match self.checked_width(domain, key, line) {
            Ok(_) => Ok(true),
            Err(Violation::Outside(..)) => Ok(false),
            Err(why) => Err(why.diagnostic(self, name, line)),
        }
    }

    /// Resolve a target domain once for all rows of an assignment or
    /// equation. Its sets cannot change before the staged writes commit.
    /// Resolve errors only on a visited key, in the ordinary check order.
    pub(crate) fn key_check<'a>(
        &'a self,
        name: &'a str,
        domain: &'a [String],
        line: usize,
        declared: bool,
    ) -> impl Fn(&[Label]) -> Result<()> + 'a {
        let mut width = 0;
        let mut checks = Vec::new();
        let uni = self.source.modes(line).has(Mode::Uni);
        let resolved = domain.iter().all(|d| {
            let root = self.root(d);
            if root == "*" {
                width += 1;
                return true;
            }
            let Some(set) = self.sets.get(root) else {
                return false;
            };
            let end = width + set.dim.max(1);
            if !uni {
                checks.push((width..end, set));
            }
            width = end;
            true
        });
        move |key| {
            if resolved
                && key.len() == width
                && checks
                    .iter()
                    .all(|(range, set)| set.contains(&key[range.clone()]))
            {
                Ok(())
            } else {
                self.validate_key(name, domain, key, line, declared)
            }
        }
    }

    pub fn validate_key(
        &self,
        name: &str,
        domain: &[String],
        key: &[Label],
        line: usize,
        declared: bool,
    ) -> Result<()> {
        let checked = self.checked_width(domain, key, line);
        let expected = checked
            .as_ref()
            .copied()
            .unwrap_or_else(|_| self.dimension(domain));
        if key.len() != expected {
            let found = key.len();
            let message = if declared {
                let hint = if expected == 0 {
                    ", since it is a scalar".into()
                } else {
                    format!(". It is declared as {name}({})", domain.join(","))
                };
                format!(
                    "Index arity mismatch for '{name}': expected {expected}, got {found} (GAMS error 148){hint}"
                )
            } else if domain.is_empty() {
                format!("Index arity mismatch for scalar '{name}': expected 0, got {found}")
            } else {
                format!("Index arity mismatch for '{name}': expected {expected}, got {found}")
            };
            return Err(Diagnostic::eval(line, message));
        }
        checked
            .map(|_| ())
            .map_err(|why| why.diagnostic(self, name, line))
    }
}

#[cfg(test)]
mod tests {
    use crate::Job;

    #[test]
    fn arity_precedes_a_bad_member_and_projection_skips_only_missing_keys() {
        let job = Job {
            source: "set i /a,b/, j /c,d/, arc(i,j) /a.c/;".into(),
            ..Default::default()
        };
        let source = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&source).unwrap();
        let mut rt = crate::runtime::Runtime::new(&program, &source, &job.options);
        rt.install_declarations().unwrap();
        let domain = ["arc".into(), "i".into()];
        let check = rt.key_check("p", &domain, 1, true);
        assert!(check(&[0, 2, 1]).is_ok());
        assert!(
            check(&[1, 2])
                .unwrap_err()
                .message
                .contains("expected 3, got 2")
        );
        assert!(
            check(&[1, 2, 3])
                .unwrap_err()
                .message
                .contains("member of set 'arc'")
        );
        assert!(!rt.projection_member("p", &domain, &[1, 2, 3], 1).unwrap());
        assert!(rt.projection_member("p", &domain, &[0, 2, 0], 1).unwrap());
        assert!(rt.projection_member("p", &domain, &[0], 1).is_err());
        assert!(
            rt.projection_member("p", &["unknown".into()], &[0], 1)
                .is_err()
        );
    }

    #[test]
    fn prepared_membership_preserves_tuple_width_aliases_and_first_errors() {
        let job = Job {
            source: "set i /a,b/,j /c,d/, arc(i,j) /a.c/;\nalias(i,k);\n$onUni\nscalar n;".into(),
            ..Default::default()
        };
        let source = crate::source::preprocess(&job).unwrap();
        let program = crate::parser::parse(&source).unwrap();
        let mut rt = crate::runtime::Runtime::new(&program, &source, &job.options);
        rt.install_declarations().unwrap();
        let last = source.text.lines().count();
        assert!(source.modes(last).has(crate::source::Mode::Uni));
        for line in [1, last] {
            for names in [
                vec!["arc", "*", "k"],
                vec!["k", "j", "*", "k"],
                vec!["i", "unknown"],
            ] {
                let domain: Vec<String> = names.into_iter().map(String::from).collect();
                let check = rt.key_check("p", &domain, line, true);
                for key in [
                    vec![],
                    vec![0, 2],
                    vec![3, 0],
                    vec![0, 2, 1, 1],
                    vec![1, 2, 3, 0],
                    vec![0, 2, 1, 3],
                    vec![0, 2, 1, 3, 2],
                ] {
                    let original = rt.validate_key("p", &domain, &key, line, true);
                    assert_eq!(
                        check(&key).map_err(|e| e.message),
                        original.map_err(|e| e.message),
                        "{domain:?} {line} {key:?}"
                    );
                }
            }
        }
    }
}
