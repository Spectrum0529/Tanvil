//! Exact Sharpe and mean replay for bounded batches of equal-length daily blocks.
use super::{multiply_words, subtract_words};
use std::cmp::Ordering;
use pyo3::{buffer::PyBuffer, exceptions::PyValueError, prelude::*, types::{PyBytes, PyMemoryView, PySlice}};

// With at most 2^15 observations and 31 bits of exponent spread, sums
// require <100 bits and squares <184. Keep the two parts of each square
// separate until the fold is complete. No heap allocation per observation.
#[derive(Clone, Copy, Default)]
struct Moments {
    n: u64,
    base: i32,
    sum: i128,
    low: u128,
    high: u128,
}

impl Moments {
    fn add(&mut self, rhs: Self) {
        self.n += rhs.n;
        self.base = rhs.base;
        self.sum += rhs.sum;
        self.low += rhs.low;
        self.high += rhs.high;
    }

    fn push(&mut self, bits: u64, mean_only: bool) {
        self.n += 1;
        if bits << 1 == 0 { return; }
        let shift = ((bits >> 52) & 2047) - self.base as u64;
        let m = (1_u128 << 52) | (bits as u128 & ((1 << 52) - 1));
        let value = (m << shift) as i128;
        self.sum += if bits >> 63 == 0 { value } else { -value };
        if mean_only { return; }
        let square = m * m;
        self.low += (square << (2 * shift)) as u64 as u128;
        self.high += square >> (64 - 2 * shift);
    }

    /// Round (sum / n) * 2^(base-1075) just once, including subnormals.
    fn mean(self) -> f64 {
        if self.sum == 0 { return 0.; }
        let a = self.sum.unsigned_abs();
        let b = self.n as u128;
        // Locate floor(log2(a/b)) by aligning the leading bits. With
        // a < 2^100 and b <= 2^15 the aligned terms fit in u128.
        let mut k = a.ilog2() as i32 - b.ilog2() as i32;
        if a << (-k).max(0) < b << k.max(0) { k -= 1; }
        let shift = (k - 52).max(1 - self.base);
        let (num, den) = (a << (-shift).max(0), b << shift.max(0));
        let (q, r) = (num / den, num % den);
        let up = 2*r > den || (2*r == den && q & 1 != 0);
        // Include the implicit bit in q so a carry advances the exponent.
        let prefix = ((self.base + shift - 1) as u64) << 52;
        let value = f64::from_bits(prefix + q as u64 + u64::from(up));
        if self.sum < 0 { -value } else { value }
    }

    fn score(self) -> f64 {
        if self.sum == 0 { return 0.; }
        let high = self.high + (self.low >> 64);
        let squares = [self.low as u64, high as u64, (high >> 64) as u64];
        let sum = words(self.sum.unsigned_abs());
        let mut s2 = [0; 4];
        let mut spread = [0; 4];
        multiply_words(&sum, &sum, &mut s2);
        multiply_words(&squares, &[self.n], &mut spread);
        subtract_words(&mut spread, &s2);
        let value = if spread == [0; 4] {
            f64::INFINITY
        } else {
            let mut a = [0; 5];
            let mut b = [0; 5];
            multiply_words(&s2, &[252 * (self.n - 1)], &mut a);
            multiply_words(&spread, &[self.n], &mut b);
            root(a, b)
        };
        if self.sum < 0 { -value } else { value }
    }
}

fn words(value: u128) -> [u64; 2] {
    [value as u64, (value >> 64) as u64]
}

// Align the squared midpoint with the ratio. Each side needs at most
// 7 words for its product and 6 more for a shift of at most 328 bits.
fn shifted(x: &[u64], bits: usize) -> [u64; 13] {
    let mut out = [0; 13];
    let (whole, rem) = (bits / 64, bits % 64);
    for (i, &word) in x.iter().enumerate() {
        let value = (word as u128) << rem;
        out[whole + i] |= value as u64;
        out[whole + i + 1] = (value >> 64) as u64;
    }
    out.reverse();
    out
}

// Positive compact numerators and denominators are <2^221. The approximate
// square root locates a normal binade; only integer comparisons decide rounding.
fn root(a: [u64; 5], b: [u64; 5]) -> f64 {
    let estimate = |x: &[u64; 5]| x.iter().rev().fold(0., |v, &w| v * (1_u128 << 64) as f64 + w as f64);
    let mut bits = (estimate(&a) / estimate(&b)).sqrt().to_bits();
    // Compare a/b with the squared midpoint between lo and its successor.
    // Use the predecessor's own spacing at a power-of-two boundary.
    let above = |lo: u64| {
        let m = (1 << 52) | (lo & ((1 << 52) - 1));
        let mid = (2*m + 1) as u128;
        let mut rhs = [0; 7];
        multiply_words(&b, &words(mid*mid), &mut rhs);
        let shift = 2 * (1076 - (lo >> 52) as i32);
        let order = shifted(&a, shift.max(0) as usize).cmp(&shifted(&rhs, (-shift).max(0) as usize));
        order == Ordering::Greater || (order == Ordering::Equal && lo & 1 != 0)
    };
    while above(bits) { bits += 1; }
    while !above(bits - 1) { bits -= 1; }
    f64::from_bits(bits)
}

#[pyclass(frozen)]
pub(crate) struct PboBlocks {
    table: Vec<Moments>,
    half: usize,
    trims: [usize; 4],
    mean_only: bool,
}

fn invalid() -> PyErr {
    PyValueError::new_err("invalid PBO block plan")
}

/// Build once per panel, sharing the exact trim tables across both halves.
#[pyfunction]
#[pyo3(signature = (data, half, purge, embargo, mean_only=false))]
pub(crate) fn pbo_blocks(
    data: &Bound<'_, PyAny>, half: usize, purge: usize, embargo: usize, mean_only: bool,
) -> PyResult<Option<PboBlocks>> {
    let py = data.py();
    let view = PyMemoryView::from(data)?;
    let panel = PyBuffer::<f64>::get(&view)?;
    let &[columns, days] = panel.shape() else { return Err(invalid()); };
    // Keep the logical two-bit plan, but store each distinct trim only
    // once. The four-column centered input also stays within 256 KiB.
    let left = usize::from(embargo != 0);
    let right = if purge == 0 { 0 } else { 1 + left };
    let trims = [0, left, right, left + right];
    let variants = 1 + trims[3];
    if !(2..=64).contains(&half) || days == 0 || days > 32768 || days % (2*half) != 0
        || columns == 0 || columns > 2048 / (2*half) || columns > 4096 / (2*half*variants) {
        return Err(invalid());
    }
    let width = days / (2*half);
    if purge >= width || embargo >= width - purge { return Err(invalid()); }
    let mut table = Vec::with_capacity(2 * columns * half * variants);
    // At most 256 KiB each for the temporary returns and the retained table.
    let step = 32768 / days;
    for start in (0..columns).step_by(step) {
        let stop = (start + step).min(columns);
        let part = view.get_item(PySlice::new(py, start as isize, stop as isize, 1))?;
        let panel = PyBuffer::<f64>::get(&part)?.to_vec(py)?;
        for column in panel.chunks_exact(days) {
            if !append_column(&mut table, column, width, purge, embargo, mean_only) { return Ok(None); }
        }
    }
    Ok(Some(PboBlocks { table, half, trims, mean_only }))
}

fn append_column(table: &mut Vec<Moments>, column: &[f64], width: usize, purge: usize, embargo: usize,
                 mean_only: bool) -> bool {
    let (mut lo, mut hi) = (2047, 0);
    for &x in column {
        if x == 0. { continue; }
        let exp = (x.to_bits() >> 52) & 2047;
        lo = lo.min(exp);
        hi = hi.max(exp);
    }
    if lo == 0 || hi == 2047 || hi > lo + 31 { return false; }
    let reduce = |chunk: &[f64]| {
        let mut part = Moments { base: lo as i32, ..Moments::default() };
        for x in chunk { part.push(x.to_bits(), mean_only); }
        part
    };
    for block in column.chunks_exact(width) {
        let (head, right) = block.split_at(width - purge);
        let (left, middle) = head.split_at(embargo);
        let (left, middle, right) = (reduce(left), reduce(middle), reduce(right));
        let mut head = middle;
        head.add(left);
        let mut tail = middle;
        tail.add(right);
        let mut full = head;
        full.add(right);
        table.push(full);
        if embargo != 0 { table.push(tail); }
        if purge != 0 { table.push(head); }
        if embargo != 0 && purge != 0 { table.push(middle); }
    }
    true
}

fn index(bytes: &[u8]) -> usize {
    u32::from_le_bytes(bytes.try_into().unwrap()) as usize
}

impl PboBlocks {
    fn slot(&self, key: usize) -> usize {
        (key / 4) * (1 + self.trims[3]) + self.trims[key % 4]
    }
}

#[pymethods]
impl PboBlocks {
    /// Each plan row selects blocks of one trial. Its low two bits
    /// indicate left embargo and right purge, respectively.
    fn scores<'py>(&self, py: Python<'py>, plan: &[u8]) -> PyResult<Bound<'py, PyBytes>> {
        if plan.len() % (4 * self.half) != 0 { return Err(invalid()); }
        let mut scores = Vec::with_capacity(plan.len() / (4 * self.half));
        for fold in plan.chunks_exact(4 * self.half) {
            let mut total = Moments::default();
            let trial = index(&fold[..4]) / (8 * self.half);
            for key in fold.chunks_exact(4).map(index) {
                if trial != key / (8 * self.half) { return Err(invalid()); }
                total.add(*self.table.get(self.slot(key)).ok_or_else(invalid)?);
            }
            scores.push(if self.mean_only { total.mean() } else { total.score() });
        }
        crate::bytes_f64(py, scores.into_iter())
    }

    /// Same centered reduction as stats._combine, in block order. Long
    /// reductions, rescaling and stored moments stay on the NumPy path.
    fn combine<'py>(&self, py: Python<'py>, variants: &[u8], plan: &[u8]) -> PyResult<Bound<'py, PyBytes>> {
        let n = 2 * self.half;
        let m = self.table.len() / ((1 + self.trims[3]) * n);
        let stride = 4 * m * 8;
        let rows = plan.len() / (4 * self.half);
        if self.half > 64 || variants.len() != 4 * n * stride
            || plan.len() != rows * 4 * self.half || rows > 32768 / m {
            return Err(invalid());
        }
        let mut result = vec![0.; rows * (1 + 2*m)];
        let mut blocks = [(&[][..], 0.); 64];
        let mut offsets = [0.; 64];
        let read = |block: &[u8], j: usize| f64::from_le_bytes(block[j*8..j*8+8].try_into().unwrap());
        let blocks = &mut blocks[..self.half];
        for (row, fold) in result.chunks_exact_mut(1 + 2*m).zip(plan.chunks_exact(4 * self.half)) {
            for (block, key) in blocks.iter_mut().zip(fold.chunks_exact(4).map(index)) {
                if key >= 4*n { return Err(invalid()); }
                let pos = (key % 4 * n + key / 4) * stride;
                let count = self.table[self.slot(key)].n as f64;
                *block = (&variants[pos..pos+stride], count);
                row[0] += count;
            }
            for j in 0..m {
                let origin = read(blocks[0].0, m+j);
                let mut sum = 0.;
                for (offset, &(block, count)) in offsets.iter_mut().zip(blocks.iter()) {
                    *offset = (read(block, m+j) - origin) + read(block, 2*m+j);
                    sum += count * *offset;
                }
                let center = sum / row[0];
                row[1+j] = origin + center;
                if self.mean_only { continue; }
                for (&offset, &(block, count)) in offsets.iter().zip(blocks.iter()) {
                    let d = offset - center;
                    row[1+m+j] += d*d*count + read(block, 3*m+j);
                }
            }
        }
        crate::bytes_f64(py, result.into_iter())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compact_means_round_halfway_and_retain_subnormals() {
        assert!(std::mem::size_of::<Moments>() <= 64);
        for (sum, n, base, expected) in [
            (1, 2, 1, 0), (3, 2, 1, 2), (5, 2, 1, 2), (5, 3, 1, 2),
            ((1_i128 << 54) - 1, 2, 1022, 1_f64.to_bits()),
            ((1_i128 << 53) + 1, 2, 1023, 1_f64.to_bits()),
            ((1_i128 << 53) + 3, 2, 1023, 1_f64.to_bits() + 2),
            (((1_i128 << 53) - 1) << 31, 1, 2015, f64::MAX.to_bits()),
        ] {
            let m = Moments { sum, n, base, ..Moments::default() };
            assert_eq!(m.mean().to_bits(), expected);
            assert_eq!(Moments { sum: -sum, ..m }.mean().to_bits(), expected | (1 << 63));
        }
    }

    #[test]
    fn midpoint_rounds_to_even_across_a_binade() {
        // The three adjacent intervals straddle 1.0. Test both sides
        // of each exact midpoint, where an approximate root is insufficient.
        for lo in (1.0_f64.to_bits()-1)..=(1.0_f64.to_bits()+1) {
            let mid = (2 * ((1_u64 << 52) | (lo & ((1 << 52) - 1))) + 1) as i128;
            let divisor = 1_i128 << (2 * (1076 - (lo >> 52)));
            for side in [-1, 0, 1] {
                let up = side > 0 || side == 0 && lo & 1 != 0;
                let mut a = [0; 5];
                let mut b = [0; 5];
                a[..2].copy_from_slice(&words((mid*mid + side) as u128));
                b[..2].copy_from_slice(&words(divisor as u128));
                let x = root(a, b);
                assert_eq!(x.to_bits(), lo + u64::from(up));
            }
        }
    }
}
