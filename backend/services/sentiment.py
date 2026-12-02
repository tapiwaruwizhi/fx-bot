"""Currency-aware headline sentiment.

The old scorer counted bullish/bearish words in a headline without knowing
which currency they were about, so "Dollar falls as euro rallies" came out
neutral. This one attaches each sentiment word to the nearest currency
mentioned, so that headline scores USD -1 and EUR +1.

Rules:
  * "EUR/USD rises" counts for the base currency (EUR +1) and against the
    quote currency (USD -1).
  * Central banks map to their currency: "Fed cuts" is USD -1, "hawkish ECB"
    is EUR +1.
  * "Australian dollar", "Canadian dollar", "kiwi dollar" etc. are not
    mistaken for the US dollar.
  * A negation just before the word flips it ("fails to rally").

It is still keyword matching, so treat it as a rough gauge, not a signal:
sarcasm, forecasts and "priced in" moves all fool it. `aggregate()` weights
recent headlines more (half-life 6 hours).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Tuple

CURRENCIES = ("USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD")

# Longest phrases first so "australian dollar" wins over "dollar".
_PHRASES: List[Tuple[str, str]] = [
    ("new zealand dollar", "NZD"), ("australian dollar", "AUD"), ("canadian dollar", "CAD"),
    ("aussie dollar", "AUD"), ("kiwi dollar", "NZD"), ("us dollar", "USD"), ("u.s. dollar", "USD"),
    ("swiss franc", "CHF"), ("federal reserve", "USD"), ("bank of england", "GBP"),
    ("bank of japan", "JPY"), ("bank of canada", "CAD"), ("reserve bank of australia", "AUD"),
    ("reserve bank of new zealand", "NZD"), ("swiss national bank", "CHF"),
    ("european central bank", "EUR"),
]
_WORDS: Dict[str, str] = {
    "usd": "USD", "dollar": "USD", "greenback": "USD", "buck": "USD", "dxy": "USD", "fed": "USD", "fomc": "USD",
    "eur": "EUR", "euro": "EUR", "ecb": "EUR",
    "gbp": "GBP", "sterling": "GBP", "pound": "GBP", "cable": "GBP", "boe": "GBP",
    "jpy": "JPY", "yen": "JPY", "boj": "JPY",
    "aud": "AUD", "aussie": "AUD", "rba": "AUD",
    "cad": "CAD", "loonie": "CAD", "boc": "CAD",
    "chf": "CHF", "franc": "CHF", "swissie": "CHF", "snb": "CHF",
    "nzd": "NZD", "kiwi": "NZD", "rbnz": "NZD",
}

_BULL = """surge surges surged rally rallies rallied gain gains gained jump jumps jumped rise rises rose
rising climb climbs climbed strengthen strengthens strengthened boost boosts boosted soar soars soared
rebound rebounds rebounded recover recovers recovered firm firms firmer higher advance advances advanced
hawkish strong stronger hike hikes hiked bullish upbeat outperform outperforms""".split()
_BEAR = """fall falls fell falling drop drops dropped plunge plunges plunged decline declines declined
weaken weakens weakened slump slumps slumped tumble tumbles tumbled slide slides slid sink sinks sank
dip dips dipped lower retreat retreats retreated dovish weak weaker cut cuts bearish downbeat selloff
sell-off pressure pressured loses lost underperform underperforms crash crashes crashed""".split()
POLARITY: Dict[str, int] = {**{w: 1 for w in _BULL}, **{w: -1 for w in _BEAR}}
_NEGATIONS = {"not", "no", "never", "fails", "failed", "unable", "without", "despite", "halts", "pares", "erases"}

_PAIR = re.compile(r"\b(" + "|".join(CURRENCIES) + r")\s*/?\s*(" + "|".join(CURRENCIES) + r")\b", re.I)
_TOKEN = re.compile(r"[a-z][a-z.\-']*")
REACH = 5  # a sentiment word applies to a currency at most this many words away


def _mentions(text: str) -> Tuple[List[str], List[Tuple[int, str, int]]]:
    """Tokens, and (token index, currency, sign) for every currency mention."""
    t = text.lower()
    # Pairs: mark as one token "pair_eurusd"
    t = _PAIR.sub(lambda m: f" pair{m.group(1).lower()}{m.group(2).lower()} ", t)
    for phrase, cur in _PHRASES:
        t = t.replace(phrase, f" cur{cur.lower()} ")
    tokens = _TOKEN.findall(t)
    out: List[Tuple[int, str, int]] = []
    for i, tok in enumerate(tokens):
        tok = tok.strip(".'-")
        tokens[i] = tok
        if (tok.startswith("pair") and len(tok) == 10
                and tok[4:7].upper() in CURRENCIES and tok[7:10].upper() in CURRENCIES):
            out.append((i, tok[4:7].upper(), 1))
            out.append((i, tok[7:10].upper(), -1))
        elif tok.startswith("cur") and tok[3:].upper() in CURRENCIES:
            out.append((i, tok[3:].upper(), 1))
        elif tok in _WORDS:
            out.append((i, _WORDS[tok], 1))
    return tokens, out


def score_text(text: str) -> Dict[str, float]:
    """Sentiment per currency mentioned in one headline, each in [-1, 1]."""
    tokens, mentions = _mentions(text)
    if not mentions:
        return {}
    raw: Dict[str, int] = {}
    for j, tok in enumerate(tokens):
        pol = POLARITY.get(tok)
        if pol is None:
            continue
        if any(tokens[k] in _NEGATIONS for k in range(max(0, j - 2), j)):
            pol = -pol
        dist = min(abs(j - i) for i, _, _ in mentions)
        if dist > REACH:
            continue
        # nearest mention(s); a pair token yields both of its currencies
        nearest = [m for m in mentions if abs(j - m[0]) == dist]
        first_pos = nearest[0][0]
        for i, cur, sign in nearest:
            if i == first_pos:
                raw[cur] = raw.get(cur, 0) + pol * sign
    return {cur: float(max(-1, min(1, v))) for cur, v in raw.items() if v}


def aggregate(items: Iterable, now: Optional[datetime] = None, max_age_hours: float = 24,
              half_life_hours: float = 6) -> Dict[str, dict]:
    """Recency-weighted sentiment per currency from NewsItem-like objects
    (need .title, .published and .currencies). Returns
    {currency: {"score": -1..1, "headlines": n}}."""
    now = now or datetime.now(timezone.utc)
    num: Dict[str, float] = {}
    den: Dict[str, float] = {}
    count: Dict[str, int] = {}
    seen = set()
    for it in items:
        key = it.title.strip().lower()
        if key in seen or not it.currencies:  # same story syndicated by several feeds
            continue
        seen.add(key)
        age = (now - it.published).total_seconds() / 3600
        if age < -1 or age > max_age_hours:
            continue
        w = 0.5 ** (max(age, 0) / half_life_hours)
        for cur, s in it.currencies.items():
            num[cur] = num.get(cur, 0.0) + w * s
            den[cur] = den.get(cur, 0.0) + w
            count[cur] = count.get(cur, 0) + 1
    return {cur: {"score": round(num[cur] / den[cur], 3), "headlines": count[cur]}
            for cur in CURRENCIES if den.get(cur)}


def pair_bias(pair: str, by_currency: Dict[str, dict]) -> Tuple[float, int]:
    """(+ = news favours buying the pair, in [-1, 1]; headlines behind it)."""
    base, quote = by_currency.get(pair[:3]), by_currency.get(pair[3:])
    b, q = (base or {}).get("score", 0.0), (quote or {}).get("score", 0.0)
    n = (base or {}).get("headlines", 0) + (quote or {}).get("headlines", 0)
    return round((b - q) / 2, 3), n
