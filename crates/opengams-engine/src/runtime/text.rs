//! Text-valued references used by display and put.
use super::{Env, Runtime};
use crate::ast::{Label, Reference};
use crate::error::{Diagnostic, Result};

pub(super) fn label(s: &str) -> String {
    if s.contains('\'') && !s.contains('"') {
        format!("\"{s}\"")
    } else {
        format!("'{}'", s.replace('\'', "''"))
    }
}

impl Runtime<'_> {
    pub(crate) fn symbol_text(&self, name: &str) -> Option<&str> {
        self.sets
            .get(self.root(name))
            .map(|s| s.description.as_str())
            .or_else(|| self.params.get(name).map(|p| p.description.as_str()))
            .or_else(|| self.field(name).map(|f| f.description.as_str()))
            .or_else(|| self.models.list.get(name).map(|m| m.description.as_str()))
    }

    pub(super) fn label_spellings(&self, key: &[Label]) -> Vec<&str> {
        key.iter()
            .map(|&n| self.labels.spelling[n as usize].as_str())
            .collect()
    }

    pub(crate) fn text_value(
        &self,
        reference: &Reference,
        env: &Env,
        fill: usize,
    ) -> Result<Option<String>> {
        let Reference {
            name,
            attr,
            args,
            line,
        } = reference;
        let line = *line;
        let value = match attr.as_str() {
            _ if name == "system" && !attr.is_empty() => self.system_text(attr, line)?,
            "ts" => self
                .symbol_text(name)
                .ok_or_else(|| Diagnostic::eval(line, format!("Undeclared symbol '{name}'")))?
                .to_owned(),
            "tl" | "te" => {
                let Some(set) = self.set(name) else {
                    return Err(Diagnostic::eval(
                        line,
                        format!("{name}.{attr}: '{name}' is not a set"),
                    ));
                };
                let key = if args.is_empty() {
                    self.bound(reference, env)
                        .map_err(|_| {
                            Diagnostic::eval(
                                line,
                                format!(
                                    "{name}.{attr}: index '{name}' is not currently controlled"
                                ),
                            )
                        })?
                        .cloned()
                } else {
                    self.key(args, env)?
                };
                let Some(key) = key else {
                    return Ok(Some(String::new()));
                };
                let text = set.elements.get(&key);
                if attr == "tl" {
                    self.label_spellings(&key).join(".")
                } else if fill == 0
                    || fill < 3 && text.is_some_and(|s| !s.is_empty())
                    || fill == 1 && !args.is_empty() && text.is_none()
                {
                    text.cloned().unwrap_or_default()
                } else if fill <= 3 {
                    self.label_spellings(&key).join(".")
                } else {
                    let values = self.label_spellings(&key);
                    if args.is_empty() {
                        label(&values.join("."))
                    } else {
                        values
                            .into_iter()
                            .map(label)
                            .collect::<Vec<_>>()
                            .join(match fill {
                                4 => ",",
                                5 => ".",
                                _ => " ",
                            })
                    }
                }
            }
            _ => return Ok(None),
        };
        Ok(Some(value))
    }

    fn system_text(&self, attr: &str, line: usize) -> Result<String> {
        let filename = self.options.filename.as_deref().unwrap_or_default();
        let text = match attr {
            "title" => &self.source.title,
            "tab" => "\t",
            "ifile" => filename,
            "fn" => {
                // Remove only the final extension, keeping directories and leading dots.
                let base = filename
                    .rsplit(std::path::is_separator)
                    .next()
                    .unwrap_or_default();
                if let Some((stem, ext)) = base.rsplit_once('.')
                    && stem.contains(|c| c != '.')
                {
                    &filename[..filename.len() - ext.len() - 1]
                } else {
                    filename
                }
            }
            "rdate" | "rfile" | "sfile" => "",
            "date" | "time" => {
                return local_time(attr).ok_or_else(|| {
                    Diagnostic::gap(line, format!("local time unavailable for system.{attr}"))
                });
            }
            _ => {
                return Err(Diagnostic::eval(
                    line,
                    format!("system.{attr} is not supported"),
                ));
            }
        };
        Ok(text.to_owned())
    }
}

#[cfg(any(
    not(feature = "native"),
    all(target_family = "wasm", not(target_os = "wasi"))
))]
fn local_time(_: &str) -> Option<String> {
    None
}

#[cfg(all(
    feature = "native",
    any(not(target_family = "wasm"), target_os = "wasi")
))]
fn local_time(attr: &str) -> Option<String> {
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .ok()?
        .as_secs();
    let offset = opengams_native::clock::utc_offset(now)? as i64;
    let local = i64::try_from(now).ok()?.checked_add(offset)?;
    if attr == "time" {
        let s = local.rem_euclid(86400);
        Some(format!("{:02}:{:02}:{:02}", s / 3600, s / 60 % 60, s % 60))
    } else {
        Some(local_date(local.div_euclid(86400)))
    }
}

#[cfg(any(
    all(
        feature = "native",
        any(not(target_family = "wasm"), target_os = "wasi")
    ),
    test
))]
fn local_date(days: i64) -> String {
    // The Gregorian calendar repeats every 400 years (146097 days).
    let mut day = days.rem_euclid(146097);
    let mut year = 1970;
    let february = loop {
        let leap = year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
        let length = if leap { 366 } else { 365 };
        if day < length {
            break if leap { 29 } else { 28 };
        }
        year += 1;
        day -= length;
    };
    let mut month = 1;
    for length in [31, february, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31] {
        if day < length {
            break;
        }
        month += 1;
        day -= length;
    }
    format!("{month:02}/{:02}/{:02}", day + 1, year % 100)
}

#[cfg(test)]
mod tests {
    use super::local_date;
    use crate::{Job, run};
    #[test]
    fn local_calendar() {
        assert_eq!(local_date(-1), "12/31/69");
        assert_eq!(local_date(0), "01/01/70");
        assert_eq!(local_date(11016), "02/29/00");
        assert_eq!(local_date(47541), "03/01/00");
        assert_eq!(local_date(146097), "01/01/70");
    }

    #[test]
    fn source_text() {
        for (filename, stem) in [
            ("dir.v1/File.gms", "dir.v1/File"),
            (".hidden", ".hidden"),
            ("a.b/.a.z", "a.b/.a"),
        ] {
            let mut job = Job {
                source: "$title Step 1\ndisplay system.title,system.fn,system.ifile,system.tab;"
                    .into(),
                ..Job::default()
            };
            job.options.filename = Some(filename.into());
            let v = run(&job);
            let d = &v["state"]["displays"];
            assert_eq!(d[0]["data"], "Step 1", "{v}");
            assert_eq!(d[1]["data"], stem);
            assert_eq!(d[2]["data"], filename);
            assert_eq!(d[3]["data"], "\t");
        }
    }
}
