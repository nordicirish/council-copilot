"""Hides account amounts (cash, portfolio value, profit, order value) in Council text, and keeps stock prices.

Free text has no certain answer, so the rules lean towards hiding when an amount is tied to an account word:
* every euro amount (stocks here trade in dollars);
* an amount next to an account word, such as "NAV $250,000" or "$900 proceeds";
* the other half of a conversion, such as "$1,080 / €1,000";
* any amount of 10,000 or more that is not about a market or a company.
"""

from __future__ import annotations

import re
from typing import Any, List, Tuple

REDACTED = "[balance redacted]"
_CONTEXT_CHARS = 60
_PRICE_WORD_CHARS = 16  # how close a word such as "limit" must stand to mark the amount as a price
_LARGE = 10_000

_NUMBER = r"\d+(?:,\d+)*(?:\.\d+)?"
_RANGE_END = r"(?:[-–]" + _NUMBER + r"(?![\d%]))?"  # "$5,000-6,000"
_SUFFIX = r"(?P<{0}>\s?(?:[kKmMbB]|bn|mn)\b|\s(?:thousand|million|billion)\b)?"
_MARKUP = r"[\s`*_~]{0,4}"  # "$**5,000**"
_START = r"(?:(?<![A-Za-z])|(?<=\\n)|(?<=\\t))"  # a word start, also after an escaped line break in stored JSON
_MONEY_RE = re.compile(
    r"(?P<pre>€|\\u20ac|US\$|[$£]|(?<![A-Za-z/])(?:EUR|USD)\b)" + _MARKUP + r"[+-]?" + _MARKUP + "(?P<n1>" + _NUMBER + ")" + _RANGE_END
    + _SUFFIX.format("s1") + "(?:" + _MARKUP + r"(?:USD|EUR)\b(?!/|\s*\d))?"
    r"|(?<![\w,.$])(?P<n2>" + _NUMBER + ")" + _RANGE_END + _SUFFIX.format("s2") + _MARKUP
    + r"(?P<post>(?:EUR|USD|euros?|dollars)\b(?!/)|€(?!\s*\d))"
    # the unmarked side of a currency proof: (1000.00 * 1.0800) = $1,080.00
    r"|(?<![\w,.$])(?P<n3>" + _NUMBER + r")(?=\s*[*×]\s*\d\.\d{3,}\s*\)?\s*=)"
)

_STRONG = (r"NAV(?!\s*(?:/|per)\s*share)|net[\s_]asset[\s_]value|net[\s_]liq\w*|buying[\s_]power|dry[\s_]powder|P&L|PnL|unallocated"
           r"|(?:cash|account)[\s_]balance|(?:account|portfolio|equity)[\s_](?:value|size|equity)|uninvested|total[\s_](?:assets|value)"
           r"|net[\s_]worth|(?:un)?reali[sz]ed\s+P&L|position[\s_](?:value|size)|P/L|(?:un)?reali[sz]ed[\s_](?:profit|loss|gain)(?:s|es)?")
_WEAK = (r"cash(?![\s-]+(?:flow|dividend|burn|runway|raise|secured|offer|deal|tender|merger|consideration|per\s+share)\b)"
         r"|liquidity(?![\s-]+(?:pocket|sweep|zone|pool|grab|void|wall|gap|vacuum|level|shelf|cluster|hunt|trap|node))"
         r"|(?<!working )capital(?!\s+(?:expenditure|raise|gain|market|return))"
         r"|equity(?!\s+(?:offering|raise|research|analyst|line))"
         r"|balance|account|portfolio|holdings|exposure|funds|proceeds|notional|market[\s_]value|MV|deposit(?:s|ed)?|withdr[ae]w\w*")
_PROFIT = r"(?<!take[ _-])(?<!stop[ _-])(?:profit|loss|gain)s?"  # a "stop loss" is a price
_ACCOUNT_RE = re.compile(
    _START + "(?:(?P<strong>" + _STRONG + r")|(?P<level>(?=liquidity|exposure|holdings))?(?:" + _WEAK + r"|available(?=[\s`*:=(~]{0,6}$)|" + _PROFIT
    + r"(?=\s?(?:of|is|was)?[\s`*:=(~+-]{0,6}$)))(?![A-Za-z])",
    re.IGNORECASE)
_ACCOUNT_AFTER_RE = re.compile(
    r"[\s`*]{0,4}(?:[/|]\s*\d[\d.]*%\s+)?(?:(?:in|of|as|is|total|gross|net|free|available|spare|settled|idle|remaining|est\.?|estimated|our|the|my|your)\s+){0,4}"
    r"(?:" + _STRONG + "|" + _WEAK + r"|(?:free|available|idle|to\s+invest)(?!\s+cash\s+flow)|(?:profit|loss|gain)(?!\s+(?:target|taking|order|per)))(?![A-Za-z])", re.IGNORECASE)
_BARE_RE = re.compile(
    _START + r"(?<!of[\s_])(?:(?P<key>(?:cash|nav|equity|balance|value|pnl|proceeds)(?:_[a-z]+){0,3}_(?:usd|eur)[\"']?\s?[:=]\s?[\"']?[+-]?)"
    r"|(?:" + _STRONG + r"|cash|balance|equity)(?:[\s_](?:balance|value|usd|eur)){0,2}(?:\s?\([^()\n]{0,20}\))?(?!\s*[*×]\s)[\s\"'`*|(:=~]{0,8}(?:(?:is|of|at)\s)?[\s`*~(]{0,4})"
    r"(?P<n>(?(key)" + _NUMBER + r"|(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?!20\d\d\b(?!\.))\d{4,}(?:\.\d+)?|\d+\.\d\d|" + _NUMBER + r"(?=\s?[kK]\b))))"
    r"(?:\s?[kK]\b)?(?![\d%]|[-.:,]\d|\s?(?:%|sh|x\b|[mMbB]\b))", re.IGNORECASE)

# A stock price follows one of these, whatever account word stands further back.
_PRICE_RE = re.compile(
    r"(?<![A-Za-z])(?:limit|stop|target|entry|spot|vwap|hod|lod|open|close[ds]?|support|resistance|sweep|price[ds]?|strike|wall|flip"
    r"|trigger|testing|watchlisted|loses|lost|clears|breaks|holds|sma|ema|buy|sell|trim|trades?|trading|invalidation|pullback|breakout|reclaim(?:s|ed)?|exit"
    r"|front[\s-]?run|session\s+(?:high|low)|shares?\s+at)(?![A-Za-z])|@", re.IGNORECASE)
# ... but not here: "cash after the trim: $5,000", "NAV at close $9,400", "cash target $5,000".
_EVENT_RE = re.compile(
    r"(?<![A-Za-z])(?:after|post|from|by|on|at|to|for|before|vs\.?)[\s-]+(?:(?:the|a|this|that|all)\s+)?(?:closed\s+|(?-i:[A-Z]{2,5})\s+(?=trim|sell|buy|trade))?"
    r"(?:trim|sell|buy|trades?|stop|close|open|entry|exit|target)(?![A-Za-z])|^[\s`*]*(?:target|limit)(?=[\s`*:=(~]*$)", re.IGNORECASE)
_CASH_AFTER_RE = re.compile(
    r"[\s`*]{1,4}(?:(?:in|of|est\.?|gross|net|free|available|idle|spare)\s+){0,2}"
    r"(?:proceeds|cash(?![\s-]+(?:flow|dividend|secured|offer|deal|tender|merger|consideration|per\s+share)))\b(?!\s*(?:of|is|[:=~])?\s*~?[$€])",
    re.IGNORECASE)
_STOCK_LEVEL_RE = re.compile(r"(?<![A-Za-z])([A-Z]{2,5})\s+(?:above|below|under|over|near|at)[\s`*~]*$")
_PER_SHARE_RE = re.compile(r"\s*(?:per|a|/)\s*sh(?:are)?\b", re.IGNORECASE)
_LEVEL_RE = re.compile(r"(?<![A-Za-z])(?:above|below|under|over|near|around|at|high|low|level|floor)(?![A-Za-z])", re.IGNORECASE)
_PRICE_AFTER_RE = re.compile(r"[\s`*]{0,4}(?:daily\s+|session\s+|gamma\s+)?(?:limit|stop|target|entry|vwap|hod|lod|support|resistance|strike|flip)\b", re.IGNORECASE)
_TICKER_BEFORE_RE = re.compile(r"(?<![A-Za-z])([A-Z]{2,5})[\s`*($~:]{0,6}(?:(?:at|now|near)\s+)?[\s`*~]{0,3}$")
_NOT_TICKERS = frozenset(
    "EUR USD NAV MV PNL CASH TOTAL IS AT OF TO FREE NOW SSOT VALUE FX LEFT GTC DAY IBKR NET GROSS SPARE OPEN CLOSE RTH ET YTD MTD QTD WTD EOD TODAY".split())
_MARKET_RE = re.compile(
    r"(?<![A-Za-z])(?:btc|bitcoin|eth|gold|nasdaq|dow|index|cap|float|gamma|gex|premium|options?|calls?|puts?|contracts?|volume|revenue|sales"
    r"|insiders?|ceo|cfo|cro|president|directors?|officers?|filing|block|shelf)(?![A-Za-z])", re.IGNORECASE)
# "1% of NAV" and "P&L +12%" already have their value, so a later amount is not theirs.
_SHARE_OF_RE = re.compile(r"%[\s`*]*(?:of\s+)?(?:the\s+|our\s+)?$")
_OWN_PERCENT_RE = re.compile(r"[\s`*(:]*[+-]?\d[\d.]*%")
_RANGE_RE = re.compile(r"[\s`*~]*(?:–|—|->|=>|→|-|/|to|or|and)[\s`*~]*", re.IGNORECASE)
# "sell 30 sh at $41.20 (est. $1,236 / …": the brackets hold another quantity, not the same one converted.
_ASIDE_RE = re.compile(r"[\s`*]*\([\s`*]*(?:~|≈|est|approx|about)", re.IGNORECASE)
_AT_RE = re.compile(r"(?<![A-Za-z])(?:at|above|below|towards?|near)[\s`*~]*$", re.IGNORECASE)
_BREAK_RE = re.compile(r"[;\n!?]|\\n|(?<!est)(?<!approx)(?<!vs)\.\s", re.IGNORECASE)
_LINK_RE = re.compile(
    r"(?:[\s`*_~|\\\"'/(=≈→>+)\[\]–—-]|[*×/]\s*\d\.\d{2,}"
    r"|(?<![A-Za-z])(?:est\.?|gross|net|total|approx\.?|about|vs\.?|reported|to|from|and|USD|EUR)(?![A-Za-z]))+")


def _belongs_to_account(before: str, size: float, millions: bool) -> bool:
    """Whether the amount that follows `before` is the value of an account word in it."""
    words = list(_ACCOUNT_RE.finditer(before))
    if not words:
        return False
    word = words[-1]
    gap = _EVENT_RE.sub(" ", before[word.end():])
    stock = _STOCK_LEVEL_RE.search(gap)
    if size < 1000 and stock and stock.group(1) not in _NOT_TICKERS:
        return False  # "use cash to add ACME below $41.20"
    if _BREAK_RE.search(gap) or _PRICE_RE.search(gap) or _ticker_before(gap):
        return False
    percent = _OWN_PERCENT_RE.match(gap)
    if (percent or _SHARE_OF_RE.search(before[:word.start()])) and re.search(r"[A-Za-z]", re.sub(r"\bto\b", "", gap[percent.end():] if percent else gap)):
        return False
    if millions:  # usually the company's own cash or capital
        return bool(word.group("strong")) and len(gap) <= 15
    return not (word.group("level") is not None and size < 1000 and _LEVEL_RE.search(gap))


def _ticker_before(text: str) -> bool:
    ticker = _TICKER_BEFORE_RE.search(text)
    return bool(ticker) and ticker.group(1) not in _NOT_TICKERS


def _amount(match: "re.Match[str]") -> Tuple[float, bool]:
    """(size, in millions or more). Used only to tell a price from an account amount, never shown or stored."""
    digits = match.group("n1") or match.group("n2") or match.group("n3")
    suffix = (match.group("s1") or match.group("s2") or "").strip().lower()
    return float(digits.replace(",", "")) * (1000 if suffix in ("k", "thousand") else 1), suffix[:1] in ("m", "b")


def redact_balances(text: Any) -> str:
    """`text` with account amounts replaced by a marker."""
    text = str(text or "")
    found = list(_MONEY_RE.finditer(text))
    hidden: List[bool] = []
    priced: List[bool] = []  # stands directly after a word that introduces a stock price
    euros: List[bool] = []
    for k, match in enumerate(found):
        start, end = match.span()
        before = text[max(found[k - 1].end() if k else 0, start - _CONTEXT_CHARS):start]
        after = text[end:end + _CONTEXT_CHARS]
        size, millions = _amount(match)
        euro = match.group("pre") in ("€", "\\u20ac", "EUR") or (match.group("post") or "").lower().startswith(("eur", "€"))
        account = _belongs_to_account(before, size, millions) and not _PER_SHARE_RE.match(after) and not (
            size < 1000 and _PRICE_AFTER_RE.match(after))
        is_price = size < _LARGE and not account and bool(
            _PRICE_RE.search(before[-_PRICE_WORD_CHARS:]) or _PRICE_AFTER_RE.match(after) or _ticker_before(before)
            or (k and priced[k - 1] and _RANGE_RE.fullmatch(before)))  # "limit $41.20–$41.60"
        if not millions and _CASH_AFTER_RE.match(after):  # "sell 30 sh for $1,236 proceeds"
            account, is_price = True, False
        priced.append(is_price)
        euros.append(euro)
        hide = euro or account or match.group("n3") is not None
        if not hide and not is_price and not millions:
            hide = bool(_ACCOUNT_AFTER_RE.match(after)) or (
                size >= _LARGE and not _MARKET_RE.search(before[-30:] + " " + after[:25]))
        hidden.append(hide)

    linked = [bool(_LINK_RE.fullmatch(text[a.end():b.start()])) for a, b in zip(found, found[1:])]
    for k, link in enumerate(linked):
        if link and hidden[k] and not priced[k] and not priced[k + 1]:
            hidden[k + 1] = True
    for k in range(len(linked) - 1, -1, -1):
        between = text[found[k].end():found[k + 1].start()]
        at_price = _AT_RE.search(text[max(0, found[k].start() - 12):found[k].start()])
        aside = (at_price or _ASIDE_RE.match(between)) if not euros[k + 1] else (at_price and _ASIDE_RE.match(between))
        if linked[k] and hidden[k + 1] and not priced[k] and not aside:
            hidden[k] = True

    spans = [match.span() for match, hide in zip(found, hidden) if hide]
    money = [match.span() for match in found]
    for match in _BARE_RE.finditer(text):
        span = match.span("n")
        if not any(a < span[1] and span[0] < b for a, b in money):
            spans.append(span)
    out, last = [], 0
    for start, end in sorted(spans):
        out += [text[last:start], REDACTED]
        last = end
    return "".join(out) + text[last:]
