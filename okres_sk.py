#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Okres inzerátu — JEDINÉ miesto s pravidlami (vlastník 21. 12. 2026: chybné okresy zahraničných inzerátov opraviť pri zdroji).

Dovtedy okres dopĺňala mapová služba (Nominatim „<obec>, Slovensko“, prvý výsledok), ktorá vždy niečo nájde:
„Chorvátsko“ → okres Martin, „Rajka“ → Bratislava, „Thajsko“ → Prešov, „Zálesie“ (pri Bratislave) → Kežmarok.

  zahranicny()  nehnuteľnosť mimo Slovenska podľa obce, okresu z portálu alebo názvu → okres „Zahraničie“, bez polohy na mape
  okresy_obce() okresy, v ktorých obec s PRESNE týmto názvom je (úradný zoznam, žiadna podobnosť)
  urci()        okres inzerátu: zahraničie · okres z portálu, ak v ňom obec je · jediný okres obce · inak None (radšej prázdny)

sk_uzemie.json = úradný zoznam 2 927 obcí, 79 okresov a 3 559 katastrálnych území (verejné údaje, žiadne osoby).
ROVNAKÁ kópia oboch súborov je v 50_GOLD_V2/flip (ranný e-mail FLIP); zhodu strážia test_zber.py aj test_flip.py —
mení sa tu a skopíruje sa tam. Len čisté funkcie nad textom, nič nesťahuje.
"""
from __future__ import annotations

import json
import os
import re
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
UZEMIE = os.path.join(HERE, "sk_uzemie.json")
ZAHRANICIE = "Zahraničie"          # pseudo-okres v appke (tabuľka okres_kraj), v slovenských cenách sa nepočíta

_U: dict = {}


def norm_txt(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]+", " ", s).strip()


def _t(s) -> str:
    return " ".join(norm_txt(s).split())


def nacitaj_uzemie(path: str = UZEMIE) -> dict:
    """{okresy: {norm: okres v tvare zo zberu}, obce: {norm: [okresy]}, casti: {norm k.ú.}, casti_okresy: {norm k.ú.: [okresy]},
    ku: {kód: [názov, obec, okres]}, ku_okres: {kód: okres v tvare zo zberu}}."""
    if path in _U:
        return _U[path]
    with open(path, encoding="utf-8") as f:
        d = json.load(f)

    def okres_zberu(o: str) -> str:          # appka má „Bratislava“, „Košice“ a „Košice-okolie“
        if re.match(r"^(Bratislava|Košice) [IV]+$", o):
            return o.split(" ")[0]
        return "Košice-okolie" if o.startswith("Košice - ") else o
    casti: dict = {}
    for v in d["ku"].values():
        casti.setdefault(norm_txt(v[0]), set()).add(okres_zberu(v[2]))
    u = {"okresy": {norm_txt(okres_zberu(o)): okres_zberu(o) for o in d["okresy"]},
         "obce": {n: sorted({okres_zberu(o) for o in xs}) for n, xs in d["obce"].items()},
         "casti": set(casti), "casti_okresy": {n: sorted(s) for n, s in casti.items()}, "ku": d["ku"],
         "ku_okres": {k: okres_zberu(v[2]) for k, v in d["ku"].items()}}
    _U[path] = u
    return u


def kanon_okres(okres, u: dict | None = None) -> str | None:
    """Okres v tvare appky („Bratislava II“, „okres Košice IV“, „Košice - okolie“ → Bratislava, Košice, Košice-okolie);
    None = nie je to slovenský okres."""
    u = u or nacitaj_uzemie()
    n = re.sub(r"^okres ", "", _t(okres))
    if re.fullmatch(r"(bratislava|kosice) (i|ii|iii|iv|v)", n):
        n = n.split(" ")[0]
    if re.fullmatch(r"nove mesto n(ad)? vahom", n):
        n = "nove mesto nad vahom"
    return u["okresy"].get(n)


# ——————————————————————————— zahraničie ———————————————————————————
KRAJINY = ("chorvatsko", "madarsko", "rakusko", "bulharsko", "taliansko", "spanielsko", "cesko", "ceska republika", "polsko", "grecko",
           "turecko", "cyprus", "egypt", "thajsko", "indonezia", "albansko", "cierna hora", "srbsko", "slovinsko", "nemecko",
           "portugalsko", "francuzsko", "svajciarsko", "gruzinsko", "azerbajdzan", "tanzania", "dominikanska republika",
           "spojene arabske emiraty", "dubaj", "finsko", "svedsko", "norsko", "litva", "lotyssko", "estonsko", "venezuela", "rumunsko",
           "ukrajina", "malta", "maroko", "mexiko", "usa", "zahranicie", "ostatne krajiny")
KRAJE_SK = ("bratislavsky", "trnavsky", "trenciansky", "nitriansky", "zilinsky", "banskobystricky", "presovsky", "kosicky")
# 6. pád: „dom v Maďarsku“, „apartmán v Chorvátsku“; „v Chorvátskom Grobe“ ani „ulica Bulharská“ sa nechytia
_KRAJINY_V = ("chorvatsku", "madarsku", "rakusku", "bulharsku", "taliansku", "spanielsku", "cesku", "polsku", "grecku", "turecku", "egypte",
              "thajsku", "albansku", "ciernej hore", "slovinsku", "nemecku", "portugalsku", "dubaji", "rakuskych alpach")
# miesta, ktoré sa v slovenských inzerátoch bežne vyskytujú ako poloha zahraničnej nehnuteľnosti (celé slovo, nie „5 min od Rajky“);
# Alicante Gate / Resort je novostavba v Dunajskej Strede (Bazoš názov orezáva na 60 znakov → „Alicante Ga“)
_MIESTA = ("rajka", "hegyeshalom", "mosonmagyarovar", "bezenye", "dunakiliti", "dunasziget", "kittsee", "parndorf", "wolfsthal", "wolfsthale",
           "hainburg", "hainburgu", "nessebar", "nesebar", "bibione", "hurgada", "hurghada", "makarska", "torrevieja", "marbella", "marbelli",
           "tenerife", r"alicante(?! (?:ga|gat|gate|resort)\b)", "lignano", "caorle", "tulum", "sunny beach", "costa del sol", "costa blanca")
_MORE = re.compile(r"\b(pri mori|od mora|k moru|na more|na pobrezi mora)\b")
_RX_N = re.compile(r"\b(" + "|".join(k for k in KRAJINY if k not in ("cesko", "usa", "malta", "cierna hora", "litva", "mexiko")) + r")\b")
_RX_V = re.compile(r"\b(?:v|vo) (" + "|".join(_KRAJINY_V) + r")\b")
_RX_M = re.compile(r"\b(" + "|".join(_MIESTA) + r")\b")
_PRED_NIE = re.compile(r"\b(na|do|od|pri|smer|hranice?|hranic|s|k|ku|ulica|ul|ulici|praca v|ako|styl\w*|dizajn\w*)$")


def _cudzie_v_nazve(t: str) -> bool:
    """Krajina alebo cudzie miesto v názve ako POLOHA nehnuteľnosti (nie „výhľad na Rakúsko“, „5 min do Rakúska“, „práca v …“)."""
    for m in _RX_V.finditer(t):
        if not re.search(r"\b(praca|pracuj\w*)$", t[:m.start()].strip()):
            return True
    for rx in (_RX_N, _RX_M):
        for m in rx.finditer(t):
            pred = t[:m.start()].strip()
            if _PRED_NIE.search(pred) or (m.group(1) in ("rakusko", "madarsko") and re.search(r"\bvyhlad\w*", pred)):
                continue                              # „výhľad na Dunaj, Karpaty a Rakúsko“
            return True
    m = _MORE.search(t)
    return bool(m) and not re.search(r"\b(ako|akoby)$", t[:m.start()].strip())


def slovenska_obec(obec, u: dict | None = None) -> bool | None:
    """True = obec / časť obce / k.ú. zo zoznamu; False = nie je na Slovensku; None = nedá sa povedať
    (prázdne, „0“, kraj, ulica)."""
    u = u or nacitaj_uzemie()
    n = _t(obec)
    if not n or n.isdigit() or n == "slovensko":
        return None
    if n.endswith(" kraj"):                          # „Bratislavský kraj“ nevieme zaradiť, „Plzeňský kraj“ je zahraničie
        return None if n[:-5] in KRAJE_SK else False
    if n in KRAJINY:
        return False
    if re.search(r"[őűŐŰěřůŘŮĚ]", str(obec)):      # písmená, ktoré slovenčina nemá (Dunaszentmiklós ő, Břeclav ř)
        return False
    if n in u["obce"] or n in u["casti"] or n in u["okresy"] or n.startswith(("bratislava", "kosice", "okres ", "nove mesto n")):
        return True
    casti = [_t(x) for x in re.split(r"[-–/,(|]", str(obec)) if _t(x)]
    if len(casti) > 1 and any(c in u["obce"] or c in u["casti"] for c in casti + [" ".join(casti[:2]), " ".join(casti)]):
        return True                                   # „Pezinok - Grinava“, „Partizanske-velke-krstenany“
    if re.fullmatch(r"[a-z]+(ova|ska|cka)", n) and not _RX_M.search(n):
        return None                                   # názov ulice namiesto obce („Gagarinova“, „Ondrašovecká“) — nevieme zaradiť
    return False


def zahranicny(title, obec, okres, u: dict | None = None) -> bool:
    u = u or nacitaj_uzemie()
    so = slovenska_obec(obec, u)
    if so is False:
        return True
    if okres and not kanon_okres(okres, u) and _t(okres) not in (_t(obec), "slovensko"):
        return True                                   # okres Mosonmagyaróvári, Zahraničie, Španielsko, Trieste…
    return _cudzie_v_nazve(_t(title))


# ——————————————————————————— okres ———————————————————————————
def okresy_obce(obec, u: dict | None = None) -> tuple:
    """([okresy], či ide o samotnú obec). Zhoda na CELÝ názov obce, časti obce (k.ú.) alebo „Obec - časť“; nie podobnosť."""
    u = u or nacitaj_uzemie()
    n = _t(obec)
    if n in u["obce"]:
        return u["obce"][n], True
    o = kanon_okres(obec, u)                          # Bazoš dáva ako obec okresné mesto („Košice-okolie“, „Nové Mesto n.Váhom“)
    if o:
        return [o], True
    for mesto in ("bratislava", "kosice"):            # „Bratislava-Ružinov“, „Košice-Sever“
        if n.startswith(mesto + " "):
            return [u["okresy"][mesto]], True
    if n in u["casti_okresy"]:
        return u["casti_okresy"][n], False
    prva = [_t(x) for x in re.split(r"[-–/,(|]", str(obec or "")) if _t(x)]
    if len(prva) > 1:                                 # „Pezinok - Grinava“, „Partizanske-velke-krstenany“
        for c in (" ".join(prva[:2]), prva[0]):
            if c in u["obce"]:
                return u["obce"][c], False
    return [], False


def _portal_sedi(platny, xs, je_obec, obec, u) -> bool:
    """Okres z portálu platí, ak v ňom taká obec alebo aspoň časť obce je (Dobrá = obec pri Trebišove aj časť Trenčianskej Teplej)."""
    return bool(platny) and (not xs or platny in xs or not je_obec or platny in u["casti_okresy"].get(_t(obec), ()))


def urci(obec, okres, title=None, kraj=None, okres_kraj: dict | None = None, u: dict | None = None) -> tuple:
    """(okres v tvare appky | None, dôvod). okres = čo o okrese hovorí PORTÁL (nie mapová služba); kraj zúži rovnaké názvy obcí.
    Dôvod: zahranicie · portal (okres sedí) · obec (jediný okres obce) · nejasne (viac okresov alebo neznáma obec → prázdny)."""
    u = u or nacitaj_uzemie()
    if zahranicny(title, obec, okres, u):
        return ZAHRANICIE, "zahranicie"
    platny = kanon_okres(okres, u)
    xs, je_obec = okresy_obce(obec, u)
    if _portal_sedi(platny, xs, je_obec, obec, u):
        return platny, "portal"
    if kraj and okres_kraj and len(xs) > 1:
        k = _t(re.sub(r"\s*kraj$", "", str(kraj), flags=re.I))
        v_kraji = [o for o in xs if _t(okres_kraj.get(o) or "") == k]
        xs = v_kraji if len(v_kraji) == 1 else xs
    return (xs[0], "obec") if len(xs) == 1 else (None, "nejasne")


def oprav_okres(obec, okres, u: dict | None = None) -> str | None:
    """Okres v tvare appky pre slovenský inzerát; None = neznámy (napr. obec toho mena je vo viacerých okresoch)."""
    u = u or nacitaj_uzemie()
    platny = kanon_okres(okres, u)
    xs, je_obec = okresy_obce(obec, u)
    if _portal_sedi(platny, xs, je_obec, obec, u):
        return platny
    return xs[0] if len(xs) == 1 else None
