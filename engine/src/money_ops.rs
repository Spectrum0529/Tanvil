use crate::wide_int::WideInt;
use std::fmt::Debug;

pub(crate) trait MoneyOps: Clone + Default + Ord + Debug + From<i128> + Send + Sync + 'static {
    const IS_WIDE: bool;

    fn checked_add(&self, rhs: &Self) -> Option<Self>;
    fn checked_sub(&self, rhs: &Self) -> Option<Self>;
    fn checked_mul(&self, rhs: &Self) -> Option<Self>;
    fn checked_div(&self, rhs: &Self) -> Option<Self>;
    fn checked_div_rem(&self, rhs: &Self) -> Option<(Self, Self)>;
    fn checked_isqrt(&self) -> Option<Self>;
    fn checked_neg(&self) -> Option<Self>;
    fn checked_abs(&self) -> Option<Self>;
    fn is_zero(&self) -> bool;
    fn is_negative(&self) -> bool;
    fn is_odd(&self) -> bool;
    fn as_i128(&self) -> Option<i128>;
    fn to_f64(&self) -> f64;
    fn ratio(&self, denominator: &Self) -> f64;
    fn magnitude_le_bytes(&self) -> Vec<u8>;

    /// Ledger NAVs are nonnegative, so their signed difference always fits.
    /// Dividing first can turn distinct gains into a false constant series.
    #[inline]
    fn return_since(&self, base: &Self) -> f64 {
        if base <= &Self::default() || self == base { return 0.; }
        self.checked_sub(base).expect("difference of nonnegative NAVs").ratio(base).min(f64::MAX)
    }
}

impl MoneyOps for i128 {
    const IS_WIDE: bool = false;

    #[inline]
    fn checked_add(&self, rhs: &Self) -> Option<Self> { i128::checked_add(*self, *rhs) }

    #[inline]
    fn checked_sub(&self, rhs: &Self) -> Option<Self> { i128::checked_sub(*self, *rhs) }

    #[inline]
    fn checked_mul(&self, rhs: &Self) -> Option<Self> { i128::checked_mul(*self, *rhs) }

    #[inline]
    fn checked_div(&self, rhs: &Self) -> Option<Self> { i128::checked_div(*self, *rhs) }

    #[inline]
    fn checked_div_rem(&self, rhs: &Self) -> Option<(Self, Self)> {
        let quotient = i128::checked_div(*self, *rhs)?;
        Some((quotient, *self % *rhs))
    }

    #[inline]
    fn checked_isqrt(&self) -> Option<Self> { i128::checked_isqrt(*self) }

    #[inline]
    fn checked_neg(&self) -> Option<Self> { i128::checked_neg(*self) }

    #[inline]
    fn checked_abs(&self) -> Option<Self> { i128::checked_abs(*self) }

    #[inline]
    fn is_zero(&self) -> bool { *self == 0 }

    #[inline]
    fn is_negative(&self) -> bool { i128::is_negative(*self) }

    #[inline]
    fn is_odd(&self) -> bool { *self & 1 != 0 }

    #[inline]
    fn as_i128(&self) -> Option<i128> { Some(*self) }

    #[inline]
    fn to_f64(&self) -> f64 {
        if let Ok(small) = i64::try_from(*self) { small as f64 } else { *self as f64 }
    }

    #[inline]
    fn ratio(&self, denominator: &Self) -> f64 {
        let q = crate::wide_int::ratio_u128(self.unsigned_abs(), denominator.unsigned_abs());
        if (*self < 0) != (*denominator < 0) { -q } else { q }
    }

    fn magnitude_le_bytes(&self) -> Vec<u8> { self.unsigned_abs().to_le_bytes().to_vec() }
}

impl MoneyOps for WideInt {
    const IS_WIDE: bool = true;

    fn checked_add(&self, rhs: &Self) -> Option<Self> { self.bounded_add(rhs) }

    fn checked_sub(&self, rhs: &Self) -> Option<Self> { self.bounded_sub(rhs) }

    fn checked_mul(&self, rhs: &Self) -> Option<Self> { self.bounded_mul(rhs) }

    fn checked_div(&self, rhs: &Self) -> Option<Self> { (!rhs.is_zero()).then(|| self.div(rhs)) }

    fn checked_div_rem(&self, rhs: &Self) -> Option<(Self, Self)> {
        (!rhs.is_zero()).then(|| self.div_rem(rhs))
    }

    fn checked_isqrt(&self) -> Option<Self> { self.bounded_isqrt() }

    fn checked_neg(&self) -> Option<Self> { Some(self.neg()) }

    fn checked_abs(&self) -> Option<Self> { Some(self.abs()) }

    fn is_zero(&self) -> bool { WideInt::is_zero(self) }

    fn is_negative(&self) -> bool { WideInt::is_negative(self) }

    fn is_odd(&self) -> bool { WideInt::is_odd(self) }

    fn as_i128(&self) -> Option<i128> { WideInt::as_i128(self) }

    fn to_f64(&self) -> f64 { WideInt::to_f64(self) }

    fn ratio(&self, denominator: &Self) -> f64 { WideInt::ratio(self, denominator) }

    fn magnitude_le_bytes(&self) -> Vec<u8> { WideInt::magnitude_le_bytes(self) }
}
