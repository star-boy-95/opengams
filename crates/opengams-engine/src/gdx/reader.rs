//! Bounded lazy v7 reader. The index delimits each section independently.
//! Neither record counts nor lengths taken from a file reserve memory.
use super::*;
use crate::error::quoted;
use std::collections::{HashMap, HashSet};
use std::io::{Read, Seek, SeekFrom};

const MAX_META: usize = 1 << 28;
const MAX_DATA: usize = 1 << 30;
fn bad(msg: impl std::fmt::Display) -> String {
    format!("corrupt or truncated GDX file ({msg})")
}
fn decode(raw: &[u8]) -> String {
    if let Ok(s) = std::str::from_utf8(raw) {
        return s.to_owned();
    }
    const HIGH: &[char; 32] = &[
        '€', '�', '‚', 'ƒ', '„', '…', '†', '‡', 'ˆ', '‰', 'Š', '‹', 'Œ', '�', 'Ž', '�', '�', '‘',
        '’', '“', '”', '•', '–', '—', '˜', '™', 'š', '›', 'œ', '�', 'ž', 'Ÿ',
    ];
    let latin = raw.iter().any(|b| matches!(b, 129 | 141 | 143 | 144 | 157));
    raw.iter()
        .map(|&b| {
            if !latin && (128..160).contains(&b) {
                HIGH[usize::from(b - 128)]
            } else {
                char::from(b)
            }
        })
        .collect()
}
struct Bytes<'a>(&'a [u8]);
impl Bytes<'_> {
    fn next<const N: usize>(&mut self) -> FileResult<[u8; N]> {
        take(&mut self.0).ok_or_else(|| bad("unexpected end of section"))
    }
    fn byte(&mut self) -> FileResult<u8> {
        Ok(self.next::<1>()?[0])
    }
    fn int(&mut self) -> FileResult<i32> {
        Ok(i32::from_le_bytes(self.next()?))
    }
    fn offset(&mut self) -> FileResult<u64> {
        Ok(u64::from_le_bytes(self.next()?))
    }
    fn count(&mut self, max: usize) -> FileResult<usize> {
        let n = self.int()?;
        if n < 0 || n as usize > max {
            return Err(bad(format!("impossible count {n}")));
        }
        Ok(n as usize)
    }
    fn text(&mut self) -> FileResult<String> {
        let n = usize::from(self.byte()?);
        let (raw, rest) = self
            .0
            .split_at_checked(n)
            .ok_or_else(|| bad("truncated string"))?;
        self.0 = rest;
        Ok(decode(raw))
    }
    fn strings(&mut self, max: usize) -> FileResult<Vec<String>> {
        let n = self.count(max)?;
        if n > self.0.len() {
            return Err(bad("truncated string table"));
        }
        let mut out = Vec::new();
        for _ in 0..n {
            out.push(self.text()?);
        }
        Ok(out)
    }
    fn mark(&mut self, expected: &str) -> FileResult<()> {
        if self.text()? == expected {
            Ok(())
        } else {
            Err(bad(format!("section marker {expected} not found")))
        }
    }
}

struct Sections<R> {
    stream: R,
    offsets: Vec<u64>,
    packed: bool,
}
impl<R: Read + Seek> Sections<R> {
    fn region(&mut self, start: u64, packed: bool, budget: usize) -> FileResult<Vec<u8>> {
        let i = self.offsets.partition_point(|&v| v <= start);
        let end = *self
            .offsets
            .get(i)
            .ok_or_else(|| bad("section offset outside the file"))?;
        self.stream.seek(SeekFrom::Start(start)).map_err(bad)?;
        let n = end - start;
        let mut buf = Vec::new();
        if !packed {
            self.stream
                .by_ref()
                .take(n.min(budget as u64))
                .read_to_end(&mut buf)
                .map_err(bad)?;
            return Ok(buf);
        }
        let mut left = n;
        let mut chunk = vec![0u8; 65535];
        while left >= 3 && buf.len() < budget {
            let mut header = [0; 3];
            self.stream.read_exact(&mut header).map_err(bad)?;
            let len = usize::from(u16::from_be_bytes([header[1], header[2]]));
            if header[0] > 1 || left < 3 + len as u64 {
                break;
            }
            left -= 3 + len as u64;
            let block = &mut chunk[..len];
            self.stream.read_exact(block).map_err(bad)?;
            let raw;
            let data = if header[0] == 1 {
                match miniz_oxide::inflate::decompress_to_vec_zlib_with_limit(block, BLOCK + 1) {
                    Ok(bytes) => {
                        raw = bytes;
                        raw.as_slice()
                    }
                    Err(e) if e.output.len() > BLOCK => {
                        return Err(bad("compressed block is larger than the format allows"));
                    }
                    Err(_) => break,
                }
            } else {
                block
            };
            if data.len() > BLOCK {
                return Err(bad("compressed block is larger than the format allows"));
            }
            buf.extend_from_slice(data);
        }
        Ok(buf)
    }
    fn section(&mut self, start: u64) -> FileResult<Vec<u8>> {
        self.region(start, self.packed, MAX_META)
    }
}

#[derive(Clone, Copy)]
struct Info {
    offset: u64,
    count: usize,
    packed: bool,
}
pub struct Reader<R> {
    file: Sections<R>,
    json: Option<Vec<String>>,
    pub(crate) record_path: String,
    pub producer: String,
    pub labels: Vec<String>,
    pub symbols: Vec<Symbol>,
    pub acronyms: HashMap<i32, String>,
    texts: Vec<String>,
    lookup: HashMap<String, usize>,
    info: Vec<Info>,
    clashes: Option<bool>,
}
impl<R: Read + Seek> Reader<R> {
    /// The extension controls output only. A JSON file may have a .gdx
    /// suffix, so use the same signature probe for both loading phases.
    pub fn open(mut stream: R, filename: &str) -> FileResult<Self> {
        let mut probe = [0u8; 64];
        let n = stream.read(&mut probe).map_err(|why| why.to_string())?;
        stream.rewind().map_err(|why| why.to_string())?;
        if probe[..n].starts_with(&[2]) {
            let mut reader = Self::new(stream)?;
            reader.record_path = filename.into();
            return Ok(reader);
        }
        if !String::from_utf8_lossy(&probe[..n])
            .trim_start_matches('\u{feff}')
            .trim_start()
            .starts_with('{')
        {
            return Err(format!("{filename} is neither a GDX nor an OGDX JSON file"));
        }
        let Dataset {
            symbols,
            labels,
            acronyms,
        } = ogdx::decode(&mut stream).map_err(|why| format!("OGDX file {filename}: {why}"))?;
        let lookup = symbols
            .iter()
            .enumerate()
            .map(|(i, s)| (s.name.clone(), i))
            .collect();
        let info = symbols
            .iter()
            .map(|s| Info {
                offset: 0,
                count: s.records.len(),
                packed: false,
            })
            .collect();
        Ok(Self {
            file: Sections {
                stream,
                offsets: Vec::new(),
                packed: false,
            },
            json: Some(acronyms),
            record_path: filename.into(),
            producer: String::new(),
            labels,
            symbols,
            info,
            lookup,
            acronyms: HashMap::new(),
            texts: vec![],
            clashes: None,
        })
    }
    pub fn new(mut stream: R) -> FileResult<Self> {
        let size = stream.seek(SeekFrom::End(0)).map_err(bad)?;
        stream.rewind().map_err(bad)?;
        let mut header = Vec::new();
        stream
            .by_ref()
            .take(1024)
            .read_to_end(&mut header)
            .map_err(bad)?;
        let order = byte_order();
        let magic = order.len() + MAGIC.len();
        if header.first() != order.first()
            || !header
                .get(order.len()..magic)
                .is_some_and(|v| v.eq_ignore_ascii_case(MAGIC))
        {
            return Err("not a GDX file".into());
        }
        if !header.starts_with(&order) {
            return Err("unsupported byte order or number format (only little-endian IEEE)".into());
        }
        let mut cur = Bytes(&header[magic..]);
        let version = cur.int()?;
        if version != 7 {
            return Err(format!(
                "GDX version {version} is not supported (only version 7)"
            ));
        }
        let packed = cur.int()? > 0;
        cur.text()?;
        let producer = cur.text()?;
        if cur.int()? != INDEX {
            return Err(bad("section index not found"));
        }
        let [sym, uel, txt, acr, end, dom] = [
            cur.offset()?,
            cur.offset()?,
            cur.offset()?,
            cur.offset()?,
            cur.offset()?,
            cur.offset()?,
        ];
        if [sym, uel, txt, acr].iter().any(|&v| v == 0 || v >= size) || dom >= size || end > size {
            return Err(bad("section offset outside the file"));
        }
        let mut offsets = vec![sym, uel, txt, acr, end, dom, size];
        offsets.sort_unstable();
        let mut file = Sections {
            stream,
            offsets,
            packed,
        };
        let mut symbols: Vec<Symbol> = Vec::new();
        let mut info = Vec::new();
        let mut lookup = HashMap::new();
        let mut domains = Vec::new();
        let buf = file.section(sym)?;
        let mut cur = Bytes(&buf);
        cur.mark("_SYMB_")?;
        let count = cur.count(MAX_SYMBOLS)?;
        for n in 0..count {
            let name = cur.text()?;
            let offset = cur.offset()?;
            let dimension = cur.int()?;
            let code = cur.byte()?;
            let user = cur.int()?;
            let records = cur.int()?;
            cur.int()?;
            cur.byte()?;
            let description = cur.text()?;
            let packed = cur.byte()? != 0;
            if !identifier(&name)
                || !(0..=20).contains(&dimension)
                || code == 0 && dimension == 0
                || code > 4
                || records < 0
                || records as usize > MAX_RECORDS
            {
                return Err(bad(format!("bad symbol table entry {}", quoted(&name))));
            }
            let dim = dimension as usize;
            let mut domain = Vec::new();
            if cur.byte()? != 0 {
                for _ in 0..dim {
                    domain.push(cur.int()?);
                }
            }
            domains.push(domain);
            for _ in 0..cur.count(i32::MAX as usize)? {
                cur.text()?;
            }
            let kind = [
                Kind::Set,
                Kind::Parameter,
                Kind::Variable,
                Kind::Equation,
                Kind::Alias,
            ][code as usize];
            let subtype = match kind {
                Kind::Set => ["", "singleton"].get(user as usize).copied(),
                Kind::Variable => VAR_TYPES.get(user as usize).copied(),
                Kind::Equation if user == 0 => Some("e"),
                Kind::Equation => user
                    .checked_sub(53)
                    .and_then(|i| EQ_TYPES.get(i as usize))
                    .copied(),
                _ => Some(""),
            }
            .ok_or_else(|| bad(format!("symbol {name} has the unknown type {user}")))?;
            let mut symbol = Symbol::new(name, kind, vec!["*".into(); dim]);
            symbol.description = description;
            symbol.subtype = subtype.into();
            if kind == Kind::Alias {
                symbol.alias_of = Some(if user == 0 {
                    "*".into()
                } else {
                    let other = user
                        .checked_sub(1)
                        .and_then(|i| symbols.get(i as usize))
                        .filter(|s| matches!(s.kind, Kind::Set | Kind::Alias))
                        .ok_or_else(|| {
                            bad(format!(
                                "alias {} does not name an earlier set",
                                quoted(&symbol.name)
                            ))
                        })?;
                    other.name.clone()
                });
            } else if offset == 0 || offset >= size {
                return Err(bad(format!(
                    "data of symbol {} is outside the file",
                    quoted(&symbol.name)
                )));
            } else {
                file.offsets.push(offset);
            }
            if lookup.insert(symbol.name.to_ascii_lowercase(), n).is_some() {
                return Err(bad("duplicate symbol name"));
            }
            symbols.push(symbol);
            info.push(Info {
                offset,
                count: if kind == Kind::Alias {
                    0
                } else {
                    records as usize
                },
                packed,
            });
        }
        cur.mark("_SYMB_")?;
        drop(buf);
        file.offsets.sort_unstable();
        file.offsets.dedup();
        let mut strings = |start, marker: &str| -> FileResult<Vec<String>> {
            let buf = file.section(start)?;
            let mut c = Bytes(&buf);
            c.mark(marker)?;
            let values = c.strings(MAX_LABELS)?;
            c.mark(marker)?;
            Ok(values)
        };
        let texts = strings(txt, "_SETT_")?;
        let labels = strings(uel, "_UEL_")?;
        let mut acronyms = HashMap::new();
        let buf = file.section(acr)?;
        let mut c = Bytes(&buf);
        c.mark("_ACRO_")?;
        for _ in 0..c.count(MAX_SYMBOLS)? {
            let name = c.text()?;
            c.text()?;
            acronyms.insert(c.int()?, name);
        }
        c.mark("_ACRO_")?;
        for (i, refs) in domains.iter().enumerate() {
            for (d, &n) in refs.iter().enumerate() {
                if n == 0 {
                    continue;
                }
                let name = n
                    .checked_sub(1)
                    .and_then(|n| symbols.get(n as usize))
                    .filter(|s| matches!(s.kind, Kind::Set | Kind::Alias))
                    .ok_or_else(|| {
                        bad(format!("bad domain of symbol {}", quoted(&symbols[i].name)))
                    })?
                    .name
                    .clone();
                symbols[i].domain[d] = name;
            }
        }
        if dom != 0 {
            let buf = file.section(dom)?;
            let mut c = Bytes(&buf);
            c.mark("_DOMS_")?;
            let names = c.strings(MAX_SYMBOLS)?;
            c.mark("_DOMS_")?;
            loop {
                let n = c.int()?;
                if n <= 0 {
                    break;
                }
                let symbol = symbols
                    .get_mut(n as usize - 1)
                    .ok_or_else(|| bad("bad relaxed domain index"))?;
                for d in &mut symbol.domain {
                    let idx = c.int()?;
                    *d = if idx == 0 {
                        "*".into()
                    } else {
                        idx.checked_sub(1)
                            .and_then(|i| names.get(i as usize))
                            .ok_or_else(|| {
                                bad(format!("bad domain of symbol {}", quoted(&symbol.name)))
                            })?
                            .clone()
                    };
                }
            }
            c.mark("_DOMS_")?;
        }
        Ok(Self {
            file,
            json: None,
            record_path: String::new(),
            producer,
            labels,
            symbols,
            info,
            lookup,
            texts,
            acronyms,
            clashes: None,
        })
    }
    pub fn symbol(&self, name: &str) -> Option<&Symbol> {
        self.lookup
            .get(&name.to_ascii_lowercase())
            .and_then(|&n| self.symbols.get(n))
    }
    pub fn count(&self, name: &str) -> Option<usize> {
        self.lookup
            .get(&name.to_ascii_lowercase())
            .and_then(|&n| self.info.get(n))
            .map(|d| d.count)
    }
    pub fn load(&mut self, name: &str, declared: &[String]) -> FileResult<Symbol> {
        let &i = self
            .lookup
            .get(&name.to_ascii_lowercase())
            .ok_or_else(|| format!("no symbol named {}", quoted(name)))?;
        let mut symbol = self
            .symbols
            .get(i)
            .ok_or_else(|| bad("symbol index"))?
            .clone();
        let result = if let Some(names) = &self.json {
            ogdx::adopt(&mut symbol, names, declared)
        } else if symbol.kind == Kind::Alias {
            Ok(())
        } else {
            self.read_records(&mut symbol, self.info[i], declared)
        };
        result.map_err(|why| {
            let message = format!("symbol {}: {why}", symbol.name);
            if self.record_path.is_empty() {
                message
            } else {
                format!("{}, {message}", self.record_path)
            }
        })?;
        Ok(symbol)
    }
    fn read_records(&mut self, s: &mut Symbol, info: Info, declared: &[String]) -> FileResult<()> {
        let dim = s.domain.len();
        let width = s.kind.width();
        let max = 64 + dim * 8;
        let budget = MAX_DATA.min(
            max + info
                .count
                .saturating_mul(1 + dim * 4 + 9 * width)
                .min(MAX_DATA),
        );
        let buf = self.file.region(info.offset, info.packed, budget)?;
        let mut cur = Bytes(&buf);
        cur.mark("_DATA_")?;
        if usize::from(cur.byte()?) != dim {
            return Err(bad("dimension differs from the symbol table"));
        }
        cur.int()?;
        let mut bounds = Vec::new();
        for _ in 0..dim {
            bounds.push((cur.int()?, cur.int()?));
        }
        let mut layout =
            Layout::new(&bounds).ok_or_else(|| bad("dimension outside the file limit"))?;
        if dim == 0 && info.count == 0 {
            return Ok(());
        }
        let clashes = *self.clashes.get_or_insert_with(|| {
            let mut labels = HashSet::new();
            self.labels
                .iter()
                .any(|key| !labels.insert(key.trim_end().to_ascii_lowercase()))
        });
        let mut keys = HashSet::new();
        let mut last = None;
        let mut increasing = true;
        let mut values = [0.; 5];
        let mut count = 0usize;
        while cur.0.first() != Some(&255) {
            layout
                .read(&mut cur.0, &mut values[..width])
                .ok_or_else(|| bad("bad record code or value"))?;
            let mut key = Key::with_capacity(dim);
            for &n in &layout.previous {
                if n <= 0 || n as usize > self.labels.len() {
                    return Err(bad("element number outside the label table"));
                }
                key.push(n as u32 - 1);
            }
            if clashes {
                let labels = key
                    .iter()
                    .map(|&j| self.labels[j as usize].trim_end().to_ascii_lowercase())
                    .collect::<Vec<_>>();
                if !keys.insert(labels) {
                    return Err(bad("two records differ only in case"));
                }
            }
            if last.as_ref().is_some_and(|k| k >= &key) {
                increasing = false;
            }
            last = Some(key.clone());
            count += 1;
            if count > info.count {
                return Err(bad(format!(
                    "{count} records where the symbol table says {}",
                    info.count
                )));
            }
            for x in &mut values[..width] {
                if (ACRONYM..f64::INFINITY).contains(x) {
                    let index = (*x / ACRONYM).round_ties_even();
                    if (*x - index * ACRONYM).abs() > 1e-9 * *x {
                        return Err(bad(format!("impossible value {x:?}")));
                    }
                    let label = self
                        .acronyms
                        .get(&(index as i32))
                        .cloned()
                        .unwrap_or_else(|| format!("number {index}"));
                    let slot = declared
                        .iter()
                        .position(|k| k.eq_ignore_ascii_case(&label))
                        .ok_or_else(|| {
                            format!("acronym {label} is not declared by the reading program")
                        })?;
                    *x = (slot + 1) as f64 * ACRONYM;
                }
            }
            let value = match s.kind {
                Kind::Set => {
                    let n = values[0];
                    let text = if n == 0. {
                        String::new()
                    } else {
                        if n < 0. || n.fract() != 0. {
                            return Err(bad("bad set text number"));
                        }
                        self.texts
                            .get(n as usize)
                            .ok_or_else(|| bad("bad set text number"))?
                            .clone()
                    };
                    Value::Text(text)
                }
                Kind::Parameter => Value::Number(values[0]),
                _ => Value::Fields(values),
            };
            s.records.push((key, value));
        }
        if !increasing {
            let mut unique = HashSet::new();
            for (key, _) in &s.records {
                unique.insert(key);
            }
            count = unique.len();
        }
        if count != info.count {
            return Err(bad(format!(
                "{count} records where the symbol table says {}",
                info.count
            )));
        }
        if s.subtype == "singleton" {
            s.records.truncate(1);
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;
    #[test]
    fn malformed_lengths_and_truncated_checksums() {
        assert_eq!(decode(&[0x80, 0xe9]), "€é");
        let text = vec![b'a'; BLOCK + 1];
        let data = miniz_oxide::deflate::compress_to_vec_zlib(&text, 6);
        for size in [data.len(), data.len() - 1] {
            let mut buf = vec![1];
            buf.extend((size as u16).to_be_bytes());
            buf.extend_from_slice(&data[..size]);
            let mut file = Sections {
                offsets: vec![buf.len() as u64],
                stream: Cursor::new(buf),
                packed: true,
            };
            let result = file.region(0, true, MAX_META);
            assert!(result.is_err() || result.is_ok_and(|r| r.is_empty()));
        }
        let mut b = Bytes(&[255; 4]);
        assert!(b.count(MAX_LABELS).is_err());
    }
}
