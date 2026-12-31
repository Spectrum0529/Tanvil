//! Prices are per quoted unit, on an ACT/365 clock. Sensitivities use absolute changes.
use pyo3::{exceptions::PyValueError, prelude::*};

const INV_SQRT_2PI: f64 = 0.3989422804014327;
const MAX_VOL: f64 = 5.;
pub(crate) const MAX_OBSERVED_IV: f64 = 100.;
type Point = [f64; 6];
type Estimate = std::result::Result<(f64, Point), &'static str>;

fn normal(x: f64) -> f64 {
    if x.abs() >= 8.3 { return if x > 0. { 1. } else { 0. }; }
    // Integrate the normal density via the convergent series for (Phi(x)-1/2)/phi(x).
    let mut term = x;
    let mut sum = x;
    for i in (3..301).step_by(2) {
        term *= x*x / i as f64;
        let next = sum+term;
        if sum == next { break; }
        sum = next;
    }
    (0.5 + INV_SQRT_2PI*(-0.5*x*x).exp()*sum).clamp(0.,1.)
}

#[derive(Clone, Copy)]
pub(crate) struct Model<'a> {
    pub spot: f64,
    pub strike: f64,
    pub years: f64,
    pub rate: f64,
    pub carry_cost: f64,
    pub put: bool,
    pub american: bool,
    pub forward: bool,
    pub dividends: &'a [(f64,f64)],
}

impl Model<'_> {
    fn sign(self) -> f64 { if self.put { -1. } else { 1. } }

    fn closed(self) -> bool {
        // Swapping spot and strike exchanges the two rates for a put.
        // Here the discounted European lower bound dominates immediate exercise.
        let (r,q) = if self.put { (self.carry_cost,self.rate) } else { (self.rate,self.carry_cost) };
        self.dividends.is_empty() && (!self.american || q<=0. && q<=r)
    }

    fn resolved(self, vol: f64) -> bool {
        let deviation = vol*self.years.sqrt();
        self.closed() || (1e-5..=2.5).contains(&deviation)
            && (self.spot/self.strike).ln().abs() + (self.rate-self.carry_cost).abs()*self.years < 8.
    }

    fn black(self, vol: f64) -> Point {
        let (s,t,r,k,z) = (self.spot,self.years,self.rate,self.strike,self.sign());
        let q = if self.forward { r } else { self.carry_cost };
        let carry = (-q*t).exp();
        let width = vol*t.sqrt();
        let d = ((s/k).ln()+(r-q)*t)/width + 0.5*width;
        let delta = z*carry*normal(z*d);
        let strike_pv = z*k*(-r*t).exp()*normal(z*(d-width));
        let price = (s*delta-strike_pv).max(0.);
        let gamma = carry*INV_SQRT_2PI*(-0.5*d*d).exp()/(s*width);
        let cash_gamma = gamma*s*s*vol;
        [price,delta,gamma,cash_gamma*t,q*s*delta-r*strike_pv-0.5*cash_gamma*vol,
            if self.forward { -t*price } else { t*strike_pv }]
    }

    // Backward log-price finite differences. Split time exactly at each ex-date;
    // damp every fresh kink before resuming Crank-Nicolson with early exercise.
    fn grid(self, vol: f64) -> [f64;3] {
        let (s,k,t,r,z) = (self.spot,self.strike,self.years,self.rate,self.sign());
        let log_spot = (s/k).ln();
        let drift = r-self.carry_cost-0.5*vol*vol;
        let width = (log_spot.abs()+6.*vol*t.sqrt()+drift.abs()*t).clamp(0.04,60.);
        // An imminent dividend creates a second kink close to the valuation time.
        const FINE: usize = 1200;
        let n = if self.dividends.first().is_some_and(|x| x.0 < t/20.) { FINE } else { 400 };
        let center = n as f64/2.;
        let dx = width/center;
        let mut workspace = [0.;4*(FINE+1)];
        let (prices,tail) = workspace[..4*(n+1)].split_at_mut(n+1);
        let (values,tail) = tail.split_at_mut(n+1);
        let (buffer,inverse) = tail.split_at_mut(n+1);
        let intrinsic = |x: f64| (z*(x-k)).max(0.);
        for (i,px) in prices.iter_mut().enumerate() {
            *px = k*((i as f64-center)*dx).exp();
            values[i] = intrinsic(*px);
        }
        // Cell average of the linear payoff kink over one local spot step.
        values[n/2] = k*dx/8.;
        let exercise = |i: usize,x: f64| x.max(if self.american { intrinsic(prices[i]) } else { 0. });
        // Match both log drift (u-l)*dx and stock carry l*down+u*up.
        // up+down = -up*down avoids cancellation. Upwind if a rate would be negative.
        let (down,up,carry) = ((-dx).exp_m1(),dx.exp_m1(),r-self.carry_cost);
        let variance = ((2.*carry-drift*(up-down)/dx)/(-up*down)).max(carry/down).max(carry/up);
        let u = ((carry-variance*down)/(up-down)).clamp(0.,variance);
        let l = variance-u;
        let mut end = t;
        let mut tail_delta = z;
        for &(start,div) in self.dividends.iter().rev().chain([&(0.,0.)]) {
            // Ikonen-Toivanen splitting. Restart the exercise multiplier at each ex-date.
            let mut dual = [0.; FINE+1];
            let steps = ((end-start)/t*200.).ceil().max(12.) as usize;
            let h = (end-start)/steps as f64;
            let (a,b,c) = (l*h/2.,1.+(variance+r)*h/2.,u*h/2.);
            for i in 1..n { inverse[i] = 1./(b-a*c*inverse[i-1]); }
            for step in 0..=steps {
                let damp = step < 2;
                let dt = if damp { h*0.5 } else { h };
                // The deep ITM tail is affine. Its slope has already
                // accrued carry from maturity to the preceding time step.
                let (dr,dq) = ((-r*dt).exp(),(-self.carry_cost*dt).exp());
                let (itm,otm) = if self.put { (0,n) } else { (n,0) };
                let continuation = values[itm]*dr+prices[itm]*tail_delta*(dq-dr);
                buffer[itm] = exercise(itm,continuation);
                buffer[otm] = exercise(otm,values[otm]*dr);
                tail_delta = if self.american && buffer[itm]>continuation { z } else { tail_delta*dq };
                for i in 1..n {
                    let rhs = if damp { values[i] } else { a*values[i-1]+(2.-b)*values[i]+c*values[i+1] };
                    buffer[i] = (rhs+dt*dual[i]+a*buffer[i-1])*inverse[i];
                }
                values[n] = buffer[n];
                for i in (1..n).rev() { values[i] = buffer[i]+c*inverse[i]*values[i+1]; }
                values[0] = buffer[0];
                if self.american {
                    let inv = 1./dt;
                    for i in 1..n {
                        let free = values[i]-dt*dual[i];
                        values[i] = exercise(i,free);
                        dual[i] = (values[i]-free)*inv;
                    }
                }
            }
            if div > 0. {
                let mut j = 0;
                for (i,&px) in prices.iter().enumerate() {
                    let ex = (px-div).max(0.);
                    while j+1 < n && prices[j+1] < ex { j += 1; }
                    let (x,y) = (values[j],values[j+1]);
                    let v = if j==0 || j+2>n {
                        x+(ex-prices[j])/(prices[j+1]-prices[j])*(y-x)
                    } else {
                        // Match the log grid without overshooting the local price range.
                        cubic(values,j,(ex/prices[j]).ln()/dx)[0].clamp(x.min(y),x.max(y))
                    };
                    buffer[i] = exercise(i,v);
                }
                values.copy_from_slice(buffer);
            }
            end = start;
        }
        // Use one cubic through four adjacent values for price and both derivatives.
        let x = log_spot/dx+center;
        let i = (x.floor() as usize).clamp(1,n-2);
        let w = x-i as f64;
        let [price,d,g] = cubic(values,i,w);
        let slope = d/dx;
        [exercise_at(self,price),slope/s,(g/(dx*dx)-slope)/(s*s)]
    }

    pub fn risk(self, vol: f64) -> Point {
        if self.closed() { return self.black(vol); }
        let [p,d,g] = self.grid(vol);
        let intrinsic = self.sign()*(self.spot-self.strike);
        if self.american && intrinsic>0. && p-intrinsic<=self.strike*1e-8 {
            return [intrinsic,self.sign(),0.,0.,0.,0.];
        }
        let dv = 0.001_f64.min(0.5*vol);
        let v = (self.grid(vol+dv)[0]-self.grid(vol-dv)[0])/(2.*dv);
        let bumped = |x| Self { rate:self.rate+x,..self }.grid(vol)[0];
        let rho = (bumped(0.001)-bumped(-0.001))/0.002;
        let theta = self.rate*p-(self.rate-self.carry_cost)*self.spot*d-0.5*(vol*self.spot).powi(2)*g;
        [p,d,g,v,theta,rho]
    }

    pub fn solve(self, target: f64, full: bool) -> Estimate {
        let (s,k,t,r) = (self.spot,self.strike,self.years,self.rate);
        if t <= 0. { return Err("expired"); }
        let disc = (-r*t).exp();
        let q = if self.forward { r } else { self.carry_cost };
        let prepaid = s*(-q*t).exp();
        let intrinsic = (self.sign()*(s-k)).max(0.);
        let mut lower = (self.sign()*(prepaid-k*disc)).max(0.);
        let mut upper = if self.put { k*disc } else { prepaid };
        if !self.closed() && (s/k).ln().abs()+(r-q).abs()*t>=8. { return Err("outside_grid"); }
        if !self.dividends.is_empty() {
            if !self.put { lower = 0.; }
            else if !self.american && target<=lower && lower>0. { return Err("out_of_bounds"); }
        }
        if self.american {
            lower = lower.max(intrinsic);
            upper = upper.max(if self.put { k } else { s });
        }
        let tolerance = 1e-12*s.max(k);
        if target < lower-tolerance || target > upper+tolerance { return Err("out_of_bounds"); }
        if target <= lower+tolerance {
            return Err(if self.american && intrinsic > 0. && !self.closed() { "non_unique" } else { "low_vega" });
        }
        let (mut lo,mut hi) = (0.,MAX_VOL);
        let mut vol = 0.25;
        let mut previous = None;
        for _ in 0..48 {
            if !self.resolved(vol) {
                if vol*t.sqrt()<1e-5 { return Err("low_vega"); }
                hi = vol;
                if hi-lo<1e-8 { return Err("outside_grid"); }
                vol = (lo+hi)*0.5;
                continue;
            }
            let [price,delta,gamma,vega,theta,rho] = if self.closed() { self.black(vol) }
                else { let [p,d,g] = self.grid(vol); [p,d,g,0.,0.,0.] };
            let diff = price-target;
            if diff.abs() <= tolerance {
                let point = if self.closed() || !full { [price,delta,gamma,vega,theta,rho] } else { self.risk(vol) };
                if (full || self.closed()) && point[3] < s*1e-8 { return Err("low_vega"); }
                return Ok((vol,point));
            }
            if diff > 0. { hi = vol; } else { lo = vol; }
            // Numerical prices use a bracketed secant. Black vega seeds the first step.
            let slope = if self.closed() { vega } else if let Some((x,y)) = previous {
                (diff-y)/(vol-x)
            } else { self.black(vol)[3] };
            previous = Some((vol,diff));
            let next = vol-diff/slope;
            vol = if next > lo && next < hi { next } else { 0.5*(lo+hi) };
        }
        Err(if lo > MAX_VOL-1e-6 { "above_vol_limit" } else { "no_convergence" })
    }
}

fn cubic(values: &[f64], i: usize, w: f64) -> [f64;3] {
    let a = values[i+1]-values[i];
    let b = a-values[i]+values[i-1];
    let c = values[i+2]-values[i+1]-a-b;
    [values[i]+w*(a+0.5*(w-1.)*(b+(w+1.)*c/3.)),
        a+(w-0.5)*b+(0.5*w*w-1./6.)*c,b+w*c]
}

fn exercise_at(m: Model<'_>, price: f64) -> f64 {
    if m.american { price.max(m.sign()*(m.spot-m.strike)) } else { price }.max(0.)
}

// A regular and a special dividend at the same instant form a single
// jump. There must be no zero-duration integration step between them.
pub(crate) fn merge_cash(rows: &mut Vec<(f64,f64)>) {
    rows.dedup_by(|a,b| {
        if a.0!=b.0 { return false; }
        b.1 += a.1;
        true
    });
}

fn validate(model: Model<'_>, valid_input: bool) -> PyResult<()> {
    let Model { spot,strike,years,rate,carry_cost,american,forward,dividends,.. } = model;
    if ![spot,strike].iter().all(|x| (1e-8..=1e13).contains(x)) || !(0.0..=50.).contains(&years)
        || !(rate.abs() <= 1. && carry_cost.abs() <= 1.) || (spot/strike).ln().abs()>20.
        || forward && (american || !dividends.is_empty() || carry_cost != 0.)
        || dividends.len()>200 || dividends.windows(2).any(|w| w[0].0 > w[1].0)
        || dividends.iter().any(|&(d,x)| !(d>0. && d<years && x>0. && x<=1e13))
        || !valid_input {
        return Err(PyValueError::new_err("invalid option model parameters"));
    }
    Ok(())
}

// Price-only revaluation for both axes and single shocks. Observed IVs
// need no inversion. The finite-difference resolution guard still applies.
#[pyfunction]
pub(crate) fn option_grid(py: Python<'_>, spot: f64, strike: f64, years: f64, rate: f64, carry_cost: f64,
    put: bool, american: bool, mut dividends: Vec<(f64,f64)>, iv: f64, external: bool,
    changes: Vec<(f64,f64)>, shocks: Vec<(f64,f64,f64,f64)>) -> PyResult<Vec<Option<f64>>> {
    if changes.len()>121 || shocks.len()>16 { return Err(PyValueError::new_err("stress grid too large")); }
    let valid_vol = |vol| (0.00001..=if external { MAX_OBSERVED_IV } else { MAX_VOL }).contains(&vol);
    validate(Model { spot,strike,years,rate,carry_cost,put,american,forward:false,dividends:&dividends },valid_vol(iv))?;
    merge_cash(&mut dividends);
    let price = |s: f64,v: f64,r: f64,dt: f64| {
        if !(1e-8..=1e13).contains(&s) || !valid_vol(v) || !(0.0..=years).contains(&dt)
            || !(-1.0..=1.0).contains(&r) || (s/strike).ln().abs()>20. { return None; }
        if years==dt { return Some((if put { strike-s } else { s-strike }).max(0.)); }
        let shifted;
        let cash = if dt==0. { &dividends } else {
            shifted = dividends.iter().filter(|x| x.0>dt).map(|&(d,x)| (d-dt,x)).collect();
            &shifted
        };
        let m = Model { spot:s,strike,years:years-dt,rate:r,carry_cost,put,american,forward:false,dividends:cash };
        if !m.resolved(v) { return None; }
        let p = if m.closed() { m.black(v)[0] } else { m.grid(v)[0] };
        p.is_finite().then_some(p)
    };
    Ok(py.detach(|| {
        let initial = price(spot,iv,rate,0.);
        let grid = changes.into_iter().map(|(ds,dv)| (spot*(1.+ds),iv+dv,rate,0.));
        let single = shocks.into_iter().map(|(ds,dv,dr,dt)| (spot+ds,iv+dv,rate+dr,dt));
        grid.chain(single).map(|(s,v,r,t)| {
            if (s,v,r,t)==(spot,iv,rate,0.) { return Some(0.); }
            let base = initial?;
            Some(price(s,v,r,t)?-base)
        }).collect()
    }))
}

#[pyfunction]
pub(crate) fn option_risk(py: Python<'_>, spot: f64, strike: f64, years: f64, rate: f64,
    carry_cost: f64, put: bool, american: bool, forward: bool, mut dividends: Vec<(f64,f64)>,
    value: f64, invert: bool) -> PyResult<(&'static str, Option<f64>, Option<Point>)> {
    let valid = if invert { (0.0..=1e15).contains(&value) } else { (0.00001..=MAX_VOL).contains(&value) };
    validate(Model { spot,strike,years,rate,carry_cost,put,american,forward,dividends:&dividends },valid)?;
    merge_cash(&mut dividends);
    let model = Model { spot,strike,years,rate,carry_cost,put,american,forward,dividends:&dividends };
    let estimate = py.detach(|| if invert { model.solve(value,true) }
        else if years==0. { Err("expired") }
        else if !model.resolved(value) { Err("outside_grid") }
        else { Ok((value,model.risk(value))) });
    Ok(match estimate {
        Ok((v,greeks)) if greeks.iter().all(|x| x.is_finite()) => ("ok",Some(v),Some(greeks)),
        Ok(_) => ("unstable",None,None),
        Err(status) => (status,None,None),
    })
}
