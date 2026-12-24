use super::*;
use sha2::{Digest, Sha256};
use std::io::Read;
#[pyfunction(signature=(paths,cancel_token=None))]
pub(super) fn sha256_batch(
    py: Python<'_>,
    paths: Vec<PathBuf>,
    cancel_token: Option<CancelToken>,
) -> PyResult<Vec<String>> {
    let token = cancel_token.unwrap_or_default();
    py.allow_threads(move || {
        paths
            .par_iter()
            .map(|p| {
                token.check()?;
                let mut f = File::open(p)?;
                let mut h = Sha256::new();
                let mut buf = vec![0; 131072];
                loop {
                    token.check()?;
                    let n = f.read(&mut buf)?;
                    if n == 0 {
                        break;
                    }
                    h.update(&buf[..n]);
                }
                Ok(format!("{:x}", h.finalize()))
            })
            .collect()
    })
}
