//! OGDX 1.x. File-local keys use the same zero-based label indices as a
//! binary GDX. Acronyms are resolved only when a symbol is selected.
mod json;
mod read;
mod write;

use super::{ACRONYM, FileResult, Symbol, Value};
use crate::arithmetic::{EPS, INF, NA, UNDF, repr};
use crate::error::quoted;
use json::Json;
pub(super) use read::decode;

fn special(s: &str) -> Option<f64> {
    Some(match s.to_ascii_uppercase().as_str() {
        "NA" => NA,
        "UNDF" => UNDF,
        "EPS" => EPS,
        "INF" | "+INF" => INF,
        "-INF" => -INF,
        _ => return None,
    })
}

fn numeric(val: &Json, place: &str, names: &[String]) -> FileResult<f64> {
    let fail = || {
        let text = match val {
            Json::Bool(_) => val.show(),
            Json::Text(text) => quoted(&text.chars().take(80).collect::<String>()),
            _ => quoted(&val.show().chars().take(80).collect::<String>()),
        };
        format!("{place}: invalid non-numeric OGDX value: {text}")
    };
    let raw = match val {
        Json::Null => return Ok(NA),
        Json::Text(s) => {
            let s = s.trim();
            if let Some(value) = special(s) {
                return Ok(value);
            }
            if let Some(n) = names.iter().position(|v| v.eq_ignore_ascii_case(s)) {
                return Ok((n + 1) as f64 * ACRONYM);
            }
            s
        }
        Json::Number(s) => s.as_str(),
        _ => return Err(fail()),
    };
    let value = raw.parse::<f64>().map_err(|_| fail())?;
    if value.is_nan() {
        return Err(format!("{place}: invalid NaN OGDX value: {}", val.show()));
    }
    if value.is_infinite() && !raw.to_ascii_uppercase().contains("INF") {
        if matches!(val, Json::Number(_)) && !raw.contains(['.', 'e', 'E']) {
            return Err(fail());
        }
        return Err(format!(
            "{place}: number too large (infinity is written as \"+INF\")"
        ));
    }
    // A numeric -0.0 in the file denotes ordinary zero. Only the string
    // "EPS" may produce a negative zero in the execution context.
    Ok(value + 0.)
}

pub(super) fn adopt(symbol: &mut Symbol, names: &[String], declared: &[String]) -> FileResult<()> {
    let convert = |v: &mut f64| -> FileResult<()> {
        if !(ACRONYM..INF).contains(v) {
            return Ok(());
        }
        let index = (*v / ACRONYM).round_ties_even() as usize;
        let expected = (index as f64) * ACRONYM;
        let old = names.is_empty();
        let fail = |mut why: String| {
            if old {
                why.push_str(&format!("; it stands for {}, and OGDX files of OpenGAMS 0.4.1 and older do not tell acronyms from numbers of 1e301 and more",repr(*v)));
            }
            why
        };
        if (*v - expected).abs() > 1e-9 * expected.max(*v) {
            return Err(fail(format!("impossible value {}", repr(*v))));
        }
        let source = if old { declared } else { names };
        let name = source
            .get(index.saturating_sub(1))
            .cloned()
            .unwrap_or_else(|| format!("number {index}"));
        let Some(n) = declared.iter().position(|s| s.eq_ignore_ascii_case(&name)) else {
            return Err(fail(format!(
                "acronym {name} is not declared by the reading program"
            )));
        };
        *v = ACRONYM * (n + 1) as f64;
        Ok(())
    };
    for (_, v) in &mut symbol.records {
        match v {
            Value::Text(_) => (),
            Value::Number(x) => convert(x)?,
            Value::Fields(v) => v.iter_mut().try_for_each(convert)?,
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn old_null_and_negative_zero() {
        for (raw, x) in [
            ("null", NA),
            ("-0.0", 0.),
            ("\"EPS\"", EPS),
            ("\"UNDF\"", UNDF),
            ("Infinity", INF),
        ] {
            let v = numeric(&json::parse(raw).unwrap(), "", &[]).unwrap();
            assert_eq!(v.to_bits(), x.to_bits());
        }
        assert!(numeric(&json::parse("1e999").unwrap(), "", &[]).is_err());
    }
    #[test]
    fn reorder_file_acronyms_only_on_load() {
        let mut sym = Symbol::new("x", crate::gdx::Kind::Parameter, vec![]);
        sym.records.push((vec![], Value::Number(ACRONYM)));
        adopt(&mut sym, &["red".into()], &["blue".into(), "red".into()]).unwrap();
        assert!(matches!(sym.records[0].1,Value::Number(x) if x==2.0*ACRONYM));
    }
}
