//! Exact ledger arithmetic and positive rational products for market returns.
use std::cmp::Ordering;

pub(crate) mod sharpe;

// A little-endian magnitude has no leading zero words. The empty magnitude
// represents zero, and only a nonzero value can carry the negative sign.
#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub(crate) struct WideInt {
    limbs: Vec<u64>,
    negative: bool,
}

impl From<i128> for WideInt {
    fn from(value: i128) -> Self {
        Self { negative: value < 0, ..Self::unsigned(value.unsigned_abs()) }
    }
}

impl WideInt {
    /// Express a finite binary64 sample in units of the smallest subnormal.
    pub(crate) fn binary_units(x: f64) -> Self {
        debug_assert!(x.is_finite());
        let bits = x.abs().to_bits();
        let exp = (bits >> 52) as usize;
        let mantissa = bits & ((1 << 52) - 1) | (u64::from(exp != 0) << 52);
        if mantissa == 0 { return Self::default(); }
        Self { limbs: shift_left(&[mantissa], exp.saturating_sub(1)), negative: x < 0. }
    }

    fn unsigned(magnitude: u128) -> Self {
        let mut limbs = Vec::new();
        if magnitude != 0 {
            limbs.push(magnitude as u64);
            if magnitude > u64::MAX as u128 {
                limbs.push((magnitude >> 64) as u64);
            }
        }
        Self { limbs, negative: false }
    }
}

impl Ord for WideInt {
    fn cmp(&self, other: &Self) -> Ordering {
        match (self.negative, other.negative) {
            (true, false) => Ordering::Less,
            (false, true) => Ordering::Greater,
            (false, false) => cmp_magnitudes(&self.limbs, &other.limbs),
            (true, true) => cmp_magnitudes(&other.limbs, &self.limbs),
        }
    }
}

impl PartialOrd for WideInt {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl WideInt {
    // Bound each exact ledger result to 64 words before it can feed bitwise
    // division. Internal binary64 rounding may still use wider scratch space.
    pub(crate) const MAX_BITS: usize = 4096;

    fn bounded(self) -> Option<Self> {
        (bit_len(&self.limbs) <= Self::MAX_BITS).then_some(self)
    }

    pub(crate) fn bounded_add(&self, rhs: &Self) -> Option<Self> {
        self.add(rhs).bounded()
    }

    pub(crate) fn bounded_sub(&self, rhs: &Self) -> Option<Self> {
        self.sub(rhs).bounded()
    }

    pub(crate) fn bounded_mul(&self, rhs: &Self) -> Option<Self> {
        // A nonzero product needs either a+b-1 or a+b bits. Reject a
        // guaranteed overflow before allocating or multiplying the words.
        if bit_len(&self.limbs) + bit_len(&rhs.limbs) > Self::MAX_BITS + 1 {
            return None;
        }
        self.mul(rhs).bounded()
    }

    pub(crate) fn bounded_isqrt(&self) -> Option<Self> {
        let bits = bit_len(&self.limbs);
        if self.negative || bits > Self::MAX_BITS { return None; }
        if let Some(n) = self.as_i128() { return Some(Self::from(n.isqrt())); }
        // Newton iteration from a strict upper bound. Once n/x >= x, x is
        // floor(sqrt(n)). Neither a square nor a 4097-bit trial is needed.
        let mut x = Self::from_parts(shift_left(&[1], bits.div_ceil(2)), false);
        loop {
            let q = self.div(&x);
            if q >= x { return Some(x); }
            x = x.bounded_add(&q)?;
            shift_right_one(&mut x.limbs);
        }
    }

    fn from_parts(mut limbs: Vec<u64>, negative: bool) -> Self {
        trim(&mut limbs);
        Self { negative: negative && !limbs.is_empty(), limbs }
    }

    pub(crate) fn is_zero(&self) -> bool {
        self.limbs.is_empty()
    }

    pub(crate) fn is_negative(&self) -> bool {
        self.negative
    }

    pub(crate) fn is_odd(&self) -> bool {
        self.limbs.first().is_some_and(|word| word & 1 != 0)
    }

    pub(crate) fn neg(&self) -> Self {
        Self { limbs: self.limbs.clone(), negative: !self.negative && !self.is_zero() }
    }

    pub(crate) fn abs(&self) -> Self {
        Self { limbs: self.limbs.clone(), negative: false }
    }

    fn add(&self, other: &Self) -> Self {
        self.combine(other, other.negative)
    }

    fn sub(&self, other: &Self) -> Self {
        self.combine(other, !other.negative)
    }

    fn combine(&self, other: &Self, negative: bool) -> Self {
        if self.negative == negative {
            return Self::from_parts(add_magnitudes(&self.limbs, &other.limbs), negative);
        }
        let (larger, smaller, sign) = match cmp_magnitudes(&self.limbs, &other.limbs) {
            Ordering::Equal => return Self::default(),
            Ordering::Greater => (&self.limbs, &other.limbs, self.negative),
            Ordering::Less => (&other.limbs, &self.limbs, negative),
        };
        let mut difference = larger.clone();
        subtract_magnitude(&mut difference, smaller);
        Self::from_parts(difference, sign)
    }

    fn mul(&self, other: &Self) -> Self {
        if self.is_zero() || other.is_zero() {
            return Self::default();
        }
        let mut words = vec![0; self.limbs.len() + other.limbs.len()];
        multiply_words(&self.limbs, &other.limbs, &mut words);
        Self::from_parts(words, self.negative != other.negative)
    }

    /// Quotient truncates toward zero and the remainder has the numerator's sign.
    pub(crate) fn div_rem(&self, other: &Self) -> (Self, Self) {
        let (quotient, remainder) = divide_magnitudes(&self.limbs, &other.limbs);
        (Self::from_parts(quotient, self.negative != other.negative),
         Self::from_parts(remainder, self.negative))
    }

    pub(crate) fn div(&self, other: &Self) -> Self {
        self.div_rem(other).0
    }

    pub(crate) fn as_i128(&self) -> Option<i128> {
        let magnitude = match self.limbs.as_slice() {
            [] => 0,
            &[lo] => lo as u128,
            &[lo, hi] => ((hi as u128) << 64) | lo as u128,
            _ => return None,
        };
        if self.negative && magnitude == 1 << 127 {
            return Some(i128::MIN);
        }
        i128::try_from(magnitude).ok().map(|value| if self.negative { -value } else { value })
    }

    /// Unsigned little-endian bytes. The sign is reported separately.
    pub(crate) fn magnitude_le_bytes(&self) -> Vec<u8> {
        let mut bytes: Vec<u8> = self.limbs.iter().flat_map(|word| word.to_le_bytes()).collect();
        while bytes.last() == Some(&0) {
            bytes.pop();
        }
        bytes
    }

    /// Correctly rounded binary64 quotient. A quotient outside binary64's
    /// range rounds to signed infinity so the report can apply its own policy.
    pub(crate) fn ratio(&self, denominator: &Self) -> f64 {
        let sign = u64::from(self.negative != denominator.negative) << 63;
        f64::from_bits(sign | ratio_bits(&self.limbs, &denominator.limbs))
    }

    pub(crate) fn to_f64(&self) -> f64 {
        let sign = u64::from(self.negative) << 63;
        f64::from_bits(sign | ratio_bits(&self.limbs, &[1]))
    }
}

// Exact comparison at the bottom of the binary64 grid. All samples
// are integer multiples of 2^-1074. With <=100000 samples the variance
// numerator needs at most 4230 bits, separate from ledger amounts.
#[derive(Default)]
pub(crate) struct BinaryMoments { sum: WideInt, squares: WideInt }

impl BinaryMoments {
    pub(crate) fn replace(&mut self, old: f64, new: f64) {
        let (a, b) = (WideInt::binary_units(old), WideInt::binary_units(new));
        self.sum = self.sum.sub(&a).add(&b);
        self.squares = self.squares.sub(&a.mul(&a)).add(&b.mul(&b));
    }

    pub(crate) fn tiny_score(&self, x: f64, w: usize) -> f64 {
        let n = WideInt::from(w as i128);
        let d = WideInt::binary_units(x).mul(&n).sub(&self.sum);
        if d.is_zero() { return 0.; }
        let v = self.squares.mul(&n).sub(&self.sum.mul(&self.sum));
        // In subnormal units z² = d² * 2^2148 / v. The caller stays
        // in the first binade, where at most 53 bits are needed for |z|.
        let a = WideInt::from_parts(shift_left(&d.mul(&d).limbs, 2148), false);
        let (q, r) = a.div_rem(&v);
        let q = q.as_i128().unwrap();
        let k = q.isqrt();
        // Compare to (k+1/2)² = k(k+1) + 1/4, rounding ties to even.
        let mid = q.cmp(&(k*(k+1))).then_with(|| r.mul(&WideInt::from(4)).cmp(&v));
        let up = mid == Ordering::Greater || (mid == Ordering::Equal && k%2 != 0);
        let bits = k as u64 + u64::from(up);
        f64::from_bits((u64::from(d.negative)<<63) | bits)
    }
}

// Positive corporate-action multipliers. Reduce small operands first and
// allocate only when a product or a cash adjustment exceeds u128. The rolling
// blocks bound the number of factors by the observation window. The ledger's
// separate 4096-bit checks do not apply to these intermediate fractions.
#[derive(Clone)]
pub(crate) enum Ratio { Small(u128, u128), Wide(Box<(WideInt, WideInt)>) }
use Ratio::{Small, Wide};

fn gcd(mut a: u128, mut b: u128) -> u128 {
    while b != 0 { (a, b) = (b, a % b); }
    a
}

impl Ratio {
    pub(crate) fn reduced(a: u128, b: u128) -> Self {
        let g = gcd(a, b);
        Small(a/g, b/g)
    }

    fn parts(&self) -> std::borrow::Cow<'_, (WideInt, WideInt)> {
        use std::borrow::Cow;
        match self {
            Small(a,b) => Cow::Owned((WideInt::unsigned(*a), WideInt::unsigned(*b))),
            Wide(pair) => Cow::Borrowed(pair),
        }
    }

    pub(crate) fn times(&self, rhs: &Self) -> Self {
        match (self, rhs) {
            (Small(1, 1), x) | (x, Small(1, 1)) => return x.clone(),
            (&Small(a, b), &Small(c, d)) => {
                let (g, h) = (gcd(a, d), gcd(c, b));
                if let (Some(n), Some(q)) = ((a/g).checked_mul(c/h), (b/h).checked_mul(d/g)) {
                    return Small(n, q);
                }
            }
            _ => {}
        }
        let (x, y) = (self.parts(), rhs.parts());
        Wide(Box::new((x.0.mul(&y.0), x.1.mul(&y.1))))
    }

    pub(crate) fn inverse(mut self) -> Self {
        match &mut self {
            Small(a, b) => std::mem::swap(a, b),
            Wide(pair) => std::mem::swap(&mut pair.0, &mut pair.1),
        }
        self
    }

    pub(crate) fn add_cash(self, cash: u128) -> Self {
        if let Small(a, b) = self {
            if let Some(n) = cash.checked_mul(b).and_then(|x| a.checked_add(x)) {
                return Small(n, b);
            }
        }
        let (a, b) = self.parts().into_owned();
        Wide(Box::new((a.add(&b.mul(&WideInt::unsigned(cash))), b)))
    }

    #[inline]
    pub(crate) fn net(&self) -> f64 {
        match self {
            &Small(a,b) => {
                let r = ratio_u128(a.abs_diff(b), b);
                if a < b { -r } else { r }
            }
            Wide(x) => x.0.sub(&x.1).ratio(&x.1),
        }
    }
}

// The split-adjusted price ratio may use the full unsigned range. Avoid
// rounding either operand independently before the division.
#[inline]
pub(crate) fn ratio_u128(numerator: u128, denominator: u128) -> f64 {
    if numerator <= 1 << 53 && denominator <= 1 << 53 {
        return numerator as i64 as f64 / denominator as i64 as f64;
    }
    fn words(v: u128) -> ([u64; 2], usize) {
        ([v as u64, (v >> 64) as u64], (128-v.leading_zeros() as usize).div_ceil(64))
    }
    let (a, n) = words(numerator);
    let (b, m) = words(denominator);
    f64::from_bits(ratio_bits(&a[..n], &b[..m]))
}

fn trim(words: &mut Vec<u64>) {
    while words.last() == Some(&0) {
        words.pop();
    }
}

fn cmp_magnitudes(lhs: &[u64], rhs: &[u64]) -> Ordering {
    lhs.len().cmp(&rhs.len()).then_with(|| lhs.iter().rev().cmp(rhs.iter().rev()))
}

fn add_magnitudes(lhs: &[u64], rhs: &[u64]) -> Vec<u64> {
    let (longer, shorter) = if lhs.len() >= rhs.len() { (lhs, rhs) } else { (rhs, lhs) };
    let mut output = Vec::with_capacity(longer.len() + 1);
    let mut carry = 0;
    for (i, &x) in longer.iter().enumerate() {
        let sum = x as u128 + shorter.get(i).copied().unwrap_or(0) as u128 + carry;
        output.push(sum as u64);
        carry = sum >> 64;
    }
    if carry != 0 {
        output.push(carry as u64);
    }
    output
}

// The ledger uses variable-length magnitudes. Compact fold moments can
// reuse the same operations with fixed-size, stack-allocated word arrays.
fn multiply_words(lhs: &[u64], rhs: &[u64], words: &mut [u64]) {
    debug_assert_eq!(words.len(), lhs.len() + rhs.len());
    for (i, &a) in lhs.iter().enumerate() {
        let mut carry = 0;
        for (j, &b) in rhs.iter().enumerate() {
            // One word product plus two word-sized addends fits in u128.
            let sum = a as u128 * b as u128 + words[i + j] as u128 + carry;
            words[i + j] = sum as u64;
            carry = sum >> 64;
        }
        words[i + rhs.len()] = carry as u64;
    }
}

fn subtract_words(lhs: &mut [u64], rhs: &[u64]) {
    let mut borrow = false;
    for (i, word) in lhs.iter_mut().enumerate() {
        let (difference, borrowed_word) = word.overflowing_sub(rhs.get(i).copied().unwrap_or(0));
        let (difference, borrowed_bit) = difference.overflowing_sub(u64::from(borrow));
        *word = difference;
        borrow = borrowed_word || borrowed_bit;
    }
    debug_assert!(!borrow);
}

fn subtract_magnitude(lhs: &mut Vec<u64>, rhs: &[u64]) {
    subtract_words(lhs, rhs);
    trim(lhs);
}

fn bit_len(words: &[u64]) -> usize {
    words.last().map_or(0, |word| 64 * words.len() - word.leading_zeros() as usize)
}

fn shift_left(words: &[u64], bits: usize) -> Vec<u64> {
    if words.is_empty() {
        return Vec::new();
    }
    let whole = bits / 64;
    let partial = bits % 64;
    let mut output = Vec::with_capacity(whole + words.len() + 1);
    output.resize(whole, 0);
    if partial == 0 {
        output.extend_from_slice(words);
    } else {
        let mut carry = 0;
        for &word in words {
            output.push((word << partial) | carry);
            carry = word >> (64 - partial);
        }
        if carry != 0 {
            output.push(carry);
        }
    }
    output
}

fn shift_right_one(words: &mut Vec<u64>) {
    let mut carry = 0;
    for word in words.iter_mut().rev() {
        let next = *word << 63;
        *word = (*word >> 1) | carry;
        carry = next;
    }
    trim(words);
}

fn divide_magnitudes(lhs: &[u64], rhs: &[u64]) -> (Vec<u64>, Vec<u64>) {
    assert!(!rhs.is_empty(), "division by zero");
    match cmp_magnitudes(lhs, rhs) {
        Ordering::Less => return (Vec::new(), lhs.to_vec()),
        Ordering::Equal => return (vec![1], Vec::new()),
        Ordering::Greater => {}
    }
    if let [word] = rhs {
        let mut remainder = 0;
        let mut quotient = vec![0; lhs.len()];
        for (q, &n) in quotient.iter_mut().zip(lhs).rev() {
            let dividend = (remainder << 64) | n as u128;
            *q = (dividend / *word as u128) as u64;
            remainder = dividend % *word as u128;
        }
        trim(&mut quotient);
        return (quotient, if remainder == 0 { vec![] } else { vec![remainder as u64] });
    }
    // Both buffers are reused through all quotient bits, including subtraction.
    let shift = bit_len(lhs) - bit_len(rhs);
    let mut divisor = shift_left(rhs, shift);
    let mut remainder = lhs.to_vec();
    let mut quotient = vec![0; shift / 64 + 1];
    for bit in (0..=shift).rev() {
        if cmp_magnitudes(&remainder, &divisor) != Ordering::Less {
            subtract_magnitude(&mut remainder, &divisor);
            quotient[bit / 64] |= 1 << (bit % 64);
        }
        shift_right_one(&mut divisor);
    }
    trim(&mut quotient);
    (quotient, remainder)
}

fn ratio_bits(numerator: &[u64], denominator: &[u64]) -> u64 {
    assert!(!denominator.is_empty(), "division by zero");
    if numerator.is_empty() {
        return 0;
    }
    let exponent = bit_len(numerator) as i128 - bit_len(denominator) as i128;
    if exponent > 1024 {
        return f64::INFINITY.to_bits();
    }
    if exponent < -1075 {
        return 0;
    }

    // The bit-length difference is at most one above the true exponent.
    let mut exponent = exponent as i32;
    let below_power = if exponent >= 0 {
        cmp_magnitudes(numerator, &shift_left(denominator, exponent as usize)) == Ordering::Less
    } else {
        cmp_magnitudes(&shift_left(numerator, (-exponent) as usize), denominator) == Ordering::Less
    };
    exponent -= i32::from(below_power);
    if exponent > 1023 {
        return f64::INFINITY.to_bits();
    }
    if exponent < -1075 {
        return 0;
    }

    // Divide in units of one significand bit and round the exact remainder.
    // For subnormals the unit stays 2^-1074 to avoid double rounding.
    let scale = 52 - exponent.max(-1022);
    let shifted;
    let (n, d) = if scale >= 0 {
        shifted = shift_left(numerator, scale as usize);
        (shifted.as_slice(), denominator)
    } else {
        shifted = shift_left(denominator, (-scale) as usize);
        (numerator, shifted.as_slice())
    };
    let (quotient, remainder) = divide_magnitudes(n, d);
    debug_assert!(quotient.len() <= 1);
    let mut significand = quotient.first().copied().unwrap_or(0);
    let halfway = cmp_magnitudes(&shift_left(&remainder, 1), d);
    if halfway == Ordering::Greater || (halfway == Ordering::Equal && significand & 1 != 0) {
        significand += 1;
    }
    if exponent < -1022 {
        significand
    } else {
        (((exponent + 1023) as u64) << 52) + significand - (1 << 52)
    }
}

#[cfg(test)]
mod tests {
    use super::WideInt;

    fn wide(value: i128) -> WideInt {
        WideInt::from(value)
    }

    fn power_of_two(exponent: usize) -> WideInt {
        let word = wide(1 << 64);
        (0..exponent / 64).fold(wide(1i128 << (exponent % 64)), |acc, _| acc.mul(&word))
    }

    #[test]
    fn product_larger_than_bounded_storage_is_rejected() {
        let wide = WideInt::binary_units(f64::MAX);
        assert!(wide.bounded_mul(&wide).is_none());
    }

    #[test]
    fn integer_square_roots_at_word_and_ledger_boundaries() {
        use crate::money_ops::MoneyOps;
        for n in [-1, 0, 1, 2, 3, 4, 8, 9, 10, i128::MAX] {
            assert_eq!(wide(n).checked_isqrt(), n.checked_isqrt().map(wide));
        }
        for bits in [64, 65, 127, 128, 129, 1024, 2048] {
            let root = power_of_two(bits).sub(&wide(1));
            let square = root.checked_mul(&root).unwrap();
            assert_eq!(square.sub(&wide(1)).checked_isqrt(), Some(root.sub(&wide(1))));
            assert_eq!(square.checked_isqrt(), Some(root.clone()));
            assert_eq!(square.add(&wide(1)).checked_isqrt(), Some(root));
        }
        let limit = power_of_two(WideInt::MAX_BITS);
        assert_eq!(limit.sub(&wide(1)).checked_isqrt(), Some(power_of_two(2048).sub(&wide(1))));
        assert_eq!(limit.checked_isqrt(), None);
    }

    #[test]
    fn ledger_limits_exact_magnitudes_including_signed_carries() {
        use crate::money_ops::MoneyOps;
        let top = power_of_two(WideInt::MAX_BITS - 1);
        let max = top.add(&top.sub(&wide(1)));
        assert_eq!(max.checked_mul(&wide(-1)), Some(max.neg()));
        assert_eq!(max.checked_add(&max.neg()), Some(wide(0)));
        assert_eq!(max.checked_sub(&max), Some(wide(0)));
        assert_eq!(max.checked_add(&wide(1)), None);
        assert_eq!(max.neg().checked_sub(&wide(1)), None);
        assert!(crate::ledger::add(&max, &wide(1)).is_err());
        assert!(crate::ledger::sub(&max.neg(), &wide(1)).is_err());
        assert_eq!(top.checked_mul(&wide(2)), None);
        let half = power_of_two(WideInt::MAX_BITS - 2);
        assert_eq!(half.checked_mul(&wide(3)), Some(half.add(&top)));
        assert_eq!(top.sub(&wide(1)).checked_mul(&wide(3)), None);
    }

    #[test]
    fn signed_carry_and_normalized_zero() {
        let min = wide(i128::MIN);
        let max = wide(i128::MAX);
        let edge = max.add(&wide(1));
        assert_eq!(edge.as_i128(), None);
        assert_eq!(min.neg(), edge);
        assert_eq!(edge.neg().as_i128(), Some(i128::MIN));
        assert_eq!(min.sub(&wide(1)).as_i128(), None);
        assert!(min.is_negative());
        assert!(max.is_odd());
        assert!(!edge.is_odd());
        assert!(min.add(&edge).is_zero());
        assert!(!wide(0).neg().is_negative());
        assert_eq!(edge.magnitude_le_bytes(), [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 128]);
        assert_eq!(min.abs(), edge);
    }

    #[test]
    fn arithmetic_multiplies_and_divides_across_words() {
        let a = power_of_two(192).sub(&wide(1));
        let b = power_of_two(128).add(&wide(3));
        let c = a.mul(&b);
        let shifted = c.add(&wide(7));
        let product_bytes = c.magnitude_le_bytes();
        assert_eq!(
            product_bytes,
            [
                253, 255, 255, 255, 255, 255, 255, 255,
                255, 255, 255, 255, 255, 255, 255, 255,
                254, 255, 255, 255, 255, 255, 255, 255,
                2, 0, 0, 0, 0, 0, 0, 0,
                0, 0, 0, 0, 0, 0, 0, 0, 1,
            ],
        );
        assert_eq!(shifted.div_rem(&b), (a.clone(), wide(7)));
        assert_eq!(shifted.neg().div_rem(&b), (a.neg(), wide(-7)));
        assert_eq!(shifted.neg().div_rem(&b.neg()), (a, wide(-7)));
        assert_eq!(wide(i128::MIN).div_rem(&wide(-1)), (power_of_two(127), wide(0)));
    }

    #[test]
    fn unsigned_ratios_round_once_before_and_after_the_high_bit() {
        for shift in [0, 32, 72] {
            let d = 12_u128 << shift;
            let n = ((1_u128 << 52)-1)*d;
            assert_eq!(super::ratio_u128(n, d), ((1_u64 << 52)-1) as f64);
            assert_eq!(super::ratio_u128(0, d), 0.);
        }
        assert_eq!(super::ratio_u128(u128::MAX, 1 << 127), 2.);
        assert_eq!(super::ratio_u128(1, u128::MAX), 2_f64.powi(-128));
    }

    #[test]
    fn ratios_round_to_even_across_normal_and_subnormal_values() {
        let denominator = power_of_two(53);
        assert_eq!(denominator.add(&wide(1)).ratio(&denominator).to_bits(), 1.0f64.to_bits());
        assert_eq!(denominator.add(&wide(3)).ratio(&denominator).to_bits(), 1.0f64.to_bits() + 2);
        let half_minimum = power_of_two(1075);
        assert_eq!(wide(1).ratio(&half_minimum).to_bits(), 0);
        assert_eq!(wide(-1).ratio(&half_minimum).to_bits(), (-0.0f64).to_bits());
        assert_eq!(wide(3).ratio(&half_minimum).to_bits(), 2);
        assert_eq!(denominator.sub(&wide(1)).ratio(&half_minimum).to_bits(), f64::MIN_POSITIVE.to_bits());
        assert_eq!(denominator.sub(&wide(2)).ratio(&half_minimum).to_bits(), f64::MIN_POSITIVE.to_bits() - 1);
    }

    #[test]
    fn ratio_divides_before_applying_floating_range() {
        let huge = power_of_two(4096);
        assert_eq!(huge.mul(&wide(3)).ratio(&huge.mul(&wide(2))), 1.5);
        assert_eq!(wide(0).ratio(&huge.neg()).to_bits(), (-0.0f64).to_bits());
        let boundary = power_of_two(1024).sub(&power_of_two(970));
        assert_eq!(boundary.ratio(&wide(1)), f64::INFINITY);
        assert_eq!(boundary.sub(&wide(1)).ratio(&wide(1)), f64::MAX);
    }
}
