#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TRI LIPY — denný scraper trhových cien nehnuteľností.
Zbiera inzeráty → lokálna SQLite (história cien, delty) → agregát (medián €/m² per obec+typ)
+ príležitosti (zníženie ceny, dlho na trhu, pod trhom) → market-data.json.

Architektúra: app (Cloudflare Worker) je edge-gatovaná, NEDÁ sa POSTovať priamo do D1.
Preto tento skript publikuje market-data.json na VEREJNÉ URL (napr. GitHub raw),
a appka si ho stiahne (server fn refreshMarketData, /ceny) a uloží do D1.

Použitie:
  python3 scraper.py --mode rolling   # RANNÝ beh v cloude (2026-11-11): najnovšie strany + obmena celého katalógu
                                      #   (Bazoš, reality.sk, nehnutelnosti.sk, topreality.sk, zoznamrealit.sk)
  python3 scraper.py --mode newest    # POPOLUDŇAJŠÍ ľahký beh (oprava 10, 2026-11-28): len NOVÉ inzeráty —
                                      #   Bazoš najnovšie strany, kraj na reality.sk (= nehnutelnosti.sk) a topreality
                                      #   zoradené od najnovších, kým strana prináša nové; bez obmeny, re-verify a trendov
  python3 scraper.py --mode delta     # len najnovšie strany (rýchly test)
  python3 scraper.py --mode full      # celý Bazoš naraz (hodiny)

PREČO ROLLING: cloud do 11. 11. bežal len `delta` = 8 strán/kategória = 160 najnovších inzerátov (na
Bazoši pár hodín z ~13 500 bytov), full sa od presunu do cloudu nespustil → 37 tis. inzerátov zamrzlo
na last_seen 20. 9. Rolling prejde každý deň 1/7 katalógu, takže každý aktívny inzerát sa uvidí
aspoň raz za týždeň a „aktívny" (videný za 21 dní) znamená naozaj aktívny.
  python3 scraper.py --test           # test parsovania (1 stránka)
Len stdlib — beží aj cez launchd bez pip.

STAV: bazos.sk funguje (jednoduché HTML, obec+PSČ+dátum priamo v inzeráte).
nehnutelnosti.sk/reality.sk načítavajú cez JS/API — doplniť v ďalšej iterácii.
"""
import argparse, json, math, os, random, re, sqlite3, statistics, sys, time, unicodedata, urllib.error, urllib.parse, urllib.request
from datetime import date, datetime, timezone
from html import unescape

DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(DIR, "listings.db")
OUT = os.path.join(DIR, "market-data.json")
sys.path.insert(0, DIR)   # portals.py / price_trends.py vedľa skriptu (aj pri `python3 -I`)
import polite             # noqa: E402 — čestný User-Agent, robots.txt, pauzy (oprava 10)
import pii                # noqa: E402 — telefóny a e-maily von z verejných súborov (oprava 10)
import okres_sk           # noqa: E402 — okres inzerátu: úradný zoznam obcí, zahraničie bokom (21. 12. 2026)
import portals            # noqa: E402 — Blocked / OutOfTime (spoločná politika: blokovanie sa neobchádza)
from portals import Blocked, OutOfTime  # noqa: E402
# Do 27. 11. 2026 tu bol User-Agent prehliadača Chrome. Vlastník 28. 11.: žiadne falšovanie prehliadača ani UA.
UA = polite.UA
# Telegram (zdieľaný modul v 17_UP_MONITOR)
sys.path.insert(0, os.path.join(os.path.dirname(DIR), "17_UP_MONITOR"))
try:
    import tg
except Exception:
    tg = None
TG_ALERTED = os.path.join(DIR, "tg_alerted.json")

BAZOS = [
    ("predam/pozemok", "pozemok", "predaj"),
    ("predam/dom", "dom", "predaj"),
    ("predam/byt", "byt", "predaj"),
    ("predam/chata", "chata", "predaj"),
    ("prenajmu/byt", "byt", "prenajom"),
    ("prenajmu/dom", "dom", "prenajom"),
]
BASE = "https://reality.bazos.sk/"
GEO_UA = "tri-lipy-scraper/1.1 (+https://github.com/kristiakbohus-hub/tri-lipy-market)"   # Nominatim: identifikácia aplikácie

# ČASOVÝ STROP (2026-11-11): prvý týždenný beh trval > 2 h a job má limit 150 min — pri prekročení GitHub
# job zruší BEZ uloženia, commitu aj ingestu (a „failure" hlásenie sa pri zrušení nepošle). Po DEADLINE sa
# ďalšie stránky nesťahujú (zvyšok obmeny príde v ďalšom behu), HARD_DEADLINE ukončí aj re-verify.
DEADLINE = None
HARD_DEADLINE = None
GEO_EXTRA_MIN = 8          # geokódovanie obcí najviac do HARD_DEADLINE + 8 min


def out_of_time(hard=False, extra=0):
    t = HARD_DEADLINE if hard else DEADLINE
    return t is not None and time.time() > t + extra


# ——— HTTP so slušným opakovaním (2026-11-11) ———
# Dovtedy fetch() bral KAŽDÚ chybu rovnako (3 pokusy, 5/10 s) a vrátil "" — aj HTTP 404 za poslednou
# stranou Bazoša. V týždennej obmene sa tak koniec každej kategórie rátal ako 5 chýb po sebe
# (6 kategórií × 5 = presne tých 30 „stránok sa nepodarilo načítať" z 11. 11.) a stál ~13 min čakania.
RETRY_5XX = (5, 20)        # výpadok / timeout / 5xx: čakanie pred 2. a 3. pokusom
RETRY_429 = (30, 90)       # 429: exponenciálne čakanie (Retry-After portálu má prednosť, ak je dlhší)
END_STATUS = (404, 410)    # neexistujúca stránka = koniec katalógu / zmazaný inzerát → neopakuje sa, nie je to chyba

# ——— Bazoš: SLUŠNE (oprava 10, 2026-11-28) ———
# 27. 11. Bazoš vrátil HTTP 429 po 151 stranách (tempo 1,3 s/strana + 800 HEAD re-verify po 0,35 s) a 9 kruhov
# Žilinského kraja išlo cez hľadanie `hlokalita=PSČ&humkreis=km`, ktoré robots.txt Bazoša ZAKAZUJE
# (Disallow: /*hledat=, /*hlokalita=, /*humkreis, /*cenaod=, /*order= …). Odteraz:
#   - len stránky kategórií (/predam/byt/, /predam/byt/40/ …), ktoré robots.txt povoľuje; každá URL sa overí,
#   - čestný User-Agent (polite.UA), pauza 5–8 s medzi stranami (polite.PACE), re-verify 2,5 s,
#   - pri 429 exponenciálne čakanie 1 → 3 → 7 min (Retry-After má prednosť; dlhší ako 15 min = koniec hneď),
#     doména sa do konca behu spomalí; potom Bazoš v behu KONČÍ (Blocked) a ostatné portály idú ďalej,
#   - strop strán na beh (BAZOS_MAX_PAGES) a obmena katalógu raz za 10 dní namiesto 7,
#   - po zablokovaní pauza Bazoša BAZOS_COOLDOWN_H hodín (popoludňajší beh ho vynechá, ráno skúsi znova).
# Kraj appky sa na Bazoši zvlášť zbierať nedá (filter polohy je len cez zakázané hľadanie). Nové inzeráty z kraja
# zachytia NAJNOVŠIE strany celoštátnych kategórií (Bazoš radí od najnovších) 2× denne; starším inzerátom sa cena
# a stav overí obmenou (1/10 katalógu denne) a re-verify.
BAZOS_HOST = "reality.bazos.sk"
BAZOS_429_WAIT = (60, 180, 420)
MAX_429_WAIT = 900
BAZOS_ROT = 10
BAZOS_NEWEST = {"rolling": 10, "newest": 6, "delta": 8, "full": 0}    # najviac najnovších strán na kategóriu
BAZOS_NEWEST_MIN = 2           # aspoň 2 najnovšie strany (na 1. strane bývajú staršie TOP inzeráty)
BAZOS_MAX_PAGES = {"rolling": 160, "newest": 40, "delta": 60, "full": 3000}
BAZOS_COOLDOWN_H = 12
_RETRY_429_HOST = {BAZOS_HOST: BAZOS_429_WAIT}


def get(url, timeout=20):
    """→ (status, html, final_url). status 0 = výpadok spojenia/timeout aj po opakovaniach.
    404/410 sa neopakuje (či ide o koniec katalógu, rozhodne volajúci). 5xx sa opakuje; 429 sa opakuje
    s exponenciálnym čakaním a rešpektuje Retry-After. 403, 429 aj po čakaní, stránka s overením „nie som robot"
    a URL zakázaná v robots.txt → Blocked: zdroj sa ZASTAVÍ a zapíše do reportu — ochrana sa neobchádza
    (rovnaká politika ako portals.py)."""
    if out_of_time():
        raise OutOfTime("časový strop — zvyšok obmeny v ďalšom behu")
    if not polite.allowed(url):
        why = "nedostupný" if polite.robots_state(url) == "unreachable" else "zakazuje túto adresu"
        raise Blocked(f"robots.txt {why} — zber portálu ukončený")
    host = urllib.parse.urlsplit(url).netloc.lower()
    waits = _RETRY_429_HOST.get(host, RETRY_429)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "sk"})
    n5 = n429 = 0
    while True:
        polite.pace(url)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                h = r.read().decode("utf-8", "replace")
                st, final = r.status, r.geturl()
            break
        except urllib.error.HTTPError as e:
            if e.code in END_STATUS:
                return e.code, "", url
            if e.code == 403:
                raise Blocked("HTTP 403")
            if e.code == 429:
                ra = polite.retry_after(e)
                polite.slow_down(url)
                if ra is not None and ra > MAX_429_WAIT:
                    raise Blocked(f"HTTP 429 — portál žiada počkať {round(ra / 60)} min", retry_after=ra)
                if n429 >= len(waits):
                    raise Blocked(f"HTTP 429 aj po {n429} čakaniach ({sum(waits[:n429]) // 60} min) — portál žiada spomaliť",
                                  retry_after=ra)
                wait = max(ra or 0, waits[n429]) * random.uniform(1.0, 1.2)
                if DEADLINE is not None and time.time() + wait > DEADLINE:
                    raise Blocked("HTTP 429 — čakanie by presiahlo časový strop behu", retry_after=ra)
                n429 += 1
                print(f"  HTTP 429 {host} — čakám {wait:.0f} s (pokus {n429}/{len(waits)}"
                      f"{', Retry-After ' + str(round(ra)) + ' s' if ra is not None else ''})", file=sys.stderr)
                time.sleep(wait); continue
            if e.code >= 500 and n5 < len(RETRY_5XX):
                ra = polite.retry_after(e)
                time.sleep(min(120.0, ra) if ra else RETRY_5XX[n5]); n5 += 1; continue
            print(f"  fetch fail {pii.mask_text(url)}: HTTP {e.code}", file=sys.stderr)
            return e.code, "", url
        except Exception as e:  # noqa: BLE001 — timeout, reset spojenia, DNS
            if n5 < len(RETRY_5XX):
                time.sleep(RETRY_5XX[n5]); n5 += 1; continue
            print(f"  fetch fail {pii.mask_text(url)}: {e}", file=sys.stderr)
            return 0, "", url
    low = h[:5000].lower()
    if ("captcha" in low or "challenge-platform" in low or "cf-chl" in low) and len(h) < 60000:
        raise Blocked("stránka s overením (captcha/challenge)")
    return st, h, final


def fetch(url):
    """Len HTML (prázdne pri chybe) — pre staré volania a --test."""
    st, h, _ = get(url)
    return h if st == 200 else ""

AREA_RE = re.compile(r"(\d[\d\s]{1,7})\s*(?:m2|m²)", re.I)
AR_RE = re.compile(r"(\d[\d\s]{0,4})\s*(?:árov|ar[ae]?|á)\b", re.I)

def txt(s): return unescape(re.sub(r"<[^>]+>", " ", s or "")).strip()
def num(s):
    s = re.sub(r"[^\d]", "", s or ""); return int(s) if s else None

# ——— Cena: rozlíšenie CENY ZA M² (jednotková) vs CELKOVEJ CENY ———
# Per-typ rozumné hranice €/m²; mimo = mis-parse (napr. €/m² zamenené za celkovú cenu) → ppm2 = None.
PPM2_BOUNDS = {"pozemok": (0.5, 1500.0), "byt": (150.0, 15000.0), "dom": (80.0, 15000.0), "chata": (20.0, 8000.0)}
def clamp_ppm2(ptype, v):
    if not v or v <= 0: return None
    lo, hi = PPM2_BOUNDS.get(ptype, (1.0, 15000.0))
    return round(v, 1) if lo <= v <= hi else None
def norm_price(ptype, price, area, is_unit):
    """→ (celkova_cena_eur, cena_za_m2). is_unit = inzerovaná cena je €/m² (typicky pozemky)."""
    if not price or price <= 0: return (None, None)
    if is_unit:                                   # cena je €/m² → celková = €/m² × výmera
        return (round(price * area) if area and area > 5 else None, clamp_ppm2(ptype, price))
    total = price if 300 <= price <= 30_000_000 else None   # celková cena (sanity)
    ppm2 = clamp_ppm2(ptype, price / area) if (total and area and area > 5) else None
    return (total, ppm2)

# chata/chalupa/zrub → samostatný typ (aj keď je inzerát v rubrike pozemok/dom)
_CHATA_RE = re.compile(r"chat|chalup|zrub|drevenic", re.I)
def refine_ptype(ptype, title):
    """Povýši pozemok/dom na 'chata', keď titulok jasne označuje rekreačnú stavbu."""
    if ptype in ("pozemok", "dom") and title and _CHATA_RE.search(title):
        return "chata"
    return ptype

def parse_bazos(html, ptype, deal):
    out = []
    for blk in html.split('<div class="inzeraty inzeratyflex">')[1:]:
        blk = blk[:2200]
        a = re.search(r'<h2 class=nadpis><a href="(/inzerat/(\d+)/[^"]*)">(.*?)</a>', blk, re.S)
        if not a: continue
        url = "https://reality.bazos.sk" + a.group(1); ext = a.group(2); title = txt(a.group(3))
        pr = re.search(r"inzeratycena.*?([\d\s]{2,})\s*€\s*(/?\s*m)?", blk, re.S)
        price = num(pr.group(1)) if pr else None
        is_unit = bool(pr and pr.group(2))   # „€/m²" → cena je jednotková (za m²), nie celková
        lok = re.search(r'inzeratylok">(.*?)</div>', blk, re.S)
        obec = psc = None
        if lok:
            parts = re.split(r"<br\s*/?>", lok.group(1))
            obec = txt(parts[0]) or None
            pm = re.search(r"(\d{3}\s?\d{2})", lok.group(1))
            psc = pm.group(1).replace(" ", "") if pm else None
        popis = re.search(r"class=popis>(.*?)</div>", blk, re.S)
        body = (txt(popis.group(1)) if popis else "") + " " + title
        area = None
        am = AREA_RE.search(body)
        if am: area = num(am.group(1))
        elif AR_RE.search(body): area = (num(AR_RE.search(body).group(1)) or 0) * 100
        dm = re.search(r"\[(\d+)\.\s*(\d+)\.\s*(\d{4})\]", blk)
        listed = f"{dm.group(3)}-{int(dm.group(2)):02d}-{int(dm.group(1)):02d}" if dm else None
        pt = refine_ptype(ptype, title)
        total, ppm2 = norm_price(pt, price, area, is_unit)
        if total or ppm2:
            out.append(dict(source="bazos", ext_id=ext, url=url, title=title[:160], ptype=pt, deal=deal,
                            obec=obec, psc=psc, area_m2=area, price_eur=total, ppm2=ppm2, listed=listed))
    return out

BAZOS_COUNTER = re.compile(r"Zobrazených\s+(\d[\d\s]*)-(\d[\d\s]*)\s+inzerátov\s+z\s+(\d[\d\s]*)")
BAZOS_BLOCK = '<div class="inzeraty inzeratyflex">'
CAT_FAIL_RUN = 5       # toľko chýb po sebe v kategórii = kategória dnes bez dát (problém v reporte)
SOURCE_FAIL_RUN = 10   # toľko chýb po sebe naprieč kategóriami = portál nedostupný → zdroj sa ukončí


def bazos_counter(html):
    """„Zobrazených 21-60 inzerátov z 2 505" → (veľkosť strany, celkový počet); (None, None) ak chýba."""
    m = BAZOS_COUNTER.search(html or "")
    if not m:
        return None, None
    a, b, n = num(m.group(1)), num(m.group(2)), num(m.group(3))
    return ((b - a + 1) if a and b and b >= a else None), n


# 27. 11. 2026 sa Žilinský kraj zbieral na Bazoši cez 9 kruhov „PSČ + okolie v km" (hlokalita/humkreis, ~326 strán
# denne). robots.txt Bazoša tieto adresy zakazuje → od 28. 11. zrušené (pozri „Bazoš: SLUŠNE" vyššie).


def crawl_bazos(mode, day_index=0, stat=None, known=frozenset()):
    """Bazoš — len stránky kategórií (robots.txt), od najnovších. Najprv pre VŠETKY kategórie:
      A) NAJNOVŠIE strany, kým prinášajú inzeráty, ktoré ešte nepoznáme (aspoň BAZOS_NEWEST_MIN, najviac
         BAZOS_NEWEST[mode]) — v ľahkom popoludňajšom behu (newest) je to všetko,
      potom B) rolling: hlbšie strany s `strana % BAZOS_ROT == day_index` (každá raz za 10 dní), full: všetky.
    Spolu najviac BAZOS_MAX_PAGES[mode] strán na beh. day_index = date.toordinal() % BAZOS_ROT.

    2026-11-11: Bazoš ukazuje 40 inzerátov na stranu; veľkosť strany aj celkový počet sa čítajú zo stránky
    („Zobrazených 1-40 inzerátov z 2 505"), krok = skutočná veľkosť strany. Koniec katalógu = HTTP 404 /
    stránka bez inzerátov / za celkovým počtom — NIE je to chyba."""
    st = stat if stat is not None else {}
    st.setdefault("pages", 0); st.setdefault("errors", 0)
    st.setdefault("newest_pages", 0); st.setdefault("new", 0)
    rows = {}                         # ext_id → riadok (ten istý inzerát z viacerých strán len raz)
    seen_ids = set()                  # ID inzerátov s cenou videné v tomto behu
    state = {"size": None, "src_err_run": 0}   # veľkosť strany (z počítadla; kým nie je známa, 20 = bezpečné prekrytie)
    smoke = portals.SMOKE
    newest_cap = BAZOS_NEWEST.get(mode, 8)
    max_pages = BAZOS_MAX_PAGES.get(mode, 160)

    ends = {}                         # seg → (prvá strana za najnovšími, posledná strana podľa počítadla)

    def walk(seg, ptype, deal, phase):
        """phase "newest" = najnovšie strany od p=0; phase "deep" = hlbšie strany (obmena) od konca najnovších."""
        p, last = ends.get(seg, (0, None)) if phase == "deep" else (0, None)
        err_run = 0
        ended = False                 # koniec katalógu (404 / prázdna strana) — obmena tu už nemá čo robiť
        newest_done = phase == "deep" or newest_cap == 0
        while p < 3000:
            if phase == "newest" and newest_done:
                break
            if smoke and p >= 1:
                break
            if last is not None and p > last:
                break                 # za koncom katalógu (podľa počítadla) — nič nesťahuj
            in_newest = not newest_done
            if not in_newest:
                if mode not in ("rolling", "full"):
                    break             # newest / delta: len najnovšie strany
                if mode == "rolling" and p % BAZOS_ROT != day_index:
                    p += 1
                    continue
            if st["pages"] >= max_pages:
                st["capped_pages"] = f"strop {max_pages} strán na beh (zvyšok obmeny v ďalšom behu)"
                break
            if out_of_time():
                st["stopped"] = "časový strop — zvyšok obmeny v ďalšom behu"
                break
            step = state["size"] or 20
            url = f"{BASE}{seg}/{p * step}/" if p else f"{BASE}{seg}/"
            code, html, _ = get(url)
            st["pages"] += 1
            if code in END_STATUS:
                ended = True
                break                 # za poslednou stranou Bazoš vracia 404 = koniec katalógu, nie chyba
            if code != 200 or not html:
                st["errors"] += 1
                err_run += 1; state["src_err_run"] += 1
                if state["src_err_run"] >= SOURCE_FAIL_RUN:   # doterajšie inzeráty sa ponechajú
                    st["error"] = f"{state['src_err_run']} chýb po sebe — portál nedostupný, zber ukončený"
                    st.setdefault("failed", []).append(seg)
                    break
                if err_run >= CAT_FAIL_RUN:
                    print(f"  bazos {seg}: {err_run} chýb po sebe na strane {p} — kategóriu ukončujem", file=sys.stderr)
                    st.setdefault("failed", []).append(seg)
                    break
                time.sleep(10); p += 1; continue
            err_run = state["src_err_run"] = 0
            psize, total = bazos_counter(html)
            if p == 0 and psize:
                state["size"] = psize
            if total is not None and state["size"]:
                last = max(0, math.ceil(total / state["size"]) - 1)
            if html.count(BAZOS_BLOCK) == 0 and p > 0:
                ended = True
                break                 # prázdna stránka = koniec katalógu
            # „nové" = inzerát s cenou, ktorý ešte nepoznáme. Inzeráty bez ceny sa do databázy nezapisujú, takže by
            # boli „nové" navždy a ľahký beh by kvôli nim zakaždým išiel až po strop (28. 11.: 33 strán namiesto ~12).
            fresh = 0
            for r in parse_bazos(html, ptype, deal):
                if r["ext_id"] not in known and r["ext_id"] not in seen_ids:
                    fresh += 1
                seen_ids.add(r["ext_id"])
                rows.setdefault(r["ext_id"], r)
            if in_newest:
                st["newest_pages"] += 1
                st["new"] += fresh
                if p + 1 >= newest_cap or (p + 1 >= BAZOS_NEWEST_MIN and fresh == 0):
                    newest_done = True
                    ends[seg] = (p + 1, last)
                    if phase == "newest":
                        return
            p += 1
        if phase == "newest":
            ends[seg] = (3000 if ended else p, last)

    # 1) NAJNOVŠIE strany všetkých kategórií (nové inzeráty majú prednosť pred stropom strán), 2) obmena hlbších
    # strán — poradie kategórií sa denne posúva, aby strop strán neskracoval obmenu stále tým istým (28. 11.:
    # po 1,5 dňa bez Bazoša išlo 50 strán na najnovšie a strop 160 zastavil obmenu).
    deep_order = BAZOS[day_index % len(BAZOS):] + BAZOS[:day_index % len(BAZOS)]
    try:
        for phase, cats in (("newest", BAZOS), ("deep", deep_order if mode in ("rolling", "full") else [])):
            for seg, ptype, deal in cats:
                if st.get("stopped") or st.get("error") or st.get("capped_pages"):
                    break
                before = len(rows)
                walk(seg, ptype, deal, phase)
                print(f"  bazos {seg} ({'najnovšie' if phase == 'newest' else 'obmena'}): +{len(rows) - before} inzerátov"
                      f" (strana {state['size'] or '?'} inz.)")
    except Blocked as e:
        if isinstance(e, OutOfTime):
            st["stopped"] = str(e)
        else:
            st["blocked"] = str(e)
            if getattr(e, "retry_after", None):
                st["retry_after"] = round(e.retry_after)
    st["rows"] = len(rows)
    if state["size"]:
        st["page_size"] = state["size"]
    return list(rows.values())

# ——— reality.sk (zoznam = JSON-LD ItemList s cenou, výmerou aj obcou; detail netreba) ———
# 2026-11-11 — prečo z 138 strán len 88 nových: (1) detail = 1 request/inzerát a strop 200/deň, takže
# z ~2 800 nových URL sa dostalo len na prvých 200 (hlbší katalóg nikdy); (2) regex ID nebral „-" a „_"
# (ID sú base64url, ~1/6 inzerátov sa ticho zahodila); (3) URL z drobčekovej navigácie (/pozemky/,
# /predaj/) sa brali ako inzeráty a míňali detailový strop; (4) cena „€/m²" pri pozemkoch sa brala ako
# celková; (5) strop 300 strán, kým portál ukáže 416. Zoznam pritom obsahuje všetko potrebné.
# POZOR: reality.sk a nehnutelnosti.sk zdieľajú databázu aj ID inzerátov (United Classifieds) — inzerát,
# ktorý už poznáme z nehnutelnosti.sk, sa len potvrdí tam (last_seen), nevzniká duplicitný riadok.
REALITY = [("pozemky", "pozemok"), ("domy", "dom"), ("byty", "byt")]
JSONLD = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
REALITY_ID = re.compile(r"/([A-Za-z0-9_-]{6,})/?$")
REALITY_PAGE = 24          # inzerátov na stranu
REALITY_MAX_PAGES = 416    # portál ukáže najviac ~10 000 výsledkov na hľadanie; ďalšia strana → 301 na /inzeraty/
REALITY_NEWEST = 4


def _area(v):
    """Výmera z JSON-LD (číslo alebo text „85,5") → float; None ak chýba / nezmysel."""
    if isinstance(v, (int, float)):
        a = float(v)
    else:
        m = re.search(r"\d+(?:[.,]\d+)?", str(v or "").replace("\xa0", "").replace(" ", ""))
        a = float(m.group(0).replace(",", ".")) if m else 0.0
    return a if a > 0 else None


def _ld_items(h):
    for b in JSONLD.findall(h or ""):
        try:
            d = json.loads(re.sub(r"[\x00-\x1f]", " ", b))
        except Exception:
            continue
        t = d.get("@type") if isinstance(d, dict) else None
        if "ItemList" in (t if isinstance(t, list) else [t]):   # len zoznam inzerátov, nie BreadcrumbList
            yield from d.get("itemListElement") or []


def reality_page(h, ptype):
    """→ (inzeráty, celkový počet). Inzerát = dict(ext_id, url, title, ptype, obec, area, price, ppm2);
    price/ppm2 None = cena dohodou."""
    out = []
    for it in _ld_items(h):
        if not isinstance(it, dict):
            continue
        me = it.get("mainEntity") if isinstance(it.get("mainEntity"), dict) else {}
        u = it.get("url") or me.get("url")
        m = REALITY_ID.search(u or "")
        if not m or "reality.sk/" not in u:
            continue
        name = txt(me.get("name"))
        off = me.get("offers")
        off = (off[0] if off else {}) if isinstance(off, list) else (off or {})
        try:
            price = float(off.get("price") or 0)
        except Exception:
            price = 0
        feats = {str(f.get("name")): f.get("value") for f in me.get("amenityFeature") or [] if isinstance(f, dict)}
        area = _area(feats.get("Plocha pozemku" if ptype == "pozemok" else "Úžitková plocha")) \
            or _area((me.get("floorSize") or {}).get("value"))
        obec = re.sub(r"^Reality\s+", "", txt((me.get("address") or {}).get("name"))) or None
        pt = refine_ptype(ptype, name)
        # malá cena = €/m² (pozemky: „210 €/m2"), rovnaké pravidlo ako zoznamrealit
        total, ppm2 = norm_price(pt, price, area, is_unit=bool(price and price < 3000))
        out.append(dict(ext_id=m.group(1), url=u, title=name[:160], ptype=pt, obec=obec, area=area, price=total, ppm2=ppm2))
    tm = re.search(r'class="page-title">.{0,600}?(\d[\d\s]*)\s+pon[úu]k', h or "", re.S)
    return out, (num(tm.group(1)) if tm else None)


def crawl_reality(c, mode, day_index=0, stat=None, nhn_known=()):
    """Zoznam (JSON-LD) → riadky priamo, bez detailu. Rolling = najnovšie 4 strany + každá 7. hlbšia.
    Inzerát známy z nehnutelnosti.sk (rovnaké ID) → len potvrdenie tam; známy bez ceny → len last_seen."""
    st = stat if stat is not None else {}
    st.setdefault("pages", 0); st.setdefault("errors", 0)
    known = {r[0] for r in c.execute("SELECT ext_id FROM listings WHERE source='reality'").fetchall()}
    nhn_known = set(nhn_known)
    full = (mode == "full")
    rows, still, via_nhn = {}, [], []
    src_err_run = 0
    try:
        for cat, ptype in REALITY:
            p = 0
            err_run = 0
            last = REALITY_MAX_PAGES - 1
            while p <= last:
                if out_of_time():
                    st["stopped"] = "časový strop — zvyšok obmeny v ďalšom behu"
                    break
                if mode == "delta" and p >= REALITY_NEWEST: break
                if mode == "rolling" and p >= REALITY_NEWEST and p % 7 != day_index:
                    p += 1; continue
                url = f"https://www.reality.sk/{cat}/predaj/" + (f"?page={p+1}" if p else "")
                code, h, final = get(url)
                st["pages"] += 1
                if code in END_STATUS or (code == 200 and "/inzeraty/" in final):
                    break             # za poslednou dostupnou stranou portál presmeruje na /inzeraty/ = koniec
                if code != 200 or not h:
                    st["errors"] += 1
                    err_run += 1; src_err_run += 1
                    if src_err_run >= SOURCE_FAIL_RUN:
                        st["error"] = f"{src_err_run} chýb po sebe — portál nedostupný, zber ukončený"
                        st.setdefault("failed", []).append(cat)
                        break
                    if err_run >= CAT_FAIL_RUN:
                        st.setdefault("failed", []).append(cat)
                        break
                    time.sleep(10); p += 1; continue
                err_run = src_err_run = 0
                items, total = reality_page(h, ptype)
                if p == 0 and total:
                    pages = math.ceil(total / REALITY_PAGE)
                    last = min(REALITY_MAX_PAGES, pages) - 1
                    if pages > REALITY_MAX_PAGES:
                        st.setdefault("capped", []).append(f"{cat}: {total}")
                if not items:
                    break
                for it in items:
                    e = it["ext_id"]
                    if e in nhn_known:
                        via_nhn.append(e)            # ten istý inzerát z nehnutelnosti.sk → potvrď tam
                    elif it["price"] or it["ppm2"]:
                        rows[e] = dict(source="reality", ext_id=e, url=it["url"], title=it["title"], ptype=it["ptype"],
                                       deal="predaj", obec=it["obec"], psc=None, area_m2=it["area"],
                                       price_eur=it["price"], ppm2=it["ppm2"], listed=None)
                    elif e in known:
                        still.append(e)              # cena dohodou — len potvrď, že žije
                p += 1                # pauzu medzi stranami robí polite.pace() v get()
                if full and p >= 40: break
            if st.get("stopped") or st.get("error"):
                break
    except Blocked as e:
        st["stopped" if isinstance(e, OutOfTime) else "blocked"] = str(e)
    today = date.today().isoformat()
    bump_seen(c, "reality", still, today)
    bump_seen(c, "nehnutelnosti", via_nhn, today)
    new = sum(1 for e in rows if e not in known)
    st["rows"] = len(rows)
    st["seen"] = len(set(still)) + len(set(via_nhn))
    st["new"] = new
    st["via_nehnutelnosti"] = len(set(via_nhn))
    print(f"  reality.sk: {len(rows)} inzerátov s cenou (nových {new}), potvrdených {len(set(still))}"
          f" + {len(set(via_nhn))} cez nehnutelnosti.sk (rovnaké ID)")
    return list(rows.values())

UC_NEWEST_PAGES = 5


def crawl_uc_newest(c, stat=None, max_pages=UC_NEWEST_PAGES):
    """POPOLUDŇAJŠÍ ľahký beh (oprava 10, 2026-11-28): nové inzeráty Žilinského kraja z reality.sk zoradené
    „Vytvorené – najnovšie" (`order=created_date-newest`; robots.txt reality.sk to povoľuje, nehnutelnosti.sk
    `?order=` zakazuje). reality.sk a nehnutelnosti.sk sú jedna databáza s rovnakými ID → nový inzerát sa zapíše
    ako source='nehnutelnosti' s adresou nehnutelnosti.sk/detail/<ID> (portál presmeruje na inzerát, overené 308),
    takže ranný zber nehnutelnosti.sk ten istý riadok len doplní (okres, presná adresa) a nevznikne duplicita.
    Strany idú, kým prinášajú ID, ktoré ešte nepoznáme z nehnutelnosti.sk ani reality.sk."""
    st = stat if stat is not None else {}
    st.setdefault("pages", 0); st.setdefault("errors", 0); st.setdefault("new", 0)
    st["via"] = "reality.sk — Žilinský kraj, vytvorené najnovšie"
    nhn = {r[0] for r in c.execute("SELECT ext_id FROM listings WHERE source='nehnutelnosti'")}
    rea = {r[0] for r in c.execute("SELECT ext_id FROM listings WHERE source='reality'")}
    rows, seen_n, seen_r = {}, [], []
    try:
        for cat, ptype in REALITY:
            for p in range(1 if portals.SMOKE else max_pages):
                if out_of_time():
                    st["stopped"] = "časový strop"
                    break
                url = f"https://www.reality.sk/{cat}/zilinsky-kraj/predaj/?order=created_date-newest" + (f"&page={p + 1}" if p else "")
                code, h, _ = get(url)
                st["pages"] += 1
                if code != 200 or not h:
                    if code not in END_STATUS:
                        st["errors"] += 1
                    break
                items, _total = reality_page(h, ptype)
                if not items:
                    break
                fresh = 0
                for it in items:
                    e = it["ext_id"]
                    if e in rows:
                        continue
                    if e in nhn:
                        seen_n.append(e); continue
                    if e in rea:
                        seen_r.append(e); continue
                    fresh += 1
                    if it["price"] or it["ppm2"]:
                        rows[e] = dict(source="nehnutelnosti", ext_id=e, url=f"https://www.nehnutelnosti.sk/detail/{e}",
                                       title=it["title"], ptype=it["ptype"], deal="predaj", obec=it["obec"], psc=None,
                                       area_m2=it["area"], price_eur=it["price"], ppm2=it["ppm2"], listed=None,
                                       okres=None, kraj="Žilinský")
                st["new"] += fresh
                if not fresh:
                    break
    except Blocked as e:
        st["stopped" if isinstance(e, OutOfTime) else "blocked"] = str(e)
    today = date.today().isoformat()
    bump_seen(c, "nehnutelnosti", seen_n, today)
    bump_seen(c, "reality", seen_r, today)
    st["rows"] = len(rows)
    st["seen"] = len(set(seen_n)) + len(set(seen_r))
    print(f"  reality.sk → nehnutelnosti (kraj, najnovšie): {len(rows)} nových s cenou, potvrdených {st['seen']}")
    return list(rows.values())


# ——— zoznamrealit.sk (detail má JSON-LD Product; cena €/m² pri pozemkoch, celková pri bytoch/domoch) ———
ZOZNAM = [("pozemky", "pozemok"), ("domy", "dom"), ("byty", "byt")]

def zoznam_search_urls(cat, page):
    url = f"https://www.zoznamrealit.sk/predaj/{cat}" + (f"?strana={page+1}" if page else "")
    h = fetch(url)
    seen = set(); res = []
    for m in re.finditer(r'href="(/[a-z0-9-]+-(\d{5,}))"', h):
        e = m.group(2)
        if e in seen: continue
        seen.add(e); res.append(("https://www.zoznamrealit.sk" + m.group(1), e))
    return res

def parse_zoznam_detail(url, eid, ptype):
    h = fetch(url)
    if not h: return None
    name = None; price = None
    for b in JSONLD.findall(h):
        try: d = json.loads(re.sub(r"[\x00-\x1f]", " ", b))
        except Exception: continue
        if isinstance(d, dict) and d.get("@type") == "Product":
            name = txt(d.get("name")); off = d.get("offers") or {}
            try: price = float(off.get("price")) if off.get("price") else None
            except Exception: price = None
    if not price: return None
    area = num(AREA_RE.search(name).group(1)) if name and AREA_RE.search(name) else None
    if price < 3000 and area:              # malá cena = €/m² (pozemky)
        ppm2 = round(price, 1); total = round(price * area)
    else:                                   # veľká = celková
        total = round(price); ppm2 = (round(total / area, 1) if area and area > 5 else None)
    obec = None
    if name:
        parts = [p.strip() for p in name.split(",") if p.strip()]
        if parts: obec = parts[-1].title()
    if total > 500:
        pt = refine_ptype(ptype, name)
        return dict(source="zoznamrealit", ext_id=eid, url=url, title=(name or "")[:160], ptype=pt, deal="predaj",
                    obec=obec, psc=None, area_m2=area, price_eur=total, ppm2=ppm2, listed=None)
    return None

def crawl_zoznam(c, full):
    seen = {r[0] for r in c.execute("SELECT ext_id FROM listings WHERE source='zoznamrealit'").fetchall()}
    pages = 40 if full else 4
    new = []
    for cat, ptype in ZOZNAM:
        for p in range(pages):
            urls = zoznam_search_urls(cat, p)
            fresh = [(u, e, ptype) for (u, e) in urls if e not in seen]
            if not urls and p > 0: break
            new += fresh
            time.sleep(1.2)
    cap = 800 if full else 200
    out = []
    for i, (u, e, ptype) in enumerate(new[:cap]):
        r = parse_zoznam_detail(u, e, ptype)
        if r: out.append(r)
        if i and i % 50 == 0: print(f"  zoznam detaily {i}/{min(cap, len(new))}")
        time.sleep(0.8)
    print(f"  zoznamrealit: {len(out)} nových inzerátov (z {len(new)} URL)")
    return out

def db():
    c = sqlite3.connect(DB)
    c.execute("""CREATE TABLE IF NOT EXISTS listings(
      source TEXT, ext_id TEXT, url TEXT, title TEXT, ptype TEXT, deal TEXT, obec TEXT, psc TEXT,
      area_m2 REAL, price_eur REAL, ppm2 REAL, first_seen TEXT, last_seen TEXT, first_price REAL,
      PRIMARY KEY(source,ext_id))""")
    c.execute("""CREATE TABLE IF NOT EXISTS price_history(
      source TEXT, ext_id TEXT, day TEXT, price_eur REAL, ppm2 REAL,
      PRIMARY KEY(source,ext_id,day))""")
    c.execute("CREATE TABLE IF NOT EXISTS geocode(obec TEXT PRIMARY KEY, lat REAL, lng REAL, okres TEXT, kraj TEXT)")
    for col in ("okres", "kraj"):
        try: c.execute(f"ALTER TABLE geocode ADD COLUMN {col} TEXT")
        except Exception: pass
    # removed_at = dátum, keď re-verify zistil 301 (vymazané); last_checked = kedy sme URL naposledy preverili
    # okres/kraj priamo z portálu (nehnutelnosti/topreality/zoznamrealit ich uvádzajú) — presnejšie než geokód obce
    for col in ("removed_at", "last_checked", "okres", "kraj"):
        try: c.execute(f"ALTER TABLE listings ADD COLUMN {col} TEXT")
        except Exception: pass
    c.execute("CREATE INDEX IF NOT EXISTS ix_listings_seen ON listings(last_seen)")
    # stav zberu medzi behmi (drží sa v cache spolu s DB): pauza Bazoša po zablokovaní (oprava 10)
    c.execute("CREATE TABLE IF NOT EXISTS zber_meta(key TEXT PRIMARY KEY, value TEXT)")
    return c


def meta_get(c, key):
    r = c.execute("SELECT value FROM zber_meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else None


def meta_set(c, key, value):
    c.execute("INSERT OR REPLACE INTO zber_meta(key,value) VALUES(?,?)", (key, None if value is None else str(value)))
    c.commit()


def _local_hm(ts):
    """Čas v Bratislave „28. 11. 14:05" (pre report; bez zoneinfo UTC+1)."""
    try:
        from zoneinfo import ZoneInfo
        d = datetime.fromtimestamp(ts, ZoneInfo("Europe/Bratislava"))
    except Exception:  # noqa: BLE001
        d = datetime.fromtimestamp(ts, timezone.utc).astimezone()
    return f"{d.day}. {d.month}. {d:%H:%M}"


def bazos_pause(c, now=None):
    """→ (do kedy, dôvod) ak má Bazoš pauzu po zablokovaní, inak None."""
    now = now or time.time()
    try:
        until = float(meta_get(c, "bazos_pause_until") or 0)
    except ValueError:
        until = 0
    return (until, meta_get(c, "bazos_pause_reason") or "") if until > now else None


def set_bazos_pause(c, reason, retry_after=None, now=None):
    now = now or time.time()
    until = now + max(float(retry_after or 0), BAZOS_COOLDOWN_H * 3600)
    meta_set(c, "bazos_pause_until", round(until))
    meta_set(c, "bazos_pause_reason", reason)
    return until

def bump_seen(c, source, ext_ids, today):
    """Inzerát videný na zozname, ktorý už poznáme a nemáme k nemu nový riadok → len potvrď, že žije."""
    ids = list(dict.fromkeys(ext_ids))
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        c.execute(f"UPDATE listings SET last_seen=?, removed_at=NULL WHERE source=? AND ext_id IN ({','.join('?' * len(part))})",
                  [today, source, *part])
    c.commit()

def geocode_ok(c, obec, okres, allow_net):
    """(lat,lng,okres,kraj), počet sieťových dopytov. Mapová služba dáva LEN polohu, okres nikdy: hľadá sa vždy
    „obec, okres X" (rovnaké názvy obcí v rôznych okresoch); cache kľúč „obec|okres". Bez okresu sa nehľadá —
    prvý výsledok na „Chorvátsko, Slovensko" bol v okrese Martin (oprava 21. 12. 2026). Bez rozpočtu len z cache."""
    if not okres: return (None, None, None, None), 0
    key = f"{obec}|{okres}"
    r = c.execute("SELECT lat,lng,okres,kraj FROM geocode WHERE obec=?", (key,)).fetchone()
    if r: return tuple(r), 0
    r = c.execute("SELECT lat,lng,okres,kraj FROM geocode WHERE obec=?", (obec,)).fetchone()
    if r and r[0] is not None and ((r[2] or "") == okres or (not r[2] and okres_sk.kanon_okres(obec) == okres)):
        return tuple(r), 0                       # poloha zo starej cache „obec" sedí s okresom (alebo je to okresné mesto)
    if not allow_net: return (None, None, okres, None), 0
    lat = lng = kraj = None
    try:
        import urllib.parse
        u = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
            {"q": f"{obec}, okres {okres}, Slovensko", "format": "jsonv2", "addressdetails": 1, "limit": 1})
        req = urllib.request.Request(u, headers={"User-Agent": GEO_UA})
        with urllib.request.urlopen(req, timeout=15) as resp:
            arr = json.loads(resp.read().decode("utf-8", "replace"))
            if arr:
                lat = float(arr[0]["lat"]); lng = float(arr[0]["lon"])
                ad = arr[0].get("address", {}) or {}
                kraj = re.sub(r"\s*kraj$", "", (ad.get("region") or ad.get("state") or ""), flags=re.I).strip() or None
        time.sleep(1.1)
    except Exception as e:
        print(f"  geocode fail {key}: {e}", file=sys.stderr)
    c.execute("INSERT OR REPLACE INTO geocode(obec,lat,lng,okres,kraj) VALUES(?,?,?,?,?)", (key, lat, lng, okres, kraj)); c.commit()
    return (lat, lng, okres, kraj), 1

_DEMAND = re.compile(r"(hladam|hladame|kupim|kupime|zhanam|zhaname)")
_NOT_DEMAND = re.compile(r"(najomc|najomnik|kupc|kupujuc|zaujemc)")
_RENT = re.compile(r"(prenaj|podnaj|najom|spolubyv)")


def demand_deal(title, deal):
    """Inzerát „hľadám / kúpim" je DOPYT, nie ponuka (2026-11-11: ~100 z 13 956, z toho 25 dopytov na kúpu) —
    kazil mediány €/m² a príležitosti. „Hľadáme nájomcu / kupca" je naopak ponuka. Rovnaké pravidlo má appka."""
    t = unicodedata.normalize("NFD", title or "")
    t = "".join(ch for ch in t if not unicodedata.combining(ch)).lower()
    if _DEMAND.search(t) and not _NOT_DEMAND.search(t):
        return "dopyt_najom" if _RENT.search(t) else "dopyt"
    return deal


def upsert(c, rows, today):
    """Zapíše riadky; vráti množinu (source, ext_id) zapísaných — ľahký beh zverejní len tie."""
    keys = set()
    for r in rows:
        keys.add((r["source"], r["ext_id"]))
        r["deal"] = demand_deal(r.get("title"), r.get("deal"))
        ex = c.execute("SELECT price_eur FROM listings WHERE source=? AND ext_id=?", (r["source"], r["ext_id"])).fetchone()
        if ex:
            old_price = ex[0]
            c.execute("UPDATE listings SET url=?,title=?,ptype=?,deal=?,obec=?,psc=?,area_m2=?,price_eur=?,ppm2=?,last_seen=?,removed_at=NULL,"
                      "okres=COALESCE(?,okres),kraj=COALESCE(?,kraj) WHERE source=? AND ext_id=?",
                      (r["url"], r["title"], r["ptype"], r["deal"], r["obec"], r["psc"], r["area_m2"], r["price_eur"], r["ppm2"], today,
                       r.get("okres"), r.get("kraj"), r["source"], r["ext_id"]))
            # price_history: snímka LEN pri zmene ceny (per-inzerát krivka pohybu ceny v čase)
            if r["price_eur"] is not None and old_price is not None and abs(float(r["price_eur"]) - float(old_price)) > 0.5:
                c.execute("INSERT OR REPLACE INTO price_history(source,ext_id,day,price_eur,ppm2) VALUES(?,?,?,?,?)",
                          (r["source"], r["ext_id"], today, r["price_eur"], r["ppm2"]))
        else:
            c.execute("INSERT INTO listings(source,ext_id,url,title,ptype,deal,obec,psc,area_m2,price_eur,ppm2,first_seen,last_seen,first_price,okres,kraj) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (r["source"], r["ext_id"], r["url"], r["title"], r["ptype"], r["deal"], r["obec"], r["psc"],
                       r["area_m2"], r["price_eur"], r["ppm2"], r.get("listed") or today, today, r["price_eur"],
                       r.get("okres"), r.get("kraj")))
            # počiatočná snímka ceny
            if r["price_eur"] is not None:
                c.execute("INSERT OR REPLACE INTO price_history(source,ext_id,day,price_eur,ppm2) VALUES(?,?,?,?,?)",
                          (r["source"], r["ext_id"], r.get("listed") or today, r["price_eur"], r["ppm2"]))
    c.commit()
    return keys

def reverify_gone(c, today, cap=None, stat=None):
    """Preverí bazos inzeráty nevidené dnes: HTTP 301/presmerovanie = vymazané (removed_at), 200 = žije (bump last_seen).
    Rotuje podľa last_checked, priorita = najčerstvejšie (najpravdepodobnejšie transakcie + najlepšie sold-comps).
    Slušne (oprava 10): čestný User-Agent, len adresy povolené v robots.txt, pauza REVERIFY_SLEEP (2,5 s;
    do 27. 11. 0,35 s), strop REVERIFY_CAP (workflow 300; do 27. 11. 800). HTTP 429 → okamžitý koniec
    (vráti sa v stat["blocked"], Bazoš dostane pauzu ako pri zablokovaní zoznamu)."""
    import urllib.error
    st = stat if stat is not None else {}
    cap = int(os.environ.get("REVERIFY_CAP", "300")) if cap is None else cap
    if cap <= 0:
        return 0
    sleep_s = float(os.environ.get("REVERIFY_SLEEP", "2.5"))
    class _NoRedir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a): return None
    opener = urllib.request.build_opener(_NoRedir)
    def _status(url):
        if not url or not polite.allowed(url):
            return None
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
            with opener.open(req, timeout=12) as r: return r.status
        except urllib.error.HTTPError as e:
            if e.code == 429:
                st["retry_after"] = polite.retry_after(e)
            return e.code
        except Exception: return None
    rows = c.execute(
        "SELECT source, ext_id, url FROM listings "
        "WHERE source='bazos' AND removed_at IS NULL AND last_seen < ? "
        "ORDER BY COALESCE(last_checked,'0000-00-00') ASC, last_seen DESC LIMIT ?", (today, cap)).fetchall()
    gone = alive = errs = 0
    miss = 0                      # po sebe idúce ne-(200/301) → možný rate-limit → stop
    for src, ext, url in rows:
        if out_of_time(hard=True):
            print("  re-verify: časový strop — zvyšok pri ďalšom behu", file=sys.stderr); break
        code = _status(url)
        if code == 429:
            st["blocked"] = "HTTP 429 pri overovaní inzerátov (re-verify) — portál žiada spomaliť"
            print(f"  re-verify STOP: HTTP 429 po {gone+alive+errs} preverených", file=sys.stderr); break
        if code == 403:
            st["blocked"] = "HTTP 403 pri overovaní inzerátov (re-verify)"
            print(f"  re-verify STOP: HTTP 403 po {gone+alive+errs} preverených", file=sys.stderr); break
        if code in (301, 302, 303, 307, 308):
            c.execute("UPDATE listings SET removed_at=?, last_checked=? WHERE source=? AND ext_id=?", (today, today, src, ext)); gone += 1; miss = 0
        elif code == 200:
            # bump last_seen LEN ak bol nedávno videný (čerstvá cena); staré len over → nefalšuj čerstvosť
            c.execute("UPDATE listings SET last_seen=CASE WHEN last_seen >= date(?, '-21 day') THEN ? ELSE last_seen END, last_checked=? WHERE source=? AND ext_id=?",
                      (today, today, today, src, ext)); alive += 1; miss = 0
        else:
            c.execute("UPDATE listings SET last_checked=? WHERE source=? AND ext_id=?", (today, src, ext)); errs += 1; miss += 1
        if miss >= 20:
            print(f"  re-verify STOP: {miss} chýb po sebe (možný rate-limit) — po {gone+alive+errs} preverených", file=sys.stderr); break
        time.sleep(sleep_s * random.uniform(1.0, 1.3))   # slušný odstup voči Bazošu
    c.commit()
    st.update(checked=gone + alive + errs, gone=gone, alive=alive, errors=errs)
    print(f"  re-verify: {gone+alive+errs} preverených → {gone} vymazaných, {alive} žije, {errs} chýb/preskočené")
    return gone

ACTIVE_DAYS = 21   # „aktívny" = videný za posledné 3 týždne (pri týždennej obmene sa aktívny uvidí ≥3×)

def _dedup_key(obec, pt, dl, area, price):
    o = re.sub(r"[^a-z0-9]", "", (obec or "").lower())
    return (o, pt, dl, round((area or 0) / 10), round((price or 0) / 1000))

INDEX_VERZIA = 2   # 24. 12. 2026: okres = úradný okres, obec samostatne (verzia 1 mala v stĺpci okres obec)


def build_market_data(c, today):
    """Cenový index + príležitosti → market-data.json (appka: tabuľky market_index a market_opportunities).
    Index verzie 2 (vlastník 24. 12. 2026 — „okres“ v indexe bol v skutočnosti obec):
      - riadok obce:   okres = úradný okres (okres_sk.urci, tvar appky), obec = obec; okres None = obec toho mena je
                       vo viacerých okresoch a portál okres neuviedol (radšej prázdny ako zlý)
      - súhrn okresu:  okres = úradný okres, obec None — medián zo VŠETKÝCH inzerátov okresu (nie medián mediánov obcí)
      - Bratislava a Košice sú v appke jeden okres („Bratislava“ = Bratislava I–V, „Košice“ = Košice I–IV),
        Košice-okolie je samostatný okres; mestské časti („Bratislava-Ružinov“) sú obce okresu Bratislava
      - zahraničie („Zahraničie“) sa do indexu ani príležitostí nepočíta
    Minimálne 3 inzeráty na riadok (obec aj okres)."""
    # LEN aktívne inzeráty (nezmazané, videné za ACTIVE_DAYS). Dovtedy sa mediány aj príležitosti
    # počítali zo VŠETKÝCH inzerátov, aké kedy boli videné — aj z mesiace mŕtvych a zmazaných
    # (151 z 300 príležitostí bolo naposledy videných 20. 9.).
    raw = c.execute(
        "SELECT ptype,deal,obec,area_m2,price_eur,ppm2,first_seen,last_seen,first_price,url,title,source,okres,kraj FROM listings "
        "WHERE ppm2 IS NOT NULL AND obec IS NOT NULL AND removed_at IS NULL AND last_seen >= date(?, ?) "
        "ORDER BY CASE source WHEN 'nehnutelnosti' THEN 0 WHEN 'topreality' THEN 1 WHEN 'reality' THEN 2 ELSE 3 END",
        (today, f"-{ACTIVE_DAYS} day")).fetchall()
    # ten istý inzerát na viacerých portáloch sa ráta raz (obec + typ + výmera ~10 m² + cena ~1 000 €)
    seen_k, rows = set(), []
    cudzie = bez_okresu = 0
    okk, okres_cache = portals.okres_kraj_map(), {}
    for r in raw:
        if okres_sk.zahranicny(r[10], r[2], r[12]):      # apartmán v Chorvátsku nepatrí do cien Námestova ani do príležitostí
            cudzie += 1; continue
        kl = (r[2], r[12], r[13])                       # názov už prešiel kontrolou zahraničia → okres závisí len od obce, portálu, kraja
        if kl not in okres_cache:
            okres_cache[kl] = okres_sk.urci(r[2], r[12], None, r[13], okk)[0]
        okres = okres_cache[kl]
        if okres == okres_sk.ZAHRANICIE:
            cudzie += 1; continue
        k = _dedup_key(r[2], r[0], r[1], r[3], r[4])
        if k in seen_k: continue
        seen_k.add(k); rows.append(r[:12] + (okres,))
        bez_okresu += okres is None
    groups, okresy = {}, {}
    for pt, dl, obec, area, price, ppm2, fs, ls, fp, url, title, src, okres in rows:
        groups.setdefault((okres, obec, pt, dl), []).append(ppm2)
        if okres:
            okresy.setdefault((okres, pt, dl), []).append(ppm2)

    def riadok(okres, obec, pt, dl, vals):
        vals.sort(); med = statistics.median(vals)
        return med, dict(okres=okres, obec=obec, ptype=pt, deal=dl, day=today,
                         median=round(med, 1), p25=round(vals[len(vals)//4], 1), p75=round(vals[3*len(vals)//4], 1), cnt=len(vals))
    index, med_by = [], {}
    for (okres, obec, pt, dl), vals in groups.items():
        if len(vals) < 3: continue
        med_by[(okres, obec, pt, dl)], x = riadok(okres, obec, pt, dl, vals)
        index.append(x)
    n_obce = len(index)
    for (okres, pt, dl), vals in sorted(okresy.items()):
        if len(vals) >= 3:
            index.append(riadok(okres, None, pt, dl, vals)[1])
    opps = []
    for pt, dl, obec, area, price, ppm2, fs, ls, fp, url, title, src, okres in rows:
        if dl in ("dopyt", "dopyt_najom"):
            continue                                   # dopyt „hľadám / kúpim" nie je ponuka
        if ls < today and (datetime.fromisoformat(today) - datetime.fromisoformat(ls)).days > 7:
            continue                                   # príležitosť len z inzerátu videného tento týždeň
        flags = []
        drop = round((fp - price) / fp * 100, 1) if fp and price and fp > price else 0
        try: dom = (datetime.fromisoformat(today) - datetime.fromisoformat(fs)).days if fs else 0
        except Exception: dom = 0
        med = med_by.get((okres, obec, pt, dl))
        below = round((med - ppm2) / med * 100, 1) if med and ppm2 and ppm2 < med else 0
        # SANITY: extrémne below/drop alebo prinízka cena = takmer isto chyba parsovania /
        # nekomparovateľný inzerát (napr. 400 € za 500 m²) → signál ignoruj, aby nezaplavil radar.
        stavba = pt in ("dom", "byt", "chata", "chalupa")
        price_ok = bool(price and price >= (15000 if stavba else 2000))
        if below > 70 or not price_ok or (ppm2 or 0) < 2: below = 0
        if drop > 90 or not price_ok: drop = 0
        if drop >= 5: flags.append("drop")
        if dom >= 90 and price_ok: flags.append("long")
        if below >= 15: flags.append("below")
        if flags and price_ok:
            opps.append(dict(source=src, ext_id=None, url=pii.public_url(src, url), title=pii.mask_text(title), ptype=pt, deal=dl,
                             okres=okres, obec=obec, area=area, price=price, ppm2=ppm2,
                             first_seen=fs, last_seen=ls, dom=dom, drop_pct=drop, below_pct=below, flags=",".join(flags)))
    opps.sort(key=lambda o: (o["below_pct"] + o["drop_pct"]), reverse=True)
    return dict(generated=today, index=index, opportunities=opps[:300],
                meta=dict(generated=today, counts=dict(listings=len(rows), index=len(index), opps=len(opps),
                                                       index_obce=n_obce, index_okresy=len(index) - n_obce, bez_okresu=bez_okresu),
                          active_days=ACTIVE_DAYS, dedup_removed=len(raw) - len(rows) - cudzie, zahranicne=cudzie,
                          index_verzia=INDEX_VERZIA,
                          index_popis="okres = úradný okres (tvar appky: Bratislava, Košice, Košice-okolie), obec samostatne; "
                                      "obec = null je súhrn celého okresu; zahraničie sa nepočíta"))

def notify_price_alerts(data, limit=10):
    """Telegram alert na NOVÉ cenové pohyby (pokles / výrazne pod mediánom).
    Ochrana proti zaplaveniu: tg_alerted.json = {url: drop_pct pri poslednom alerte};
    znovu upozorní len ak pokles narástol o ≥5 p.b."""
    if not tg:
        return
    try:
        alerted = json.load(open(TG_ALERTED, encoding="utf-8")) if os.path.exists(TG_ALERTED) else {}
    except Exception:
        alerted = {}
    fresh = []
    for o in data.get("opportunities", []):
        url = o.get("url")
        if not url:
            continue
        drop, below = o.get("drop_pct", 0), o.get("below_pct", 0)
        if drop < 8 and below < 20:            # prah pre alert (menšie výkyvy ignoruj)
            continue
        prev = alerted.get(url)
        if prev is not None and drop - prev < 5:  # už sme hlásili a nič výrazne nové
            continue
        fresh.append(o)
        alerted[url] = drop
    if not fresh:
        json.dump(alerted, open(TG_ALERTED, "w", encoding="utf-8"))
        return
    fresh.sort(key=lambda o: (o.get("below_pct", 0) + o.get("drop_pct", 0)), reverse=True)
    lines = [f"💰 Cenové pohyby: {len(fresh)} nových"]
    for o in fresh[:limit]:
        tag = []
        if o.get("drop_pct", 0) >= 8: tag.append(f"↓{o['drop_pct']}%")
        if o.get("below_pct", 0) >= 20: tag.append(f"{o['below_pct']}% pod mediánom")
        t = (o.get("title") or "")[:70]
        price = f"{int(o['price']):,} €".replace(",", " ") if o.get("price") else "?"
        lines.append(f"\n🏠 {t}\n  {price} · {' · '.join(tag)}\n  {o.get('url')}")
    if len(fresh) > limit:
        lines.append(f"\n… a ďalších {len(fresh)-limit} (detail v appke /prilezitosti).")
    tg.send("\n".join(lines), parse_mode="")
    json.dump(alerted, open(TG_ALERTED, "w", encoding="utf-8"))

REPORT = {"newest": "scrape-report-newest.json"}   # ľahký beh má vlastný report — ranný (scrape-report.json) ostane


def report_path(mode):
    return os.path.join(DIR, REPORT.get(mode, "scrape-report.json"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["delta", "full", "rolling", "newest"], default="delta")
    ap.add_argument("--only", default="", help="čiarkou oddelené zdroje (test): bazos,reality,nehnutelnosti,topreality,zoznamrealit")
    ap.add_argument("--test", action="store_true")
    a = ap.parse_args()
    today = date.today().isoformat()
    if a.test:
        got = parse_bazos(fetch(f"{BASE}predam/pozemok/"), "pozemok", "predaj")
        print(f"TEST: {len(got)} inzerátov z 1. stránky. Ukážka:")
        for g in got[:4]: print("  ", {k: g[k] for k in ("title", "obec", "psc", "area_m2", "price_eur", "ppm2", "listed")})
        return
    c = db()
    t0 = time.time()
    global DEADLINE, HARD_DEADLINE
    budget_min = float(os.environ.get("SCRAPE_BUDGET_MIN", "0") or 0)
    if budget_min > 0:
        DEADLINE = t0 + budget_min * 60
        HARD_DEADLINE = DEADLINE + float(os.environ.get("REVERIFY_BUDGET_MIN", "10")) * 60
    day_index = date.today().toordinal() % 7
    light = a.mode == "newest"
    only = {x.strip() for x in a.only.split(",") if x.strip()}
    want = lambda name: not only or name in only
    report = {"date": today, "mode": a.mode, "day_index": day_index, "sources": {},
              "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

    def run(name, fn):
        st = {"pages": 0, "rows": 0}
        t = time.time()
        try:
            got = fn(st)
        except Exception as e:                       # jeden zdroj nezhodí celý beh
            print(f"  {name} ZLYHAL: {e}", file=sys.stderr)
            st["error"] = str(e)[:200]; got = []
        st["seconds"] = round(time.time() - t)
        report["sources"][name] = st
        return got

    portals.DEADLINE = DEADLINE
    rows = []
    bazos_st = None
    if want("bazos"):
        pause = bazos_pause(c)
        if pause:                                    # po zablokovaní Bazoš nechávame na pokoji (oprava 10)
            report["sources"]["bazos"] = bazos_st = {
                "pages": 0, "rows": 0, "seconds": 0,
                "skipped": f"pauza po zablokovaní do {_local_hm(pause[0])} ({pause[1]})"}
            print(f"  bazos: VYNECHANÝ — {bazos_st['skipped']}")
        else:
            known = {r[0] for r in c.execute("SELECT ext_id FROM listings WHERE source='bazos'")}
            rows += run("bazos", lambda st: crawl_bazos(a.mode, date.today().toordinal() % BAZOS_ROT, st, known))
            bazos_st = report["sources"]["bazos"]
    okk = portals.okres_kraj_map()

    def portal(name, fn):
        def go(st):
            got, seen, pst = fn()
            st.update(pst)
            if seen: bump_seen(c, name, seen, today)
            return got
        return run(name, go)

    if light:
        # POPOLUDNIE: len nové inzeráty Žilinského kraja (Bazoš vyššie = najnovšie strany celého SR)
        if want("nehnutelnosti") or want("reality"):
            rows += run("nehnutelnosti", lambda st: crawl_uc_newest(c, st))
        if want("topreality"):
            known_tr = {r[0] for r in c.execute("SELECT ext_id FROM listings WHERE source='topreality'")}
            rows += portal("topreality", lambda: portals.crawl_topreality_newest(refine_ptype, okk, known_tr))
    else:
        portal_mode = a.mode != "full"
        if portal_mode and want("nehnutelnosti"):
            rows += portal("nehnutelnosti", lambda: portals.crawl_nehnutelnosti(day_index, refine_ptype))
        if want("reality"):
            # reality.sk = tá istá databáza a ID ako nehnutelnosti.sk → beží PO nej, inzeráty videné tam (aj dnes)
            # len potvrdí a nerobí z nich druhý (duplicitný) riadok
            nhn = {r[0] for r in c.execute("SELECT ext_id FROM listings WHERE source='nehnutelnosti'")}
            nhn |= {r["ext_id"] for r in rows if r.get("source") == "nehnutelnosti"}
            rows += run("reality", lambda st: crawl_reality(c, a.mode, day_index, st, nhn))
        if portal_mode and want("topreality"):
            rows += portal("topreality", lambda: portals.crawl_topreality(day_index, refine_ptype, okk))
        if portal_mode and want("zoznamrealit"):
            known = {r[0] for r in c.execute("SELECT ext_id FROM listings WHERE source='zoznamrealit'")}
            rows += portal("zoznamrealit", lambda: portals.crawl_zoznamrealit(day_index, refine_ptype, known, okk))
    for k, v in report["sources"].items():
        v["error_rate"] = error_rate(v)
        print(f"  [{k}] strán {v.get('pages')} · inzerátov {v.get('rows')} · potvrdených {v.get('seen', 0)}"
              f" · chýb {v.get('errors', 0)} ({v['error_rate']} %)"
              f"{' · BLOKOVANÉ: ' + v['blocked'] if v.get('blocked') else ''}{' · ZASTAVENÉ: ' + v['stopped'] if v.get('stopped') else ''}"
              f"{' · VYNECHANÉ: ' + v['skipped'] if v.get('skipped') else ''}"
              f"{' · CHYBA: ' + v['error'] if v.get('error') else ''} · {v['seconds']} s")
    touched = upsert(c, rows, today)
    # re-verify Bazoša len v rannom behu a len keď Bazoš dnes neblokoval / nemá pauzu
    if not light and bazos_st is not None and not bazos_st.get("blocked") and not bazos_st.get("skipped"):
        rv = {}
        try:                                # re-verify: označ vymazané (301) + potvrď žijúce (bump last_seen)
            reverify_gone(c, today, stat=rv)
        except Exception as e:
            print(f"  re-verify fail: {e}", file=sys.stderr)
        bazos_st["reverify"] = {k: v for k, v in rv.items() if k != "retry_after"}
        if rv.get("blocked"):
            bazos_st["blocked"] = rv["blocked"]
            if rv.get("retry_after"):
                bazos_st["retry_after"] = round(rv["retry_after"])
    if bazos_st is not None and bazos_st.get("blocked"):
        until = set_bazos_pause(c, bazos_st["blocked"], bazos_st.get("retry_after"))
        bazos_st["pause_until"] = _local_hm(until)
        print(f"  bazos: pauza do {bazos_st['pause_until']} (ďalšie behy ho dovtedy vynechajú)")
    if not light:
        try:                                    # denný snapshot mediánov → historické trendy
            import price_trends
            n = price_trends.snapshot(c, today)
            price_trends.trends(c)              # prepočítaj + publikuj market-trends.json
            print(f"  trendy: snapshot {n} skupín")
        except Exception as e:
            print(f"  trendy fail: {e}", file=sys.stderr)
    data = build_market_data(c, today)
    data["mode"] = a.mode
    report["active_listings"] = data["meta"]["counts"]["listings"]
    report["seen_today"] = c.execute("SELECT COUNT(*) FROM listings WHERE last_seen=?", (today,)).fetchone()[0]
    report["new_today"] = c.execute("SELECT COUNT(*) FROM listings WHERE first_seen=?", (today,)).fetchone()[0]
    report["by_source_active"] = dict(c.execute(
        "SELECT source, COUNT(*) FROM listings WHERE removed_at IS NULL AND last_seen >= date(?, ?) GROUP BY source",
        (today, f"-{ACTIVE_DAYS} day")).fetchall())
    if light:
        report["written"] = len(touched)
        report["new_rows"] = sum(1 for s, e in touched
                                 if c.execute("SELECT first_seen FROM listings WHERE source=? AND ext_id=?", (s, e)).fetchone()[0] == today)
    data["listings_chunks"] = write_listings_chunks(c, today, keys=touched if light else None)
    # história cien: ľahký beh ju nemení → 0 chunkov (ingest ju nečíta, súbory z rána v repe ostanú)
    data["pricehistory_chunks"] = 0 if light else write_price_history_chunks(c)
    json.dump(data, open(OUT, "w", encoding="utf-8"), ensure_ascii=False)
    report["seconds"] = round(time.time() - t0)
    report["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    report["chunks"] = data["listings_chunks"]
    report["problems"] = health_problems(report)
    report["info"] = health_info(report)
    report["summary"] = [source_summary(k, v) for k, v in report["sources"].items()]
    report["ok"] = not report["problems"]
    # report behu ide do repa (verejne čitateľný) — bez neho sa dalo zistiť stav zberu len z logov
    json.dump(report, open(report_path(a.mode), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"Hotovo: {data['meta']['counts']}, chunkov {data['listings_chunks']} → {OUT}")
    # TG alerty scrapera vypnuté — konsolidované do jedného ranného brífingu (deal_radar_tg.py --digest).
    # Zapnú sa len s explicitným --tg.
    if "--tg" in sys.argv:
        notify_price_alerts(data)
    publish()


# Prahy zdravia behu (rolling, celé SR). Pod nimi niečo nie je v poriadku — pošle sa varovanie do Telegramu.
MIN_ROWS = {"bazos": 3000, "nehnutelnosti": 1500, "topreality": 1500, "reality": 1, "zoznamrealit": 1}
MIN_SEEN_TODAY = 8000
# Chybovosť: pár prechodných výpadkov za deň je normálny šum, nie problém (dovtedy pevný prah 20 chýb
# a koniec katalógu rátaný ako chyba → Telegram „problém" každý deň). Problém = viac ako 5 % požiadaviek
# (a aspoň 5 chýb), alebo celá kategória bez dát (CAT_FAIL_RUN chýb po sebe).
ERR_RATE_MAX = 5.0
ERR_MIN_COUNT = 5


def error_rate(st):
    """Chybovosť zdroja v % zo všetkých požiadaviek (strany zoznamu + detaily)."""
    req = (st.get("pages") or 0) + (st.get("detail") or 0)
    return round(100.0 * (st.get("errors") or 0) / req, 1) if req else 0.0


def health_problems(report):
    """Zoznam problémov behu (prázdny = v poriadku). Číta ho workflow a pri probléme pošle Telegram."""
    out = []
    if report.get("mode") != "rolling":
        return out
    for name, st in report.get("sources", {}).items():
        errs, rate = st.get("errors") or 0, error_rate(st)
        if st.get("blocked"):
            out.append(f"{name}: portál zablokoval prístup ({st['blocked']})"
                       + (f" — zber ho do {st['pause_until']} vynecháva, ostatné portály idú ďalej" if st.get("pause_until") else ""))
        elif st.get("skipped"):
            out.append(f"{name}: dnes nezbieraný — {st['skipped']}")
        elif st.get("error"):
            out.append(f"{name}: zlyhal ({st['error'][:120]})")
        elif st.get("stopped"):
            pass                           # zastavené časovým stropom = plán, nie chyba (zvyšok v ďalšom behu) → info
        elif (st.get("rows") or 0) + (st.get("seen") or 0) < MIN_ROWS.get(name, 1):
            out.append(f"{name}: len {(st.get('rows') or 0) + (st.get('seen') or 0)} inzerátov (očakávané ≥ {MIN_ROWS.get(name, 1)})")
        if st.get("failed") and not st.get("error"):
            out.append(f"{name}: kategórie bez dát ({', '.join(st['failed'])}) — {CAT_FAIL_RUN} chýb po sebe")
        if errs >= ERR_MIN_COUNT and rate > ERR_RATE_MAX:
            out.append(f"{name}: {errs} z {(st.get('pages') or 0) + (st.get('detail') or 0)} požiadaviek zlyhalo ({rate} %)")
    stopped = any(st.get("stopped") for st in report.get("sources", {}).values())
    if (report.get("seen_today") or 0) < MIN_SEEN_TODAY and not stopped:
        out.append(f"dnes videných len {report.get('seen_today')} inzerátov (očakávané ≥ {MIN_SEEN_TODAY})")
    return out


def health_info(report):
    """Poznámky, ktoré NIE sú problém (bez Telegramu): časový strop, prechodné chyby pod prahom, orezané hľadania."""
    out = []
    for name, st in report.get("sources", {}).items():
        if st.get("stopped"):
            out.append(f"{name}: zastavené ({st['stopped']}) po {st.get('pages', 0)} stranách")
        if st.get("capped_pages"):
            out.append(f"{name}: {st['capped_pages']}")
        if report.get("mode") != "rolling" and st.get("blocked"):
            out.append(f"{name}: portál zablokoval prístup ({st['blocked']})"
                       + (f", pauza do {st['pause_until']}" if st.get("pause_until") else ""))
        if report.get("mode") != "rolling" and st.get("skipped"):
            out.append(f"{name}: nezbieraný — {st['skipped']}")
        errs, rate = st.get("errors") or 0, error_rate(st)
        if errs and not (errs >= ERR_MIN_COUNT and rate > ERR_RATE_MAX) and not st.get("failed"):
            out.append(f"{name}: {errs} prechodných chýb ({rate} %, prah {ERR_RATE_MAX:g} %)")
        if st.get("capped"):
            out.append(f"{name}: portál ukáže len časť výsledkov — {len(st['capped'])} hľadaní orezaných")
    return out


def source_summary(name, st):
    """Jeden riadok na zdroj do scrape-report.json (pre ľudí; stroje čítajú „sources")."""
    state = ("BLOKOVANÉ" if st.get("blocked") else "VYNECHANÉ" if st.get("skipped") else "CHYBA" if st.get("error") else
             "zastavené časovým stropom" if st.get("stopped") else "strop strán" if st.get("capped_pages") else "ok")
    return (f"{name}: {state} · {st.get('pages', 0)} strán · {st.get('rows', 0)} inzerátov · "
            f"{st.get('seen', 0)} potvrdených · chybovosť {error_rate(st)} % · {round((st.get('seconds') or 0) / 60, 1)} min")


def write_listings_chunks(c, today, size=3000, keys=None):
    """Všetky dnes videné inzeráty (s lat/lng z geokódu obce) → market-listings-<i>.json chunky.
    Okres určuje okres_sk.urci() z obce, okresu z portálu a názvu (nie mapová služba): zahraničie = okres „Zahraničie"
    bez polohy, obec toho istého mena vo viacerých okresoch bez okresu z portálu = prázdny okres aj poloha.
    keys = len tieto (source, ext_id) — ľahký popoludňajší beh zverejní len to, čo sám zapísal (nové inzeráty),
    nie znova celý ranný zber (~60 000 riadkov = zbytočné zápisy do D1).
    Repo je verejné: titulok bez telefónov/e-mailov, adresa inzerátu bez čísla (pii.py, oprava 10)."""
    rows = c.execute("SELECT source,ext_id,url,title,ptype,deal,obec,psc,area_m2,price_eur,ppm2,first_seen,last_seen,first_price,removed_at,okres,kraj FROM listings WHERE last_seen=? OR removed_at=?", (today, today)).fetchall()
    if keys is not None:
        rows = [r for r in rows if (r[0], r[1]) in keys]
    okk = portals.okres_kraj_map()
    urcene, dovody = [], {}
    for r in rows:
        ok, dovod = okres_sk.urci(r[6], r[15], r[3], r[16], okk)
        if dovod == "portal": ok = re.sub(r"^okres\s+", "", r[15].strip(), flags=re.I)     # „Bratislava II" ostáva (kľúč cache polohy)
        urcene.append(ok); dovody[dovod] = dovody.get(dovod, 0) + 1
    print(f"  okresy: {dovody}")
    pairs = sorted({(r[6], ok) for r, ok in zip(rows, urcene) if r[6] and ok and ok != okres_sk.ZAHRANICIE})
    geo = {}
    budget = int(os.environ.get("GEOCODE_BUDGET", "400"))   # nové dopyty na Nominatim za beh (1/s); zvyšok ďalší deň
    for i, (ob, ok) in enumerate(pairs):
        # geokód (1 dopyt/s) je ohraničený aj časom: po HARD_DEADLINE + GEO_EXTRA_MIN už len z cache, aby
        # zostal čas na commit a ingest do appky v rámci limitu jobu (zvyšok obcí sa dopočíta ďalší deň)
        geo[(ob, ok)], used = geocode_ok(c, ob, ok, budget > 0 and not out_of_time(hard=True, extra=GEO_EXTRA_MIN * 60))
        budget -= used
        if i and i % 200 == 0: print(f"  geokód obcí {i}/{len(pairs)} (zostáva dopytov {max(budget, 0)})")
    out = []
    for r, okres in zip(rows, urcene):
        la, ln, _, g_kraj = geo.get((r[6], okres), (None, None, None, None))
        kraj = okres_sk.ZAHRANICIE if okres == okres_sk.ZAHRANICIE else (okk.get(okres) or r[16] or g_kraj)
        fp, pr = r[13], r[9]
        drop = round((fp - pr) / fp * 100, 1) if fp and pr and fp > pr else 0
        flags = ["drop"] if drop >= 5 else []
        out.append(dict(source=r[0], ext_id=r[1], url=pii.public_url(r[0], r[2]), title=pii.mask_text(r[3]), ptype=r[4], deal=r[5], obec=r[6], okres=okres, kraj=kraj, psc=r[7],
                        lat=la, lng=ln, area_m2=r[8], price_eur=pr, ppm2=r[10], first_seen=r[11], last_seen=r[12],
                        first_price=fp, flags=",".join(flags), removed_at=r[14]))
    n = 0
    for i in range(0, len(out), size):
        json.dump(out[i:i + size], open(os.path.join(DIR, f"market-listings-{n}.json"), "w", encoding="utf-8"), ensure_ascii=False)
        n += 1
    print(f"  inzerátov {len(out)} v {n} chunkoch (obcí {len(pairs)})")
    return n

def write_price_history_chunks(c, size=5000):
    """Per-inzerát krivky ceny (len inzeráty s ≥2 snímkami) → market-pricehistory-<i>.json chunky."""
    rows = c.execute(
        """SELECT ph.source, ph.ext_id, ph.day, ph.price_eur, ph.ppm2 FROM price_history ph
           WHERE (ph.source, ph.ext_id) IN (SELECT source, ext_id FROM price_history GROUP BY source, ext_id HAVING COUNT(*) > 1)
           ORDER BY ph.source, ph.ext_id, ph.day""").fetchall()
    out = [dict(source=r[0], ext_id=r[1], day=r[2], price_eur=r[3], ppm2=r[4]) for r in rows]
    n = 0
    for i in range(0, len(out), size):
        json.dump(out[i:i + size], open(os.path.join(DIR, f"market-pricehistory-{n}.json"), "w", encoding="utf-8"), ensure_ascii=False)
        n += 1
    print(f"  price_history {len(out)} snímok v {n} chunkoch")
    return n

def publish():
    """Manifest + chunky → git repo → push na GitHub (verejné raw URL pre appku)."""
    import shutil, subprocess, glob
    repo = os.path.join(DIR, "repo")
    if not os.path.isdir(os.path.join(repo, ".git")):
        print("  (repo/ nenájdené — preskakujem publish)"); return
    try:
        for old in glob.glob(os.path.join(repo, "market-listings-*.json")): os.remove(old)
        for old in glob.glob(os.path.join(repo, "market-pricehistory-*.json")): os.remove(old)
        for f in glob.glob(os.path.join(DIR, "market-pricehistory-*.json")): shutil.copy(f, os.path.join(repo, os.path.basename(f)))
        shutil.copy(OUT, os.path.join(repo, "market-data.json"))
        trends_f = os.path.join(DIR, "market-trends.json")
        if os.path.exists(trends_f): shutil.copy(trends_f, os.path.join(repo, "market-trends.json"))
        for f in glob.glob(os.path.join(DIR, "market-listings-*.json")): shutil.copy(f, os.path.join(repo, os.path.basename(f)))
        subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
        subprocess.run(["git", "-C", repo, "commit", "-m", f"data {date.today().isoformat()}"], check=False)
        subprocess.run(["git", "-C", repo, "push", "origin", "main"], check=True)
        print("  publikované na GitHub (manifest + chunky).")
    except Exception as e:
        print(f"  publish zlyhal: {e}", file=sys.stderr)

if __name__ == "__main__":
    main()
