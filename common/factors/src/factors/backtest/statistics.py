"""Anti-overfitting backtest statistics: Walk-Forward IS/OOS, Bootstrap CI, and Deflated Sharpe (#1996)."""

from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from statistics import NormalDist
from typing import Any

from factors.backtest.engine import Valuation, performance

_EULER_MASCHERONI = 0.5772156649015329
_DAYS_PER_YEAR = 365.25
_STD_NORM = NormalDist()


@dataclass(frozen=True)
class WalkForwardSplit:
    is_sessions: int
    oos_sessions: int
    is_cagr: Decimal | None
    oos_cagr: Decimal | None
    is_sharpe: Decimal | None
    oos_sharpe: Decimal | None
    is_max_drawdown: Decimal
    oos_max_drawdown: Decimal
    oos_sharpe_retention: Decimal | None


@dataclass(frozen=True)
class BootstrapConfidenceInterval:
    n_resamples: int
    sharpe_ci_low: Decimal | None
    sharpe_ci_high: Decimal | None
    cagr_ci_low: Decimal | None
    cagr_ci_high: Decimal | None


@dataclass(frozen=True)
class DeflatedSharpeSummary:
    probabilistic_sharpe: Decimal | None
    deflated_sharpe: Decimal | None
    expected_max_null_sharpe: Decimal | None
    skewness: Decimal | None
    excess_kurtosis: Decimal | None
    trial_count: int


@dataclass(frozen=True)
class StatisticalValidation:
    observations: int
    t_stat: Decimal | None
    p_value: Decimal | None
    walk_forward: WalkForwardSplit | None
    bootstrap_95_ci: BootstrapConfidenceInterval
    deflated_sharpe: DeflatedSharpeSummary

    def to_payload(self) -> dict[str, Any]:
        wf = self.walk_forward
        ci = self.bootstrap_95_ci
        dsr = self.deflated_sharpe
        return {
            "observations": self.observations,
            "t_stat": _str(self.t_stat),
            "p_value": _str(self.p_value),
            "walk_forward": (
                None
                if wf is None
                else {
                    "is_sessions": wf.is_sessions,
                    "oos_sessions": wf.oos_sessions,
                    "is_cagr": _str(wf.is_cagr),
                    "oos_cagr": _str(wf.oos_cagr),
                    "is_sharpe": _str(wf.is_sharpe),
                    "oos_sharpe": _str(wf.oos_sharpe),
                    "is_max_drawdown": _str(wf.is_max_drawdown),
                    "oos_max_drawdown": _str(wf.oos_max_drawdown),
                    "oos_sharpe_retention": _str(wf.oos_sharpe_retention),
                }
            ),
            "bootstrap_95_ci": {
                "n_resamples": ci.n_resamples,
                "sharpe_ci_low": _str(ci.sharpe_ci_low),
                "sharpe_ci_high": _str(ci.sharpe_ci_high),
                "cagr_ci_low": _str(ci.cagr_ci_low),
                "cagr_ci_high": _str(ci.cagr_ci_high),
            },
            "deflated_sharpe": {
                "probabilistic_sharpe": _str(dsr.probabilistic_sharpe),
                "deflated_sharpe": _str(dsr.deflated_sharpe),
                "expected_max_null_sharpe": _str(dsr.expected_max_null_sharpe),
                "skewness": _str(dsr.skewness),
                "excess_kurtosis": _str(dsr.excess_kurtosis),
                "trial_count": dsr.trial_count,
            },
        }


def _str(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def _dec(value: float | None, places: str = "0.0001") -> Decimal | None:
    if value is None or not math.isfinite(value):
        return None
    return Decimal(f"{value:.10f}").quantize(Decimal(places))


def _rebase_segment(segment: Sequence[Valuation]) -> list[Valuation]:
    base_nav = segment[0].cum_nav
    if base_nav <= 0:
        return list(segment)
    out: list[Valuation] = []
    peak = Decimal("1")
    for item in segment:
        nav = item.cum_nav / base_nav
        peak = max(peak, nav)
        out.append(replace(item, cum_nav=nav, drawdown=(peak - nav) / peak))
    return out


def _walk_forward(
    valuations: Sequence[Valuation],
    *,
    risk_free_annual: Decimal,
    is_fraction: Decimal,
) -> WalkForwardSplit | None:
    split_idx = int(Decimal(len(valuations)) * is_fraction)
    if split_idx < 10 or (len(valuations) - split_idx) < 10:
        return None
    is_seg = valuations[:split_idx]
    oos_seg = _rebase_segment(valuations[split_idx:])
    is_perf = performance(is_seg, risk_free_annual=risk_free_annual)
    oos_perf = performance(oos_seg, risk_free_annual=risk_free_annual)
    retention: Decimal | None = None
    if is_perf.sharpe is not None and oos_perf.sharpe is not None and is_perf.sharpe > 0:
        retention = (oos_perf.sharpe / is_perf.sharpe).quantize(Decimal("0.0001"))
    return WalkForwardSplit(
        is_sessions=len(is_seg),
        oos_sessions=len(oos_seg),
        is_cagr=_dec(float(is_perf.cagr)) if is_perf.cagr is not None else None,
        oos_cagr=_dec(float(oos_perf.cagr)) if oos_perf.cagr is not None else None,
        is_sharpe=_dec(float(is_perf.sharpe)) if is_perf.sharpe is not None else None,
        oos_sharpe=_dec(float(oos_perf.sharpe)) if oos_perf.sharpe is not None else None,
        is_max_drawdown=_dec(float(is_perf.max_drawdown)) or Decimal("0"),
        oos_max_drawdown=_dec(float(oos_perf.max_drawdown)) or Decimal("0"),
        oos_sharpe_retention=retention,
    )


def _bootstrap_ci(
    returns: Sequence[float],
    *,
    daily_rf: float,
    sessions_per_year: float,
    years: float,
    seed_key: str,
    n_bootstrap: int,
) -> BootstrapConfidenceInterval:
    n = len(returns)
    if n < 5 or years <= 0 or sessions_per_year <= 0 or n_bootstrap < 20:
        return BootstrapConfidenceInterval(n_bootstrap, None, None, None, None)
    digest = hashlib.sha256(seed_key.encode("utf-8")).hexdigest()
    rng = random.Random(int(digest[:16], 16))
    root = math.sqrt(sessions_per_year)
    sharpes: list[float] = []
    cagrs: list[float] = []
    for _ in range(n_bootstrap):
        sample = [returns[rng.randrange(n)] for _ in range(n)]
        excess = [r - daily_rf for r in sample]
        mean = sum(excess) / n
        var = sum((x - mean) ** 2 for x in excess) / (n - 1)
        if var > 0:
            sharpes.append((mean / math.sqrt(var)) * root)
        log_ret = 0.0
        valid = True
        for r in sample:
            if 1.0 + r <= 0:
                valid = False
                break
            log_ret += math.log(1.0 + r)
        if valid:
            cagrs.append(math.exp(log_ret / years) - 1.0)
    sharpes.sort()
    cagrs.sort()

    def _bounds(vals: list[float]) -> tuple[Decimal | None, Decimal | None]:
        if len(vals) < 10:
            return None, None
        lo = vals[int(0.025 * len(vals))]
        hi = vals[min(len(vals) - 1, int(0.975 * len(vals)))]
        return _dec(lo), _dec(hi)

    s_lo, s_hi = _bounds(sharpes)
    c_lo, c_hi = _bounds(cagrs)
    return BootstrapConfidenceInterval(n_bootstrap, s_lo, s_hi, c_lo, c_hi)


def _deflated_sharpe(
    excess: Sequence[float],
    *,
    sessions_per_year: float,
    trial_count: int,
) -> DeflatedSharpeSummary:
    n = len(excess)
    m_trials = max(1, int(trial_count))
    if n < 5 or sessions_per_year <= 0:
        return DeflatedSharpeSummary(None, None, None, None, None, m_trials)
    mean = sum(excess) / n
    var = sum((x - mean) ** 2 for x in excess) / (n - 1)
    if var <= 0:
        return DeflatedSharpeSummary(None, None, None, None, None, m_trials)
    std = math.sqrt(var)
    sr_daily = mean / std
    z_scores = [(x - mean) / std for x in excess]
    skew = sum(z**3 for z in z_scores) / n
    pearson_kurt = max(1.0, sum(z**4 for z in z_scores) / n)
    excess_kurt = pearson_kurt - 3.0

    # Variance of estimated daily Sharpe under non-normal returns (Bailey & Lopez de Prado, 2014).
    denom_sq = max(1e-12, 1.0 - skew * sr_daily + ((pearson_kurt - 1.0) / 4.0) * (sr_daily**2))
    sr_se = math.sqrt(denom_sq / (n - 1))
    psr = _STD_NORM.cdf(sr_daily / sr_se) if sr_se > 0 else 0.5

    if m_trials <= 1:
        exp_max_daily = 0.0
        dsr = psr
    else:
        p1 = 1.0 - 1.0 / m_trials
        p2 = 1.0 - 1.0 / (m_trials * math.e)
        z1 = _STD_NORM.inv_cdf(min(0.999999999, max(1e-9, p1)))
        z2 = _STD_NORM.inv_cdf(min(0.999999999, max(1e-9, p2)))
        trial_std_daily = 1.0 / math.sqrt(n)
        exp_max_daily = trial_std_daily * ((1.0 - _EULER_MASCHERONI) * z1 + _EULER_MASCHERONI * z2)
        dsr = _STD_NORM.cdf((sr_daily - exp_max_daily) / sr_se) if sr_se > 0 else 0.0

    exp_max_ann = exp_max_daily * math.sqrt(sessions_per_year)
    return DeflatedSharpeSummary(
        probabilistic_sharpe=_dec(psr),
        deflated_sharpe=_dec(dsr),
        expected_max_null_sharpe=_dec(exp_max_ann),
        skewness=_dec(skew),
        excess_kurtosis=_dec(excess_kurt),
        trial_count=m_trials,
    )


def evaluate_backtest_statistics(
    valuations: Sequence[Valuation],
    *,
    risk_free_annual: Decimal = Decimal(0),
    trial_count: int = 1,
    is_fraction: Decimal = Decimal("0.60"),
    n_bootstrap: int = 500,
) -> StatisticalValidation:
    """Compute Walk-Forward IS/OOS splits, t-stat/p-value, Bootstrap 95% CI, and Deflated Sharpe."""
    n_obs = len(valuations)
    if n_obs < 3:
        return StatisticalValidation(
            observations=n_obs,
            t_stat=None,
            p_value=None,
            walk_forward=None,
            bootstrap_95_ci=BootstrapConfidenceInterval(n_bootstrap, None, None, None, None),
            deflated_sharpe=DeflatedSharpeSummary(None, None, None, None, None, max(1, trial_count)),
        )
    returns = [float(cur.cum_nav / prev.cum_nav - Decimal(1)) for prev, cur in zip(valuations, valuations[1:])]
    years = max(1e-9, (valuations[-1].session - valuations[0].session).days / _DAYS_PER_YEAR)
    sessions_per_year = len(returns) / years
    daily_rf = float(risk_free_annual) / sessions_per_year if sessions_per_year > 0 else 0.0
    excess = [r - daily_rf for r in returns]
    n_ret = len(excess)
    mean_ex = sum(excess) / n_ret
    var_ex = sum((x - mean_ex) ** 2 for x in excess) / max(1, n_ret - 1)
    if var_ex > 0 and n_ret >= 2:
        t_val = (mean_ex / math.sqrt(var_ex)) * math.sqrt(n_ret)
        p_val = math.erfc(abs(t_val) / math.sqrt(2.0))
        t_stat = _dec(t_val)
        p_value = _dec(p_val, "0.000001")
    else:
        t_stat, p_value = None, None
    wf = _walk_forward(valuations, risk_free_annual=risk_free_annual, is_fraction=is_fraction)
    seed_key = f"{valuations[0].session.isoformat()}:{valuations[-1].session.isoformat()}:{n_obs}:{n_bootstrap}"
    ci = _bootstrap_ci(
        returns,
        daily_rf=daily_rf,
        sessions_per_year=sessions_per_year,
        years=years,
        seed_key=seed_key,
        n_bootstrap=n_bootstrap,
    )
    dsr = _deflated_sharpe(excess, sessions_per_year=sessions_per_year, trial_count=trial_count)
    return StatisticalValidation(
        observations=n_obs,
        t_stat=t_stat,
        p_value=p_value,
        walk_forward=wf,
        bootstrap_95_ci=ci,
        deflated_sharpe=dsr,
    )
