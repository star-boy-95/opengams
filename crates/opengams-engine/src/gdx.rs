//! GDX v7 record streams, derived from GAMS-dev/gdx (see THIRD_PARTY_LICENSES).
//! The reader loads metadata followed by individual bounded sections.
//! Public record keys index the label table starting at zero.
pub(crate) mod exchange;
mod ogdx;
mod reader;
mod writer;
use crate::ast::Key;
pub use reader::Reader;
pub use writer::encode;

pub type FileResult<T> = std::result::Result<T, String>;
const BLOCK: usize = 32 * 1024;
const MAX_RECORDS: usize = 1 << 26;
const MAX_LABELS: usize = 1 << 24;
const MAX_SYMBOLS: usize = 1 << 20;
const INDEX: i32 = 19_510_624;
const MAGIC: &[u8] = b"\x7b\x07GAMSGDX";
const ACRONYM: f64 = 1e301;
const VAR_TYPES: [&str; 10] = [
    "unknown", "binary", "integer", "positive", "negative", "free", "sos1", "sos2", "semicont",
    "semiint",
];
const EQ_TYPES: [&str; 7] = ["e", "g", "l", "n", "x", "c", "b"];
fn byte_order() -> Vec<u8> {
    let mut b = vec![2, 0x34, 0x12, 4, 0x78, 0x56, 0x34, 0x12, 8];
    b.extend(std::f64::consts::PI.to_le_bytes());
    b
}
pub(crate) fn identifier(name: &str) -> bool {
    name.len() <= 63
        && name.starts_with(|c: char| c.is_ascii_alphabetic())
        && name.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum Kind {
    Set = 0,
    Parameter,
    Variable,
    Equation,
    Alias,
}
impl Kind {
    fn width(self) -> usize {
        match self {
            Self::Set | Self::Parameter => 1,
            Self::Variable | Self::Equation => 5,
            Self::Alias => 0,
        }
    }
}
#[derive(Debug, Clone)]
pub enum Value {
    Text(String),
    Number(f64),
    Fields([f64; 5]),
}
#[derive(Debug, Clone)]
pub struct Symbol {
    pub name: String,
    pub kind: Kind,
    pub description: String,
    pub subtype: String,
    pub domain: Vec<String>,
    pub alias_of: Option<String>,
    pub records: Vec<(Key, Value)>,
}
impl Symbol {
    pub fn new(name: impl Into<String>, kind: Kind, domain: Vec<String>) -> Self {
        Self {
            name: name.into(),
            kind,
            domain,
            description: String::new(),
            subtype: String::new(),
            alias_of: None,
            records: Vec::new(),
        }
    }
}
#[derive(Debug, Default)]
pub struct Dataset {
    pub labels: Vec<String>,
    pub symbols: Vec<Symbol>,
    pub acronyms: Vec<String>,
}

const SPECIAL: [f64; 10] = [
    f64::from_bits(0x7ff8_0000_0000_0000),
    f64::from_bits(0x7ff8_0000_0000_07a2),
    f64::INFINITY,
    f64::NEG_INFINITY,
    -0.0,
    0.0,
    1.0,
    -1.0,
    0.5,
    2.0,
];

fn take<const N: usize>(input: &mut &[u8]) -> Option<[u8; N]> {
    let (item, rest) = input.split_first_chunk::<N>()?;
    *input = rest;
    Some(*item)
}

fn read_value(input: &mut &[u8]) -> Option<f64> {
    let tag = take::<1>(input)?[0];
    if tag != 10 {
        return SPECIAL.get(tag as usize).copied();
    }
    Some(f64::from_le_bytes(take(input)?))
}

fn write_value(out: &mut Vec<u8>, value: f64) -> Option<()> {
    out.push(if value == 0.0 {
        if value.is_sign_negative() { 4 } else { 5 }
    } else if value == 1.0 {
        6
    } else if value == -1.0 {
        7
    } else if value == 0.5 {
        8
    } else if value == 2.0 {
        9
    } else if value.is_nan() {
        u8::from(value.to_bits() == SPECIAL[1].to_bits())
    } else if value == f64::INFINITY {
        2
    } else if value == f64::NEG_INFINITY {
        3
    } else {
        out.push(10);
        out.extend_from_slice(&value.to_le_bytes());
        return Some(());
    });
    Some(())
}

pub struct Layout {
    bounds: Vec<(i32, i32, usize)>,
    previous: Vec<i32>,
    started: bool,
}

impl Layout {
    pub fn new(bounds: &[(i32, i32)]) -> Option<Self> {
        if bounds.len() > 20 {
            return None;
        }
        let fields = bounds
            .iter()
            .map(|&(lo, hi)| {
                let span = i64::from(hi) - i64::from(lo) + 1;
                let width = match span {
                    1..=255 => 1,
                    256..=65535 => 2,
                    _ => 4,
                };
                (lo, hi, width)
            })
            .collect();
        Some(Self {
            bounds: fields,
            previous: vec![0; bounds.len()],
            started: false,
        })
    }

    /// Return the changed suffix and values. The empty stream ends with 255.
    pub fn read<'a>(&'a mut self, input: &mut &[u8], values: &mut [f64]) -> Option<&'a [i32]> {
        let dim = self.bounds.len();
        let code = usize::from(take::<1>(input)?[0]);
        if code == 0 || code == 255 || (!self.started && dim > 0 && code != 1) {
            return None;
        }
        let first = if dim == 0 {
            0
        } else if code > dim {
            let last = self.previous.last_mut()?;
            *last = last.checked_add((code - dim) as i32)?;
            if *last > self.bounds.last()?.1 {
                return None;
            }
            dim - 1
        } else {
            for i in code - 1..dim {
                let (lo, hi, width) = self.bounds[i];
                let offset = match width {
                    1 => i32::from(take::<1>(input)?[0]),
                    2 => i32::from(u16::from_le_bytes(take(input)?)),
                    _ => i32::from_le_bytes(take(input)?),
                };
                let number = lo.checked_add(offset)?;
                if number < lo.max(1) || number > hi {
                    return None;
                }
                self.previous[i] = number;
            }
            code - 1
        };
        for value in values {
            *value = read_value(input)?;
        }
        self.started = true;
        Some(&self.previous[first..])
    }

    pub fn write(&mut self, out: &mut Vec<u8>, key: &[i32], values: &[f64]) -> Option<()> {
        let dim = self.bounds.len();
        if key.len() != dim {
            return None;
        }
        let first = if self.started {
            self.previous.iter().zip(key).position(|(a, b)| a != b)?
        } else {
            0
        };
        let step = if self.started && first + 1 == dim {
            key[first].checked_sub(self.previous[first])?
        } else {
            0
        };
        if step > 0 && step <= 254 - dim as i32 {
            out.push(dim as u8 + step as u8);
        } else {
            out.push(first as u8 + 1);
            for (i, &number) in key.iter().enumerate().skip(first) {
                let (lo, hi, width) = self.bounds[i];
                if number < lo.max(1) || number > hi {
                    return None;
                }
                out.extend_from_slice(&number.checked_sub(lo)?.to_le_bytes()[..width]);
            }
        }
        for &value in values {
            write_value(out, value)?;
        }
        self.previous.copy_from_slice(key);
        self.started = true;
        Some(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn round_trip_and_truncations() {
        let bounds = [(1, 200), (0, 500), (1, 100000)];
        let mut writer = Layout::new(&bounds).unwrap();
        let mut data = vec![];
        let keys = [[1, 500, 300], [1, 500, 301], [1, 500, 90000], [2, 1, 5]];
        for key in keys {
            writer.write(&mut data, &key, &SPECIAL).unwrap();
        }
        for end in 0..=data.len() {
            let mut reader = Layout::new(&bounds).unwrap();
            let mut input = &data[..end];
            let mut values = [0.; 10];
            for (i, key) in keys.iter().enumerate() {
                if reader.read(&mut input, &mut values).is_none() {
                    assert!(end < data.len());
                    break;
                }
                assert_eq!(&reader.previous, key);
                assert_eq!(values.map(f64::to_bits), SPECIAL.map(f64::to_bits));
                if i == 3 {
                    assert_eq!(end, data.len());
                }
            }
        }
    }

    #[test]
    fn invalid_codes_and_offsets() {
        for code in 0..=255 {
            let mut reader = Layout::new(&[(1, i32::MAX)]).unwrap();
            let data = [code, 255, 255, 255, 127, 5];
            assert!(reader.read(&mut data.as_slice(), &mut [0.]).is_none());
        }
        for code in 11..=255 {
            assert!(read_value(&mut [code].as_slice()).is_none());
        }
    }
}
