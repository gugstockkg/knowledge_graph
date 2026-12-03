"""Replay the frozen FINTOS intraday and daily portfolio pilot from cached chart responses."""

import argparse
import csv
import hashlib
import json
import math
import random
import re
import statistics as st
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

STOCKS = ("005930", "000660", "005380", "000270", "035420",
          "105560", "055550", "207940", "005490", "006400")
ETFS = ("069500", "229200")
MARKET = ETFS[0]
SYMBOLS = STOCKS + ETFS
KST = timezone(timedelta(hours=9))
TEST_START = "2026-10-26"
DAILY_START = "2026-07-01"
END = "2026-12-02"
COSTS = {"gross": 0, "base": 5, "stress": 10}
ORB_TIMES = range(550, 661, 5)


@dataclass(frozen=True)
class Bar:
    open: float
    high: float
    low: float
    close: float
    volume: int


def read_chart(path):
    chart = json.loads(path.read_bytes())["chart"]
    result, = chart["result"]
    if result["meta"]["exchangeTimezoneName"] != "Asia/Seoul":
        raise ValueError(f"Unexpected timezone: {path}")
    quote, = result["indicators"]["quote"]
    stamps = [datetime.fromtimestamp(ts, KST) for ts in result["timestamp"]]
    if len(set(stamps)) != len(stamps):
        raise ValueError(f"Duplicate timestamps: {path}")
    return stamps, quote, result["indicators"]


def load_intraday(path):
    stamps, quote, _ = read_chart(path)
    bars = {}
    for index, stamp in enumerate(stamps):
        o, h, low, c, v = (quote[k][index] for k in ("open", "high", "low", "close", "volume"))
        if None in (o, h, low, c, v) or not 0 < low <= min(o, c) <= max(o, c) <= h or v < 0:
            continue
        bars.setdefault(stamp.date().isoformat(), {})[stamp.hour * 60 + stamp.minute] = Bar(o, h, low, c, v)
    return bars


def load_daily(path):
    stamps, quote, indicators = read_chart(path)
    adjusted = indicators["adjclose"][0]["adjclose"]
    prices = {}
    for i, stamp in enumerate(stamps):
        o, c, adj = quote["open"][i], quote["close"][i], adjusted[i]
        if all(value is not None and value > 0 for value in (o, c, adj)):
            prices[stamp.date().isoformat()] = (o * adj / c, adj, c)
    return prices


def load_naver_daily(path):
    prices = {}
    for raw in re.findall(rb'data="([^"]+)"', path.read_bytes()):
        ymd, opening, _, _, close, _ = raw.decode("ascii").split("|")
        day = datetime.strptime(ymd, "%Y%m%d").date().isoformat()
        o, c = float(opening), float(close)
        if o > 0 and c > 0:
            prices[day] = (o, c, c)
    if not prices:
        raise ValueError(f"No daily prices: {path}")
    return prices


def cost(symbol, cost_name):
    side = COSTS[cost_name] / 10000
    tax = 0.002 if symbol in STOCKS and cost_name != "gross" else 0
    return side, side + tax


def day_return(entry, exit_price, costs):
    buy, sell = costs
    return exit_price * (1 - sell) / (entry * (1 + buy)) - 1


def orb_entry(bars):
    return next((t + 5 for t in ORB_TIMES if bars[t].close > bars[540].high), None)


def intraday_run(intraday, daily, sessions, days, daily_days):
    output, orders = [], []
    daily_index = {day: i for i, day in enumerate(daily_days)}
    for i, day in enumerate(sessions):
        if i < 10 or day not in daily_index or day not in days:
            continue
        previous = daily_days[daily_index[day] - 1]
        market = intraday[MARKET][day][565].close / daily[MARKET][previous][2] - 1
        direction = "opening_up" if market > 0 else "opening_non_up"
        movement = "opening_large" if abs(market) >= 0.01 else "opening_small"
        for family, universe in (("orb", STOCKS), ("late", ETFS)):
            fills = {}
            for symbol in universe:
                bars = intraday[symbol][day]
                if family == "orb":
                    fill = orb_entry(bars)
                    old = [sum(intraday[symbol][d][t].volume for t in (545, 550))
                           for d in sessions[i - 10:i]]
                    rvol = sum(bars[t].volume for t in (545, 550)) / st.median(old)
                    entries = {"orb_hold": 555, "orb": fill, "orb_rvol": fill if rvol >= 1.5 else None}
                else:
                    momentum = bars[565].close / daily[symbol][previous][2] - 1
                    entries = {"late_hold": 860, "late_momentum": 860 if momentum > 0 else None}
                for strategy, entry in entries.items():
                    fills.setdefault(strategy, []).append((symbol, entry))
            for strategy, candidates in fills.items():
                for cost_name, lag in (("gross", 0), ("base", 0), ("stress", 0), ("base", 5)):
                    returns = []
                    for symbol, candidate in candidates:
                        if candidate is None:
                            continue
                        entry = candidate + lag
                        bars = intraday[symbol][day]
                        ret = day_return(bars[entry].open, bars[890].open, cost(symbol, cost_name))
                        returns.append(ret)
                        if cost_name == "base" and lag == 0:
                            orders.append({"date": day, "strategy": strategy, "symbol": symbol,
                                           "entry_kst": f"{entry // 60:02d}:{entry % 60:02d}",
                                           "exit_kst": "14:50", "entry": bars[entry].open,
                                           "exit": bars[890].open, "net_return": ret, "weight": 1 / len(universe)})
                    exposure = len(returns) / len(universe)
                    output.append(series_row(day, strategy, cost_name, lag, sum(returns) / len(universe),
                                             len(returns), exposure, 2 * exposure, direction, movement))
    return output, orders


def series_row(day, strategy, cost_name, lag, ret, trades, exposure, turnover, regime, movement=""):
    return {"date": day, "strategy": strategy, "cost": cost_name, "lag": lag, "return": ret,
            "trades": trades, "exposure": exposure, "turnover": turnover, "regime": regime, "movement": movement}


def target_weights(strategy, history, daily):
    if strategy == "portfolio_market":
        return {MARKET: 1.0}
    if strategy == "portfolio_equal":
        return dict.fromkeys(ETFS, 0.5)
    if strategy == "portfolio_cash":
        return dict.fromkeys(ETFS, 0.25)
    if strategy == "portfolio_trend":
        return {s: 0.5 for s in ETFS if above_average(s, history[-20:], daily)}
    if strategy == "factor_equal":
        return dict.fromkeys(STOCKS, 1 / len(STOCKS))
    ranks = sorted(STOCKS, key=lambda s: (-daily[s][history[-5]][1] / daily[s][history[-20]][1], s))
    return dict.fromkeys(ranks[:2], 0.5)


def above_average(symbol, days, daily):
    closes = [daily[symbol][day][1] for day in days]
    return closes[-1] >= st.mean(closes)


def rebalance(positions, cash, targets, cost_name):
    symbols = positions.keys() | targets.keys()
    opening = cash + sum(positions.values())

    def trading_cost(equity):
        return sum(abs(delta) * cost(s, cost_name)[int(delta < 0)]
                   for s in symbols if (delta := equity * targets.get(s, 0) - positions.get(s, 0)))

    lo, hi = 0.0, opening
    for _ in range(45):
        mid = (lo + hi) / 2
        if mid + trading_cost(mid) > opening:
            hi = mid
        else:
            lo = mid
    held = {s: lo * w for s, w in targets.items()}
    deltas = {s: abs(held.get(s, 0) - positions.get(s, 0)) for s in symbols}
    return held, lo * (1 - sum(targets.values())), sum(deltas.values()) / opening, sum(
        delta / opening > 1e-8 for delta in deltas.values())


def daily_run(daily, calendar, *, initial_date=DAILY_START, liquidate=False):
    output = []
    eligible = [i for i, day in enumerate(calendar) if i >= 20 and initial_date <= day <= END]
    strategies = ("portfolio_market", "portfolio_equal", "portfolio_cash", "portfolio_trend",
                  "factor_equal", "factor_momentum")
    passive = {
        "etf_buy_hold": "portfolio_equal",
        "etf_cash_buy_hold": "portfolio_cash",
        "stock_buy_hold": "factor_equal",
    }
    if liquidate:
        strategies += tuple(passive)
    for strategy in strategies:
        for cost_name in COSTS:
            cash, equity, shares = 1.0, 1.0, {}
            for i in eligible:
                day = calendar[i]
                history = calendar[:i]
                regime = "prior_above_ma20" if above_average(MARKET, history[-20:], daily) else "prior_below_ma20"
                positions = {s: qty * daily[s][day][0] for s, qty in shares.items()}
                turnover, trades = 0, 0
                if i == eligible[0] or (strategy not in passive and day[:7] != history[-1][:7]):
                    targets = target_weights(passive.get(strategy, strategy), history, daily)
                    positions, cash, turnover, trades = rebalance(positions, cash, targets, cost_name)
                    shares = {s: value / daily[s][day][0] for s, value in positions.items()}
                exposure = sum(positions.values()) / (cash + sum(positions.values()))
                close_equity = cash + sum(qty * daily[s][day][1] for s, qty in shares.items())
                if liquidate and i == eligible[-1]:
                    closing_value = {s: qty * daily[s][day][1] for s, qty in shares.items()}
                    close_equity -= sum(value * cost(s, cost_name)[1] for s, value in closing_value.items())
                    turnover += sum(closing_value.values()) / equity
                    trades += len(closing_value)
                output.append(series_row(day, strategy, cost_name, 0, close_equity / equity - 1,
                                         trades, exposure, turnover, regime))
                equity = close_equity
    return output


def buy_hold_comparison(daily, calendar, intraday_rows):
    """Compare fresh investments on the same calendar and liquidate at the endpoint."""
    daily_rows = daily_run(daily, calendar, initial_date=TEST_START, liquidate=True)
    dates = [row["date"] for row in daily_rows if row["strategy"] == "etf_buy_hold" and row["cost"] == "base"]
    targets = {
        "orb_hold": "stock_buy_hold", "orb": "stock_buy_hold", "orb_rvol": "stock_buy_hold",
        "late_hold": "etf_buy_hold", "late_momentum": "etf_buy_hold",
        "portfolio_market": "etf_buy_hold", "portfolio_equal": "etf_buy_hold",
        "portfolio_cash": "etf_cash_buy_hold", "portfolio_trend": "etf_buy_hold",
        "factor_equal": "stock_buy_hold", "factor_momentum": "stock_buy_hold",
    }
    groups = {}
    for row in daily_rows + intraday_rows:
        if row["date"] >= TEST_START and row["cost"] == "base" and row["lag"] == 0:
            groups.setdefault(row["strategy"], {})[row["date"]] = row
    metrics = {}
    for name, series in groups.items():
        padded = [series.get(day) or series_row(day, name, "base", 0, 0, 0, 0, 0, "") for day in dates]
        metrics[name] = dict(performance(padded), strategy=name, observed_days=len(series))
    for name, comparison in targets.items():
        strategy, benchmark = metrics[name], metrics[comparison]
        strategy.update(benchmark=comparison, excess_return=strategy["return"] - benchmark["return"],
                        drawdown_difference=strategy["max_drawdown"] - benchmark["max_drawdown"])
    return list(metrics.values())


def cumulative(values):
    return math.prod(1 + value for value in values) - 1


def performance(rows):
    values = [r["return"] for r in rows]
    deviation = st.stdev(values) if len(values) > 1 else 0
    peak = wealth = 1.0
    drawdown = 0
    for value in values:
        wealth *= 1 + value
        peak = max(peak, wealth)
        drawdown = min(drawdown, wealth / peak - 1)
    return {"days": len(rows), "return": wealth - 1, "daily_mean": st.mean(values),
            "sharpe": st.mean(values) * math.sqrt(252) / deviation if deviation > 0 else None,
            "annualized_volatility": deviation * math.sqrt(252), "max_drawdown": drawdown,
            "trades": sum(r["trades"] for r in rows), "mean_exposure": st.mean(r["exposure"] for r in rows),
            "turnover": sum(r["turnover"] for r in rows)}


BENCHMARK = {"orb": "orb_hold", "orb_rvol": "orb_hold", "late_momentum": "late_hold",
             "portfolio_equal": "portfolio_market", "portfolio_trend": "portfolio_equal",
             "portfolio_cash": "portfolio_equal", "factor_momentum": "factor_equal"}


def mean_interval(values):
    rng = random.Random(20261204)
    n = len(values)
    means = []
    for _ in range(2000):
        indices = [rng.randrange(n) for _ in range((n + 4) // 5)]
        sample = [values[(start + offset) % n] for start in indices for offset in range(5)]
        means.append(st.mean(sample[:n]))
    means.sort()
    return means[50], means[1949]


def summarize(rows):
    groups = {}
    for row in rows:
        segment = "test" if row["date"] >= TEST_START else "early"
        keys = [(segment, "all"), ("full", "all")]
        if segment == "test" and row["cost"] == "base" and row["lag"] == 0:
            keys.extend((segment, condition) for condition in (row["regime"], row["movement"]) if condition)
        for period, condition in keys:
            groups.setdefault((period, condition, row["strategy"], row["cost"], row["lag"]), []).append(row)
    summary = []
    for (period, condition, strategy, cost_name, lag), series in sorted(groups.items()):
        item = dict(period=period, condition=condition, strategy=strategy, cost=cost_name, lag=lag)
        item.update(performance(series))
        reference = BENCHMARK.get(strategy)
        comparison = groups.get((period, condition, reference, cost_name, lag))
        if comparison:
            if [r["date"] for r in series] != [r["date"] for r in comparison]:
                raise ValueError("Unpaired portfolio dates")
            values = [a["return"] - b["return"] for a, b in zip(series, comparison)]
            item.update(benchmark=reference, active_daily_mean=st.mean(values),
                        cumulative_diff=item["return"] - cumulative([r["return"] for r in comparison]))
            if period == "test" and condition == "all" and cost_name == "base" and lag == 0:
                item["active_daily_ci95"] = mean_interval(values)
        summary.append(item)
    return summary


def crosscheck(source, daily, intraday):
    checks = {}
    for symbol in SYMBOLS:
        path = source / f"{symbol}.naver_daily.response"
        if not path.exists():
            continue
        naver = load_naver_daily(path)
        dates = sorted(day for day in daily[symbol].keys() & naver.keys() if TEST_START <= day <= END)
        open_dates = [day for day in dates if 540 in intraday[symbol].get(day, {})]
        close_bps = [abs(daily[symbol][d][2] / naver[d][2] - 1) * 10000 for d in dates]
        open_bps = [abs(intraday[symbol][d][540].open / naver[d][0] - 1) * 10000 for d in open_dates]
        checks[symbol] = {
            "daily_close_pairs": len(dates), "exact_closes": close_bps.count(0),
            "median_abs_close_bps": st.median(close_bps) if close_bps else None,
            "max_abs_close_bps": max(close_bps, default=None),
            "intraday_open_pairs": len(open_dates), "exact_intraday_opens": open_bps.count(0),
            "max_abs_open_bps": max(open_bps, default=None),
        }
    return checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--naver-daily", action="store_true",
                        help="Use Naver price-only daily bars on the original shared calendar")
    args = parser.parse_args()
    intraday = {s: load_intraday(args.source / f"{s}.5m.response") for s in SYMBOLS}
    yahoo_daily = {s: load_daily(args.source / f"{s}.1d.response") for s in SYMBOLS}
    daily = ({s: load_naver_daily(args.source / f"{s}.naver_daily.response") for s in SYMBOLS}
             if args.naver_daily else yahoo_daily)
    calendar = sorted(set.intersection(*(set(rows) for rows in list(yahoo_daily.values()) + list(daily.values()))))
    excluded = {}
    sessions = []
    for day in (d for d in calendar if "2026-09-07" <= d <= END):
        bad = []
        for symbol in SYMBOLS:
            bars = intraday[symbol].get(day, {})
            if any(t not in bars for t in range(540, 891, 5)) or any(
                bars[t].volume <= 0 for t in (545, 550, 555, 860, 865, 890)
            ):
                bad.append(symbol)
        if bad:
            excluded[day] = bad
        else:
            sessions.append(day)
    if len(sessions) <= 10:
        raise ValueError("Insufficient shared intraday coverage")
    rows, orders = intraday_run(intraday, daily, sessions, set(calendar), calendar)
    comparison = buy_hold_comparison(daily, calendar, rows)
    rows.extend(daily_run(daily, calendar))
    args.output.mkdir(parents=True, exist_ok=True)
    for name, records in (("daily_pnl", rows), ("intraday_trades", orders)):
        with (args.output / f"{name}.csv").open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(records[0]))
            writer.writeheader()
            writer.writerows(records)
    summary = summarize(rows)
    audit = {"inputs": {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in sorted(args.source.glob("*.response"))},
             "daily_source": "naver_price_only" if args.naver_daily else "yahoo_adjusted",
             "crosscheck": crosscheck(args.source, yahoo_daily, intraday), "excluded_intraday": excluded,
             "daily_calendar": sorted({row["date"] for row in rows if row["strategy"] == "portfolio_market"}),
             "intraday_sessions": sessions, "warmup_sessions": sessions[:10]}
    for name, obj in (("summary", summary), ("data_audit", audit), ("buy_hold_comparison", comparison)):
        (args.output / f"{name}.json").write_text(json.dumps(obj, indent=2) + "\n")
    print(f"{len(sessions)} shared intraday sessions (10 warm-up); {len(audit['daily_calendar'])} daily sessions")
    print(f"{len(orders)} simulated round trips across overlapping intraday strategies")


if __name__ == "__main__":
    main()
