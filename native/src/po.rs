//! Read-only gettext message key extraction, preserving context and line numbers.
use pyo3::{exceptions::PyValueError, prelude::*};
use rayon::prelude::*;
type Key = (String, String, usize);
fn quoted(raw: &str) -> Option<String> {
    let body = raw.strip_prefix('"')?.strip_suffix('"')?;
    let mut chars = body.chars();
    let mut out = String::new();
    while let Some(c) = chars.next() {
        match c {
            '"' => return None,
            '\\' => out.push(match chars.next()? {
                'r' => '\r',
                'n' => '\n',
                't' => '\t',
                '"' => '"',
                '\\' => '\\',
                _ => return None,
            }),
            _ => out.push(c),
        }
    }
    Some(out)
}
fn parse(data: &[u8]) -> Result<Vec<Key>, usize> {
    let text = std::str::from_utf8(data).map_err(|_| 1usize)?;
    let mut rows = Vec::new();
    let mut context = String::new();
    let mut has_context = false;
    let mut id = String::new();
    let mut start = 0;
    let mut part = "";
    for (i, line) in text.trim_start_matches('\u{feff}').lines().enumerate() {
        let s = line.trim();
        if s.is_empty() || s.starts_with(['#', ';']) {
            continue;
        }
        let Some(pos) = s.find('"') else {
            return Err(i + 1);
        };
        let field = s[..pos].trim_end();
        if !field.is_empty() {
            part = field;
            if field == "msgid" || field == "msgctxt" {
                if start != 0 {
                    return Err(i + 1);
                }
                if field == "msgctxt" {
                    if has_context {
                        return Err(i + 1);
                    }
                    has_context = true;
                } else {
                    start = i + 1
                }
            } else if field == "msgstr" || field == "msgstr[0]" {
                if start == 0 {
                    return Err(i + 1);
                }
                if !id.is_empty() {
                    rows.push((std::mem::take(&mut context), std::mem::take(&mut id), start));
                }
                context.clear();
                has_context = false;
                start = 0;
            } else if field != "msgid_plural" && !field.starts_with("msgstr[") {
                return Err(i + 1);
            }
        }
        match part {
            "msgctxt" => context.push_str(&quoted(&s[pos..]).ok_or(i + 1)?),
            "msgid" => id.push_str(&quoted(&s[pos..]).ok_or(i + 1)?),
            "" => return Err(i + 1),
            _ => {}
        }
    }
    if start != 0 {
        return Err(start);
    }
    Ok(rows)
}

#[pyfunction]
pub fn po_keys(py: Python<'_>, documents: Vec<Vec<u8>>) -> PyResult<Vec<Vec<Key>>> {
    py.allow_threads(move || {
        documents
            .par_iter()
            .enumerate()
            .map(|(n, data)| parse(data).map_err(|line| PyValueError::new_err((n, line))))
            .collect()
    })
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn repeated_context() {
        assert_eq!(
            parse(b"msgctxt \"\"\nmsgctxt \"b\"\nmsgid \"x\"\nmsgstr \"\""),
            Err(2)
        );
        assert_eq!(
            parse(
                b"msgctxt \"a\"\nmsgid \"x\"\nmsgstr \"\"\nmsgctxt \"b\"\nmsgid \"y\"\nmsgstr \"\""
            )
            .unwrap()
            .len(),
            2
        );
    }
    #[test]
    fn multiline() {
        assert_eq!(
            parse(b"msgctxt \"x\"\nmsgid \"y\"\n\"z\"\nmsgstr \"\"").unwrap(),
            vec![("x".into(), "yz".into(), 2)]
        );
        assert!(parse(b"msgid \"bad").is_err());
    }
}
