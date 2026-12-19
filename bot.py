"""Solana memecoin alert bot v9 (paper trading + KOL info line + daily 09:00 digest/pick, alerts only, no trading). Standard library only."""
import html
import json
import os
import statistics
import time
from datetime import datetime
import urllib.parse
import urllib.request

MIN_LIQUIDITY = 20_000     # USD
MIN_VOLUME_1H = 15_000     # USD
MIN_TXNS_1H = 100
MIN_BUY_RATIO = 0.50       # buys / all txns (count)
MAX_AGE_HOURS = 24
MIN_AGE_MIN = 20           # skip the first chaotic minutes
MIN_AVG_TRADE = 15         # USD; tiny average trades = bot spam
MIN_SAMPLES = 10           # results needed before showing hit-rates
PAPER_TP = 50              # % take profit (virtual trade)
PAPER_SL = 30              # % stop loss (virtual trade)
PAPER_COST = 6             # % round-trip fees + slippage assumed (pessimistic)
PAPER_MAX_HOURS = 24       # close at market after this long
PAPER_SIZE = 100           # virtual USD per trade
KEEP_DAYS = 45             # drop tracked entries older than this
MAX_RUG_SCORE = 30         # RugCheck normalised score, lower is safer
MIN_LP_LOCKED = 50         # percent
MAX_TOP_HOLDER = 15        # percent, largest non-pool wallet
MAX_TOP10 = 40             # percent, top 10 non-pool wallets
DIGEST_MODE = True         # True: single alerts are silent (recorded only); one digest per day. False: alerts as before.
DIGEST_UTC = (5, 30)       # 09:00 Tehran (UTC+3:30). GitHub cron is not exact: sent at the first run after this time.
DIGEST_WINDOW_HOURS = 12   # only alerts found in the last N hours before the digest are candidates (fresh ones)
DIGEST_TOP = 7             # max alerts shown in the digest
PICK_MIN_LP = 90           # pick rule: LP locked at least this percent
PICK_SIZE = 5              # virtual USD per pick trade (real-money size)
PICK_COST = 10             # % round-trip fees + slippage on such a small size (assumption, pessimistic)
PICK_SLIP = 4              # % worse entry price than the quote (you buy minutes later)
KOL_KEEP_HOURS = 12        # how long KOL trades are remembered
KOL_MAX_TRADES = 3000      # cap on remembered KOL trades (keeps state.json small)
ERRORS = set()             # services that failed during this run

DEX = "https://api.dexscreener.com"
RUG = "https://api.rugcheck.xyz/v1/tokens/{}/report/summary"
RUG_FULL = "https://api.rugcheck.xyz/v1/tokens/{}/report"
KOL_FEED = "https://madeonsol.com/api/v1/kol/feed"
STATE_FILE = "state.json"
CHECKS = {"15m": 900, "1h": 3600, "24h": 86400}


def get_json(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "memebot/1.0", **(headers or {})})
    for attempt in range(3):
        time.sleep(0.4)  # space out requests
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return json.load(r)
        except Exception as e:
            code = getattr(e, "code", None)
            permanent = code is not None and 400 <= code < 500 and code != 429
            if permanent or attempt == 2:
                raise
            time.sleep(2 ** (attempt + 1))


def telegram(text):
    token, chat = os.environ["TELEGRAM_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage",
                                    data, timeout=15) as r:
            return json.load(r).get("ok") is True
    except Exception as e:
        print("telegram error:", type(e).__name__)  # never print the URL (contains token)
        return False


def load():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            return json.load(f)
    return {"alerts": {}}


def save(state):
    with open(STATE_FILE + ".tmp", "w") as f:
        json.dump(state, f, indent=1)
    os.replace(STATE_FILE + ".tmp", STATE_FILE)


def best_pairs(mints):
    best = {}
    mints = list(dict.fromkeys(mints))
    for i in range(0, len(mints), 30):
        try:
            pairs = get_json(f"{DEX}/tokens/v1/solana/" + ",".join(mints[i:i + 30]))
        except Exception as e:
            print("dexscreener error:", e)
            ERRORS.add("DexScreener")
            continue
        for p in pairs or []:
            m = (p.get("baseToken") or {}).get("address")
            if m in mints and (m not in best or liq(p) > liq(best[m])):
                best[m] = p
    return best


def liq(p):
    return float((p.get("liquidity") or {}).get("usd") or 0)


def market_ok(p, now):
    created = p.get("pairCreatedAt")
    t = (p.get("txns") or {}).get("h1") or {}
    b, s = t.get("buys", 0), t.get("sells", 0)
    return bool(created and p.get("priceUsd")
                and MIN_AGE_MIN * 60 <= now - created / 1000 <= MAX_AGE_HOURS * 3600
                and liq(p) >= MIN_LIQUIDITY
                and float((p.get("volume") or {}).get("h1") or 0) >= MIN_VOLUME_1H
                and b + s >= MIN_TXNS_1H and s > 0
                and b / (b + s) >= MIN_BUY_RATIO)


def parse_ts(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def kol_update(state, now):
    """Optional, fail-safe: read the MadeOnSol KOL feed (1 call per run) and remember recent trades.
    Never raises, never blocks the bot, never prints the key. Info only: it does not change labels."""
    key = os.environ.get("MADEONSOL_API_KEY", "").strip()
    if not key:
        print("kol: no key, skipped")
        return
    try:
        data = get_json(KOL_FEED, {"Authorization": "Bearer " + key})
        trades = data.get("trades") or []
    except Exception as e:
        print("kol error:", type(e).__name__, getattr(e, "code", ""))
        return
    mem = state.setdefault("kol", [])
    seen = {t["sig"] for t in mem}
    added = 0
    for t in trades:
        try:
            sig, mint = t["tx_signature"], t["token_mint"]
            ts = parse_ts(t.get("traded_at"))
            if sig in seen or not ts or t.get("action") not in ("buy", "sell"):
                continue
            mem.append({"sig": sig, "mint": mint, "act": t["action"], "ts": ts,
                        "name": str(t.get("kol_name") or "?")[:24],
                        "wr30": t.get("kol_winrate_30d"), "sol": t.get("sol_amount")})
            seen.add(sig)
            added += 1
        except Exception:
            continue
    cutoff = now - KOL_KEEP_HOURS * 3600
    mem[:] = sorted((t for t in mem if t["ts"] >= cutoff), key=lambda t: t["ts"])[-KOL_MAX_TRADES:]
    print(f"kol: feed trades={len(trades)} new={added} remembered={len(mem)}")


def kol_info(state, mint):
    """Summary of remembered KOL trades for one token."""
    ts = [t for t in state.get("kol", []) if t["mint"] == mint]
    buyers = {t["name"]: t for t in ts if t["act"] == "buy"}
    sellers = {t["name"] for t in ts if t["act"] == "sell"}
    return {"buys": len(buyers), "sells": len(sellers),
            "who": [(n, t.get("wr30")) for n, t in list(buyers.items())[:3]]}


def kol_text(k):
    if not k or (not k["buys"] and not k["sells"]):
        return "KOL: هیچ معامله‌ای از KOLهای فهرست پیدا نشد (فید ۵ دقیقه تاخیر دارد)"
    who = "، ".join(html.escape(n) + (f" (وین‌ریت ۳۰ روزه {w:.0f}٪)" if isinstance(w, (int, float)) else "")
                    for n, w in k["who"])
    return (f"KOL: {k['buys']} خریدار، {k['sells']} فروشنده در ۱۲ ساعت اخیر"
            + (f"\n     {who}" if who else "") + "\n     (اطلاعات است، تایید نیست؛ KOL ممکن است بخرد و بفروشد)")


def insider_info(full):
    """Collect insider-related data from the RugCheck report. Field names are unverified,
    so this searches generically and the raw summary is logged/stored for later analysis."""
    fields = {}
    for k, v in full.items():
        if "insider" in k.lower():
            fields[k] = len(v) if isinstance(v, (list, dict)) else v
    flagged = sum(1 for h in full.get("topHolders") or [] if h.get("insider"))
    found = flagged > 0 or any((x is True) or (isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0)
                               for x in fields.values())
    raw = {k: json.dumps(v)[:500] for k, v in full.items() if "insider" in k.lower()}
    return {"seen": bool(fields) or flagged > 0, "found": found, "fields": fields,
            "flagged": flagged, "raw": raw}


def security(mint):
    """Fail closed: missing data or an API error means rejected."""
    try:
        r = get_json(RUG.format(mint))
        score, risks = r["score_normalised"], r["risks"] or []
        lp = float(r["lpLockedPct"])
        if score > MAX_RUG_SCORE or lp < MIN_LP_LOCKED or any(
                x.get("level") == "danger" for x in risks):
            print("rejected (score/lp/danger):", mint)
            return None
        full = get_json(RUG_FULL.format(mint))
        token = full["token"]
        if token["mintAuthority"] or token["freezeAuthority"]:
            print("rejected (mint/freeze authority):", mint)
            return None
        known = full.get("knownAccounts") or {}
        ins = insider_info(full)
        print("rugcheck keys:", sorted(full.keys()), "| insider:", ins)

        def is_pool(h):
            return any((known.get(h.get(k)) or {}).get("type") == "AMM"
                       for k in ("address", "owner"))

        pcts = sorted((float(h["pct"]) for h in full["topHolders"] if not is_pool(h)),
                      reverse=True)
        if not pcts:
            raise ValueError("no holder data")
    except Exception as e:
        print("rugcheck unavailable:", mint, type(e).__name__)
        ERRORS.add("RugCheck")
        return None
    top1, top10 = pcts[0], sum(pcts[:10])
    if top1 > MAX_TOP_HOLDER or top10 > MAX_TOP10:
        print(f"rejected (holders top1={top1:.1f}% top10={top10:.1f}%):", mint)
        return None
    return {"score": score, "lp": lp, "top1": top1, "top10": top10, "ins": ins}


def trend(p):
    pc = p.get("priceChange") or {}
    return {k: float(pc.get(k) or 0) for k in ("m5", "h1", "h6")}


def avg_trade(p):
    t = (p.get("txns") or {}).get("h1") or {}
    n = t.get("buys", 0) + t.get("sells", 0)
    return float((p.get("volume") or {}).get("h1") or 0) / n if n else 0


def dumping(p):
    t = trend(p)
    return t["m5"] < -5 or t["h1"] < -15 or t["h6"] < -40


def rate(p, sec):
    """green = strong candidate, yellow = watch. (red is decided earlier by dumping())"""
    t = trend(p)
    if (t["m5"] >= 0 and t["h1"] >= 0 and t["h6"] >= -10 and avg_trade(p) >= MIN_AVG_TRADE
            and sec["top1"] <= 10 and sec["top10"] <= 30 and sec["score"] <= 10
            and not sec["ins"]["found"]):
        return "green"
    return "yellow"


def stats(state):
    out = {}
    for a in state["alerts"].values():
        r = a["results"].get("1h")
        if r:
            out.setdefault(a.get("label", "old"), []).append(r["change_pct"])
    res = {}
    for k, v in out.items():
        v.sort()
        res[k] = {"n": len(v), "up": 100 * sum(x > 0 for x in v) / len(v), "med": statistics.median(v)}
    return res


LABELS = {"green": "🟢 کاندید قوی", "yellow": "🟡 زیر نظر بگیر", "red": "🔴 رد"}


def insider_text(ins):
    if not ins["seen"]:
        return "فیلد insider تو گزارش نیومد (نامشخص)"
    if not ins["found"]:
        return "چیزی پیدا نشد"
    parts = [f"{k}={v}" for k, v in ins["fields"].items()]
    if ins["flagged"]:
        parts.append(f"هولدر علامت‌خورده={ins['flagged']}")
    return "⚠️ " + "، ".join(parts)


def paper_text(ps, label):
    x = (ps or {}).get(label)
    if x and x["n"] >= MIN_SAMPLES:
        return (f"🧪 معامله مجازی تا الان (این برچسب): {x['n']} بسته‌شده، {x['win']:.0f}٪ برد، "
                f"میانگین {x['avg']:+.0f}٪ بعد از هزینه")
    return f"🧪 معامله مجازی: داده کافی نیست ({x['n'] if x else 0} از {MIN_SAMPLES})"


def message(mint, p, sec, label, st, ps=None, kol=None):
    t, tr = p["txns"]["h1"], trend(p)
    s_ = st.get(label)
    hist = (f"📈 از {s_['n']} مورد قبلی با این برچسب، {s_['up']:.0f}٪ بعد ۱ ساعت بالاتر بودن (میانه {s_['med']:+.0f}٪)"
            if s_ and s_["n"] >= MIN_SAMPLES else
            f"📈 هنوز داده کافی برای آمار این برچسب نیست ({s_['n'] if s_ else 0} از {MIN_SAMPLES})")
    return (f"{LABELS[label]}  <b>{html.escape(p['baseToken'].get('symbol', '?'))}</b>\n"
            f"<code>{mint}</code>\n\n"
            f"💧 نقدینگی: ${liq(p):,.0f}\n"
            f"📊 حجم ۱ ساعته: ${float(p['volume']['h1']):,.0f} | میانگین هر معامله: ${avg_trade(p):,.0f}\n"
            f"🟢 خرید {t['buys']} | 🔴 فروش {t['sells']}\n"
            f"📉 تغییر قیمت: ۵د {tr['m5']:+.0f}٪ | ۱س {tr['h1']:+.0f}٪ | ۶س {tr['h6']:+.0f}٪\n"
            f"🛡 ریسک RugCheck: {sec['score']}/100 | LP قفل: {sec['lp']:.0f}%\n"
            f"👛 بزرگ‌ترین هولدر: {sec['top1']:.1f}% | ۱۰ تای اول: {sec['top10']:.1f}%\n"
            f"🕵️ اینسایدر: {insider_text(sec['ins'])}\n"
            f"🧑‍💼 {kol_text(kol)}\n\n"
            f"{hist}\n"
            f"{paper_text(ps, label)}\n\n"
            f"{p.get('url', '')}\nhttps://rugcheck.xyz/tokens/{mint}\n\n"
            "⚠️ سیگنال خرید نیست؛ پیش‌بینی ممکن نیست و بیشتر میم‌کوین‌ها ضرر می‌دن.")


def paper_step(mint, a, change, now):
    """Virtual trade: exit on take-profit / stop-loss / timeout. Exit price is the price
    actually observed at this run (gaps and rugs are NOT smoothed to the TP/SL level)."""
    pp = a.get("paper")
    if not pp or not pp.get("open"):
        return
    age = now - a["time"]
    reason = ("tp" if change >= PAPER_TP else "sl" if change <= -PAPER_SL
              else "time" if age >= PAPER_MAX_HOURS * 3600 else None)
    if not reason:
        return
    a["paper"] = {"open": False, "exit_pct": change, "pnl_pct": max(-100.0, round(change - a.get("cost", PAPER_COST), 1)),
                  "reason": reason, "after_min": round(age / 60)}
    if a.get("sent", True):
        names = {"tp": "حد سود", "sl": "حد ضرر", "time": "پایان ۲۴ ساعت"}
        pnl = a["paper"]["pnl_pct"]
        size = a.get("size", PAPER_SIZE)
        telegram(f"🧪 معامله مجازی بسته شد: <b>{html.escape(str(a.get('symbol')))}</b> "
                 f"({a.get('label', '?')})\n{names[reason]} | نتیجه بعد از هزینه: {pnl:+.0f}٪ "
                 f"(≈ ${size * pnl / 100:+.2f} از ${size})\n"
                 f"بعد از {a['paper']['after_min']} دقیقه\n<code>{mint}</code>")


def paper_stats(state):
    out = {}
    for a in state["alerts"].values():
        pp = a.get("paper") or {}
        if pp.get("open") is False:
            out.setdefault(a.get("label", "old"), []).append(pp["pnl_pct"])
    return {k: {"n": len(v), "win": 100 * sum(x > 0 for x in v) / len(v), "avg": sum(v) / len(v)}
            for k, v in out.items()}


def tracked_pairs(state, active):
    """Batch prices: 30 tokens per request; always use the pair that was recorded at alert time."""
    res = {}
    for i in range(0, len(active), 30):
        chunk = active[i:i + 30]
        try:
            data = get_json(f"{DEX}/tokens/v1/solana/" + ",".join(chunk))
        except Exception as e:
            print("dexscreener error:", e)
            ERRORS.add("DexScreener")
            continue
        by_pair = {p.get("pairAddress"): p for p in data or []}
        for m in chunk:
            want = state["alerts"][m].get("pair")
            if want:
                res[m] = by_pair.get(want)
            else:
                cands = [p for p in data or [] if (p.get("baseToken") or {}).get("address") == m]
                res[m] = max(cands, key=liq) if cands else None
    return res


def pair_prices(wanted):
    """wanted: {mint: pairAddress} -> {mint: pair data or None}. Same batching as tracked_pairs."""
    res, mints = {}, list(wanted)
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            data = get_json(f"{DEX}/tokens/v1/solana/" + ",".join(chunk))
        except Exception as e:
            print("dexscreener error:", e)
            ERRORS.add("DexScreener")
            continue
        by_pair = {p.get("pairAddress"): p for p in data or []}
        for m in chunk:
            res[m] = by_pair.get(wanted[m])
    return res


def track_picks(state, now):
    """Track virtual 'pick' trades (own list, does not touch label stats)."""
    picks = state.setdefault("picks", {})
    active = {k: a for k, a in picks.items() if now - a["time"] < 90000}
    prices = pair_prices({a["mint"]: a["pair"] for a in active.values()})
    for k, a in active.items():
        p = prices.get(a["mint"])
        if not p or not p.get("priceUsd"):
            continue
        change = round((float(p["priceUsd"]) / a["price"] - 1) * 100, 1)
        a["max"], a["min"] = max(a["max"], change), min(a["min"], change)
        paper_step(a["mint"], a, change, now)
        for name, secs in CHECKS.items():
            if name not in a["results"] and now - a["time"] >= secs:
                a["results"][name] = {"change_pct": change, "after_min": round((now - a["time"]) / 60)}


def pick_state(state):
    pk = state.setdefault("pick", {})
    pk.setdefault("pending", [])
    pk.setdefault("msgs", {})
    pk.setdefault("last_day", None)
    return pk


def pick_step(state, now):
    """Daily digest at ~09:00 Tehran (virtual only). Rule fixed in advance, NOT tuned on results:
    among alerts of the last day that are still alive, require LP locked >= PICK_MIN_LP, rank by the
    smallest 6h gain at alert time (least 'extended'), show the top DIGEST_TOP and pick the first.
    Baseline = simply the first alive alert (silent). Both enter at the CURRENT price + PICK_SLIP."""
    pk = pick_state(state)
    t = time.gmtime(now)
    today = time.strftime("%Y-%m-%d", t)
    if pk["last_day"] == today or (t.tm_hour, t.tm_min) < DIGEST_UTC:
        return
    if pk["last_day"] is None:  # first activation after noon: arm only, first digest is tomorrow
        pk["last_day"] = today
        return
    al = state["alerts"]
    pend = [m for m in pk["pending"] if m in al and al[m].get("feat") and now - al[m]["time"] <= DIGEST_WINDOW_HOURS * 3600]
    if not pend:
        telegram(f"🗓 خلاصه صبح: در {DIGEST_WINDOW_HOURS} ساعت اخیر هشداری نبود؛ امروز انتخابی نیست.")
        pk.update(pending=[], msgs={}, last_day=today)
        return
    prices = pair_prices({m: al[m]["pair"] for m in pend})
    minutes_after = t.tm_hour * 60 + t.tm_min - (DIGEST_UTC[0] * 60 + DIGEST_UTC[1])
    if not any(prices.values()) and minutes_after < 180:
        return  # fetch failed or empty answer: keep the list and retry next run (for up to 3 hours)
    alive = []
    for m in sorted(pend, key=lambda x: al[x]["time"]):
        p = prices.get(m)
        if p and p.get("priceUsd") and liq(p) >= MIN_LIQUIDITY and not dumping(p):
            alive.append((m, p))
    picks = state.setdefault("picks", {})

    def enter(m, p, kind):
        picks[f"{m}|{kind}|{int(now)}"] = {
            "time": now, "mint": m, "pair": al[m]["pair"], "price": float(p["priceUsd"]) * (1 + PICK_SLIP / 100),
            "symbol": al[m].get("symbol"), "label": kind, "sent": kind == "pick",
            "size": PICK_SIZE, "cost": PICK_COST,
            "paper": {"open": True}, "max": 0, "min": 0, "results": {}, "alert_label": al[m].get("label")}

    if alive:
        enter(alive[0][0], alive[0][1], "baseline")
    ranked = sorted(((al[m]["feat"]["h6"], m, p) for m, p in alive if al[m]["feat"]["lp"] >= PICK_MIN_LP),
                    key=lambda x: x[0])[:DIGEST_TOP]
    head = (f"🗓 <b>خلاصه صبح</b>: از {len(pend)} هشدار {DIGEST_WINDOW_HOURS} ساعت اخیر، {len(alive)} تا هنوز زنده‌ان "
            f"و {len(ranked)} تا شرط (LP قفل ≥ {PICK_MIN_LP}٪) رو دارن.")
    if not ranked:
        telegram(head + "\nامروز انتخابی نیست.")
        print(f"pick: no eligible candidate among {len(pend)} (alive {len(alive)})")
    else:
        telegram(head + "\nبه ترتیب (کمترین رشد ۶ ساعته اول) می‌فرستم:")
        for n, (h6, m, p) in enumerate(ranked, 1):
            time.sleep(1)
            a = al[m]
            moved = (float(p["priceUsd"]) / a["price"] - 1) * 100
            body = pk["msgs"].get(m) or f"<b>{html.escape(str(a.get('symbol')))}</b>\n<code>{m}</code>"
            telegram(f"#{n} | ⏱ {(now - a['time']) / 3600:.1f} ساعت پیش هشدار | تغییر قیمت از هشدار تا الان: {moved:+.0f}٪\n\n{body}")
        h6, m, p = ranked[0]
        enter(m, p, "pick")
        a = al[m]
        time.sleep(1)
        tp, sl = PAPER_TP - PICK_COST, -PAPER_SL - PICK_COST
        telegram(f"🎯 <b>انتخاب امروز (مجازی)</b>: <b>{html.escape(str(a.get('symbol')))}</b>\n"
                 f"<code>{m}</code>\n"
                 f"قانون ثابت: LP قفل ≥ {PICK_MIN_LP}٪ و کمترین رشد ۶ ساعته ({h6:+.0f}٪ موقع هشدار)\n\n"
                 f"با ${PICK_SIZE} (ورود با قیمت الان + {PICK_SLIP}٪ لغزش، هزینه کل {PICK_COST}٪):\n"
                 f"✅ حد سود +{PAPER_TP}٪ ≈ +${PICK_SIZE * tp / 100:.2f}\n"
                 f"🛑 حد ضرر −{PAPER_SL}٪ ≈ −${-PICK_SIZE * sl / 100:.2f}\n"
                 f"💀 اگه راگ بشه ≈ −${PICK_SIZE:.2f}\n"
                 f"{p.get('url', '')}\n\n"
                 "🧪 فقط معامله مجازی است؛ سیگنال خرید نیست. بات فقط هر ~۴۵ دقیقه قیمت رو چک می‌کنه.")
    pk.update(pending=[], msgs={}, last_day=today)


def track(state, now):
    active = [m for m, a in state["alerts"].items() if now - a["time"] < 90000]
    pairs = tracked_pairs(state, active)
    for m in active:
        p = pairs.get(m)
        if not p or not p.get("priceUsd"):
            continue
        a = state["alerts"][m]
        change = round((float(p["priceUsd"]) / a["price"] - 1) * 100, 1)
        a["max"], a["min"] = max(a["max"], change), min(a["min"], change)
        paper_step(m, a, change, now)
        for name, secs in CHECKS.items():
            if name not in a["results"] and now - a["time"] >= secs:
                a["results"][name] = {"change_pct": change,
                                      "after_min": round((now - a["time"]) / 60)}


def record(state, mint, p, now, label, sent, ins=None, kol=None, feat=None):
    state["alerts"][mint] = {"time": now, "pair": p["pairAddress"], "price": float(p["priceUsd"]),
                             "symbol": p["baseToken"].get("symbol"), "label": label, "sent": sent,
                             "insiders": ins, "kol": kol, "feat": feat, "paper": {"open": True}, "max": 0, "min": 0, "results": {}}


def scan(state, now):
    try:
        profiles = get_json(f"{DEX}/token-profiles/latest/v1")
    except Exception as e:
        print("discovery error:", e)
        ERRORS.add("DexScreener")
        return
    mints = [x["tokenAddress"] for x in profiles
             if x.get("chainId") == "solana" and x["tokenAddress"] not in state["alerts"]]
    st, ps = stats(state), paper_stats(state)
    for mint, p in best_pairs(mints).items():
        if not market_ok(p, now):
            continue
        if dumping(p):  # silent: tracked only, to measure whether the filter is right
            print("red (dumping), tracked silently:", mint)
            record(state, mint, p, now, "red", False, kol=kol_info(state, mint))
            continue
        sec = security(mint)
        if not sec:
            continue
        label = rate(p, sec)
        kol = kol_info(state, mint)
        msg = message(mint, p, sec, label, st, ps, kol)
        if DIGEST_MODE or telegram(msg):
            feat = {"h6": trend(p)["h6"], "lp": sec["lp"], "top1": sec["top1"], "avg": round(avg_trade(p), 1),
                    "ins": bool(sec["ins"]["found"]), "liq": round(liq(p))}
            record(state, mint, p, now, label, not DIGEST_MODE, sec["ins"], kol, feat)
            pk = pick_state(state)
            pk["pending"].append(mint)
            if DIGEST_MODE:
                pk["msgs"][mint] = msg
            save(state)


def prune(state, now):
    cutoff = now - KEEP_DAYS * 86400
    state["alerts"] = {m: a for m, a in state["alerts"].items() if a["time"] >= cutoff}
    state["picks"] = {k: a for k, a in state.get("picks", {}).items() if a["time"] >= cutoff}


def report_errors(state, now):
    if ERRORS and now - state.get("last_error_notice", 0) >= 3600:
        if telegram("⚠️ مشکل تو گرفتن داده از: " + "، ".join(sorted(ERRORS))
                    + "\nلاگ GitHub Actions رو چک کن."):
            state["last_error_notice"] = now


if __name__ == "__main__":
    state, now = load(), time.time()
    track(state, now)
    for extra in (track_picks, kol_update):  # optional parts: must never break the main bot
        try:
            extra(state, now)
        except Exception as e:
            print("optional step failed:", extra.__name__, type(e).__name__, str(e)[:100])
    scan(state, now)
    try:
        pick_step(state, now)
    except Exception as e:
        print("optional step failed: pick_step", type(e).__name__, str(e)[:100])
    report_errors(state, now)
    prune(state, now)
    save(state)
    print("done, sent:", sum(a.get("sent", True) for a in state["alerts"].values()),
          "| tracked total:", len(state["alerts"]))
    for k, v in paper_stats(state).items():
        print(f"paper {k}: closed={v['n']} win={v['win']:.0f}% avg_pnl={v['avg']:+.1f}%")
    pst = {}
    for a in state.get("picks", {}).values():
        pp = a.get("paper") or {}
        if pp.get("open") is False:
            pst.setdefault(a["label"], []).append(pp["pnl_pct"])
    for k, v in pst.items():
        print(f"picks {k}: closed={len(v)} win={100 * sum(x > 0 for x in v) / len(v):.0f}% avg_pnl={sum(v) / len(v):+.1f}%")
    print("picks open/total:", sum(1 for a in state.get("picks", {}).values() if (a.get("paper") or {}).get("open")),
          "/", len(state.get("picks", {})), "| pending alerts:", len((state.get("pick") or {}).get("pending", [])))
    for flag, name in ((True, "with_kol_buy"), (False, "no_kol_buy")):
        v = [a["results"]["1h"]["change_pct"] for a in state["alerts"].values()
             if a.get("sent", True) and "1h" in a["results"]
             and bool((a.get("kol") or {}).get("buys")) is flag]
        if v:
            print(f"kol {name}: n={len(v)} up={100 * sum(x > 0 for x in v) / len(v):.0f}% median={statistics.median(v):+.0f}%")
    for k, v in stats(state).items():
        print(f"stats {k}: n={v['n']} up={v['up']:.0f}% median={v['med']:+.0f}%")
