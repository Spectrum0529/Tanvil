//! Per-run terminal state. Only open quotes and events up to this day are observed.
use super::*;
use crate::config::DelistMode;

#[derive(Default)]
pub(super) struct Delistings {
    delisted: Vec<bool>,
    explicit: Vec<bool>,
    ever_quoted: Vec<bool>,
    stale: Vec<u32>,
    cursor: usize,
}

impl Delistings {
    #[inline]
    pub(super) fn enabled(m: &MarketBuffer, c: &Config) -> bool {
        c.delist_mode == DelistMode::Haircut
            || c.delist_mode != DelistMode::Off && !m.delist_price_atoms.is_empty()
    }

    pub(super) fn start(m: &MarketBuffer, c: &Config, warmup: Range<usize>) -> Self {
        let mut state = Self {
            delisted: vec![false; m.n],
            explicit: vec![false; m.n],
            cursor: m.delist_events.partition_point(|&(d, _, _)| d < warmup.start),
            ..Self::default()
        };
        if c.delist_mode == DelistMode::Haircut {
            state.ever_quoted.resize(m.n, false);
            state.stale.resize(m.n, 0);
        }
        for d in warmup { state.advance(m, c, d); }
        state
    }

    #[inline]
    pub(super) fn blocked(&self, j: usize) -> bool {
        self.delisted.get(j).copied().unwrap_or(false)
    }

    pub(super) fn advance(&mut self, m: &MarketBuffer, c: &Config, day: usize) {
        while let Some(&(d, j, _)) = m.delist_events.get(self.cursor) {
            if d != day { break; }
            self.cursor += 1;
            self.delisted[j] = true;
            self.explicit[j] = true;
        }
        if let Some(threshold) = c.delist_stale_days {
            for (j, &open) in m.open_atoms[day*m.n..(day+1)*m.n].iter().enumerate() {
                if self.explicit[j] { continue; }
                if open > 0 {
                    self.ever_quoted[j] = true;
                    self.stale[j] = 0;
                    self.delisted[j] = false;
                } else if self.ever_quoted[j] && !self.delisted[j] {
                    self.stale[j] += 1;
                    self.delisted[j] = self.stale[j] >= threshold;
                }
            }
        }
    }

    pub(super) fn settle<M: MoneyOps>(m: &MarketBuffer, c: &Config, k: usize,
                                      shares: &M, mark: &M) -> Result<M> {
        let price = match m.delist_price_atoms.get(k) {
            Some(&px) if px >= 0 => M::from(px.into()),
            _ => {
                let rate = c.delist_haircut_bps.ok_or("missing haircut for delisting")?;
                portion(mark, &M::from(BASIS - Money::from(rate)), Rounding::HalfEven)?
            }
        };
        mul(shares, &price)
    }
}
