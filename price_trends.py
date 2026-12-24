#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Historické cenové trendy z listings.db.
- market_history_okres: denné/týždenné snapshoty mediánu €/m² per (okres, ptype, deal), okres = úradný okres (stĺpec listings.okres).
  2026-12-24 (verzia 2): pôvodná tabuľka market_history mala v stĺpci „okres“ v skutočnosti OBEC (zoskupovalo sa podľa listings.obec);
  ostáva bez zmeny ako archív a nová tabuľka sa pri prvom behu sama doplní spätne z first_seen/last_seen — história kľúčovaná obcou
  sa s okresnou nemieša.
- Backfill: rekonštrukcia týždenných mediánov z first_seen/last_seen (inzeráty aktívne v danom týždni).
- Ongoing: snapshot_today() volá scraper po každom behu → denné body do budúcna.
- Trendy: %zmena 30/90 dní + medziročne (keď budú dáta) → market-trends.json pre appku (NL filter „ceny rastú", AVM korekcia).

Použitie:
  python3 price_trends.py --backfill        # rekonštruuj históriu (týždenne) z listings.db
  python3 price_trends.py --trends          # prepočítaj trendy + publikuj market-trends.json
  python3 price_trends.py --snapshot        # zapíš dnešný bod (volá aj scraper)
"""
import json, os, sqlite3, statistics, sys
from datetime import date, datetime, timedelta

DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, DIR)
import okres_sk  # noqa: E402  — zahraničné inzeráty nepatria do slovenských trendov
DB = os.path.join(DIR, "listings.db")
OUT = os.path.join(DIR, "market-trends.json")
MIN_N = 3   # min. inzerátov v skupine na medián
ACTIVE_DAYS = 21   # dnešný bod = len aktívne inzeráty (ako cenový index verzie 2, scraper.ACTIVE_DAYS)
HIST = "market_history_okres"   # verzia 2 (2026-12-24): kľúč = úradný okres; stará market_history (kľúč = obec) sa nepoužíva ani nemaže
VERZIA = 2

def _ensure(c):
    c.execute(f"""CREATE TABLE IF NOT EXISTS {HIST}(
        day TEXT, okres TEXT, ptype TEXT, deal TEXT,
        median REAL, p25 REAL, p75 REAL, cnt INTEGER,
        PRIMARY KEY(day, okres, ptype, deal))""")

def _agg(vals):
    vals = sorted(v for v in vals if v)
    if len(vals) < MIN_N:
        return None
    return (round(statistics.median(vals), 1), round(vals[len(vals)//4], 1), round(vals[3*len(vals)//4], 1), len(vals))

def _kraj_col(c):
    return "kraj" if any(r[1] == "kraj" for r in c.execute("PRAGMA table_info(listings)")) else "NULL"

def snapshot(c, day, active_on=None):
    """Zapíše medián €/m² per (okres, ptype, deal) k danému dňu.
    active_on=None → dnešný stav: aktívne inzeráty (nezmazané, videné za ACTIVE_DAYS — 2026-12-24, predtým všetky, aké kedy
    boli videné, čo sa nedalo porovnať so spätne doplnenými bodmi); inak inzeráty aktívne v daný deň (first_seen<=day<=last_seen).
    Okres = úradný okres rovnako ako cenový index verzie 2 (okres_sk.urci z obce, okresu z portálu a kraja)."""
    _ensure(c)
    kc = _kraj_col(c)
    if active_on is None:
        rows = c.execute(f"""SELECT obec,ptype,deal,ppm2,okres,title,{kc} FROM listings
                             WHERE ppm2 IS NOT NULL AND obec IS NOT NULL AND removed_at IS NULL
                               AND first_seen<=? AND last_seen>=date(?, ?)""", (day, day, f"-{ACTIVE_DAYS} day")).fetchall()
    else:
        rows = c.execute(f"""SELECT obec,ptype,deal,ppm2,okres,title,{kc} FROM listings
                             WHERE ppm2 IS NOT NULL AND obec IS NOT NULL
                               AND first_seen<=? AND last_seen>=?""", (active_on, active_on)).fetchall()
    try:
        import portals
        okk = portals.okres_kraj_map()
    except Exception:  # noqa: BLE001 — bez mapy krajov urci rozhodne len podľa obce a okresu z portálu
        okk = None
    groups, cache = {}, {}
    for obec, pt, dl, ppm2, okres, title, kraj in rows:
        if okres_sk.zahranicny(title, obec, okres):
            continue
        kl = (obec, okres, kraj)
        if kl not in cache:
            cache[kl] = okres_sk.urci(obec, okres, None, kraj, okk)[0]
        ok = cache[kl]
        # bez jednoznačného okresu (obec toho mena vo viacerých okresoch) alebo zahraničie → do trendov nejde
        if not ok or ok == okres_sk.ZAHRANICIE:
            continue
        groups.setdefault((ok, pt, dl), []).append(ppm2)
    n = 0
    for (okres, pt, dl), vals in groups.items():
        a = _agg(vals)
        if not a:
            continue
        c.execute(f"INSERT OR REPLACE INTO {HIST}(day,okres,ptype,deal,median,p25,p75,cnt) VALUES(?,?,?,?,?,?,?,?)",
                  (day, okres, pt, dl, a[0], a[1], a[2], a[3]))
        n += 1
    c.commit()
    return n

def backfill(c):
    _ensure(c)
    rng = c.execute("SELECT MIN(first_seen), MAX(last_seen) FROM listings").fetchone()
    if not rng or not rng[0]:
        print("Žiadne dáta."); return
    d0 = datetime.fromisoformat(rng[0]).date(); d1 = datetime.fromisoformat(rng[1]).date()
    # týždenné body (nedeľa ako referenčný deň)
    days, cur = [], d0
    while cur <= d1:
        days.append(cur); cur += timedelta(days=7)
    if days[-1] != d1:
        days.append(d1)
    tot = 0
    for d in days:
        iso = d.isoformat()
        tot += snapshot(c, iso, active_on=iso)
    print(f"Backfill: {len(days)} týždenných bodov ({d0}…{d1}), {tot} riadkov histórie.")

def trends(c):
    _ensure(c)
    days = [r[0] for r in c.execute(f"SELECT DISTINCT day FROM {HIST} ORDER BY day").fetchall()]
    if len(days) < 2:
        # verzia 2: nová tabuľka je pri prvom behu prázdna (alebo má len dnešný bod) → spätne doplniť týždenné body z listings
        print(f"{HIST}: {len(days)} dní histórie — dopĺňam spätne z first_seen/last_seen")
        backfill(c)
        days = [r[0] for r in c.execute(f"SELECT DISTINCT day FROM {HIST} ORDER BY day").fetchall()]
    if not days:
        print("Prázdna história — spusti --backfill."); return
    latest = days[-1]
    def near(target):  # najbližší deň k target
        return min(days, key=lambda d: abs((datetime.fromisoformat(d).date() - target).days))
    ld = datetime.fromisoformat(latest).date()
    d30, d90 = near(ld - timedelta(days=30)), near(ld - timedelta(days=90))
    def snap(day):
        return {(o, p, dl): (m, cnt) for o, p, dl, m, cnt in
                c.execute(f"SELECT okres,ptype,deal,median,cnt FROM {HIST} WHERE day=?", (day,)).fetchall()}
    cur, s30, s90 = snap(latest), snap(d30), snap(d90)
    MIN_TREND = 8   # porovnaj len skupiny s dosť inzerátmi na OBOCH koncoch (inak = šum nábehu)
    out = []
    for key, (m, cnt) in cur.items():
        o, p, dl = key
        if cnt < MIN_TREND:
            continue
        def chg(prev):
            pm, pc = prev.get(key, (None, 0))
            return round((m - pm) / pm * 100, 1) if (pm and pc >= MIN_TREND) else None
        out.append(dict(okres=o, ptype=p, deal=dl, median=m, cnt=cnt,
                        chg_30d=chg(s30), chg_90d=chg(s90)))
    out.sort(key=lambda x: -(x["chg_90d"] if x["chg_90d"] is not None else -999))
    payload = dict(version=VERZIA, kluc="okres (úradný zoznam území, listings.okres)", generated=latest, ref_30d=d30, ref_90d=d90, points=len(days),
                   note="Trend spoľahlivý len pri cnt>=8 na oboch koncoch; skoré body (nábeh zberu) môžu byť None.",
                   trends=out)
    json.dump(payload, open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    valid90 = [t for t in out if t["chg_90d"] is not None]
    rising = [t for t in valid90 if t["chg_90d"] > 0]
    print(f"Trendy: {len(out)} skupín (cnt>=8), {len(valid90)} s platným 90d, {len(rising)} rastúcich. {latest} vs {d30}/{d90} → {OUT}")
    for t in out[:8]:
        print(f"  {t['okres']:<16} {t['ptype']:<8} {t['deal']:<8} {t['median']:>7} €/m²  30d {t['chg_30d']}%  90d {t['chg_90d']}%")

def main():
    c = sqlite3.connect(DB)
    a = sys.argv[1:] or ["--trends"]
    if "--backfill" in a: backfill(c)
    if "--snapshot" in a: print("snapshot:", snapshot(c, date.today().isoformat()), "skupín")
    if "--trends" in a or a == ["--trends"]: trends(c)

if __name__ == "__main__":
    main()
