#!/usr/bin/env python3
"""
market_brief.py - the daily Stonks Run Market Brief
===================================================

Turns one scan (latest.json) plus the session record (history.json) into a
short, plain-English read of the market: what today's market status means,
how broad the move was, which sectors lead, which stocks the screen ranks
highest, what is on the earnings calendar and what would change the read.

It is rules-based and deterministic. The same numbers always produce the same
words, and every sentence traces back to a number in the scan, so the brief
can be checked against the screen. No language model, no network, standard
library only.

Used by
  sepa_scanner.py      after every scan: adds "brief" to latest.json and keeps
                       docs/data/briefs.json (one brief per trading session)
  tools/build_site.py  renders /brief, /brief/YYYY-MM-DD and /brief/feed.xml
  tools/post_brief.py  optional: posts the closing brief to Discord

Tickers in the text are written [[NVDA]]. Each renderer turns them into links
(to /stock/nvda on the built site) or plain tickers (email, Discord, social).

Command line
  python market_brief.py --selftest
  python market_brief.py --print docs/data/latest.json [docs/data/history.json]
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
BRIEF_VERSION = 1
ARCHIVE_KEEP = 400          # sessions kept in briefs.json (~19 months)
SITE = "https://stonks.run"

STATUS = {
    "CONFIRMED UPTREND": ("Confirmed Uptrend", "up"),
    "MIXED": ("Mixed", "mixed"),
    "UNDER PRESSURE": ("Under Pressure", "down"),
}
TAPE_ORDER = ("SPY", "QQQ", "IWM", "DIA", "RSP")
TAPE_NAMES = {
    "SPY": "S&P 500", "QQQ": "Nasdaq-100", "IWM": "Russell 2000 (small caps)",
    "DIA": "Dow Jones Industrial Average", "RSP": "S&P 500 Equal Weight",
}
# How each benchmark reads at the start of a sentence, for the "who led" line.
TAPE_GROUP = {"SPY": "The S&P 500", "QQQ": "Large-cap tech (QQQ)", "IWM": "Small caps (IWM)", "DIA": "The Dow (DIA)"}
INDEX_SHORT = {"SP500": "S&P 500", "SP400": "S&P 400", "NDX": "Nasdaq-100", "DJIA": "Dow 30",
               "DJTA": "Dow Transports", "DJUA": "Dow Utilities"}

# Breadth bands used in the brief's wording (documented on the methodology page).
BREADTH_BROAD = 60.0
BREADTH_WEAK = 40.0

MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
WDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
TICKER_TOKEN = re.compile(r"\[\[([A-Z][A-Z0-9.\-]{0,9})\]\]")

DISCLAIMER = ("Educational only, not investment advice. Generated automatically from the Stonks Run screen's "
              "data; prices may be delayed and may contain errors.")
SESSION_NOTE = ("U.S. stocks now trade about 23 hours a day, from Sunday 9:00 p.m. to Friday 8:00 p.m. ET. "
                "This brief and the screen use the official 4:00 p.m. ET close; overnight and extended-hours "
                "prices don't change any signal here.")


# --------------------------------------------------------------------------
# Small formatting helpers
# --------------------------------------------------------------------------

def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v  # NaN check


def money(v) -> str:
    return f"${v:,.2f}" if _num(v) else "n/a"


def spct(v, d: int = 1) -> str:
    """Signed percent with an ASCII sign: +1.2% / -0.4% / 0.0%."""
    if not _num(v):
        return "n/a"
    r = round(v, d)
    if r == 0:
        return f"{0:.{d}f}%"
    return f"{'+' if r > 0 else '-'}{abs(r):.{d}f}%"


def ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        suf = "th"
    else:
        suf = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def join_list(items: List[str]) -> str:
    items = [i for i in items if i]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " and " + items[-1]


def day_label(iso: Optional[str], year: bool = False) -> str:
    if not iso:
        return ""
    d = datetime.fromisoformat(iso[:10]).date()
    return f"{WDAYS[d.weekday()]}, {MONTHS[d.month - 1]} {d.day}" + (f", {d.year}" if year else "")


def time_label(ts: datetime) -> str:
    t = ts.astimezone(ET)
    h = t.hour % 12 or 12
    return f"{h}:{t.minute:02d} {'a.m.' if t.hour < 12 else 'p.m.'} ET"


def status_key(market_status: Optional[str]) -> str:
    key = (market_status or "").split(" (")[0].strip().upper()
    return key if key in STATUS else "UNKNOWN"


def status_label(key: str) -> str:
    return STATUS.get(key, ("Unavailable", "unknown"))[0]


def short_company(name: str) -> str:
    """'Performance Food Group Company' -> 'Performance Food Group'."""
    if not name:
        return ""
    n = re.sub(r",?\s+(Inc\.?|Incorporated|Corporation|Corp\.?|Company|Co\.?|Ltd\.?|Limited|plc|N\.V\.|S\.A\.|"
               r"Holdings?|Group,? Inc\.?|L\.P\.|LP|Trust|SE|AG)$", "", name.strip(), flags=re.I)
    n = re.sub(r"\s+(Inc\.?|Corp\.?|Corporation|Company)$", "", n, flags=re.I)
    n = re.sub(r",$", "", n).strip()
    return n or name


def is_final(generated_at: datetime, session_date: str) -> bool:
    """True when the scan saw the session's closing prices (4:00 p.m. ET)."""
    g = generated_at.astimezone(ET)
    sd = datetime.fromisoformat(session_date).date()
    return g.date() > sd or (g.date() == sd and (g.hour, g.minute) >= (16, 0))


def strip_tokens(text: str) -> str:
    return TICKER_TOKEN.sub(r"\1", text)


def linkify(text: str, href_for, esc) -> str:
    """Escape text for HTML and turn [[TICKER]] into links via href_for(ticker)."""
    out, pos = [], 0
    for m in TICKER_TOKEN.finditer(text):
        out.append(esc(text[pos:m.start()]))
        t = m.group(1)
        href = href_for(t)
        out.append(f'<a class="tk-link" href="{esc(href)}">{esc(t)}</a>' if href else esc(t))
        pos = m.end()
    out.append(esc(text[pos:]))
    return "".join(out)


# --------------------------------------------------------------------------
# Reading the history record
# --------------------------------------------------------------------------

def _days_before(history: Optional[dict], session_date: str) -> List[dict]:
    days = [d for d in ((history or {}).get("days") or []) if d.get("date") and d["date"] < session_date]
    return sorted(days, key=lambda d: d["date"])


def status_streak(prior: List[dict], key: str) -> Tuple[int, Optional[str], Optional[str]]:
    """(sessions in the current status including today, previous status, date it started)."""
    n, start = 1, None
    for d in reversed(prior):
        if (d.get("market") or "").upper() == key:
            n += 1
            start = d["date"]
        else:
            return n, (d.get("market") or "").upper() or None, start
    return n, None, start


def _sector_shares(counts: Dict[str, int], sizes: Dict[str, int]) -> Dict[str, float]:
    return {k: counts[k] / sizes[k] * 100 for k in counts if sizes.get(k)}


# --------------------------------------------------------------------------
# Section builders. Each returns a list of paragraphs (and sometimes items).
# --------------------------------------------------------------------------

def _move(sym: str, t: dict, final: bool) -> str:
    chg, px = t.get("chg"), t.get("close")
    a = abs(chg) if _num(chg) else None
    if a is None:
        return f"{sym} is at {money(px)}"
    if final:
        if a < 0.05:
            return f"{sym} finished flat at {money(px)}"
        return f"{sym} {'rose' if chg > 0 else 'fell'} {a:.1f}% to {money(px)}"
    if a < 0.05:
        return f"{sym} is flat at {money(px)}"
    return f"{sym} is {'up' if chg > 0 else 'down'} {a:.1f}% at {money(px)}"


def _short_move(sym: str, chg, final: bool) -> str:
    if not _num(chg):
        return ""
    a = abs(chg)
    if final:
        return f"{sym} was flat" if a < 0.05 else f"{sym} {'rose' if chg > 0 else 'fell'} {a:.1f}%"
    return f"{sym} is flat" if a < 0.05 else f"{sym} is {'up' if chg > 0 else 'down'} {a:.1f}%"


def tape_section(tape: dict, key: str, streak: int, prev_key: Optional[str], final: bool) -> List[str]:
    sy = (tape or {}).get("symbols") or {}
    spy = sy.get("SPY")
    paras: List[str] = []
    if spy and _num(spy.get("close")):
        s = _move("SPY", spy, final) + "."
        others = [_short_move(t, (sy.get(t) or {}).get("chg"), final) for t in ("QQQ", "IWM", "DIA") if sy.get(t)]
        others = [o for o in others if o]
        if others:
            s += " " + join_list(others)[0].upper() + join_list(others)[1:] + "."
        moves = {t: sy[t]["chg"] for t in ("SPY", "QQQ", "IWM", "DIA") if sy.get(t) and _num(sy[t].get("chg"))}
        if len(moves) >= 3:
            best = max(moves, key=moves.get)
            worst = min(moves, key=moves.get)
            spread = moves[best] - moves[worst]
            if spread >= 0.75:
                s += (f" {TAPE_GROUP[best]} {'led' if final else 'is leading'} and "
                      f"{TAPE_GROUP[worst][0].lower() + TAPE_GROUP[worst][1:]} "
                      f"{'lagged' if final else 'is lagging'}, a {spread:.1f}-point gap.")
        rsp = sy.get("RSP")
        if rsp and _num(rsp.get("chg")) and _num(spy.get("chg")):
            d = rsp["chg"] - spy["chg"]
            if d >= 0.4:
                s += (f" The equal-weight RSP {'beat' if final else 'is beating'} SPY by {d:.1f} points, so the "
                      "typical stock did better than the giants that dominate the index.")
            elif d <= -0.4:
                s += (f" The equal-weight RSP {'trailed' if final else 'is trailing'} SPY by {abs(d):.1f} points: "
                      "the biggest stocks did better than the typical one.")
        paras.append(s)

        close, s50, s200 = spy.get("close"), spy.get("sma50"), spy.get("sma200")
        pos = ""
        if _num(close) and _num(s50) and _num(s200):
            v50, v200 = (close / s50 - 1) * 100, (close / s200 - 1) * 100
            if key == "UNDER PRESSURE":
                pos = (f"SPY is {abs(v200):.1f}% below its 200-day average ({money(s200)}), the line between "
                       f"Under Pressure and Mixed in this site's market status.")
            elif key == "MIXED" and close <= s50:
                pos = (f"SPY sits between its averages: {v200:.1f}% above the 200-day ({money(s200)}) but "
                       f"{abs(v50):.1f}% below the 50-day ({money(s50)}).")
            elif key == "MIXED":
                gap = (s200 / s50 - 1) * 100
                pos = (f"SPY is above both its 50-day ({money(s50)}) and 200-day ({money(s200)}) averages, but the "
                       f"50-day is still {gap:.1f}% below the 200-day, so the status stays Mixed until it crosses.")
            elif key == "CONFIRMED UPTREND":
                pos = (f"SPY is {v50:.1f}% above its 50-day average ({money(s50)}) and {v200:.1f}% above its "
                       f"200-day, with the 50-day above the 200-day: the textbook uptrend stack.")
        r20, off = spy.get("r20"), spy.get("off_high")
        if _num(r20) and _num(off):
            hi = ("at a 52-week high" if off >= -0.3 else f"{abs(off):.1f}% below its 52-week high")
            pos += (f" Over the past 20 sessions it is {'up' if r20 >= 0 else 'down'} {abs(r20):.1f}%, and it sits {hi}.")
        if pos:
            paras.append(pos.strip())
    else:
        what = {"UNDER PRESSURE": "SPY is below its 200-day average",
                "MIXED": "SPY is above its 200-day average but not in a full uptrend stack",
                "CONFIRMED UPTREND": "SPY is above its 50-day average, which is above its 200-day"}.get(key)
        if what:
            paras.append(f"The market status is {status_label(key)}: {what}.")

    if prev_key and prev_key != key and prev_key in STATUS and key in STATUS:
        paras.append(f"The status changed today, from {status_label(prev_key)} to {status_label(key)}.")
    elif key in STATUS and streak >= 2:
        paras.append(f"This is the {ordinal(streak)} straight session with the market {status_label(key)}.")
    return paras


CONTEXT = {
    "UNDER PRESSURE": ("Why it matters: William O'Neil argued that most stocks follow the general market's direction, "
                       "which is why market direction, the M in CANSLIM, comes first in his method. The screen keeps "
                       "ranking stocks in every market, but while the status is Under Pressure its lists show relative "
                       "strength, not the conditions these frameworks consider favorable for new breakouts."),
    "MIXED": ("Why it matters: in a mixed market the frameworks behind this screen put the weight on selectivity, "
              "meaning the strongest stocks in the strongest groups, and treat the rest as noise."),
    "CONFIRMED UPTREND": ("Why it matters: a confirmed uptrend is the backdrop in which the frameworks behind this "
                          "screen expect breakouts to have their best odds. It is not a guarantee; plenty of breakouts "
                          "fail in good markets too."),
}


def breadth_section(L: dict, prev: Optional[dict], week: Optional[dict], prior: List[dict], final: bool) -> List[str]:
    b = L.get("breadth") or {}
    if not b.get("n"):
        return []
    paras = []
    p50, p200 = b.get("pct_above_50"), b.get("pct_above_200")
    s = f"{p50:.0f}% of the {b['n']} stocks Stonks Run tracks are above their 50-day average"
    pb = (prev or {}).get("breadth") or {}
    wb = (week or {}).get("breadth") or {}
    if _num(pb.get("pct_above_50")):
        d = p50 - pb["pct_above_50"]
        if abs(d) < 1:
            s += ", little changed from the prior session"
        else:
            s += f", {'up' if d > 0 else 'down'} from {pb['pct_above_50']:.0f}% the prior session"
            if _num(wb.get("pct_above_50")):
                s += f" and {wb['pct_above_50']:.0f}% a week ago"
    s += f", and {p200:.0f}% are above their 200-day."
    if p50 >= BREADTH_BROAD:
        s += " By this site's yardstick that is broad participation."
    elif p50 < BREADTH_WEAK:
        s += " By this site's yardstick that is weak participation: fewer than four in ten stocks are in short-term uptrends."
    else:
        s += " By this site's yardstick that is middling participation."
    paras.append(s)

    hi, lo = b.get("new_highs"), b.get("new_lows")
    adv, dec = b.get("advancers"), b.get("decliners")
    if _num(hi) and _num(lo):
        s = f"New 52-week highs: {hi}. New lows: {lo}."
        if lo >= 15 and lo >= 3 * max(hi, 1):
            s += " Lows outnumbering highs this heavily means more stocks are breaking down than breaking out."
        elif hi >= 15 and hi >= 3 * max(lo, 1):
            s += " Highs outnumbering lows this heavily is what broad strength looks like."
        elif hi < 10 and lo < 10:
            s += " Few stocks are at either extreme."
        if _num(adv) and _num(dec):
            s += (f" {adv} stocks rose and {dec} fell." if final else f" So far {adv} stocks are up and {dec} are down.")
        paras.append(s)

    n8 = b.get("trend_8")
    if _num(n8):
        s = f"{n8} stocks pass all eight Trend Template checks"
        if _num(pb.get("trend_8")):
            d = n8 - pb["trend_8"]
            s += " (unchanged from the prior session)" if d == 0 else f" ({'+' if d > 0 else '-'}{abs(d)} vs the prior session)"
        q, need = L.get("qualifying_count"), L.get("min_trend_needed", 6)
        if _num(q):
            s += f", and {q} clear the screen's gate of at least {need} of 8."
        else:
            s += "."
        hist8 = [d["breadth"]["trend_8"] for d in prior[-20:] if _num((d.get("breadth") or {}).get("trend_8"))]
        if len(hist8) >= 10:
            avg = sum(hist8) / len(hist8)
            if avg > 0 and n8 >= 1.25 * avg:
                s += f" That is well above the 20-session average of {avg:.0f}."
            elif avg > 0 and n8 <= 0.8 * avg:
                s += f" That is well below the 20-session average of {avg:.0f}."
        paras.append(s)
    return paras


def leadership_section(L: dict, prev: Optional[dict], week: Optional[dict], prior: List[dict]) -> List[str]:
    sectors = [s for s in (L.get("sectors") or []) if (s.get("n") or 0) >= 8 and _num(s.get("pct_qualified"))]
    if len(sectors) < 3:
        return []
    sectors.sort(key=lambda s: (s["pct_qualified"], s.get("avg_rs") or 0), reverse=True)
    sizes = {s["name"]: s["n"] for s in sectors}
    top = sectors[0]

    # How long has the top sector led? Re-rank past sessions with today's sector sizes.
    run, prev_top = 1, None
    for i, d in enumerate(reversed(prior)):
        shares = _sector_shares({k: v for k, v in (d.get("sectors") or {}).items() if k in sizes}, sizes)
        if not shares:
            break
        leader = max(shares, key=shares.get)
        if i == 0:
            prev_top = leader
        if leader != top["name"]:
            break
        run += 1

    leaders = [f"[[{t}]]" for t in (top.get("leaders") or [])[:3]]
    verb = "leads"
    if prev_top and prev_top == top["name"]:
        verb = "still leads" if run < 5 else f"has led for {run} sessions"
    elif prev_top:
        verb = f"takes the lead from {prev_top}"
    s = (f"{top['name']} {verb}: {top['pct_qualified']:.0f}% of its {top['n']} stocks clear the screen's gate"
         + (f", with {join_list(leaders)} out front." if leaders else "."))
    s += (f" {sectors[1]['name']} ({sectors[1]['pct_qualified']:.0f}%) and "
          f"{sectors[2]['name']} ({sectors[2]['pct_qualified']:.0f}%) are next.")
    if len(sectors) >= 6:
        lo1, lo2 = sectors[-1], sectors[-2]
        s += (f" At the other end, {lo1['name']} ({lo1['pct_qualified']:.0f}%) and {lo2['name']} "
              f"({lo2['pct_qualified']:.0f}%) have the fewest stocks in shape.")
    paras = [s]

    wk = (week or {}).get("sectors") or {}
    if wk:
        deltas = {s["name"]: s["qualified"] - wk[s["name"]] for s in sectors if s["name"] in wk and _num(s.get("qualified"))}
        if deltas:
            up = max(deltas, key=deltas.get)
            dn = min(deltas, key=deltas.get)
            bits = []
            if deltas[up] >= 4:
                bits.append(f"{up} added the most stocks clearing the gate (+{deltas[up]})")
            if deltas[dn] <= -4:
                bits.append(f"{dn} lost the most ({deltas[dn]})")
            if bits:
                paras.append("Over the past week, " + " and ".join(bits) + ".")

    inds = [i for i in (L.get("industries") or []) if (i.get("n") or 0) >= 4 and _num(i.get("avg_rs"))]
    inds.sort(key=lambda i: i["avg_rs"], reverse=True)
    extra = []
    if len(inds) >= 3:
        extra.append("The strongest industry groups by average RS rating are "
                     + join_list([f"{i['name']} ({i['avg_rs']:.0f})" for i in inds[:3]]) + ".")
    ix = {c: v for c, v in (L.get("indexes") or {}).items()
          if (v.get("scored") or 0) >= 25 and _num(v.get("pct_above_50"))}
    if len(ix) >= 3:
        hi = max(ix, key=lambda c: ix[c]["pct_above_50"])
        lo = min(ix, key=lambda c: ix[c]["pct_above_50"])
        if ix[hi]["pct_above_50"] - ix[lo]["pct_above_50"] >= 5:
            extra.append(f"By index, the {INDEX_SHORT.get(hi, hi)} has the largest share of stocks above their 50-day "
                         f"({ix[hi]['pct_above_50']:.0f}%) and the {INDEX_SHORT.get(lo, lo)} the smallest "
                         f"({ix[lo]['pct_above_50']:.0f}%).")
    if extra:
        paras.append(" ".join(extra))
    return paras


def _eps_growth(canslim: List[str]) -> Optional[int]:
    for s in canslim or []:
        m = re.match(r"C: qtr EPS growth (-?\d+)%", s)
        if m:
            return int(m.group(1))
    return None


def stock_reasons(r: dict) -> List[str]:
    """Up to three short, factual reasons a stock ranks where it does."""
    sig = r.get("signals") or {}
    z, q, c = sig.get("zanger") or [], sig.get("qullamaggie") or [], sig.get("canslim") or []
    m = r.get("metrics") or {}
    h = r.get("history") or {}
    rv = r.get("rel_vol")
    out = []
    ep = next((s for s in q if s.startswith("Episodic pivot")), None)
    vol = f" on {rv:.1f}x normal volume" if _num(rv) and rv >= 1.5 else ""
    if ep:
        g = re.search(r"gap ([\d.]+)%", ep)
        out.append(f"gapped up {g.group(1)}%{vol} (an episodic pivot)" if g else f"episodic pivot{vol}")
        vol = ""
    elif "50d breakout" in q:
        out.append(f"cleared its 50-day high{vol}")
        vol = ""
    elif "New 20d-high breakout" in z:
        out.append(f"new 20-day high{vol}")
        vol = ""
    elif vol:
        out.append(f"{rv:.1f}x normal volume")
    eps = _eps_growth(c)
    if eps is not None and eps >= 100:
        x = eps / 100 + 1
        out.append(f"quarterly EPS {x:.0f}x a year earlier" if x >= 10 else f"quarterly EPS {x:.1f}x a year earlier")
    elif eps is not None and eps >= 25:
        out.append(f"quarterly EPS up {eps}% from a year earlier")
    off = m.get("pct_off_52w_high")
    if _num(off) and off >= -2:
        out.append("at a 52-week high" if off >= -0.3 else f"within {abs(off):.0f}% of its 52-week high")
    if "Tight base (contraction)" in q and len(out) < 3:
        out.append("tight base")
    ext = next((s for s in q if s.startswith("CAUTION")), None)
    if ext:
        n = re.search(r"(\d+)%", ext)
        out.append(f"extended, {n.group(1)}% above its 50-day" if n else "extended above its 50-day")
    streak, sessions = h.get("streak"), h.get("sessions")
    if _num(streak) and streak >= 10 and len(out) < 3:
        out.append(f"{streak} straight sessions on the lists")
    return out[:3]


def stocks_section(L: dict, prev: Optional[dict], final: bool) -> Tuple[List[str], List[dict], List[str]]:
    rows = (L.get("section1") or [])[:5]
    items = []
    for r in rows:
        t = r.get("ticker")
        if not t:
            continue
        h = r.get("history") or {}
        tag = ""
        if h.get("sessions") == 1:
            tag = "new to the list"
        elif h.get("streak") == 1 and (h.get("sessions") or 0) > 1:
            tag = "back on the list"
        bits = [f"RS {r['rs']}" if _num(r.get("rs")) else "", spct(r.get("pct_chg"))]
        reasons = stock_reasons(r)
        if tag:
            reasons = [tag] + reasons[:2]
        line = (f"[[{t}]] {short_company(r.get('company') or '')} ({', '.join(b for b in bits if b and b != 'n/a')})"
                + (": " + "; ".join(reasons) if reasons else "") + ".")
        items.append({"t": t, "text": line})

    paras = []
    today = [r["ticker"] for r in (L.get("section1") or []) + (L.get("section2") or []) if r.get("ticker")]
    prev_picks = [p["t"] for p in ((prev or {}).get("picks") or []) if p.get("t")]
    if today and prev_picks:
        new = [t for t in today if t not in prev_picks]
        gone = [t for t in prev_picks if t not in today]
        s = ""
        if new:
            s += (f"New to the two lists {'today' if final else 'so far today'} ({len(new)} of {len(today)}): "
                  + join_list([f"[[{t}]]" for t in new[:8]]) + (" and others" if len(new) > 8 else "") + ".")
        else:
            s += "No new names on the lists today."
        if gone:
            s += " Dropped off: " + join_list([f"[[{t}]]" for t in gone[:8]]) + (" and others" if len(gone) > 8 else "") + "."
        paras.append(s)
    runs = [(r.get("history") or {}).get("streak") or 0 for r in (L.get("section1") or []) + (L.get("section2") or [])]
    if runs and max(runs) >= 5:
        r = max((L.get("section1") or []) + (L.get("section2") or []),
                key=lambda x: (x.get("history") or {}).get("streak") or 0)
        paras.append(f"Longest current run: [[{r['ticker']}]], on the lists {r['history']['streak']} sessions in a row.")
    intro = (["The five highest-ranked names on the Momentum Leaders list, and why they rank there:"] if items else [])
    return intro, items, paras


def calendar_section(L: dict) -> List[str]:
    rows = (L.get("section1") or []) + (L.get("section2") or [])
    up = []
    for r in rows:
        e = r.get("earnings") or {}
        if _num(e.get("days")) and 0 <= e["days"] <= 7 and e.get("next"):
            up.append((e["days"], r["ticker"], e["next"], e.get("estimate")))
    if not up:
        return []
    up.sort()
    names = [f"[[{t}]] ({day_label(d)}{', estimated' if est else ''})" for _, t, d, est in up[:8]]
    return ["Earnings in the next week for names on the lists: " + join_list(names) + ". A report can move a stock "
            "sharply either way, and the frameworks behind this screen treat a pending one as added risk."]


def watch_section(L: dict, key: str, tape: dict) -> List[str]:
    spy = ((tape or {}).get("symbols") or {}).get("SPY") or {}
    close, s50, s200 = spy.get("close"), spy.get("sma50"), spy.get("sma200")
    out = []
    if _num(close) and _num(s50) and _num(s200):
        if key == "UNDER PRESSURE":
            out.append(f"Market status: a SPY close above {money(s200)} (its 200-day average, "
                       f"{(s200 / close - 1) * 100:+.1f}% from here) would move the status from Under Pressure to Mixed.")
        elif key == "MIXED":
            out.append(f"Market status: a SPY close below {money(s200)} (its 200-day, {(s200 / close - 1) * 100:+.1f}%) "
                       "would make it Under Pressure. "
                       + (f"A close above {money(s50)} (its 50-day, {(s50 / close - 1) * 100:+.1f}%) would make it a "
                          "Confirmed Uptrend." if s50 > s200 and close <= s50 else
                          "Confirmed Uptrend needs the 50-day to cross above the 200-day."))
        elif key == "CONFIRMED UPTREND":
            out.append(f"Market status: a SPY close below {money(s50)} (its 50-day, {(s50 / close - 1) * 100:+.1f}%) "
                       "would ease the status to Mixed.")
    b = L.get("breadth") or {}
    if _num(b.get("pct_above_50")):
        out.append(f"Breadth: this site calls participation broad when more than {BREADTH_BROAD:.0f}% of stocks are "
                   f"above their 50-day average and weak below {BREADTH_WEAK:.0f}%. Today: {b['pct_above_50']:.0f}%.")
    return out


# --------------------------------------------------------------------------
# Headline, dek, social post
# --------------------------------------------------------------------------

def headline(L: dict, key: str, streak: int, prev_key: Optional[str], prev: Optional[dict],
             lead: Optional[str], tape: dict) -> str:
    label = status_label(key)
    spy = ((tape or {}).get("symbols") or {}).get("SPY") or {}
    chg = spy.get("chg")
    b = L.get("breadth") or {}
    pb = (prev or {}).get("breadth") or {}
    n8 = b.get("trend_8")

    if prev_key in STATUS and key in STATUS and prev_key != key:
        return {
            ("MIXED", "UNDER PRESSURE"): "Market slips to Under Pressure as SPY loses its 200-day",
            ("CONFIRMED UPTREND", "UNDER PRESSURE"): "Market drops to Under Pressure as SPY loses its 200-day",
            ("UNDER PRESSURE", "MIXED"): "SPY reclaims its 200-day; market status improves to Mixed",
            ("CONFIRMED UPTREND", "MIXED"): "Confirmed Uptrend ends; market status eases to Mixed",
            ("MIXED", "CONFIRMED UPTREND"): "Market status upgrades to Confirmed Uptrend",
            ("UNDER PRESSURE", "CONFIRMED UPTREND"): "Market status jumps to Confirmed Uptrend",
        }.get((prev_key, key), f"Market status changes to {label}")
    tag = f"{label}, day {streak}" if key in STATUS and streak >= 2 else label
    if _num(chg) and abs(chg) >= 1.5:
        return (f"{tag}: SPY {'rallies' if chg > 0 else 'tumbles'} {abs(chg):.1f}%"
                + (f" and {n8} stocks pass all eight trend checks" if _num(n8) else ""))
    if _num(b.get("pct_above_50")) and _num(pb.get("pct_above_50")):
        d = b["pct_above_50"] - pb["pct_above_50"]
        if d >= 7:
            return f"{tag}: breadth jumps, {b['pct_above_50']:.0f}% of stocks back above their 50-day"
        if d <= -7:
            return f"{tag}: breadth cracks, only {b['pct_above_50']:.0f}% of stocks hold their 50-day"
    hi, lo = b.get("new_highs"), b.get("new_lows")
    if _num(hi) and _num(lo):
        if lo >= 25 and lo >= 4 * max(hi, 1):
            return f"{tag}: new lows swamp new highs {lo} to {hi}" + (f" as {lead} holds up" if lead else "")
        if hi >= 25 and hi >= 4 * max(lo, 1):
            return f"{tag}: new highs beat new lows {hi} to {lo}" + (f", {lead} in front" if lead else "")
    if lead and _num(n8):
        return f"{tag}: {lead} leads, {n8} stocks pass all eight trend checks"
    if lead:
        return f"{tag}: {lead} leads the screen"
    return f"Market: {label}"


def dek(L: dict, key: str, tape: dict, final: bool) -> str:
    spy = ((tape or {}).get("symbols") or {}).get("SPY") or {}
    b = L.get("breadth") or {}
    parts = []
    if _num(spy.get("chg")) and _num(spy.get("close")):
        s = _move("SPY", spy, final)
        if _num(spy.get("sma200")):
            v = (spy["close"] / spy["sma200"] - 1) * 100
            s += f", {abs(v):.1f}% {'above' if v >= 0 else 'below'} its 200-day average"
        parts.append(s + ".")
    if _num(b.get("pct_above_50")):
        s = f"{b['pct_above_50']:.0f}% of stocks are above their 50-day average"
        if _num(b.get("new_highs")) and _num(b.get("new_lows")):
            hi, lo = b["new_highs"], b["new_lows"]
            if lo > hi:
                s += f", and new lows beat new highs {lo} to {hi}"
            elif hi > lo:
                s += f", and new highs beat new lows {hi} to {lo}"
            else:
                s += f", with {hi} new highs and as many new lows"
        parts.append(s + ".")
    return " ".join(parts) or f"The market status is {status_label(key)}."


def social_post(brief: dict, url: str) -> str:
    st = brief["stats"]
    lines = [f"Market: {brief['status_label']}" + (f" (day {brief['streak']})" if brief.get("streak", 0) >= 2 else "")]
    nums = [f"{s['k']} {s['v']}" for s in st if s["k"] in ("SPY", "Above 50-day", "Highs / lows")]
    if nums:
        lines.append(" · ".join(nums))
    if brief.get("lead_sector"):
        lines.append(f"Leading: {brief['lead_sector']}")
    top = [i["t"] for i in (brief.get("top") or [])][:3]
    if top:
        lines.append("Top of the screen: " + ", ".join("$" + t for t in top))
    lines.append(f"Full brief: {url}")
    text = "\n".join(lines)
    while len(text) > 280 and len(lines) > 2:
        lines.pop(-2)
        text = "\n".join(lines)
    return text[:280]


# --------------------------------------------------------------------------
# The brief
# --------------------------------------------------------------------------

def build_brief(latest: dict, history: Optional[dict] = None, *, site: str = SITE) -> Optional[dict]:
    """Build the brief for the session in `latest`. Returns None if there is
    not enough data (no session date or no lists)."""
    sd = latest.get("session_date")
    if not sd or not (latest.get("section1") or latest.get("breadth")):
        return None
    try:
        gen = datetime.fromisoformat(latest.get("generated_at"))
        if gen.tzinfo is None:
            gen = gen.replace(tzinfo=ET)
    except Exception:
        gen = datetime.now(ET)
    final = is_final(gen, sd)
    key = status_key(latest.get("market_status"))
    tape = latest.get("tape") or {}
    prior = _days_before(history, sd)
    prev = prior[-1] if prior else None
    week = prior[-5] if len(prior) >= 5 else None
    streak, _, _ = status_streak(prior, key)
    prev_key = ((prev or {}).get("market") or "").upper() or None

    secs = []

    def add(sid, title, paras, items=None, notes=None):
        paras = [p for p in paras if p]
        if paras or items or notes:
            sec = {"id": sid, "title": title, "paras": paras}
            if items:
                sec["items"] = items
            if notes:
                sec["notes"] = notes
            secs.append(sec)

    tp = tape_section(tape, key, streak, prev_key, final)
    if key in CONTEXT:
        tp.append(CONTEXT[key])
    add("tape", "The market", tp)
    add("breadth", "Breadth", breadth_section(latest, prev, week, prior, final))
    lead_paras = leadership_section(latest, prev, week, prior)
    add("leadership", "Where the leadership is", lead_paras)
    sp, items, notes = stocks_section(latest, prev, final)
    add("stocks", "Strongest on the screen", sp, items, notes)
    add("calendar", "On the calendar", calendar_section(latest))
    add("watch", "What would change the read", watch_section(latest, key, tape))

    sectors = sorted([s for s in (latest.get("sectors") or []) if (s.get("n") or 0) >= 8 and _num(s.get("pct_qualified"))],
                     key=lambda s: (s["pct_qualified"], s.get("avg_rs") or 0), reverse=True)
    lead = sectors[0]["name"] if sectors else None

    b = latest.get("breadth") or {}
    spy = (tape.get("symbols") or {}).get("SPY") or {}
    stats = []
    if _num(spy.get("chg")):
        stats.append({"k": "SPY", "v": spct(spy["chg"]), "tone": "up" if spy["chg"] > 0 else "down" if spy["chg"] < 0 else ""})
    for t in ("QQQ", "IWM"):
        v = (tape.get("symbols") or {}).get(t) or {}
        if _num(v.get("chg")):
            stats.append({"k": t, "v": spct(v["chg"]), "tone": "up" if v["chg"] > 0 else "down" if v["chg"] < 0 else ""})
    if _num(b.get("pct_above_50")):
        stats.append({"k": "Above 50-day", "v": f"{b['pct_above_50']:.0f}%",
                      "tone": "up" if b["pct_above_50"] >= BREADTH_BROAD else "down" if b["pct_above_50"] < BREADTH_WEAK else ""})
    if _num(b.get("new_highs")) and _num(b.get("new_lows")):
        stats.append({"k": "Highs / lows", "v": f"{b['new_highs']} / {b['new_lows']}",
                      "tone": "up" if b["new_highs"] > b["new_lows"] else "down" if b["new_lows"] > b["new_highs"] else ""})
    if _num(b.get("trend_8")):
        stats.append({"k": "Pass 8/8", "v": str(b["trend_8"]), "tone": ""})

    url = f"{site}/brief/{sd}"
    brief = {
        "version": BRIEF_VERSION,
        "date": sd,
        "generated_at": gen.isoformat(),
        "final": final,
        "as_of": (f"After the close, {day_label(sd)}" if final else f"As of {time_label(gen)}, {day_label(sd)} (intraday)"),
        "status": key,
        "status_label": status_label(key),
        "tone": STATUS.get(key, ("", "unknown"))[1],
        "streak": streak if key in STATUS else 0,
        "headline": headline(latest, key, streak, prev_key, prev, lead, tape),
        "dek": dek(latest, key, tape, final),
        "stats": stats,
        "lead_sector": lead,
        "top": [{"t": i["t"]} for i in items],
        "sections": secs,
        "session_note": SESSION_NOTE,
        "disclaimer": DISCLAIMER,
        "url": url,
    }
    brief["social"] = social_post(brief, f"{site}/brief")
    return brief


# --------------------------------------------------------------------------
# Plain-text / Markdown (newsletter, Discord) and the archive file
# --------------------------------------------------------------------------

def to_text(brief: dict, markdown: bool = True, site: str = SITE) -> str:
    b = brief
    H = (lambda s: f"**{s}**") if markdown else (lambda s: s.upper())
    lines = [H(b["headline"]), b["as_of"], "", b["dek"], ""]
    if b.get("stats"):
        lines.append(" · ".join(f"{s['k']} {s['v']}" for s in b["stats"]))
        lines.append("")
    for sec in b.get("sections") or []:
        lines.append(H(sec["title"]))
        for p in sec.get("paras") or []:
            lines.append(strip_tokens(p))
        for it in sec.get("items") or []:
            lines.append("- " + strip_tokens(it["text"]))
        for p in sec.get("notes") or []:
            lines.append(strip_tokens(p))
        lines.append("")
    lines.append(strip_tokens(b.get("session_note") or ""))
    lines.append("")
    lines.append(f"Full brief and the screen: {b.get('url') or site + '/brief'}")
    lines.append(b.get("disclaimer") or DISCLAIMER)
    return "\n".join(lines).strip() + "\n"


def upsert_archive(archive: Optional[dict], brief: dict, keep: int = ARCHIVE_KEEP) -> Tuple[dict, bool]:
    """Record `brief` in the archive. A final (post-close) brief is never
    replaced by an intraday one for the same session. Returns (archive, changed)."""
    archive = archive if isinstance(archive, dict) else {}
    archive["version"] = BRIEF_VERSION
    days = [d for d in (archive.get("days") or []) if isinstance(d, dict) and d.get("date")]
    entry = {"date": brief["date"], "final": bool(brief.get("final")), "generated_at": brief.get("generated_at"),
             "brief": brief}
    changed = True
    for i, d in enumerate(days):
        if d["date"] == brief["date"]:
            if d.get("final") and not entry["final"]:
                changed = False
            else:
                days[i] = {**entry, **({"posted": d["posted"]} if d.get("posted") else {})}
            break
    else:
        days.append(entry)
    days.sort(key=lambda d: d["date"])
    archive["days"] = days[-keep:]
    if changed:
        archive["updated_at"] = brief.get("generated_at")
    return archive, changed


def load_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


# --------------------------------------------------------------------------
# Self-test (synthetic data, no network)
# --------------------------------------------------------------------------

def _sample(status="UNDER PRESSURE (SPY below 200MA)", gen="2026-12-11T16:19:00-05:00", spy_chg=-0.42,
            p50=39.6, hi=3, lo=43, n8=122, rsp_chg=0.1):
    sect = lambda name, n, q, leaders: {"name": name, "n": n, "qualified": q, "pct_qualified": round(q / n * 100, 1),
                                        "avg_rs": 60, "leaders": leaders}
    row = lambda t, name, chg, rs, sessions=1, streak=1, sig=None, earn=None, off=-5.0: {
        "ticker": t, "company": name, "pct_chg": chg, "rs": rs, "rel_vol": 2.3,
        "signals": sig or {"zanger": ["New 20d-high breakout", "RelVol 2.3x"], "qullamaggie": [],
                           "canslim": ["C: qtr EPS growth 38%"]},
        "metrics": {"pct_off_52w_high": off}, "history": {"sessions": sessions, "streak": streak},
        "earnings": earn}
    return {
        "generated_at": gen, "session_date": "2026-12-11", "market_status": status,
        "total_scored": 914, "qualifying_count": 274, "min_trend_needed": 6,
        "breadth": {"n": 915, "pct_above_50": p50, "pct_above_200": 44.7, "new_highs": hi, "new_lows": lo,
                    "advancers": 473, "decliners": 439, "trend_8": n8},
        "sectors": [sect("Healthcare", 97, 61, ["BTSG", "REGN", "THC"]), sect("Consumer Defensive", 47, 17, ["PFGC"]),
                    sect("Technology", 154, 54, ["SHOP"]), sect("Industrials", 120, 40, []),
                    sect("Financial Services", 110, 30, []), sect("Energy", 40, 6, []), sect("Utilities", 40, 5, [])],
        "industries": [{"name": "Diagnostics & Research", "n": 14, "avg_rs": 87.0},
                       {"name": "Lodging", "n": 5, "avg_rs": 83.8}, {"name": "Apparel Manufacturing", "n": 4, "avg_rs": 82.8},
                       {"name": "Tiny Group", "n": 2, "avg_rs": 99.0}],
        "indexes": {"SP500": {"scored": 500, "pct_above_50": 40.2}, "NDX": {"scored": 99, "pct_above_50": 31.3},
                    "DJIA": {"scored": 30, "pct_above_50": 43.3}, "DJUA": {"scored": 15, "pct_above_50": 90.0}},
        "tape": {"as_of": "2026-12-11", "symbols": {
            "SPY": {"close": 580.12, "chg": spy_chg, "sma50": 595.0, "sma200": 592.5, "r20": -3.1, "off_high": -6.0},
            "QQQ": {"close": 500.0, "chg": -0.9}, "IWM": {"close": 220.0, "chg": 0.3}, "DIA": {"close": 430.0, "chg": -0.1},
            "RSP": {"close": 180.0, "chg": rsp_chg}}},
        "section1": [row("PFGC", "Performance Food Group Company", 1.91, 85),
                     row("SHOP", "Shopify Inc.", 10.43, 89, sig={"zanger": ["New 20d-high breakout"],
                         "qullamaggie": ["Episodic pivot (gap 7.5%)", "CAUTION: 31% above 50MA (extended)"],
                         "canslim": ["C: qtr EPS growth 75%"]}),
                     row("GWW", "W.W. Grainger, Inc.", -0.23, 87, sessions=30, streak=24,
                         earn={"next": "2026-12-15", "days": 2, "estimate": True}, off=-0.1)],
        "section2": [row("CBOE", "Cboe Global Markets, Inc.", 0.05, 95, sessions=14, streak=14)],
    }


def _history(markets: List[str], sectors_wk=None) -> dict:
    days = []
    start = datetime(2026, 12, 11) - timedelta(days=len(markets))
    for i, m in enumerate(markets):
        d = (start + timedelta(days=i)).date().isoformat()
        days.append({"date": d, "market": m, "breadth": {"pct_above_50": 45.0, "trend_8": 100},
                     "sectors": sectors_wk if i == len(markets) - 5 and sectors_wk else
                     {"Healthcare": 60, "Technology": 40, "Consumer Defensive": 16},
                     "picks": [{"t": "PFGC"}, {"t": "OLD1"}, {"t": "GWW"}]})
    return {"days": days}


def selftest() -> List[str]:
    fails: List[str] = []

    def check(name, cond):
        print(f"  [{'PASS' if cond else 'FAIL'}] brief: {name}")
        if not cond:
            fails.append(name)

    L = _sample()
    H = _history(["MIXED"] * 6 + ["UNDER PRESSURE"] * 5, sectors_wk={"Healthcare": 50, "Technology": 60, "Energy": 12})
    b = build_brief(L, H)
    txt = json.dumps(b)
    check("builds a final brief after the close", b and b["final"] and b["as_of"].startswith("After the close"))
    check("status streak counts today", b["streak"] == 6 and "day 6" in b["headline"])
    check("headline picks the lows-vs-highs story", "new lows swamp new highs 43 to 3" in b["headline"])
    check("dek states SPY move and 200-day gap", "SPY fell 0.4% to $580.12" in b["dek"] and "below its 200-day" in b["dek"])
    check("tape notes the QQQ/IWM spread", "Small caps (IWM) led and large-cap tech (QQQ) lagged, a 1.2-point gap" in txt)
    check("equal weight beat cap weight", "RSP beat SPY by 0.5 points" in txt)
    check("distance to the 200-day", "2.1% below its 200-day average ($592.50), the line between" in txt)
    check("breadth band wording", "weak participation" in txt and "down from 45% the prior session" in txt)
    check("trend template delta vs prior session", "122 stocks pass all eight Trend Template checks (+22 vs the prior session)" in txt)
    check("leadership names leaders as ticker tokens", "with [[BTSG]], [[REGN]] and [[THC]] out front" in txt)
    check("weekly rotation", "Healthcare added the most stocks clearing the gate (+11)" in txt and "Technology lost the most (-6)" in txt)
    check("small industry groups and indexes are skipped", "Tiny Group" not in txt and "Dow Utilities" not in txt)
    check("index breadth comparison", "the Dow 30 has the largest share" in txt and "the Nasdaq-100 the smallest" in txt)
    shop = next(i for i in b["sections"][3]["items"] if i["t"] == "SHOP")["text"]
    check("stock line: episodic pivot, EPS and extension", "gapped up 7.5% on 2.3x normal volume (an episodic pivot)" in shop
          and "quarterly EPS up 75% from a year earlier" in shop)
    check("company names are shortened", "[[PFGC]] Performance Food Group (" in txt and "Shopify (" in txt)
    check("new and dropped names vs prior session", "Dropped off: [[OLD1]]" in txt and "[[SHOP]]" in txt)
    check("longest run", "[[GWW]], on the lists 24 sessions in a row" in txt)
    check("earnings within a week", "[[GWW]] (Tue, Dec 15, estimated)" in txt)
    check("what would change the read", "a SPY close above $592.50" in txt)
    check("social post fits on X", len(b["social"]) <= 280 and "$PFGC" in b["social"])
    t = to_text(b)
    check("text version strips tokens", "[[" not in t and "PFGC" in t and DISCLAIMER in t)

    # Intraday tense, status change, and missing tape.
    L2 = _sample(gen="2026-12-11T11:47:00-05:00")
    b2 = build_brief(L2, _history(["MIXED"] * 3))
    check("intraday brief uses present tense", not b2["final"] and "SPY is down 0.4% at $580.12" in b2["dek"]
          and "11:47 a.m. ET" in b2["as_of"])
    check("status change headline", b2["headline"].startswith("Market slips to Under Pressure"))
    check("status change sentence", "The status changed today, from Mixed to Under Pressure." in json.dumps(b2))
    L3 = _sample(status="CONFIRMED UPTREND (SPY > 50MA > 200MA)", spy_chg=1.8, p50=66, hi=80, lo=4)
    L3["tape"]["symbols"]["SPY"].update({"close": 610.0, "sma50": 600.0, "sma200": 580.0})
    b3 = build_brief(L3, _history(["CONFIRMED UPTREND"] * 2))
    check("big up day headline", "SPY rallies 1.8%" in b3["headline"] and "day 3" in b3["headline"])
    check("broad breadth wording", "broad participation" in json.dumps(b3))
    L4 = _sample()
    L4.pop("tape")
    b4 = build_brief(L4, None)
    check("works without tape or history", b4 and b4["sections"][0]["paras"][0].startswith("The market status is Under Pressure")
          and b4["streak"] == 1 and "day" not in b4["headline"])
    check("no brief without a session", build_brief({"section1": []}) is None)

    # Archive: a final brief is never replaced by an intraday one.
    arc, ch = upsert_archive(None, b)
    arc, ch2 = upsert_archive(arc, b2)
    check("archive keeps the final brief", ch and not ch2 and arc["days"][0]["final"] and len(arc["days"]) == 1)
    arc["days"][0]["posted"] = "2026-12-11T16:30:00-05:00"
    arc, ch3 = upsert_archive(arc, dict(b, generated_at="2026-12-11T16:47:00-05:00"))
    check("re-running after the close keeps the posted mark", ch3 and arc["days"][0].get("posted"))
    for i in range(5):
        arc, _ = upsert_archive(arc, dict(b, date=f"2026-12-{12 + i:02d}"), keep=3)
    check("archive is trimmed to the newest sessions", [d["date"] for d in arc["days"]] == ["2026-12-14", "2026-12-15", "2026-12-16"])
    html = linkify("A [[BRK-B]] & <b>", lambda t: f"/stock/{t.lower()}", lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
    check("linkify escapes text and links tickers", html == 'A <a class="tk-link" href="/stock/brk-b">BRK-B</a> &amp; &lt;b&gt;')
    return fails


def main(argv: List[str]) -> int:
    if "--selftest" in argv:
        fails = selftest()
        print("\nBRIEF SELF-TEST " + ("FAILED: " + ", ".join(fails) if fails else "PASSED"))
        return 1 if fails else 0
    if "--print" in argv:
        i = argv.index("--print")
        latest = load_json(argv[i + 1] if len(argv) > i + 1 else "docs/data/latest.json")
        hist_path = argv[i + 2] if len(argv) > i + 2 else os.path.join(os.path.dirname(argv[i + 1]) if len(argv) > i + 1 else "docs/data", "history.json")
        brief = build_brief(latest or {}, load_json(hist_path))
        if not brief:
            print("Not enough data for a brief.")
            return 1
        print(to_text(brief))
        print("--- social ---\n" + brief["social"])
        return 0
    print(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
