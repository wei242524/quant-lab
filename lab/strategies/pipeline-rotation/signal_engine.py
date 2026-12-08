from __future__ import annotations

import pandas as pd

# Lookback for a 28-bar return (close[t] / close[t-28] - 1). Min closes = this + 1.
_RETURN_LOOKBACK_BARS = 28


def _iso_week_key(ts: pd.Timestamp) -> tuple[int, int]:
    iso = pd.Timestamp(ts).isocalendar()
    return int(iso.year), int(iso.week)


def _decision_bars(union_index: pd.DatetimeIndex) -> list[pd.Timestamp]:
    """First timestamp of each ISO week on the union calendar across symbols."""
    decisions: list[pd.Timestamp] = []
    seen: set[tuple[int, int]] = set()
    for ts in union_index:
        key = _iso_week_key(ts)
        if key in seen:
            continue
        seen.add(key)
        decisions.append(pd.Timestamp(ts))
    return decisions


def _bar_return(closes: pd.Series, decision_ts: pd.Timestamp) -> float | None:
    """28-bar return from closes at or before decision_ts, or None if ineligible."""
    min_closes = _RETURN_LOOKBACK_BARS + 1
    hist = closes.loc[:decision_ts].dropna()
    if len(hist) < min_closes:
        return None
    last = float(hist.iloc[-1])
    past = float(hist.iloc[-min_closes])
    if past == 0.0:
        return None
    return last / past - 1.0


class SignalEngine:
    """Weekly top-N rotation by 28-bar return; fixed 1/N weights (hold-friendly).

    Decision bars are the first bar of each ISO week on the union of all symbol
    calendars. A symbol that remains selected keeps the same constant weight
    1/N so hold mode never sees a same-direction resize.
    """

    def __init__(self, top_n: int = 1) -> None:
        self.top_n = int(top_n)

    def generate(self, data_map: dict[str, pd.DataFrame]) -> dict[str, pd.Series]:
        if self.top_n <= 0:
            raise ValueError(f"top_n must be positive, got {self.top_n}")

        codes = sorted(data_map.keys())
        closes: dict[str, pd.Series] = {
            code: data_map[code]["close"].astype(float) for code in codes
        }

        if not codes:
            return {}

        union = pd.DatetimeIndex(sorted({ts for s in closes.values() for ts in s.index}))
        decisions = _decision_bars(union)
        weight_per_name = 1.0 / float(self.top_n)

        # decision_ts -> {code: weight}
        decision_weights: list[tuple[pd.Timestamp, dict[str, float]]] = []
        for decision_ts in decisions:
            scored: list[tuple[float, str]] = []
            for code in codes:
                ret = _bar_return(closes[code], decision_ts)
                if ret is None:
                    continue
                scored.append((ret, code))
            # Highest return first; ties broken by symbol name ascending.
            scored.sort(key=lambda item: (-item[0], item[1]))
            selected = {code for _, code in scored[: self.top_n]}
            weights = {
                code: (weight_per_name if code in selected else 0.0) for code in codes
            }
            decision_weights.append((decision_ts, weights))

        out: dict[str, pd.Series] = {}
        for code in codes:
            frame = data_map[code]
            values = []
            decision_i = -1
            for ts in frame.index:
                ts_p = pd.Timestamp(ts)
                while (
                    decision_i + 1 < len(decision_weights)
                    and decision_weights[decision_i + 1][0] <= ts_p
                ):
                    decision_i += 1
                if decision_i < 0:
                    values.append(0.0)
                else:
                    values.append(float(decision_weights[decision_i][1][code]))
            series = pd.Series(values, index=frame.index, dtype=float)
            out[code] = series.clip(lower=0.0, upper=1.0)
        return out
