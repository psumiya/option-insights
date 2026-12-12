#!/usr/bin/env python3
"""
Options trade analysis engine.

Reconstructs trades from a tastytrade transactions-history export, classifies
each into a strategy, links rolls into campaigns, and writes a markdown report.

Usage:
    python analyze.py \
        --transactions /path/to/tastytrade_transactions_history_*.csv \
        --ytd /path/to/tastytrade_year_to_date_history_*.csv \
        --net-liquidity 56373.96 \
        --out /path/to/report.md \
        [--spy-ytd-return 12.4]   # optional, in percent, if known

All numbers in the report are computed from the two CSVs plus the two
optional command-line figures (net liquidity, SPY return). Nothing is
estimated or invented; if a figure can't be computed from the data it is
omitted from the report rather than guessed.
"""
import argparse
import sys
from collections import defaultdict, deque

import numpy as np
import pandas as pd

pd.set_option("display.width", 300)


# --------------------------------------------------------------------------
# Loading & reconstruction
# --------------------------------------------------------------------------

def load(transactions_path, ytd_path):
    T = pd.read_csv(transactions_path, thousands=",")
    Y = pd.read_csv(ytd_path, thousands=",")
    for c in ["Value", "Commissions", "Fees", "Quantity", "Strike Price", "Total"]:
        if c in T.columns:
            T[c] = pd.to_numeric(T[c], errors="coerce")
    T["dt"] = pd.to_datetime(T["Date"], utc=True, format="mixed").dt.tz_convert("America/New_York")
    T["date"] = T["dt"].dt.date
    T["net"] = T["Value"].fillna(0) + T["Commissions"].fillna(0) + T["Fees"].fillna(0)
    return T, Y


def signed_qty(r):
    st = str(r.get("Sub Type", ""))
    if st == "Assignment":
        return float(r["Quantity"])
    if st == "Exercise":
        return -float(r["Quantity"])
    if st.startswith("Cash Settled"):
        return 0.0
    a = str(r["Action"])
    if a in ("BUY_TO_OPEN", "BUY_TO_CLOSE"):
        return float(r["Quantity"])
    if a in ("SELL_TO_OPEN", "SELL_TO_CLOSE"):
        return -float(r["Quantity"])
    return 0.0


def fifo_match(OPT):
    """FIFO-match closing legs against opening legs, per option symbol.
    Returns a long-format DataFrame of P/L rows tagged with the opening order #."""
    OPT = OPT.copy()
    OPT["sqty"] = OPT.apply(signed_qty, axis=1)
    OPT["prio"] = OPT["Sub Type"].map(lambda x: 0 if str(x).startswith("Cash Settled") else 1)
    OPT["oc"] = OPT["Action"].isin(["BUY_TO_OPEN", "SELL_TO_OPEN"]).astype(int)
    OPT = OPT.sort_values(["dt", "prio", "oc"], kind="stable").reset_index(drop=True)

    lots = defaultdict(deque)
    rows = []
    remap = {}
    for _, r in OPT.iterrows():
        sym = r["Symbol"]
        q = abs(r["sqty"])
        if q == 0:  # cash-settlement rows: allocate across whatever's still open on that symbol
            dq = lots[sym]
            tot = sum(l[1] for l in dq)
            if tot:
                for l in dq:
                    rows.append(dict(order=l[0], sym=sym, pl=r["net"] * l[1] / tot, kind="settle", dt=r["dt"]))
            else:
                rows.append(dict(order=np.nan, sym=sym, pl=r["net"], kind="orphan", dt=r["dt"]))
            continue
        npu = r["net"] / q
        if str(r["Action"]) in ("BUY_TO_OPEN", "SELL_TO_OPEN"):
            oid = remap.get(r["Order #"], r["Order #"])
            lots[sym].append([oid, q, np.sign(r["sqty"])])
            rows.append(dict(order=oid, sym=sym, pl=r["net"], kind="open", dt=r["dt"]))
        else:
            rem = q
            while rem > 1e-9:
                if not lots[sym]:
                    rows.append(dict(order=np.nan, sym=sym, pl=npu * rem, kind="orphan", dt=r["dt"]))
                    break
                l = lots[sym][0]
                if pd.notna(r["Order #"]) and r["Order #"] not in remap:
                    remap[r["Order #"]] = l[0]
                take = min(rem, l[1])
                rows.append(dict(order=l[0], sym=sym, pl=npu * take, kind="close", dt=r["dt"]))
                l[1] -= take
                rem -= take
                if l[1] <= 1e-9:
                    lots[sym].popleft()

    A = pd.DataFrame(rows)
    open_orders = set(l[0] for dq in lots.values() for l in dq)
    return A, open_orders, remap


def classify(g):
    """Classify one opening order's legs into a strategy label."""
    legs = [
        (r["Call or Put"], float(r["Strike Price"]), int(r["Quantity"]) * (1 if "BUY" in r["Action"] else -1), r["exp"])
        for _, r in g.iterrows()
    ]
    n = len(legs)
    exps = {l[3] for l in legs}
    puts = [l for l in legs if l[0] == "PUT"]
    calls = [l for l in legs if l[0] == "CALL"]

    if len(exps) > 1:
        if n == 2 and len({l[1] for l in legs}) == 1:
            return "calendar", abs(legs[0][2]), np.nan
        return "diagonal", max(abs(l[2]) for l in legs), np.nan

    def vert(ls):
        return len(ls) == 2 and sum(x[2] for x in ls) == 0

    if n == 1:
        return ("long_single" if legs[0][2] > 0 else "short_single"), abs(legs[0][2]), np.nan
    if n == 2 and vert(puts) and not calls:
        s = [x for x in puts if x[2] < 0][0]
        l = [x for x in puts if x[2] > 0][0]
        return ("put_credit_spread" if s[1] > l[1] else "put_debit_spread"), abs(puts[0][2]), abs(s[1] - l[1])
    if n == 2 and vert(calls) and not puts:
        s = [x for x in calls if x[2] < 0][0]
        l = [x for x in calls if x[2] > 0][0]
        return ("call_credit_spread" if s[1] < l[1] else "call_debit_spread"), abs(calls[0][2]), abs(s[1] - l[1])
    if n == 2 and len(puts) == 1 and len(calls) == 1:
        if puts[0][2] < 0 and calls[0][2] < 0:
            return "short_strangle", abs(puts[0][2]), np.nan
        if puts[0][2] > 0 and calls[0][2] > 0:
            return "long_strangle", abs(puts[0][2]), np.nan
        return "risk_reversal", abs(puts[0][2]), np.nan
    if n == 3:
        if len(puts) == 1 and puts[0][2] < 0 and vert(calls):
            sc = [x for x in calls if x[2] < 0][0]
            lc = [x for x in calls if x[2] > 0][0]
            if sc[1] < lc[1]:
                return "jade_lizard", 1, abs(lc[1] - sc[1])
        if len(calls) == 1 and calls[0][2] < 0 and vert(puts):
            sp = [x for x in puts if x[2] < 0][0]
            lp = [x for x in puts if x[2] > 0][0]
            if sp[1] > lp[1]:
                return "rev_jade_lizard", 1, abs(sp[1] - lp[1])
        ls = puts if len(puts) == 3 else (calls if len(calls) == 3 else None)
        if ls:
            ls = sorted(ls, key=lambda x: x[1])
            if ls[0][2] > 0 and ls[2][2] > 0 and ls[1][2] == -2:
                return "butterfly", 1, abs(ls[1][1] - ls[0][1])
            if ls[0][2] < 0 and ls[2][2] < 0 and ls[1][2] == 2:
                return "butterfly_short", 1, abs(ls[1][1] - ls[0][1])
        return "three_leg_other", 1, np.nan
    if n == 2 and (len(calls) == 2 or len(puts) == 2):
        ls = calls if len(calls) == 2 else puts
        return "ratio_2leg", max(abs(l[2]) for l in ls), np.nan
    if n == 4 and vert(puts) and vert(calls):
        wp = abs(puts[0][1] - puts[1][1])
        wc = abs(calls[0][1] - calls[1][1])
        sp = [x for x in puts if x[2] < 0][0]
        lp = [x for x in puts if x[2] > 0][0]
        sc = [x for x in calls if x[2] < 0][0]
        lc = [x for x in calls if x[2] > 0][0]
        if sp[1] > lp[1] and sc[1] < lc[1]:
            return "iron_condor", abs(puts[0][2]), max(wp, wc)
        return "directional_4leg", abs(puts[0][2]), max(wp, wc)
    return "other_%dleg" % n, int(max(abs(l[2]) for l in legs)), np.nan


def build_trades(T):
    """Return (D, A, open_orders) where D is one row per opening order."""
    OPT = T[T["Instrument Type"] == "Equity Option"].copy()
    A, open_orders, remap = fifo_match(OPT)

    op = OPT[OPT["Action"].isin(["BUY_TO_OPEN", "SELL_TO_OPEN"])].copy()
    op = op[~op["Order #"].isin(remap.keys())]
    op["exp"] = pd.to_datetime(op["Expiration Date"], format="%m/%d/%y")

    recs = []
    for oid, g in op.groupby("Order #"):
        strat, size, width = classify(g)
        entry = g["dt"].min()
        exp = g["exp"].max()
        recs.append(dict(
            order=oid, und=g["Underlying Symbol"].iloc[0], entry=entry, exp=exp.date(),
            dte=(exp.date() - entry.date()).days, strat=strat, size=size, width=width, legs=len(g),
            credit=g["Value"].sum(), pl=A[A.order == oid]["pl"].sum(), open=oid in open_orders,
        ))
    D = pd.DataFrame(recs).sort_values("entry").reset_index(drop=True)
    ex = A[A.kind.isin(["close", "settle"])].groupby("order").dt.max()
    D["exit"] = D.order.map(ex)
    D["hold"] = (D["exit"] - D.entry).dt.total_seconds() / 86400
    return D, A, OPT


def link_campaigns(D, max_gap_seconds=120):
    """Chain trades where a new position opens within max_gap_seconds of a
    prior position (same underlying) closing -- i.e. a roll -- into one
    campaign. Returns D with a 'camp' column and a campaign-level frame G."""
    X = D[~D["open"]].copy().sort_values("entry").reset_index(drop=True)
    parent = {}
    for i, b in X.iterrows():
        cand = X[(X.und == b.und) & (X["exit"].notna()) &
                 ((b.entry - X["exit"]).dt.total_seconds().between(-5, max_gap_seconds))]
        cand = cand[cand.index != i]
        if len(cand):
            parent[i] = cand.index[-1]

    def find(i):
        while i in parent:
            i = parent[i]
        return i

    X["camp"] = [find(i) for i in X.index]
    G = X.groupby("camp").agg(und=("und", "first"), n=("pl", "size"),
                               start=("entry", "min"), end=("exit", "max"), pl=("pl", "sum"))
    return X, G


# --------------------------------------------------------------------------
# Stats helpers
# --------------------------------------------------------------------------

def win_loss_stats(pl):
    pl = pd.Series(pl)
    w = pl > 0
    n = len(pl)
    win_rate = w.mean() if n else np.nan
    avg_win = pl[w].mean() if w.any() else np.nan
    avg_loss = pl[~w].mean() if (~w).any() else np.nan
    be = abs(avg_loss) / (avg_win + abs(avg_loss)) if pd.notna(avg_win) and pd.notna(avg_loss) else np.nan
    return dict(n=n, net=pl.sum(), win_rate=win_rate, avg_win=avg_win, avg_loss=avg_loss,
                expectancy=pl.mean() if n else np.nan, breakeven=be, worst=pl.min() if n else np.nan)


def fmt_money(x):
    if pd.isna(x):
        return "n/a"
    sign = "-" if x < 0 else ""
    return f"{sign}${abs(x):,.0f}"


def fmt_pct(x, d=1):
    if pd.isna(x):
        return "n/a"
    return f"{x*100:.{d}f}%"


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def build_report(T, Y, D, A, G, X, OPT, net_liquidity=None, total_deposits=None, spy_ytd_return=None,
                  template_strats=None):
    lines = []
    add = lines.append

    C = D[~D["open"]].copy()
    C["win"] = C.pl > 0
    C["date"] = C.entry.dt.date
    C["m"] = pd.PeriodIndex(C.entry.dt.tz_localize(None), freq="M")

    period_start = T["dt"].min().date()
    period_end = T["dt"].max().date()

    add("# Options Trading Analysis")
    add("")
    add(f"*Covers trades from {period_start} through {period_end}, reconstructed from the transactions export "
        f"and reconciled against the year-to-date summary.*")
    add("")

    # ---------------- Reconciliation ----------------
    ytd_realized = Y["P/L Realized"].sum()
    ytd_open = Y["P/L Open"].sum()
    ytd_comm = Y["Commissions"].sum()
    ytd_fees = Y["Fees"].sum()
    ytd_net = Y["P/L YTD w/ Fees"].sum()

    add("## What this is based on")
    add("")
    add(f"- {len(C)} closed trades and {D['open'].sum()} still-open positions, rebuilt from every fill in the "
        f"transactions file (trade, assignment, exercise, and expiration rows).")
    add(f"- Broker-reported year-to-date total: realized {fmt_money(ytd_realized)}, open {fmt_money(ytd_open)}, "
        f"commissions {fmt_money(ytd_comm)}, fees {fmt_money(ytd_fees)}, net **{fmt_money(ytd_net)}**.")
    add(f"- Reconstructed closed-trade total from the ledger: **{fmt_money(C.pl.sum())}**.")
    if net_liquidity is not None and total_deposits is not None:
        add(f"- Net liquidity provided: {fmt_money(net_liquidity)} against {fmt_money(total_deposits)} contributed, "
            f"so total account P/L is **{fmt_money(net_liquidity - total_deposits)}**.")
    add("")

    # ---------------- Headline ----------------
    hs = win_loss_stats(C.pl)
    add("## Headline")
    add("")
    add(f"- **{hs['n']} closed trades, {fmt_money(hs['net'])} net, {fmt_pct(hs['win_rate'])} win rate.**")
    add(f"- Average win {fmt_money(hs['avg_win'])}, average loss {fmt_money(hs['avg_loss'])}, "
        f"breakeven win rate needed: {fmt_pct(hs['breakeven'])}.")
    worst = C.nsmallest(5, "pl")[["entry", "und", "strat", "width", "dte", "pl"]]
    add("")
    add("**Worst five trades:**")
    add("")
    add("| Date | Underlying | Strategy | Width | DTE | P/L |")
    add("|---|---|---|---|---|---|")
    for _, r in worst.iterrows():
        add(f"| {r.entry.date()} | {r.und} | {r.strat} | {r.width if pd.notna(r.width) else '-'} | "
            f"{r.dte} | {fmt_money(r.pl)} |")
    add("")

    # ---------------- Template vs off-template ----------------
    if template_strats:
        in_tpl = C[C.strat.isin(template_strats)]
        off_tpl = C[~C.strat.isin(template_strats)]
        add("## Usual playbook vs. everything else")
        add("")
        add("Splits trades into the strategies you said you normally trade (\"usual playbook\") versus "
            "anything outside that list (\"off-plan\") — one-off trades, experiments, or structures you "
            "don't consider part of your regular approach.")
        add("")
        add("| Book | Trades | Net | Win rate | Expectancy |")
        add("|---|---|---|---|---|")
        for label, df in [("Usual playbook", in_tpl), ("Off-plan", off_tpl)]:
            s = win_loss_stats(df.pl)
            add(f"| {label} | {s['n']} | {fmt_money(s['net'])} | {fmt_pct(s['win_rate'])} | {fmt_money(s['expectancy'])} |")
        add("")

    # ---------------- Strategy table ----------------
    add("## By strategy")
    add("")
    add("| Strategy | Trades | Win rate | Net | Expectancy |")
    add("|---|---|---|---|---|")
    g = C.groupby("strat").apply(lambda d: pd.Series(win_loss_stats(d.pl)), include_groups=False)
    for strat, r in g.sort_values("net", ascending=False).iterrows():
        add(f"| {strat} | {int(r.n)} | {fmt_pct(r.win_rate)} | {fmt_money(r.net)} | {fmt_money(r.expectancy)} |")
    add("")

    # ---------------- Campaign-level (roll-aware) ----------------
    roll_camps = G[G.n > 1]
    if len(roll_camps):
        add("## Rolled positions (linked as one trade)")
        add("")
        add(f"{len(roll_camps)} groups of trades were rolled (closed and immediately reopened in the same "
            f"underlying) and are counted here as a single continuous trade rather than separate wins/losses.")
        add("")
        cs = win_loss_stats(G.pl)
        add(f"- Campaign-level: {cs['n']} trades/campaigns, {fmt_money(cs['net'])} net, {fmt_pct(cs['win_rate'])} win rate.")
        add(f"- Trade-level (rolls counted separately): {hs['n']} trades, {fmt_money(hs['net'])} net, {fmt_pct(hs['win_rate'])} win rate.")
        add("")
        add("**Largest rolled campaigns:**")
        add("")
        add("| Underlying | Legs rolled | Start | End | Net P/L |")
        add("|---|---|---|---|---|")
        for camp, r in roll_camps.sort_values("pl").iterrows():
            add(f"| {r.und} | {r.n} | {r.start.date()} | {r.end.date() if pd.notna(r.end) else '-'} | {fmt_money(r.pl)} |")
        add("")

    # ---------------- Per-underlying, hold time, by-index sections ----------------
    add("## Hold time (all closed trades)")
    add("")
    Cx = X.copy()
    Cx["hb"] = pd.cut(Cx.hold, [-1, 1, 3, 7, 14, 10**6], labels=["<1d", "1-3d", "3-7d", "7-14d", ">14d"])
    add("| Hold time | Trades | Win rate | Net | Expectancy |")
    add("|---|---|---|---|---|")
    for b, d in Cx.groupby("hb", observed=True):
        s = win_loss_stats(d.pl)
        add(f"| {b} | {s['n']} | {fmt_pct(s['win_rate'])} | {fmt_money(s['net'])} | {fmt_money(s['expectancy'])} |")
    add("")

    add("## By underlying (4+ trades)")
    add("")
    add("| Underlying | Trades | Win rate | Net | Expectancy |")
    add("|---|---|---|---|---|")
    gg = C.groupby("und").apply(lambda d: pd.Series(win_loss_stats(d.pl)), include_groups=False)
    for u, r in gg[gg.n >= 4].sort_values("net", ascending=False).iterrows():
        add(f"| {u} | {int(r.n)} | {fmt_pct(r.win_rate)} | {fmt_money(r.net)} | {fmt_money(r.expectancy)} |")
    add("")

    # ---------------- Defined-risk width breakdown ----------------
    W = C[C.width.notna()].copy()
    if len(W) >= 8:
        add("## Defined-risk spreads: width vs. structure")
        add("")
        add("Widening a single credit spread increases max risk faster than it increases the credit "
            "collected, because the extra width is bought with a cheap far-out long option. Iron condors "
            "don't have this problem the same way, since both sides collect credit. This table checks "
            "whether width is hurting you, and whether it depends on structure.")
        add("")
        W["struct"] = np.where(W.strat == "iron_condor", "iron_condor",
                        np.where(W.strat.isin(["put_credit_spread", "call_credit_spread"]), "standalone_vertical", W.strat))
        add("| Underlying | Structure | Width | Trades | Win rate | Net | Note |")
        add("|---|---|---|---|---|---|---|")
        for (und, struct, width), d in W.groupby(["und", "struct", "width"]):
            if struct not in ("iron_condor", "standalone_vertical") or len(d) < 3:
                continue
            s = win_loss_stats(d.pl)
            note = "small sample" if s["n"] < 20 else ""
            add(f"| {und} | {struct} | {width:g} | {s['n']} | {fmt_pct(s['win_rate'])} | {fmt_money(s['net'])} | {note} |")
        add("")

    # ---------------- Short premium: put/call side ----------------
    legs = OPT[OPT["Action"].isin(["BUY_TO_OPEN", "SELL_TO_OPEN"])]
    side = legs.groupby("Order #")["Call or Put"].apply(
        lambda s: "PUT" if set(s) == {"PUT"} else ("CALL" if set(s) == {"CALL"} else "BOTH"))
    SP = C[C.strat.isin(["short_single", "short_strangle"])].copy()
    SP["side"] = SP.order.map(side)
    if len(SP) >= 8:
        add("## Naked short premium: puts vs. calls")
        add("")
        add("Splits naked short options by which side was sold. If one side is carrying the book and "
            "the other is flat or losing, that's a directional tilt worth knowing about even if the "
            "position sizing looks balanced.")
        add("")
        add("| Side | Trades | Win rate | Net | Expectancy |")
        add("|---|---|---|---|---|")
        for sd, d in SP.groupby("side"):
            s = win_loss_stats(d.pl)
            add(f"| {sd} | {s['n']} | {fmt_pct(s['win_rate'])} | {fmt_money(s['net'])} | {fmt_money(s['expectancy'])} |")
        add("")

    # ---------------- Same-day clustering ----------------
    d = C.groupby("date").agg(n=("pl", "size"), losses=("win", lambda x: (~x).sum()), pl=("pl", "sum"))
    bad_days = d[d.losses >= 2].sort_values("pl")
    if len(bad_days):
        add("## Days with two or more losing trades")
        add("")
        add("Losses landing on the same day usually mean correlated bets (the same view expressed twice) "
            "rather than a string of independent bad luck. Worth checking whether these days share a "
            "common thread -- same underlying, same direction, same event.")
        add("")
        add(f"{len(bad_days)} of {len(d)} trading days had 2+ losses, together accounting for "
            f"{fmt_money(bad_days.pl.sum())}.")
        add("")
        add("| Date | Trades | Losses | Day P/L |")
        add("|---|---|---|---|")
        for dt, r in bad_days.head(10).iterrows():
            add(f"| {dt} | {int(r.n)} | {int(r.losses)} | {fmt_money(r.pl)} |")
        add("")

    # ---------------- Monthly ----------------
    add("## Monthly")
    add("")
    add("| Month | Trades | Net | Win rate |")
    add("|---|---|---|---|")
    for m, d in C.groupby("m"):
        s = win_loss_stats(d.pl)
        add(f"| {m} | {s['n']} | {fmt_money(s['net'])} | {fmt_pct(s['win_rate'])} |")
    add("")

    # ---------------- SPY comparison ----------------
    if net_liquidity is not None and total_deposits is not None:
        pl_total = net_liquidity - total_deposits
        acct_ret_ending = pl_total / total_deposits * 100
        add("## Versus SPY")
        add("")
        add(f"- Total account P/L: **{fmt_money(pl_total)}** on {fmt_money(total_deposits)} contributed.")
        add(f"- Return measured against the final contributed total: **{acct_ret_ending:.1f}%**.")

        # Time-weighted estimate using deposit dates found in the ledger, if any, plus starting capital
        mm = T[T["Type"] == "Money Movement"]
        deps = mm[mm["Sub Type"] == "Deposit"][["date", "Value"]].copy()
        starting = total_deposits - deps["Value"].sum()
        if starting > 0 or len(deps):
            days = pd.date_range(period_start, period_end, freq="B")
            dep_map = dict(zip(pd.to_datetime(deps["date"]).dt.date, deps["Value"]))
            bal = starting
            caps = []
            for d in days:
                if d.date() in dep_map:
                    bal += dep_map[d.date()]
                caps.append((pd.Period(d, freq="M"), bal))
            capdf = pd.DataFrame(caps, columns=["m", "capital"])
            avg_cap_by_month = capdf.groupby("m").capital.mean()
            pl_by_month = C.groupby("m").pl.sum()
            monthly_ret = (pl_by_month / avg_cap_by_month).dropna()
            if len(monthly_ret):
                twr = (np.prod(1 + monthly_ret) - 1) * 100
                add(f"- Time-weighted return (accounts for deposits arriving gradually, realized P/L only): "
                    f"**{twr:.1f}%**. This is the fairer number to compare against an index return, "
                    f"since it doesn't penalize the account for money that arrived partway through the year.")
        if spy_ytd_return is not None:
            add(f"- SPY year-to-date return provided: **{spy_ytd_return:.1f}%**.")
        add("")

    add("---")
    add(f"*Report generated from {T.shape[0]} ledger rows across {D.und.nunique()} underlyings.*")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def get_deposits(T):
    mm = T[T["Type"] == "Money Movement"]
    dep = mm[mm["Sub Type"] == "Deposit"]["Value"].sum()
    return dep if dep else 0.0


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--transactions", required=True)
    p.add_argument("--ytd", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--net-liquidity", type=float, default=None)
    p.add_argument("--starting-capital", type=float, default=0.0,
                    help="Capital already in the account before the transactions file begins "
                         "(e.g. balance on Jan 1). Deposits found in the file's Money Movement "
                         "rows are added to this automatically -- don't include them here.")
    p.add_argument("--spy-ytd-return", type=float, default=None,
                    help="SPY YTD total return in percent, e.g. 12.4 -- look this up, don't guess.")
    p.add_argument("--template", default=None,
                    help="Comma-separated strategy labels the user considers 'on template', e.g. "
                         "put_credit_spread,call_credit_spread,iron_condor,short_single,short_strangle")
    args = p.parse_args()

    T, Y = load(args.transactions, args.ytd)
    D, A, OPT = build_trades(T)
    X, G = link_campaigns(D)

    deposits_in_file = get_deposits(T)
    total_contributed = args.starting_capital + deposits_in_file

    template_strats = args.template.split(",") if args.template else None

    report = build_report(T, Y, D, A, G, X, OPT,
                           net_liquidity=args.net_liquidity,
                           total_deposits=total_contributed if total_contributed > 0 else None,
                           spy_ytd_return=args.spy_ytd_return,
                           template_strats=template_strats)

    with open(args.out, "w") as f:
        f.write(report)
    print(f"Wrote {args.out}")


if __name__ == "__main__":
    main()
