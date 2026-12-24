//! Linear-space Hirschberg alignment with bit-parallel LCS prefix lengths.
use crate::CancelToken;
use pyo3::prelude::*;
use std::collections::HashMap;
type Op = (&'static str, usize, usize, usize, usize);

fn lengths(a: &[usize], b: &[usize], rev: bool, token: &CancelToken) -> PyResult<Vec<usize>> {
    let words = b.len().div_ceil(64);
    let mut mask: HashMap<usize, Vec<(usize, u64)>> = HashMap::new();
    for i in 0..b.len() {
        let id = b[if rev { b.len() - 1 - i } else { i }];
        let runs = mask.entry(id).or_default();
        let bit = 1u64 << (i % 64);
        match runs.last_mut() {
            Some((pos, m)) if *pos == i / 64 => *m |= bit,
            _ => runs.push((i / 64, bit)),
        }
    }
    let mut bits = vec![0u64; words];
    for i in 0..a.len() {
        if i % 128 == 0 {
            token.check()?
        }
        let id = a[if rev { a.len() - 1 - i } else { i }];
        let Some(matches) = mask.get(&id) else {
            continue;
        };
        let mut carry = 1;
        let mut borrow = false;
        let mut masks = matches.iter().peekable();
        for (pos, word) in bits.iter_mut().enumerate() {
            let mut x = *word;
            if let Some((_, m)) = masks.next_if(|(p, _)| *p == pos) {
                x |= *m
            }
            let y = (*word << 1) | carry;
            carry = *word >> 63;
            let (sub, under) = x.overflowing_sub(y);
            let (diff, extra) = sub.overflowing_sub(u64::from(borrow));
            borrow = under || extra;
            *word = x & !diff;
        }
    }
    let mut scores = vec![0; b.len() + 1];
    for j in 0..b.len() {
        scores[j + 1] = scores[j] + ((bits[j / 64] >> (j % 64)) & 1) as usize;
    }
    Ok(scores)
}

struct Alignment<'a> {
    matches: Vec<(usize, usize)>,
    token: &'a CancelToken,
}
impl Alignment<'_> {
    fn find(
        &mut self,
        mut a: &[usize],
        mut b: &[usize],
        mut x: usize,
        mut y: usize,
    ) -> PyResult<()> {
        self.token.check()?;
        let head = a.iter().zip(b).take_while(|(l, r)| l == r).count();
        self.matches.extend((0..head).map(|i| (x + i, y + i)));
        a = &a[head..];
        b = &b[head..];
        x += head;
        y += head;
        let tail = a
            .iter()
            .rev()
            .zip(b.iter().rev())
            .take_while(|(l, r)| l == r)
            .count();
        a = &a[..a.len() - tail];
        b = &b[..b.len() - tail];
        if !a.is_empty() && !b.is_empty() {
            if a.len() == 1 {
                if let Some(j) = b.iter().position(|&v| v == a[0]) {
                    self.matches.push((x, y + j));
                }
            } else {
                let mid = a.len() / 2;
                let left = lengths(&a[..mid], b, false, self.token)?;
                let right = lengths(&a[mid..], b, true, self.token)?;
                let mut best = (0, 0);
                for j in 0..=b.len() {
                    let score = left[j] + right[b.len() - j];
                    if score > best.0 {
                        best = (score, j)
                    }
                }
                drop(left);
                drop(right);
                if best.0 != 0 {
                    let j = best.1;
                    self.find(&a[..mid], &b[..j], x, y)?;
                    self.find(&a[mid..], &b[j..], x + mid, y + j)?;
                }
            }
        }
        self.matches
            .extend((0..tail).map(|i| (x + a.len() + i, y + b.len() + i)));
        Ok(())
    }
}
fn diff(a: &[usize], b: &[usize], token: &CancelToken) -> PyResult<Vec<Op>> {
    let mut align = Alignment {
        matches: Vec::new(),
        token,
    };
    align.find(a, b, 0, 0)?;
    let mut ops: Vec<Op> = Vec::new();
    let (mut x, mut y) = (0, 0);
    for (i, j) in align.matches.into_iter().chain([(a.len(), b.len())]) {
        if i != x || j != y {
            ops.push((
                if i == x {
                    "insert"
                } else if j == y {
                    "delete"
                } else {
                    "replace"
                },
                x,
                i,
                y,
                j,
            ));
        }
        if i < a.len() {
            match ops.last_mut() {
                Some(("equal", _, end, _, other)) => {
                    *end += 1;
                    *other += 1;
                }
                _ => ops.push(("equal", i, i + 1, j, j + 1)),
            }
        }
        x = i + 1;
        y = j + 1;
    }
    Ok(ops)
}
#[pyfunction(signature=(winner,loser,base,cancel_token=None))]
pub fn diff_three_way(
    py: Python<'_>,
    winner: Vec<usize>,
    loser: Vec<usize>,
    base: Vec<usize>,
    cancel_token: Option<CancelToken>,
) -> PyResult<[Vec<Op>; 3]> {
    py.allow_threads(move || {
        let token = cancel_token.unwrap_or_default();
        let (one, (two, three)) = rayon::join(
            || diff(&winner, &loser, &token),
            || {
                rayon::join(
                    || diff(&winner, &base, &token),
                    || diff(&loser, &base, &token),
                )
            },
        );
        Ok([one?, two?, three?])
    })
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn across_words() {
        let b = vec![2; 132];
        let mut a = b.clone();
        a[64] = 3;
        assert_eq!(
            lengths(&a, &b, false, &CancelToken::default()).unwrap()[132],
            131
        );
    }
}
