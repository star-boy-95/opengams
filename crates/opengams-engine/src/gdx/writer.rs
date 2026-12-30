//! Deterministic v7 file layout. Complete validation and serialization
//! happen before the host may replace the destination file.
use super::*;
use crate::error::quoted;
use std::collections::{HashMap, HashSet};
use std::rc::Rc;

fn int(buf: &mut Vec<u8>, n: i32) {
    buf.extend(n.to_le_bytes());
}
fn put(buf: &mut Vec<u8>, s: &str, what: &str) -> FileResult<()> {
    if s.len() > 255 {
        return Err(format!(
            "{what}: longer than 255 bytes: {}",
            quoted(&s.chars().take(80).collect::<String>())
        ));
    }
    buf.push(s.len() as u8);
    buf.extend_from_slice(s.as_bytes());
    Ok(())
}
fn pack(out: &mut Vec<u8>, section: &[u8], compress: bool) {
    if !compress {
        out.extend_from_slice(section);
        return;
    }
    for raw in section.chunks(BLOCK) {
        #[cfg(feature = "native")]
        let encoded = opengams_native::zlib::block(raw);
        #[cfg(not(feature = "native"))]
        let encoded: Option<Vec<u8>> = None;
        let packed = encoded.unwrap_or_else(|| miniz_oxide::deflate::compress_to_vec_zlib(raw, 6));
        let smaller = packed.len() < raw.len();
        let data = if smaller { &packed[..] } else { raw };
        out.push(u8::from(smaller));
        out.extend((data.len() as u16).to_be_bytes());
        out.extend_from_slice(data);
    }
}
#[derive(Default)]
struct Pool<'a> {
    keys: HashMap<&'a str, i32>,
    values: Vec<&'a str>,
}
impl<'a> Pool<'a> {
    fn intern(&mut self, s: &'a str) -> i32 {
        *self.keys.entry(s).or_insert_with(|| {
            self.values.push(s);
            self.values.len() as i32
        })
    }
    fn strings(&self, what: &str) -> FileResult<Vec<u8>> {
        let mut buf = Vec::new();
        int(&mut buf, self.values.len() as i32);
        for s in &self.values {
            put(&mut buf, s, what)?;
        }
        Ok(buf)
    }
}
#[derive(Clone)]
struct Set<'a> {
    id: i32,
    name: &'a str,
    dim: usize,
    members: Option<Rc<HashSet<i32>>>,
}

fn data<'a>(
    s: &'a Symbol,
    labels: &[i32],
    texts: &mut Pool<'a>,
    acronyms: usize,
) -> FileResult<(Vec<u8>, bool)> {
    let what = format!("symbol {}", s.name);
    let dim = s.domain.len();
    let mut bounds = vec![(i32::MAX, 0); dim];
    let mut rows = Vec::with_capacity(s.records.len());
    let mut has_text = false;
    for (key, value) in &s.records {
        if key.len() != dim {
            return Err(format!("{what}: record key does not have {dim} elements"));
        }
        let mut indices = Vec::with_capacity(dim);
        for (d, &k) in key.iter().enumerate() {
            let &n = labels
                .get(k as usize)
                .ok_or_else(|| format!("{what}: invalid label number"))?;
            bounds[d].0 = bounds[d].0.min(n);
            bounds[d].1 = bounds[d].1.max(n);
            indices.push(n);
        }
        let mut fields = [0.; 5];
        match (s.kind, value) {
            (Kind::Set, Value::Text(t)) => {
                has_text |= !t.is_empty();
                fields[0] = f64::from(texts.intern(t) - 1);
            }
            (Kind::Parameter, Value::Number(x)) => fields[0] = *x,
            (Kind::Variable | Kind::Equation, Value::Fields(f)) => fields = *f,
            _ => return Err(format!("{what}: record does not match symbol type")),
        }
        for &v in &fields[..s.kind.width()] {
            if (ACRONYM..f64::INFINITY).contains(&v) {
                let n = (v / ACRONYM).round_ties_even();
                if n < 1. || n > acronyms as f64 || n * ACRONYM != v {
                    return Err(format!(
                        "{what}: {v:?} is in the range GDX reserves for acronyms"
                    ));
                }
            }
        }
        rows.push((indices, fields));
    }
    rows.sort_unstable_by(|a, b| a.0.cmp(&b.0));
    let mut buf = b"\x06_DATA_".to_vec();
    buf.push(dim as u8);
    int(&mut buf, rows.len() as i32);
    for &(lo, up) in &bounds {
        int(&mut buf, lo);
        int(&mut buf, up);
    }
    let mut layout = Layout::new(&bounds).ok_or_else(|| format!("{what}: invalid dimension"))?;
    for (k, v) in rows {
        layout
            .write(&mut buf, &k, &v[..s.kind.width()])
            .ok_or_else(|| format!("{what}: two records differ only in case or trailing blanks"))?;
    }
    buf.push(255);
    Ok((buf, has_text))
}

pub fn encode(dataset: &Dataset, compress: bool) -> FileResult<Vec<u8>> {
    if dataset.symbols.len() > MAX_SYMBOLS || dataset.labels.len() > MAX_LABELS {
        return Err("GDX metadata limit exceeded".into());
    }
    let mut out = byte_order();
    out.extend_from_slice(MAGIC);
    int(&mut out, 7);
    int(&mut out, i32::from(compress));
    put(&mut out, "GDX Library V7 OpenGAMS 0.7.3", "header")?;
    put(&mut out, "OpenGAMS 0.7.3", "header")?;
    let index = out.len();
    out.resize(index + 80, 0);
    let mut texts = Pool::default();
    texts.intern("");
    let mut domains = Pool::default();
    let mut relaxed = Vec::new();
    let mut names = HashSet::new();
    let mut sets = HashMap::<String, Set>::new();
    let mut labels = Pool::default();
    let mut canonical = HashMap::new();
    let mut index_of = Vec::with_capacity(dataset.labels.len());
    for label in &dataset.labels {
        let key = label.trim_end_matches(|c: char| c <= ' ');
        if key.len() > 63 {
            return Err(format!("uels: longer than 63 bytes: {}", quoted(key)));
        }
        if key.chars().any(|c| c < ' ') || key.contains('"') && key.contains('\'') {
            return Err(format!("uels: invalid element label {}", quoted(key)));
        }
        let n = canonical
            .entry(key.to_ascii_lowercase())
            .or_insert_with(|| labels.intern(key));
        index_of.push(*n);
    }
    let mut entries = Vec::new();
    int(&mut entries, dataset.symbols.len() as i32);
    for (i, s) in dataset.symbols.iter().enumerate() {
        let id = i as i32 + 1;
        let what = format!("symbol {}", s.name);
        let name = s.name.to_ascii_lowercase();
        if !identifier(&s.name) {
            return Err(format!("invalid symbol name {}", quoted(&s.name)));
        }
        if !names.insert(name.clone()) {
            return Err(format!("{what}: defined twice"));
        }
        let mut dim = s.domain.len();
        if dim > 20 || dim == 0 && s.kind == Kind::Set {
            return Err(format!("{what}: invalid dimension {dim}"));
        }
        if s.records.len() > MAX_RECORDS {
            return Err(format!("{what}: more than {MAX_RECORDS} records"));
        }
        let mut description = s.description.clone();
        let mut refs = Vec::new();
        let mut position = 0;
        let mut has_text = false;
        let packed = compress && dim > 0 && s.kind != Kind::Alias;
        let user;
        if s.kind == Kind::Alias {
            if !s.records.is_empty() {
                return Err(format!("{what}: an alias has no records"));
            }
            let key = s.alias_of.as_deref().unwrap_or("*");
            let parent = if key == "*" {
                Set {
                    id: 0,
                    name: "*",
                    dim: 1,
                    members: None,
                }
            } else {
                sets.get(&key.to_ascii_lowercase())
                    .cloned()
                    .ok_or_else(|| {
                        format!(
                            "{what}: alias of {}, which is not an earlier set",
                            quoted(key)
                        )
                    })?
            };
            dim = parent.dim;
            user = parent.id;
            if description.is_empty() {
                description = format!("Aliased with {}", parent.name);
            }
            sets.insert(
                name,
                Set {
                    id,
                    name: &s.name,
                    dim,
                    members: parent.members,
                },
            );
        } else {
            user = match s.kind {
                Kind::Set => match s.subtype.as_str() {
                    "" => 0,
                    "singleton" if s.records.len() <= 1 => 1,
                    "singleton" => {
                        return Err(format!("{what}: a singleton set has at most one element"));
                    }
                    _ => {
                        return Err(format!(
                            "{what}: invalid set subtype {}",
                            quoted(&s.subtype)
                        ));
                    }
                },
                Kind::Variable if s.subtype.is_empty() => 5,
                Kind::Variable => {
                    VAR_TYPES
                        .iter()
                        .position(|&k| k == s.subtype)
                        .ok_or_else(|| {
                            format!("{what}: invalid variable type {}", quoted(&s.subtype))
                        })? as i32
                }
                Kind::Equation if s.subtype.is_empty() => 53,
                Kind::Equation => {
                    53 + EQ_TYPES
                        .iter()
                        .position(|&k| k == s.subtype)
                        .ok_or_else(|| {
                            format!("{what}: invalid equation type {}", quoted(&s.subtype))
                        })? as i32
                }
                _ => 0,
            };
            let (block, nonempty) = data(s, &index_of, &mut texts, dataset.acronyms.len())?;
            has_text = nonempty;
            position = out.len() as i64;
            pack(&mut out, &block, packed);
            if s.kind == Kind::Set {
                let members = (dim == 1).then(|| {
                    Rc::new(
                        s.records
                            .iter()
                            .map(|(k, _)| index_of[k[0] as usize])
                            .collect(),
                    )
                });
                sets.insert(
                    name,
                    Set {
                        id,
                        name: &s.name,
                        dim,
                        members,
                    },
                );
            }
            let mut real = true;
            for (d, domain) in s.domain.iter().enumerate() {
                if let Some(set) = sets.get(&domain.to_ascii_lowercase())
                    && set.name == domain
                    && set.dim == 1
                    && set.members.as_ref().is_none_or(|members| {
                        s.records
                            .iter()
                            .all(|(key, _)| members.contains(&index_of[key[d] as usize]))
                    })
                {
                    refs.push(set.id);
                } else {
                    refs.push(0);
                    real &= domain == "*";
                }
            }
            if !real {
                refs.clear();
                int(&mut relaxed, id);
                for name in &s.domain {
                    if name != "*" && !identifier(name) {
                        return Err(format!("{what}: invalid domain name {}", quoted(name)));
                    }
                    int(
                        &mut relaxed,
                        if name == "*" { 0 } else { domains.intern(name) },
                    );
                }
            } else if refs.iter().all(|&n| n == 0) {
                refs.clear();
            }
        }
        put(&mut entries, &s.name, &what)?;
        entries.extend(position.to_le_bytes());
        int(&mut entries, dim as i32);
        entries.push(s.kind as u8);
        int(&mut entries, user);
        int(&mut entries, s.records.len() as i32);
        int(&mut entries, 0);
        entries.push(u8::from(has_text));
        put(
            &mut entries,
            &description,
            &format!("{what}, explanatory text"),
        )?;
        entries.push(u8::from(packed));
        entries.push(u8::from(!refs.is_empty()));
        for nr in refs {
            int(&mut entries, nr);
        }
        int(&mut entries, 0);
    }
    let mut section = |marker: &str, body: &[u8]| -> FileResult<i64> {
        let here = out.len() as i64;
        let mut buf = Vec::new();
        put(&mut buf, marker, "marker")?;
        buf.extend_from_slice(body);
        put(&mut buf, marker, "marker")?;
        pack(&mut out, &buf, compress);
        Ok(here)
    };
    let sym = section("_SYMB_", &entries)?;
    let txt = section("_SETT_", &texts.strings("set text")?)?;
    let uel = section("_UEL_", &labels.strings("uels")?)?;
    let mut names = Vec::new();
    int(&mut names, dataset.acronyms.len() as i32);
    for (n, name) in dataset.acronyms.iter().enumerate() {
        put(&mut names, name, "acronym")?;
        names.push(0);
        int(&mut names, n as i32 + 1);
    }
    let acr = section("_ACRO_", &names)?;
    let mut doms = domains.strings("domain")?;
    put(&mut doms, "_DOMS_", "marker")?;
    doms.extend(relaxed);
    int(&mut doms, -1);
    let dom = section("_DOMS_", &doms)?;
    out[index..index + 4].copy_from_slice(&INDEX.to_le_bytes());
    for (i, pos) in [sym, uel, txt, acr, sym, dom].iter().enumerate() {
        let at = index + 4 + i * 8;
        out[at..at + 8].copy_from_slice(&pos.to_le_bytes());
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;
    fn sample() -> Dataset {
        let mut i = Symbol::new("i", Kind::Set, vec!["*".into()]);
        i.records = vec![
            (vec![0], Value::Text("Bear".into())),
            (vec![1], Value::Text("Bee".into())),
        ];
        let mut alias = Symbol::new("j", Kind::Alias, vec![]);
        alias.alias_of = Some("i".into());
        let mut p = Symbol::new("p", Kind::Parameter, vec!["i".into(), "j".into()]);
        p.records = vec![
            (vec![1, 0], Value::Number(-0.0)),
            (vec![0, 0], Value::Number(12.5)),
        ];
        let mut v = Symbol::new("v", Kind::Variable, vec!["missing".into()]);
        v.records = vec![(
            vec![1],
            Value::Fields([1., SPECIAL[1], SPECIAL[0], SPECIAL[2], 0.5]),
        )];
        let mut e = Symbol::new("e", Kind::Equation, vec![]);
        e.records = vec![(vec![], Value::Fields([2., -1., 0., 5., 1.]))];
        Dataset {
            labels: vec!["Aa".into(), "B".into()],
            symbols: vec![i, alias, p, v, e],
            acronyms: vec![],
        }
    }
    #[test]
    fn both_compressions_with_aliases_and_relaxed_domains() {
        for packed in [false, true] {
            let bytes = encode(&sample(), packed).unwrap();
            let mut reader = Reader::new(Cursor::new(&bytes)).unwrap();
            assert_eq!(reader.producer, "OpenGAMS 0.7.3");
            assert_eq!(reader.labels, ["Aa", "B"]);
            assert_eq!(reader.symbol("J").unwrap().alias_of.as_deref(), Some("i"));
            assert_eq!(reader.symbol("p").unwrap().domain, ["i", "j"]);
            assert_eq!(reader.symbol("V").unwrap().domain, ["missing"]);
            assert_eq!(reader.count("p"), Some(2));
            assert!(
                matches!(reader.load("i",&[]).unwrap().records[0].1,Value::Text(ref t) if t=="Bear")
            );
            let p = reader.load("P", &[]).unwrap();
            assert_eq!(p.records[0].0, [0, 0]);
            assert!(matches!(p.records[1].1,Value::Number(x) if x.is_sign_negative()));
            if let Value::Fields(data) = reader.load("v", &[]).unwrap().records[0].1 {
                assert_eq!(
                    data.map(f64::to_bits),
                    [1., SPECIAL[1], SPECIAL[0], SPECIAL[2], 0.5].map(f64::to_bits)
                );
            } else {
                panic!("missing fields");
            }
            assert_eq!(
                reader.load("e", &[]).unwrap().records[0].0,
                Vec::<u32>::new()
            );
            for n in 0..bytes.len() {
                assert!(Reader::new(Cursor::new(&bytes[..n])).is_err(), "{n}");
            }
        }
    }

    // Produced by OpenGAMS 0.6.4 binary._write with the symbols in sample().
    #[test]
    fn python_v7_interoperability() {
        let bytes = |hex: &str| {
            hex.lines()
                .flat_map(|line| line.as_bytes().as_chunks::<2>().0)
                .map(|pair| u8::from_str_radix(std::str::from_utf8(pair).unwrap(), 16).unwrap())
                .collect::<Vec<_>>()
        };
        let uncompressed = bytes(include_str!("reference.hex"));
        let rust = encode(&sample(), false).unwrap();
        assert_eq!(rust.len(), uncompressed.len());
        for (i, (a, b)) in rust.iter().zip(&uncompressed).enumerate() {
            assert_eq!(a, b, "byte {i}");
        }
        let packed = bytes(include_str!("reference-packed.hex"));
        #[cfg(feature = "native")]
        if opengams_native::zlib::block(b"abc").is_some() {
            assert_eq!(encode(&sample(), true).unwrap(), packed);
        }
        let mut reader = Reader::new(Cursor::new(packed)).unwrap();
        for s in sample().symbols {
            let sym = reader.load(&s.name, &[]).unwrap();
            assert_eq!(sym.records.len(), s.records.len());
        }
    }

    #[test]
    fn validate_before_writing() {
        let mut d = sample();
        d.labels[1] = "aa  ".into();
        assert!(encode(&d, false).unwrap_err().contains("differ only"));
        let mut d = sample();
        d.symbols[0].records[0].0[0] = 42;
        assert!(encode(&d, false).is_err());
        let mut d = sample();
        d.symbols[1].alias_of = Some("later".into());
        assert!(encode(&d, false).is_err());
    }

    #[test]
    fn damaged_data_are_rejected_when_loaded() {
        let mut bytes = encode(&sample(), false).unwrap();
        let data = bytes.windows(6).position(|k| k == b"_DATA_").unwrap();
        bytes[data + 6] = 21;
        let mut reader = Reader::new(Cursor::new(&bytes)).unwrap();
        assert!(reader.load("i", &[]).is_err());
        assert!(reader.load("p", &[]).is_ok());
    }
    #[test]
    fn acronym_indices_are_local() {
        let mut d = sample();
        d.acronyms = vec!["Dry".into()];
        d.symbols[2].records[0].1 = Value::Number(ACRONYM);
        let mut reader = Reader::new(Cursor::new(encode(&d, true).unwrap())).unwrap();
        assert!(reader.load("p", &[]).is_err());
        let p = reader.load("p", &["wet".into(), "dry".into()]).unwrap();
        assert!(matches!(p.records[1].1,Value::Number(v) if v==2.*ACRONYM));
    }
}
