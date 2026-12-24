//! Non-recursive GEM syntax tree. Parent indexes are one-based; zero is the file.
use pyo3::{exceptions::PyValueError, prelude::*};
use rayon::prelude::*;
type Node = (usize, u8, usize, usize, usize);
type Tree = Vec<Node>;
type Fault = (usize, &'static str);
type Parsed = (Tree, Option<Fault>);

fn parse(input: &[u8], token: &crate::CancelToken) -> Result<Tree, Fault> {
    std::str::from_utf8(input).map_err(|_| (1, "utf8"))?;
    let mut out: Tree = Vec::new();
    let mut stack: Vec<usize> = Vec::new();
    let mut i = if input.starts_with(b"\xef\xbb\xbf") {
        3
    } else {
        0
    };
    let mut line = 1;
    while i < input.len() {
        if token.__call__() {
            return Err((line, "cancelled"));
        }
        let start = i;
        let ch = input[i];
        let parent = stack.last().map_or(0, |idx| idx + 1);
        let first = line;
        i += 1;
        match ch {
            b'\n' => line += 1,
            b';' => {
                while i < input.len() && input[i] != b'\n' {
                    i += 1
                }
            }
            b'{' | b'(' => {
                if stack.len() == 256 {
                    return Err((line, "depth"));
                }
                stack.push(out.len());
                out.push((parent, ch, start, 0, line));
            }
            b'}' | b')' => {
                let idx = stack.pop().ok_or((line, "extra"))?;
                let open = if ch == b'}' { b'{' } else { b'(' };
                if out[idx].1 != open {
                    return Err((line, "mismatch"));
                }
                out[idx].3 = i;
            }
            b'"' => {
                let mut escape = false;
                loop {
                    let byte = *input.get(i).ok_or((first, "string"))?;
                    i += 1;
                    if byte == b'\n' {
                        line += 1
                    }
                    if !escape && byte == b'"' {
                        break;
                    }
                    escape = !escape && byte == b'\\';
                }
                out.push((parent, ch, start, i, first));
            }
            b' ' | b'\t' | b'\r' | 11 | 12 => (),
            _ => {
                while i < input.len() && !b" \t\n\r\x0b\x0c;\"{}()".contains(&input[i]) {
                    i += 1
                }
                out.push((parent, 0, start, i, line))
            }
        }
    }
    if let Some(&idx) = stack.last() {
        return Err((out[idx].4, "unclosed"));
    }
    Ok(out)
}

#[pyfunction]
pub fn parse_gem_dual_syntax(py: Python<'_>, data: Vec<u8>) -> PyResult<Tree> {
    py.allow_threads(move || parse(&data, &crate::CancelToken::default()))
        .map_err(|(line, code)| PyValueError::new_err((line, code)))
}

#[pyfunction(signature=(documents,cancel_token=None))]
pub fn parse_gem_batch(
    py: Python<'_>,
    documents: Vec<Vec<u8>>,
    cancel_token: Option<crate::CancelToken>,
) -> PyResult<Vec<Parsed>> {
    py.allow_threads(move || {
        let token = cancel_token.unwrap_or_default();
        token.check()?;
        let result = documents
            .par_iter()
            .map(|data| match parse(data, &token) {
                Ok(tree) => (tree, None),
                Err(error) => (Vec::new(), Some(error)),
            })
            .collect();
        token.check()?;
        Ok(result)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn depth_limit() {
        let mut data = vec![b'('; 256];
        data.extend([b')'; 256]);
        assert_eq!(
            parse(&data, &crate::CancelToken::default()).unwrap().len(),
            256
        );
        data.insert(0, b'(');
        assert_eq!(
            parse(&data, &crate::CancelToken::default()),
            Err((1, "depth"))
        );
    }
    #[test]
    fn bad_input() {
        for raw in [b"\xff".as_slice(), b"{)", b"(", b")", b"\"\\"] {
            assert!(parse(raw, &crate::CancelToken::default()).is_err());
        }
    }
}
