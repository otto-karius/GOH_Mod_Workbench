//! Build sorted read-only vanilla pages. Database transactions remain in Python.
use pyo3::{exceptions::PyValueError, prelude::*};
use rayon::prelude::*;
use std::{
    fmt::Write,
    fs::File,
    io::{BufReader, Read, Seek, SeekFrom},
    path::PathBuf,
};

type Input = (PathBuf, String, String, bool);
type Row = (String, String, String, u64);
type Page = (String, String, String);
type Output = (usize, usize, Vec<Page>);

fn clean(value: &str) -> bool {
    !value
        .as_bytes()
        .iter()
        .any(|b| matches!(b, b'\t' | b'\n' | b'\r' | 0))
}

// Fast path for single-volume ZIP/ZIP64 with a standard trailer. For other
// layouts return None and let Python's compatibility scanner handle the source.
fn directory(stream: &mut BufReader<File>) -> Option<(u64, usize, u64)> {
    let trailer = stream.seek(SeekFrom::End(-22)).ok()?;
    let mut end = [0u8; 22];
    stream.read_exact(&mut end).ok()?;
    if &end[..8] != b"PK\x05\x06\0\0\0\0" || end[20..] != [0, 0] || end[8..10] != end[10..12] {
        return None;
    }
    let count = u16::from_le_bytes(end[10..12].try_into().ok()?);
    let size = u32::from_le_bytes(end[12..16].try_into().ok()?);
    let start = u32::from_le_bytes(end[16..20].try_into().ok()?);
    let (start, size, count, limit) = if count == u16::MAX
        || size == u32::MAX
        || start == u32::MAX
        || u64::from(start) + u64::from(size) != trailer
    {
        let offset = trailer.checked_sub(76)?;
        stream.seek(SeekFrom::Start(offset)).ok()?;
        let mut extra = [0; 76];
        stream.read_exact(&mut extra).ok()?;
        let wide = |n: usize| Some(u64::from_le_bytes(extra.get(n..n + 8)?.try_into().ok()?));
        if &extra[..4] != b"PK\x06\x06"
            || wide(4)? != 44
            || wide(16)? != 0
            || wide(24)? != wide(32)?
            || &extra[56..64] != b"PK\x06\x07\0\0\0\0"
            || wide(64)? != offset
            || extra[72..] != [1, 0, 0, 0]
        {
            return None;
        }
        (wide(48)?, wide(40)?, wide(32)?, offset)
    } else {
        (start.into(), size.into(), count.into(), trailer)
    };
    if start.checked_add(size)? != limit || count > size / 46 || count > 2_000_000 {
        return None;
    }
    Some((start, count as usize, limit))
}

fn members(
    input: &Input,
    roots: &[String],
    token: &crate::CancelToken,
) -> Option<(usize, Vec<Row>)> {
    let (path, container, prefix, locale) = input;
    if !clean(container) || !clean(prefix) {
        return None;
    }
    let mut stream = BufReader::with_capacity(131072, File::open(path).ok()?);
    let (start, count, limit) = directory(&mut stream)?;
    stream.seek(SeekFrom::Start(start)).ok()?;
    let mut rows = Vec::with_capacity(count);
    let mut field = Vec::new();
    for n in 0..count {
        if n % 256 == 0 && token.__call__() {
            return None;
        }
        let mut h = [0u8; 46];
        stream.read_exact(&mut h).ok()?;
        if &h[..4] != b"PK\x01\x02" {
            return None;
        }
        let size = u32::from_le_bytes(h[24..28].try_into().ok()?);
        if size == u32::MAX {
            return None;
        }
        let word = |n: usize| usize::from(u16::from_le_bytes([h[n], h[n + 1]]));
        field.resize(word(28), 0);
        stream.read_exact(&mut field).ok()?;
        stream.seek_relative((word(30) + word(32)) as i64).ok()?;
        if !field.is_ascii() && word(8) & 0x800 == 0 {
            return None;
        }
        let name = std::str::from_utf8(&field).ok()?;
        if !clean(name) {
            return None;
        }
        if name.ends_with('/') {
            continue;
        }
        let lower = name
            .replace('\\', "/")
            .trim_start_matches('/')
            .to_lowercase();
        let key = lower.strip_prefix("resource/").unwrap_or(&lower);
        if key.is_empty() {
            continue;
        }
        let first = key.split('/').next();
        let logical = if key.starts_with("localizations/") {
            key.to_owned()
        } else if *locale {
            format!("localizations/{key}")
        } else if !prefix.is_empty() && !roots.iter().any(|s| Some(s.as_str()) == first) {
            format!("{prefix}/{key}")
        } else {
            key.to_owned()
        };
        rows.push((logical, container.clone(), name.to_owned(), u64::from(size)));
    }
    if stream.stream_position().ok()? != limit {
        return None;
    }
    let mut end = [0; 4];
    stream.read_exact(&mut end).ok()?;
    if &end != b"PK\x05\x06" && &end != b"PK\x06\x06" {
        return None;
    }
    Some((count, rows))
}

fn encode(mut rows: Vec<Row>, raw: usize) -> Option<Output> {
    // Stable precedence: ordered inputs, then scatter files, last occurrence wins.
    rows.reverse();
    rows.par_sort_by(|a, b| a.0.cmp(&b.0));
    rows.dedup_by(|a, b| a.0 == b.0);
    let pages: Option<Vec<Page>> = rows
        .par_chunks(1024)
        .map(|chunk| {
            let mut page = String::new();
            for (key, container, member, size) in chunk {
                if !clean(key) || !clean(container) {
                    return None;
                }
                writeln!(&mut page, "{key}\t{container}\t{member}\t{size}").ok()?;
            }
            Some((chunk.first()?.0.clone(), chunk.last()?.0.clone(), page))
        })
        .collect();
    Some((raw, rows.len(), pages?))
}

#[pyfunction(signature=(inputs,scatter,roots,cancel_token=None))]
pub fn vanilla_pages(
    py: Python<'_>,
    inputs: Vec<Input>,
    scatter: Vec<(String, String, u64)>,
    roots: Vec<String>,
    cancel_token: Option<crate::CancelToken>,
) -> PyResult<Output> {
    py.allow_threads(move || {
        let token = cancel_token.unwrap_or_default();
        token.check()?;
        let batches: Vec<_> = inputs
            .par_iter()
            .map(|item| members(item, &roots, &token))
            .collect();
        token.check()?;
        let mut raw = scatter.len();
        let mut rows = Vec::new();
        for (i, batch) in batches.into_iter().enumerate() {
            let (n, mut batch) = batch.ok_or_else(|| {
                PyValueError::new_err(format!("unsupported central directory at {i}"))
            })?;
            raw += n;
            rows.append(&mut batch);
        }
        rows.extend(
            scatter
                .into_iter()
                .map(|(key, container, size)| (key, container, String::new(), size)),
        );
        let output = encode(rows, raw);
        token.check()?;
        output.ok_or_else(|| PyValueError::new_err("unsupported path characters"))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn later_file_wins() {
        let row = |n| ("a".into(), "b".into(), "c".into(), n);
        let (raw, total, pages) = encode(vec![row(1), row(2)], 2).unwrap();
        assert_eq!((raw, total), (2, 1));
        assert_eq!(pages[0].2, "a\tb\tc\t2\n");
    }
}
