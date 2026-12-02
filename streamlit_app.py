"""
premarket_agent.py — Intraday Premarket Watchlist Agent (NSE)
=============================================================
Reads premarket-report screenshots (e.g. "STOCKS IN NEWS", F&O ban, GIFT Nifty,
FII/DII, ADR cards), parses them, scores every stock on news sentiment x
materiality x liquidity x market tone, and ranks a top-N intraday watchlist with
trade plans. After 09:30 IST it computes live Opening-Range + VWAP signals.

Research / paper-trading aid only. It never places orders.

Run:   streamlit run streamlit_app.py
CLI:   python streamlit_app.py shot1.jpg shot2.jpg ... [--news] [--offline]
       python streamlit_app.py --news          (top-20 news + watchlist from free sources only)
       python streamlit_app.py --whatsapp      (morning brief → WhatsApp; used by GitHub Actions)
       python streamlit_app.py --signals --whatsapp   (live OR/VWAP triggers → WhatsApp)
Cloud: push this folder to GitHub -> share.streamlit.io -> New app -> streamlit_app.py

Deps:  pip install streamlit yfinance pandas pytesseract pillow
       + Tesseract binary  (Ubuntu: sudo apt install tesseract-ocr ;
         Windows: UB-Mannheim installer, then set TESSERACT_CMD below or in env)
"""
from __future__ import annotations

import difflib
import io
import time
import math
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pandas as pd

IST = timezone(timedelta(hours=5, minutes=30))
IMG_SEP = "<<<NEXT_IMAGE>>>"
TESSERACT_CMD = os.environ.get("TESSERACT_CMD", "")  # e.g. C:\Program Files\Tesseract-OCR\tesseract.exe

# --------------------------------------------------------------------------- #
# 1. OCR
# --------------------------------------------------------------------------- #
def ocr_image(data: bytes) -> str:
    """OCR one screenshot. Upscales + grayscales for better accuracy."""
    import pytesseract
    from PIL import Image, ImageOps

    if TESSERACT_CMD:
        pytesseract.pytesseract.tesseract_cmd = TESSERACT_CMD
    elif os.name == "nt" and os.path.exists(r"C:\Program Files\Tesseract-OCR\tesseract.exe"):
        pytesseract.pytesseract.tesseract_cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    img = Image.open(io.BytesIO(data)).convert("L")
    if img.width < 1600:
        s = 1600 / img.width
        img = img.resize((int(img.width * s), int(img.height * s)))
    # these reports are light text on dark background -> invert for tesseract
    small = img.resize((50, 50))
    if sum(small.getpixel((x, y)) for x in range(50) for y in range(50)) / 2500 < 110:
        img = ImageOps.invert(img)
    return pytesseract.image_to_string(img, config="--psm 4")


# --------------------------------------------------------------------------- #
# 2. Parsing
# --------------------------------------------------------------------------- #
@dataclass
class NewsItem:
    company: str
    text: str
    derived: bool = False          # True if extracted as a counter-party (e.g. stake target)


@dataclass
class MarketCues:
    gift_nifty: float | None = None
    gift_chg_pct: float | None = None   # signed; set from Nifty prev close or manually
    gift_abs_pct: float | None = None   # unsigned, as OCR'd
    fii_net: float | None = None
    dii_net: float | None = None
    fno_ban: list[str] = field(default_factory=list)
    nasdaq_pct: float | None = None
    sp500_pct: float | None = None
    max_call_oi: float | None = None
    max_put_oi: float | None = None
    expiry_today: bool = False
    ipos: list[str] = field(default_factory=list)


SECTION_HEADERS = re.compile(
    r"(STOCKS IN NEWS|WORLD MARKETS|IPO UPDATES|INDIAN ADR|F&O CUES|FIIs? ?& ?DIIs?|"
    r"MAJOR GLOBAL EVENTS|STOCKS UNDER F&O BAN|IPO LISTING|IPO ALLOTMENT)",
    re.I,
)
ENTRY_START = re.compile(
    r"^\s*(?:[e•●·*¢©o]\s+)?([A-Z|][A-Za-z0-9&.'’\-|]*(?:\s+(?:[A-Z&(][A-Za-z0-9&.'’\-)]*|of|and|the|for|de|da)){0,6})\s*:\s+(.*)$"
)
NOT_COMPANY = {"nifty options", "nifty", "note", "source", "disclaimer", "ipo name"}
OCR_FIX = {"|SW": "JSW", "|TC": "ITC", "|RCTC": "IRCTC", "|DFC": "IDFC", "|CICI": "ICICI"}


def _clean_company(name: str) -> str:
    for bad, good in OCR_FIX.items():
        if name.startswith(bad):
            name = good + name[len(bad):]
    return re.sub(r"\s+", " ", name.replace("|", "I")).strip(" .-")


def parse_news(text: str) -> list[NewsItem]:
    """Extract 'Company: headline' bullets from every STOCKS IN NEWS block."""
    items: list[NewsItem] = []
    in_news, cur = False, None
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        hdr = SECTION_HEADERS.search(line)
        if hdr:
            if cur:
                items.append(cur)
                cur = None
            in_news = hdr.group(1).upper() == "STOCKS IN NEWS"
            continue
        if not in_news:
            continue
        if line == IMG_SEP or re.search(r"Join Stocks|Link in bio|minutes ago|See translation|"
                                        r"Tradelogbook|^S\W?[WwUu]\W?[IiLl1|]\W?P\W?E", line, re.I):
            if cur:
                items.append(cur)
                cur = None
            in_news = False
            continue
        m = ENTRY_START.match(line)
        if m and m.group(1).lower() not in NOT_COMPANY and len(m.group(1)) <= 60:
            if cur:
                items.append(cur)
            cur = NewsItem(_clean_company(m.group(1)), m.group(2).strip())
        elif cur:
            cur.text += " " + line
    if cur:
        items.append(cur)

    # derived counter-parties: "Acquires X shares of <Target> for Rs ..."
    extra = []
    for it in items:
        t = re.search(r"shares of ([A-Z][A-Za-z&.' ]{2,50}?) (?:for|from|at)\b", it.text)
        if t and re.search(r"acquir|buy|purchas|stake rises", it.text, re.I):
            amt = deal_value_cr(it.text)
            extra.append(NewsItem(t.group(1).strip(),
                                  f"Promoter/parent {it.company} buys stake"
                                  + (f" worth Rs {amt:g} crore" if amt else ""), derived=True))
    # de-dup by company
    seen, out = set(), []
    for it in items + extra:
        k = it.company.lower()
        if k not in seen:
            seen.add(k)
            out.append(it)
    return out


def _num(s: str) -> float | None:
    try:
        return float(s.replace(",", ""))
    except (ValueError, AttributeError):
        return None


def parse_cues(text: str, today: datetime | None = None) -> MarketCues:
    c = MarketCues()
    T = text
    # FII / DII (OCR reads ₹ as %, €, ¢ ... so allow junk between label and number)
    for lab, attr in (("F", "fii_net"), ("D", "dii_net")):
        m = re.search(r"^\s*" + lab + r"[Il1|i]{1,3}[lsS]{0,2}\b[^\d+\-\n]{0,6}([+\-]\s?[\d,]+\.?\d*)\s*cr",
                      T, re.M)
        if m:
            setattr(c, attr, _num(m.group(1).replace(" ", "")))
    # US markets
    for key, attr in (("Nasdaq", "nasdaq_pct"), ("S&P ?500", "sp500_pct")):
        m = re.search(key + r"[^\n]*?([+\-]\d+\.\d+)%", T, re.I)
        if m:
            setattr(c, attr, float(m.group(1)))
    # GIFT Nifty: first 5-digit level ~ 15k-40k on the Asian-markets line
    m = re.search(r"(?:Gift\s*Nifty|NIKKEI|ASIAN MARKETS)[\s\S]{0,120}?\b(\d{2},\d{3}\.\d{2})", T, re.I)
    if m:
        v = _num(m.group(1))
        if v and 15000 < v < 40000:
            c.gift_nifty = v
            # point change & % (sign is colour-coded in the image -> unknown here)
            m2 = re.search(re.escape(m.group(1)) + r"[\s\S]{0,80}?\n\s*([\d.]+)\s+([\d.]+)%", T)
            if m2:
                c.gift_abs_pct = float(m2.group(2))  # magnitude only; sign is colour-coded
    # F&O cues
    m = re.search(r"Maximum\s+Call\s+Open\s+Interest\s+at\s+([\d,]+)", T, re.I)
    c.max_call_oi = _num(m.group(1)) if m else None
    m = re.search(r"Maximum\s+Put\s+Open\s+Interest\s+at\s+([\d,]+)", T, re.I)
    c.max_put_oi = _num(m.group(1)) if m else None
    today = today or datetime.now(IST)
    m = re.search(r"\((\w{3})\.? ?(\d{1,2}) expiry\)", T)
    if m:
        try:
            d = datetime.strptime(f"{m.group(2)} {m.group(1)} {today.year}", "%d %b %Y")
            c.expiry_today = d.date() == today.date()
        except ValueError:
            pass
    # F&O ban list: ALL-CAPS tokens after the header
    m = re.search(r"F&O BAN([\s\S]{0,400})", T, re.I)
    if m:
        block = m.group(1)
        block = block.split(IMG_SEP)[0]
        toks = re.findall(r"^\s*(?:[e•●·*¢©o]\s+|\W{0,3})([A-Z][A-Z0-9&\-]{2,15})\W{0,2}$", block, re.M)
        nse = load_nse_list()
        valid = set(nse.SYMBOL) if nse is not None else None
        c.fno_ban = [w for w in toks
                     if (valid is None or w in valid)
                     and not difflib.get_close_matches(w, ["SWIPE", "IPO", "GMP"], cutoff=0.6)]
    # IPOs
    c.ipos = sorted(set(re.findall(r"([A-Z][a-z]+\s?[A-Z][a-z]+)\s?IPO", T)))
    return c


# --------------------------------------------------------------------------- #
# 3. News scoring (rule lexicon — transparent and tweakable)
# --------------------------------------------------------------------------- #
# (pattern, score, tag). Positive = bullish. "two_way" tags flag event volatility.
RULES: list[tuple[str, float, str]] = [
    (r"\b(bags|wins|secures|secured|receives|bagged)\b.*\border", 2.0, "order win"),
    (r"promoter.*\b(infuse|buy|bought|acquire|increase)", 1.5, "promoter buying"),
    (r"Promoter/parent .* buys stake", 2.0, "parent raises stake"),
    (r"acquires .*shares of", -0.3, "cash outflow for acquirer"),
    (r"\bstake rises\b", 0.3, "stake up"),
    (r"buyback", 0.6, "buyback"),
    (r"\b(power|wind|solar).*(agreement|ppa)|captive", 1.0, "power-cost saving"),
    (r"\b(launches|inaugurates|opens)\b", 0.5, "expansion"),
    (r"showroom count|store count|stores", 0.3, "retail expansion"),
    (r"\bmerger\b.*effective|scheme of arrangement.*effective", 0.3, "restructuring done"),
    (r"\bcertification|rating\b", 0.2, "ESG/cert"),
    (r"no (inventory )?loss|no (material|financial) impact", 0.6, "relief clarification"),
    (r"\bclarifies\b", 0.1, "clarification"),
    (r"\b(sell|sale|divest)\w*\b.*\bbusiness\b", 1.0, "two_way:asset sale"),
    (r"promoters?.*\b(sell|sold|offload|pledge)", -2.0, "promoter selling"),
    (r"\b(defers?|deferred|delay\w*|postpone\w*)\b", -1.5, "project delay"),
    (r"pending approvals", -0.3, "approval risk"),
    (r"\bstrike\b", -0.5, "strike"),
    (r"\bterminat\w+", -0.5, "two_way:termination"),
    (r"\b(penalty|raid|fraud|probe|default|fire at|insolvency|ED searches?)\b", -2.0, "red flag"),
    (r"\b(CEO|MD|managing director|CFO|chairman|auditors?)\b.{0,50}\bresign|resign\w*.{0,50}\b(CEO|MD|managing director|CFO|chairman|auditors?)\b", -1.5, "top-level exit"),
    (r"\bresign\w*", -0.4, "board change"),
    (r"\b(sales|wholesales|volumes?|dispatches|deliveries|registrations)\b.{0,30}\b(rises?|grows?|jumps?|surges?|climbs?|up \d)", 1.0, "sales growth"),
    (r"\b(sales|wholesales|volumes?|dispatches|deliveries|registrations)\b.{0,30}\b(falls?|declines?|drops?|slumps?|dips?|down \d)", -1.0, "sales decline"),
    (r"burglary|theft", -0.3, "incident"),
    (r"allot\w*.*\bNCDs?\b|\bNCDs?\b.*private placement", 0.0, "debt raise (neutral)"),
    (r"term loan|loan to its", -0.1, "debt raise"),
    (r"allot\w*.*(warrant|preferential)|warrant conversion", 0.4, "equity infusion"),
    (r"board approves allotment", 0.2, "equity allotment"),
    (r"\bbid\b|awaiting", 0.2, "two_way:pending bid"),
    # results / brokerage / regulatory (used by the news radar too)
    (r"(profit|pat|net income|earnings|ebitda|revenue)\b.{0,40}\b(jumps?|surges?|soars?|rises?|climbs?|beats?|doubles?|up \d)", 1.5, "strong results"),
    (r"(profit|pat|net income|earnings|ebitda|revenue)\b.{0,40}\b(falls?|drops?|slumps?|declines?|plunges?|misses|down \d)", -1.5, "weak results"),
    (r"\b(net )?loss\b.{0,30}\b(widens?|swells?)", -1.5, "loss widens"),
    (r"\bupgrades?\b|raises? target|target price (raised|hiked)|initiates? .*\bbuy\b", 1.0, "broker upgrade"),
    (r"\bdowngrades?\b|cuts? target|target price (cut|lowered)|\bsell rating", -1.0, "broker downgrade"),
    (r"block deal|bulk deal|stake sale|\bOFS\b", 0.0, "two_way:block/stake deal"),
    (r"\bQIP\b|rights issue|fund ?rais", -0.3, "equity dilution"),
    (r"\b(dividend|bonus issue|stock split)\b", 0.5, "shareholder payout"),
    (r"USFDA.{0,40}(approval|nod|clears?)|(approval|nod).{0,20}USFDA", 1.0, "USFDA approval"),
    (r"warning letter|form 483|import alert|observations", -1.5, "USFDA/regulatory flag"),
    (r"tax demand|show.cause|gst notice|income tax notice", -0.8, "tax notice"),
    (r"\b(shutdown|accident|explosion|blaze)\b", -1.0, "operational disruption"),
    (r"\b(contract|deal) worth|\bLoA\b|letter of award", 1.5, "contract win"),
    (r"\b(acquisition|acquires|to acquire)\b", 0.0, "two_way:M&A"),
    (r"52.week high|record high|all.time high", 0.5, "momentum high"),
    (r"52.week low|hits? lower circuit|crash(es)?", -0.5, "momentum low"),
]

# Macro / sector rules: (pattern, score, tag, affected sectors)
MACRO_RULES: list[tuple[str, float, str, str]] = [
    (r"\b(repo rate|RBI|MPC)\b.{0,40}\b(cuts?|reduc\w*|lowers?)\b|\b(cuts?|reduc\w*)\b.{0,20}\brepo", 1.5, "RBI rate cut", "Banks, NBFCs, Auto, Realty"),
    (r"\b(repo rate|RBI|MPC)\b.{0,40}\b(hikes?|rais\w*|increas\w*)\b", -1.5, "RBI rate hike", "Banks, NBFCs, Auto, Realty"),
    (r"repo rate.{0,30}(unchanged|status quo|holds?|pause)", 0.2, "RBI on hold", "Banks, NBFCs"),
    (r"(crude|brent|oil prices?).{0,30}(jumps?|surges?|spikes?|rises?|climbs?|soars?)", -1.0, "crude up", "OMCs, Paints, Aviation, Tyres"),
    (r"(crude|brent|oil prices?).{0,30}(falls?|slips?|drops?|slumps?|eases?|tumbles?)", 1.0, "crude down", "OMCs, Paints, Aviation, Tyres"),
    (r"rupee.{0,30}(falls?|slumps?|weakens?|record low|depreciat)", -0.8, "rupee weak", "Importers (+IT, Pharma exporters)"),
    (r"rupee.{0,30}(gains?|rises?|strengthens?|appreciat)", 0.6, "rupee strong", "Importers"),
    (r"\bF(II|PI)s?\b.{0,40}(buy|bought|inflow|net buyers?|pump)", 0.8, "FII buying", "Large caps, Banks"),
    (r"\bF(II|PI)s?\b.{0,40}(sell|sold|outflow|net sellers?|pull out|dump)", -0.8, "FII selling", "Large caps, Banks"),
    (r"inflation.{0,30}(eases?|cools?|softens?|falls?|lowest)", 0.8, "inflation easing", "Rate-sensitives, FMCG"),
    (r"inflation.{0,30}(rises?|accelerat|jumps?|highest|spikes?)", -0.8, "inflation rising", "Rate-sensitives, FMCG"),
    (r"\bfed\b.{0,40}(cut|dovish|eas)", 0.8, "Fed dovish", "IT, Metals, Broad market"),
    (r"\bfed\b.{0,40}(hike|hawkish|tighten)", -0.8, "Fed hawkish", "IT, Metals, Broad market"),
    (r"\bGDP\b.{0,40}(beats?|grows?|accelerat|expands?|faster)", 0.8, "GDP strong", "Broad market"),
    (r"\bGDP\b.{0,40}(slows?|misses|contracts?|slowest|decelerat)", -0.8, "GDP weak", "Broad market"),
    (r"\btariffs?\b|sanctions?|trade war", -1.0, "tariff / sanctions risk", "Exporters, Metals, Auto parts"),
    (r"\bGST\b.{0,30}(cut|rationalis|lower|reduc)", 1.0, "GST cut", "Consumption, Auto"),
    (r"\bPMI\b.{0,40}(rises?|expands?|beats?|high)", 0.5, "PMI strong", "Manufacturing, Capital goods"),
    (r"\bPMI\b.{0,40}(falls?|contracts?|slows?|low)", -0.5, "PMI weak", "Manufacturing, Capital goods"),
    (r"monsoon.{0,40}(deficient|below.normal|weak|delay)", -0.8, "weak monsoon", "FMCG, Agri, Tractors"),
    (r"monsoon.{0,40}(above.normal|normal|good|surplus)", 0.6, "good monsoon", "FMCG, Agri, Tractors"),
    (r"\b(SEBI|RBI)\b.{0,40}(bans?|penal|restrict|curbs?|tightens?)", -1.0, "regulatory curb", "Affected financials"),
    (r"\b(war|missile|attack|conflict|geopolitic)", -1.0, "geopolitical risk", "Broad market, OMCs"),
    (r"\bstrike\b", -0.3, "strike", "Affected sector"),
    (r"\bPLI\b|capex push|infrastructure spending|budget allocation", 0.8, "policy support", "Capital goods, Infra"),
    (r"gift nifty.{0,30}(up|higher|positive|gains?)|nifty.{0,20}(rall|gains?|jumps?|record)", 0.5, "positive open cue", "Broad market"),
    (r"gift nifty.{0,30}(down|lower|negative|falls?)|nifty.{0,20}(falls?|slumps?|tumbles?|crash)", -0.5, "negative open cue", "Broad market"),
]


def score_news(text: str) -> tuple[float, list[str], bool]:
    s, tags, two_way = 0.0, [], False
    for pat, w, tag in RULES:
        if re.search(pat, text, re.I):
            s += w
            if tag.startswith("two_way:"):
                two_way, tag = True, tag[8:]
            tags.append(tag)
    # relief clarification neutralises the incident
    if "relief clarification" in tags and "incident" in tags:
        s += 0.3
    return round(s, 2), tags, two_way


def deal_value_cr(text: str) -> float | None:
    """Largest INR/USD amount mentioned, in ₹ crore."""
    vals = []
    for m in re.finditer(r"Rs\.?\s?([\d,]+\.?\d*)\s*(crore|cr|lakh)", text, re.I):
        v = _num(m.group(1)) or 0
        vals.append(v / 100 if m.group(2).lower() == "lakh" else v)
    for m in re.finditer(r"\$\s?([\d,]+\.?\d*)\s*(million|mn|billion|bn)", text, re.I):
        v = _num(m.group(1)) or 0
        usd = v * (1000 if m.group(2).lower() in ("billion", "bn") else 1)
        vals.append(usd * 1e6 * 88 / 1e7)  # approx USDINR 88
    return max(vals) if vals else None


# --------------------------------------------------------------------------- #
# 4. Symbol mapping
# --------------------------------------------------------------------------- #
ALIASES = {
    "acevector": "ACEVECTOR", "hd fire protect": "HDFIRE", "ethos": "ETHOSLTD", "ncc": "NCC",
    "l&t finance": "LTF", "gujarat alkalies & chemicals": "GUJALKALI", "gujarat alkalies": "GUJALKALI",
    "united polyfab gujarat": "UNITEDPOLY", "senco gold": "SENCO", "zee entertainment": "ZEEL",
    "narayana hrudayalaya": "NH", "jindal stainless": "JSL", "aditya vision": "AVL",
    "grasim industries": "GRASIM", "aditya birla capital": "ABCAPITAL", "fiem industries": "FIEMIND",
    "rategain travel technologies": "RATEGAIN", "jsw infrastructure": "JSWINFRA",
    "kansai nerolac paints": "KANSAINER", "puravankara": "PURVA", "cantabil retail": "CANTABIL",
    "delta corp": "DELTACORP", "crescentis capital": "", "bank of baroda": "BANKBARODA",
    "motilal oswal financial services": "MOTILALOFS", "ugro capital": "UGROCAP",
    "reliance industries": "RELIANCE", "infosys": "INFY",
    "hdfc bank": "HDFCBANK", "icici bank": "ICICIBANK", "state bank of india": "SBIN",
    "sbi": "SBIN", "larsen & toubro": "LT", "l&t": "LT", "wipro": "WIPRO", "tcs": "TCS",
    "bharti airtel": "BHARTIARTL", "adani enterprises": "ADANIENT", "dr reddy's lab": "DRREDDY",
    "ril": "RELIANCE", "reliance": "RELIANCE", "airtel": "BHARTIARTL", "maruti": "MARUTI",
    "maruti suzuki": "MARUTI", "hul": "HINDUNILVR", "hindustan unilever": "HINDUNILVR", "itc": "ITC",
    "m&m": "M&M", "mahindra & mahindra": "M&M", "kotak mahindra bank": "KOTAKBANK", "kotak bank": "KOTAKBANK",
    "axis bank": "AXISBANK", "bajaj finance": "BAJFINANCE", "sun pharma": "SUNPHARMA", "hcltech": "HCLTECH",
    "hcl tech": "HCLTECH", "tech mahindra": "TECHM", "asian paints": "ASIANPAINT", "titan": "TITAN",
    "ultratech": "ULTRACEMCO", "ultratech cement": "ULTRACEMCO", "ntpc": "NTPC", "ongc": "ONGC",
    "coal india": "COALINDIA", "tata steel": "TATASTEEL", "jsw steel": "JSWSTEEL", "hindalco": "HINDALCO",
    "adani ports": "ADANIPORTS", "power grid": "POWERGRID", "nestle india": "NESTLEIND", "cipla": "CIPLA",
    "zomato": "ETERNAL", "eternal": "ETERNAL", "paytm": "PAYTM", "nykaa": "NYKAA", "lic": "LICI",
    "indusind bank": "INDUSINDBK", "yes bank": "YESBANK", "vedanta": "VEDL", "bel": "BEL",
    "bharat electronics": "BEL", "hal": "HAL", "hindustan aeronautics": "HAL", "irfc": "IRFC",
    "tata power": "TATAPOWER", "bpcl": "BPCL", "hpcl": "HINDPETRO", "ioc": "IOC", "indian oil": "IOC",
    "dmart": "DMART", "avenue supermarts": "DMART", "trent": "TRENT", "eicher motors": "EICHERMOT",
    "hero motocorp": "HEROMOTOCO", "bajaj auto": "BAJAJ-AUTO", "tvs motor": "TVSMOTOR", "ltimindtree": "LTIM",
}
_NSE_LIST: pd.DataFrame | None = None


def load_nse_list() -> pd.DataFrame | None:
    """NSE equity master (symbol, name). Cached to disk; works offline after first fetch."""
    global _NSE_LIST
    if _NSE_LIST is not None:
        return _NSE_LIST
    import tempfile
    cache = os.path.join(tempfile.gettempdir(), "premarket_agent_EQUITY_L.csv")
    try:
        if not os.path.exists(cache) or (datetime.now().timestamp() - os.path.getmtime(cache)) > 7 * 86400:
            import urllib.request
            req = urllib.request.Request(
                "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
                headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=10) as r, open(cache, "wb") as f:
                f.write(r.read())
        df = pd.read_csv(cache)
        df.columns = [c.strip() for c in df.columns]
        _NSE_LIST = df[["SYMBOL", "NAME OF COMPANY"]].rename(columns={"NAME OF COMPANY": "NAME"})
    except Exception:
        _NSE_LIST = None
    return _NSE_LIST


def _norm(s: str) -> str:
    s = s.lower().replace("’", "'")
    s = re.sub(r"\b(limited|ltd|india|the|co|company|corporation|corp)\b\.?", " ", s)
    return re.sub(r"[^a-z0-9& ]", " ", re.sub(r"\s+", " ", s)).strip()


def map_symbol(company: str) -> str:
    k = company.lower().strip()
    if k in ALIASES:
        return ALIASES[k]
    nse = load_nse_list()
    if nse is not None:
        names = {_norm(n): s for n, s in zip(nse["NAME"], nse["SYMBOL"])}
        tgt = _norm(company)
        for n, s in names.items():          # prefix match first
            if n.startswith(tgt) and len(tgt) >= 4:
                return s
        best = difflib.get_close_matches(tgt, list(names), n=1, cutoff=0.72)
        if best:
            return names[best[0]]
    return re.sub(r"[^A-Z0-9]", "", company.upper())[:10]  # last-resort guess (edit in UI)


# --------------------------------------------------------------------------- #
# 5. Market data (yfinance — free, ~15 min delayed intraday)
# --------------------------------------------------------------------------- #
def _history(ticker: str, **kw) -> pd.DataFrame:
    """yfinance history with 2 retries (shared cloud IPs get rate-limited)."""
    import time
    import yfinance as yf
    for i in range(3):
        try:
            h = yf.Ticker(ticker).history(**kw)
            if not h.empty:
                return h
        except Exception:
            pass
        time.sleep(1.5 * (i + 1))
    return pd.DataFrame()


def fetch_daily(symbol: str) -> dict:
    """Prev-day OHLC, ATR14, 20d avg traded value (₹ cr), market cap (₹ cr)."""
    import yfinance as yf
    out = {"symbol": symbol}
    if not symbol:
        return out
    try:
        t = yf.Ticker(symbol + ".NS")
        h = _history(symbol + ".NS", period="2mo", interval="1d", auto_adjust=False)
        if h.empty:
            return out
        h = h.dropna()
        today = datetime.now(IST).date()
        if h.index[-1].date() == today:      # during market hours, drop today's partial bar
            h = h.iloc[:-1]
        last = h.iloc[-1]
        tr = pd.concat([h.High - h.Low, (h.High - h.Close.shift()).abs(),
                        (h.Low - h.Close.shift()).abs()], axis=1).max(axis=1)
        out.update(
            prev_close=round(last.Close, 2), prev_high=round(last.High, 2), prev_low=round(last.Low, 2),
            atr=round(tr.tail(14).mean(), 2),
            atr_pct=round(tr.tail(14).mean() / last.Close * 100, 2),
            avg_value_cr=round((h.Close * h.Volume).tail(20).mean() / 1e7, 1),
            ret_5d=round((last.Close / h.Close.iloc[-6] - 1) * 100, 2) if len(h) > 6 else None,
        )
        try:
            mc = t.fast_info.get("marketCap")
            out["mcap_cr"] = round(mc / 1e7, 0) if mc else None
        except Exception:
            out["mcap_cr"] = None
    except Exception as e:
        out["error"] = str(e)[:80]
    return out


def fetch_index_context() -> dict:
    """Nifty prev close (to sign GIFT Nifty) and US ADR moves of Indian heavyweights."""
    import yfinance as yf
    ctx = {}
    try:
        n = _history("^NSEI", period="5d")
        today = datetime.now(IST).date()
        if n.index[-1].date() == today:
            n = n.iloc[:-1]
        ctx["nifty_prev_close"] = float(n.Close.iloc[-1])
    except Exception:
        pass
    adrs = {"INFY": "IT", "WIT": "IT", "IBN": "BANK", "HDB": "BANK", "RDY": "PHARMA"}
    moves = {}
    for a, sec in adrs.items():
        try:
            h = _history(a, period="5d")
            moves[a] = (sec, round((h.Close.iloc[-1] / h.Close.iloc[-2] - 1) * 100, 2))
        except Exception:
            pass
    ctx["adr"] = moves
    for sym, key in (("^IXIC", "nasdaq_pct"), ("^GSPC", "sp500_pct")):
        try:
            h = _history(sym, period="5d")
            ctx[key] = round((h.Close.iloc[-1] / h.Close.iloc[-2] - 1) * 100, 2)
        except Exception:
            pass
    ctx.update(fetch_fii_dii())
    return ctx


def fetch_fii_dii() -> dict:
    """Previous session's FII/DII cash-market net (₹ cr) from NSE's public API."""
    try:
        import requests
        s = requests.Session()
        _http_get("https://www.nseindia.com/reports/fii-dii", session=s)
        rows = _http_get("https://www.nseindia.com/api/fiidiiTradeReact", session=s,
                         headers={"Referer": "https://www.nseindia.com/", "Accept": "application/json"}).json()
        out = {}
        for r in rows:
            cat = str(r.get("category", "")).upper()
            val = _num(str(r.get("netValue", "")))
            if val is None:
                continue
            if "FII" in cat or "FPI" in cat:
                out["fii_net"], out["fii_date"] = val, r.get("date")
            elif "DII" in cat:
                out["dii_net"] = val
        return out
    except Exception:
        return {}


def fetch_intraday(symbol: str) -> pd.DataFrame:
    import yfinance as yf
    try:
        d = _history(symbol + ".NS", period="1d", interval="5m")
        return d.tz_convert(IST) if not d.empty else d
    except Exception:
        return pd.DataFrame()


# --------------------------------------------------------------------------- #
# 6. Ranking + trade plans
# --------------------------------------------------------------------------- #
SECTOR_HINTS = {
    "BANK": r"bank|finance|financial|capital|ncd", "IT": r"infosys|wipro|tech|software|infotech",
    "PHARMA": r"pharma|lab|hrudayalaya|health",
}


def market_tone(c: MarketCues, ctx: dict) -> tuple[float, list[str]]:
    """-1 (risk-off) .. +1 (risk-on) + human-readable notes."""
    t, notes = 0.0, []
    if c.gift_chg_pct is None and c.gift_nifty and ctx.get("nifty_prev_close"):
        g = (c.gift_nifty / ctx["nifty_prev_close"] - 1) * 100
        c.gift_chg_pct = round(g, 2)
    if c.gift_chg_pct is not None:
        t += max(-0.5, min(0.5, c.gift_chg_pct / 0.6))
        notes.append(f"GIFT Nifty {c.gift_chg_pct:+.2f}%")
    elif c.gift_abs_pct is not None:
        notes.append(f"GIFT Nifty ±{c.gift_abs_pct:.2f}% (sign unknown — set it in sidebar)")
    if c.fii_net is not None:
        t += max(-0.3, min(0.3, c.fii_net / 10000))
        notes.append(f"FII net ₹{c.fii_net:+,.0f} cr")
    if c.nasdaq_pct is not None:
        t += max(-0.2, min(0.2, c.nasdaq_pct / 5))
        notes.append(f"Nasdaq {c.nasdaq_pct:+.2f}%")
    if c.expiry_today:
        notes.append("⚠ Weekly expiry today — expect whipsaws")
    if c.max_call_oi and c.max_put_oi:
        notes.append(f"OI range {c.max_put_oi:,.0f} (PE) – {c.max_call_oi:,.0f} (CE)")
    return round(max(-1, min(1, t)), 2), notes


def rank(news: list[NewsItem], cues: MarketCues, ctx: dict, data: dict[str, dict],
         symbols: dict[str, str], min_value_cr: float = 15.0, top_n: int = 5) -> pd.DataFrame:
    tone, _ = market_tone(cues, ctx)
    sector_adr = {}
    for _, (sec, mv) in ctx.get("adr", {}).items():
        sector_adr.setdefault(sec, []).append(mv)
    rows = []
    for it in news:
        sym = symbols.get(it.company, "")
        s, tags, two_way = score_news(it.text)
        d = data.get(sym, {})
        deal = deal_value_cr(it.text)
        mcap = d.get("mcap_cr")
        if deal is None and d.get("prev_close"):       # "12.3 lakh shares" -> ₹ value
            q = re.search(r"([\d.]+)\s*(lakh|crore)\s+(?:equity\s+)?shares", it.text, re.I)
            if q:
                n = float(q.group(1)) * (1e5 if q.group(2).lower() == "lakh" else 1e7)
                deal = round(n * d["prev_close"] / 1e7, 1)
        # materiality: deal size as % of market cap (saturates at 5%)
        if deal and mcap:
            mat = min(deal / mcap * 100, 5) / 5
        elif deal:
            mat = 0.5
        else:
            mat = 0.25
        liq = d.get("avg_value_cr")
        liq_f = 0.6 if liq is None else (0 if liq < min_value_cr else min(1.0, 0.4 + math.log10(liq) / 3))
        vol_f = 1.0 if d.get("atr_pct") is None else min(1.5, max(0.5, d["atr_pct"] / 2.5))
        sec_bonus = 0.0
        for sec, pat in SECTOR_HINTS.items():
            if re.search(pat, it.company, re.I) and sec in sector_adr:
                sec_bonus = sum(sector_adr[sec]) / len(sector_adr[sec]) / 2
        bias_dir = 0 if two_way and abs(s) < 1.5 else (1 if s > 0 else -1 if s < 0 else 0)
        tone_adj = 0.3 * tone * bias_dir
        conviction = (abs(s) + (1.0 if two_way else 0)) * (0.5 + mat) * liq_f * vol_f
        conviction += tone_adj + sec_bonus * (bias_dir or 1)
        banned = sym.upper() in {b.upper() for b in cues.fno_ban}
        bias = "TWO-WAY" if bias_dir == 0 and (two_way or abs(s) >= 0.5) else \
               "LONG" if bias_dir > 0 else "SHORT" if bias_dir < 0 else "NEUTRAL"
        rows.append(dict(
            company=it.company, symbol=sym, bias=bias, conviction=round(conviction, 2),
            news_score=s, tags=", ".join(tags), deal_cr=deal, mcap_cr=mcap,
            deal_pct_mcap=round(deal / mcap * 100, 2) if deal and mcap else None,
            avg_value_cr=liq, atr_pct=d.get("atr_pct"), prev_close=d.get("prev_close"),
            prev_high=d.get("prev_high"), prev_low=d.get("prev_low"), atr=d.get("atr"),
            fno_ban=banned, derived=it.derived, headline=it.text,
        ))
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df = df[(df.bias != "NEUTRAL") & (~df.fno_ban) & (df.symbol != "")]
    if "avg_value_cr" in df and df.avg_value_cr.notna().any():
        df = df[df.avg_value_cr.isna() | (df.avg_value_cr >= min_value_cr)]
    df = df.sort_values("conviction", ascending=False).reset_index(drop=True)
    df["plan"] = df.apply(trade_plan, axis=1)
    df.attrs["all"] = rows
    return df.head(top_n)


def trade_plan(r) -> str:
    atr = r.get("atr")
    stop = f"{0.4 * atr:.1f} pts (0.4×ATR)" if atr and not pd.isna(atr) else "0.6–1.2%"
    pdh = f" | PDH {r.prev_high} / PDL {r.prev_low}" if r.get("prev_high") and not pd.isna(r.prev_high) else ""
    if r.bias == "LONG":
        return f"Buy > 15-min OR high & above VWAP; SL {stop}; T1 1.5R, trail rest{pdh}"
    if r.bias == "SHORT":
        return f"Sell < 15-min OR low & below VWAP; SL {stop}; T1 1.5R, trail rest{pdh}"
    return f"Trade only a clean OR break (either side) with volume; SL {stop}{pdh}"


def live_signal(symbol: str, bias: str, or_minutes: int = 15, data: pd.DataFrame | None = None) -> dict:
    """Opening-range + VWAP check on 5-min candles."""
    d = data if data is not None else fetch_intraday(symbol)
    if d.empty:
        return {"symbol": symbol, "status": "no intraday data yet"}
    start = d.index[0]
    orng = d[d.index < start + timedelta(minutes=or_minutes)]
    if len(d) <= len(orng):
        return {"symbol": symbol, "status": f"opening range forming ({len(orng)} bars)"}
    orh, orl = orng.High.max(), orng.Low.min()
    tp = (d.High + d.Low + d.Close) / 3
    vwap = (tp * d.Volume).cumsum() / d.Volume.cumsum().replace(0, pd.NA)
    px, vw = d.Close.iloc[-1], float(vwap.iloc[-1])
    rvol = d.Volume.iloc[-3:].mean() / max(d.Volume.mean(), 1)
    sig = "WAIT"
    if px > orh and px > vw and bias in ("LONG", "TWO-WAY"):
        sig = "LONG TRIGGERED"
    elif px < orl and px < vw and bias in ("SHORT", "TWO-WAY"):
        sig = "SHORT TRIGGERED"
    elif (bias == "LONG" and px < orl) or (bias == "SHORT" and px > orh):
        sig = "BIAS FAILED — skip"
    return {"symbol": symbol, "last": round(float(px), 2), "OR_high": round(float(orh), 2),
            "OR_low": round(float(orl), 2), "VWAP": round(vw, 2), "rel_vol": round(float(rvol), 2), "signal": sig,
            "as_of": d.index[-1].strftime("%H:%M")}


# --------------------------------------------------------------------------- #
# 7. News radar — free sources (RSS + exchange filings)
# --------------------------------------------------------------------------- #
from urllib.parse import quote_plus

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
      "Accept-Language": "en-IN,en;q=0.9"}


def _gnews(q: str) -> str:
    return f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=en-IN&gl=IN&ceid=IN:en"


# name: (url, credibility weight, kind)
FEEDS: dict[str, tuple[str, float, str]] = {
    "ET Markets": ("https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms", 1.0, "news"),
    "ET Stocks": ("https://economictimes.indiatimes.com/markets/stocks/news/rssfeeds/2146842.cms", 1.0, "news"),
    "ET Economy": ("https://economictimes.indiatimes.com/news/economy/rssfeeds/1373380680.cms", 0.9, "macro"),
    "Moneycontrol Markets": ("https://www.moneycontrol.com/rss/marketreports.xml", 0.9, "news"),
    "Moneycontrol Business": ("https://www.moneycontrol.com/rss/business.xml", 0.9, "news"),
    "Moneycontrol Results": ("https://www.moneycontrol.com/rss/results.xml", 1.0, "news"),
    "Mint Markets": ("https://www.livemint.com/rss/markets", 1.0, "news"),
    "Mint Companies": ("https://www.livemint.com/rss/companies", 0.9, "news"),
    "Business Standard Markets": ("https://www.business-standard.com/rss/markets-106.rss", 1.0, "news"),
    "Business Standard Companies": ("https://www.business-standard.com/rss/companies-101.rss", 0.9, "news"),
    "BusinessLine Markets": ("https://www.thehindubusinessline.com/markets/feeder/default.rss", 0.9, "news"),
    "RBI Press Releases": ("https://www.rbi.org.in/pressreleases_rss.xml", 1.2, "macro"),
    "Google News · Indian stocks": (_gnews("Sensex OR Nifty OR \"NSE\" stocks when:1d"), 0.8, "news"),
    "Google News · Results/orders": (_gnews("India shares (Q2 OR Q3 OR results OR order OR stake) when:1d"), 0.8, "news"),
    "Google News · Global cues": (_gnews("(crude OR Fed OR \"Wall Street\" OR dollar) markets when:1d"), 0.7, "macro"),
}

ROUTINE_FILINGS = re.compile(
    r"trading window|newspaper|reg(ulation)?\.? ?74|loss of share|duplicate share|certificate|"
    r"compliance|closure of|esop|esos|investor (meet|presentation)|analyst|earnings call|"
    r"change in (address|registrar)|copy of|intimation of (book|record)|transcript|audio recording|"
    r"spurious|postal ballot|scrutinizer|kyc|unclaimed", re.I)


@dataclass
class Article:
    title: str
    summary: str
    source: str
    url: str
    published: datetime | None
    weight: float = 1.0
    kind: str = "news"                     # news | macro | filing
    symbols: list[str] = field(default_factory=list)
    score: float = 0.0
    tags: list[str] = field(default_factory=list)
    sectors: str = ""
    two_way: bool = False
    impact: float = 0.0
    sources: list[str] = field(default_factory=list)


def _http_get(url: str, headers: dict | None = None, session=None, timeout: int = 10):
    import requests
    h = dict(UA)
    h.update(headers or {})
    r = (session or requests).get(url, headers=h, timeout=timeout)
    r.raise_for_status()
    return r


def _strip_html(s: str) -> str:
    import html
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    from email.utils import parsedate_to_datetime
    for fn in (parsedate_to_datetime,
               lambda x: datetime.fromisoformat(x.replace("Z", "+00:00")),
               lambda x: datetime.strptime(x, "%d-%b-%Y %H:%M:%S"),
               lambda x: datetime.strptime(x[:19], "%Y-%m-%dT%H:%M:%S")):
        try:
            d = fn(s.strip())
            return (d if d.tzinfo else d.replace(tzinfo=IST)).astimezone(IST)
        except Exception:
            continue
    return None


def parse_rss(xml_bytes: bytes, source: str, weight: float, kind: str) -> list[Article]:
    import xml.etree.ElementTree as ET
    root = ET.fromstring(xml_bytes)
    out = []
    atom = "{http://www.w3.org/2005/Atom}"
    for it in list(root.iter("item")) + list(root.iter(atom + "entry")):
        def g(tag):
            el = it.find(tag)
            if el is None:
                el = it.find(atom + tag)
            if el is None:
                return ""
            return el.get("href") if tag == "link" and el.get("href") else (el.text or "")
        title = _strip_html(g("title"))
        src = source
        if "news.google" in source.lower() or source.startswith("Google News"):
            m = re.match(r"(.*) - ([^-]{2,40})$", title)          # "Headline - Publisher"
            if m:
                title, src = m.group(1).strip(), f"{m.group(2).strip()} (via Google News)"
        desc = _strip_html(g("description") or g("summary") or g("content"))
        if "Google News" in src:
            desc = ""                                              # GN descriptions just repeat the title
        out.append(Article(title=title, summary=desc, source=src, url=g("link").strip(),
                           published=_parse_date(g("pubDate") or g("published") or g("updated")),
                           weight=weight, kind=kind))
    return out


def fetch_feed(name: str) -> tuple[list[Article], str]:
    url, w, kind = FEEDS[name]
    try:
        return parse_rss(_http_get(url).content, name, w, kind), "ok"
    except Exception as e:
        return [], f"failed: {type(e).__name__}"


def fetch_nse_filings() -> tuple[list[Article], str]:
    """NSE corporate announcements (needs a cookie warm-up; often blocked on cloud IPs)."""
    import requests
    try:
        s = requests.Session()
        _http_get("https://www.nseindia.com/companies-listing/corporate-filings-announcements", session=s)
        r = _http_get("https://www.nseindia.com/api/corporate-announcements?index=equities", session=s,
                      headers={"Referer": "https://www.nseindia.com/", "Accept": "application/json"})
        out = []
        for d in r.json()[:400]:
            desc, body = d.get("desc", ""), _strip_html(d.get("attchmntText", ""))
            if ROUTINE_FILINGS.search(desc + " " + body[:120]):
                continue
            out.append(Article(title=f"{d.get('sm_name') or d.get('symbol')}: {desc}", summary=body[:400],
                               source="NSE filing", url=d.get("attchmntFile", ""),
                               published=_parse_date(d.get("an_dt") or d.get("sort_date")),
                               weight=1.1, kind="filing", symbols=[d.get("symbol", "")]))
        return out, "ok"
    except Exception as e:
        return [], f"failed: {type(e).__name__}"


def fetch_bse_filings() -> tuple[list[Article], str]:
    """BSE corporate announcements API (free, public JSON)."""
    try:
        today = datetime.now(IST)
        prev = today - timedelta(days=1)
        url = ("https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w?pageno=1&strCat=-1"
               f"&strPrevDate={prev:%Y%m%d}&strScrip=&strSearch=P&strToDate={today:%Y%m%d}&strType=C&subcategory=-1")
        r = _http_get(url, headers={"Referer": "https://www.bseindia.com/", "Origin": "https://www.bseindia.com",
                                    "Accept": "application/json"})
        out = []
        for d in (r.json().get("Table") or [])[:400]:
            head = d.get("NEWSSUB") or d.get("HEADLINE") or ""
            if ROUTINE_FILINGS.search(head + " " + (d.get("CATEGORYNAME") or "")):
                continue
            name = d.get("SLONGNAME") or ""
            att = d.get("ATTACHMENTNAME")
            out.append(Article(title=head if name.lower()[:10] in head.lower() else f"{name}: {head}",
                               summary=_strip_html(d.get("HEADLINE") or "")[:400], source="BSE filing",
                               url=f"https://www.bseindia.com/xml-data/corpfiling/AttachLive/{att}" if att else "",
                               published=_parse_date(d.get("NEWS_DT") or d.get("DT_TM")),
                               weight=1.1, kind="filing"))
        return out, "ok"
    except Exception as e:
        return [], f"failed: {type(e).__name__}"


def fetch_stock_headlines(company: str, n: int = 5) -> list[dict]:
    """Latest headlines for one company (Google News RSS, last 2 days)."""
    try:
        arts = parse_rss(_http_get(_gnews(f'"{company}" share OR stock when:2d')).content,
                         "Google News", 0.8, "news")
        return [{"time": a.published.strftime("%d %b %H:%M") if a.published else "",
                 "headline": a.title, "source": a.source, "url": a.url} for a in arts[:n]]
    except Exception:
        return []


# ---- entity linking ------------------------------------------------------- #
GENERIC_FIRST = {"india", "indian", "national", "state", "bharat", "new", "united", "global", "the",
                 "first", "eastern", "western", "southern", "northern", "central", "general", "modern",
                 "standard", "premier", "super", "best", "great", "royal", "star", "prime", "future",
                 "city", "power", "gold", "capital", "finance", "home", "life", "steel", "sun"}
COMMON_WORD_SYMBOLS = {"IT", "ALL", "ONE", "BEST", "GOOD", "HOME", "LIFE", "STAR", "GOLD", "SUN",
                       "NEWS", "MARKET", "BANK", "GDP", "RBI", "SEBI", "IPO", "CEO", "FII", "DII",
                       "USA", "UK", "NSE", "BSE", "FDA", "GST", "PMI", "EV", "AI", "MD", "CFO", "Q2", "Q3"}
_ENTITY_IDX: dict | None = None


def build_entity_index() -> dict:
    """phrase(lowercase n-gram) -> symbol, plus 'SYM:<symbol>' for raw ticker hits."""
    global _ENTITY_IDX
    if _ENTITY_IDX is not None:
        return _ENTITY_IDX
    idx, clash, full = {}, set(), {}

    def add(k, v, is_full=False):
        if not k or not v:
            return
        if is_full:
            full[k] = v
        if k in idx and idx[k] != v:
            clash.add(k)
        idx[k] = v
    nse = load_nse_list()
    if nse is not None:
        for sym, name in zip(nse.SYMBOL, nse.NAME):
            n = _norm(name)
            w = n.split()
            if not w:
                continue
            add(n, sym, is_full=True)
            if len(w) >= 2 and w[0] not in GENERIC_FIRST and len(w[0]) >= 3:
                add(" ".join(w[:2]), sym)
            if len(w[0]) >= 6 and w[0] not in GENERIC_FIRST:
                add(w[0], sym)
            if len(sym) >= 3 and sym not in COMMON_WORD_SYMBOLS and sym.isalpha():
                idx["SYM:" + sym] = sym
    for k in clash:
        if k in full:
            idx[k] = full[k]          # exact company name wins over a shared short form
        else:
            idx.pop(k, None)
    for k, v in ALIASES.items():          # curated aliases always win
        if v:
            idx[_norm(k) if "&" not in k else k] = v
            idx["SYM:" + v] = v
    _ENTITY_IDX = idx
    return idx


ENGLISH_WORDS = set("""commercial silver golden master global royal capital premier united standard
national supreme modern central general precision quality century balance diamond crystal pioneer
digital network systems solutions energy power steel cement chemicals pharma finance investment
textiles foods agro infra industries enterprises ventures holdings trading exports imports retail
housing motors auto electric electricals cables polymers plastics paper sugar tea coffee hotels
resorts marine shipping logistics aviation airlines media entertainment broadcast studios games
security services technologies software tech data cloud mobile wireless telecom satellite vision
health hospital hospitals medical healthcare lifesciences labs research bio green solar wind water
gas oil petroleum mining metals minerals gold jewellery fashion apparel home homes estates realty
property properties builders construction engineering projects equipment machines tools castings
forgings bearings pumps valves pipes tubes glass ceramics tiles paints colours dyes fertilisers
seeds farm rural urban smart future first best great star prime super mega micro nano alpha beta
delta omega fortune wealth money credit bank banking insurance assurance life""".split())


def link_entities(text: str, idx: dict) -> list[str]:
    """Match company names/tickers; returns symbols in order of first appearance."""
    hits: dict[str, int] = {}
    covered: set[int] = set()                  # words already used by a longer name
    clean = re.sub(r"[^A-Za-z0-9& ]", " ", text.replace("’", "'"))
    orig = clean.split()
    words = [w.lower() for w in orig]
    for n in (4, 3, 2, 1):
        for i in range(len(words) - n + 1):
            g = " ".join(words[i:i + n])
            if g not in idx or covered & set(range(i, i + n)):
                continue
            if n == 1:                         # single word: must look like a name, not English
                w0 = orig[i]
                if len(g) < 3 or not w0[:1].isupper() or (g in ENGLISH_WORDS and not w0.isupper()):
                    continue
            hits.setdefault(idx[g], i)
            covered |= set(range(i, i + n))
    for m in re.finditer(r"\b[A-Z][A-Z0-9&\-]{2,14}\b", text):   # raw tickers in caps
        tok = m.group(0)
        if "SYM:" + tok in idx and tok not in COMMON_WORD_SYMBOLS:
            hits.setdefault(idx["SYM:" + tok], len(text[:m.start()].split()))
    return [s for s, _ in sorted(hits.items(), key=lambda kv: kv[1])][:4]


# ---- scoring, clustering, summaries -------------------------------------- #
def _tokens(t: str) -> set[str]:
    stop = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "at", "as", "by", "with", "from",
            "is", "its", "after", "over", "says", "share", "shares", "stock", "stocks", "price"}
    return {w for w in re.findall(r"[a-z0-9]+", t.lower()) if w not in stop and len(w) > 2}


def cluster(arts: list[Article], thresh: float = 0.5) -> list[Article]:
    """Merge near-duplicate stories from different outlets; keep the richest one."""
    reps: list[tuple[set, Article]] = []
    for a in sorted(arts, key=lambda x: (len(x.summary), x.weight), reverse=True):
        tk = _tokens(a.title)
        if not tk:
            continue
        for rtk, r in reps:
            j = len(tk & rtk) / max(1, len(tk | rtk))
            same_stock = a.symbols and set(a.symbols) == set(r.symbols) and (a.score > 0) == (r.score > 0)
            if j >= thresh or (same_stock and j >= 0.15):
                if a.source not in r.sources:
                    r.sources.append(a.source)
                if a.published and (not r.published or a.published > r.published):
                    r.published = a.published
                break
        else:
            a.sources = [a.source]
            reps.append((tk, a))
    return [r for _, r in reps]


def score_article(a: Article, watch: set[str], now: datetime) -> Article:
    text = f"{a.title}. {a.summary[:300]}"
    s_t, tags, two = score_news(a.title)                 # headline counts fully
    s_s, tags_s, two_s = score_news(a.summary[:300])     # summary only half
    s = s_t + 0.5 * s_s
    tags += [t for t in tags_s if t not in tags]
    two = two or (two_s and s_t == 0)
    ms, mtags, secs = 0.0, [], []
    for pat, w, tag, sec in MACRO_RULES:
        in_title = re.search(pat, a.title, re.I)
        if in_title or re.search(pat, a.summary[:300], re.I):
            ms += w if in_title else 0.5 * w
            mtags.append(tag)
            secs.append(sec)
    if len(a.symbols) > 1 and {"order win", "contract win"} & set(tags):
        a.symbols = a.symbols[:1]                       # "X bags order from Y" → X benefits
    if a.symbols:
        a.score = round(s + 0.3 * ms, 2)
        a.tags = tags + [t for t in mtags if t not in tags][:2]
    else:
        a.score = round(ms + 0.5 * s, 2)
        a.tags = mtags + tags
        if mtags and a.kind == "news":
            a.kind = "macro"
    a.two_way = two
    a.sectors = ", ".join(dict.fromkeys(x.strip() for sec in secs for x in sec.split(",")))
    hrs = (now - a.published).total_seconds() / 3600 if a.published else 12
    recency = max(0.15, math.exp(-max(hrs, 0) / 14))
    mag = abs(a.score) + (0.8 if two else 0) or 0.15
    entity_f = 1.0 if a.symbols else (0.9 if mtags else 0.3)
    corro = min(2.0, 1 + 0.3 * (max(1, len(a.sources)) - 1))
    watch_f = 1.3 if watch & set(a.symbols) else 1.0
    a.impact = round(mag * a.weight * entity_f * (0.4 + 0.6 * recency) * corro * watch_f, 3)
    return a


def short_summary(a: Article, max_chars: int = 240) -> str:
    body = a.summary if a.summary and _tokens(a.summary) - _tokens(a.title) else ""
    if not body:
        return a.title
    sents = re.split(r"(?<=[.!?])\s+", body)
    out = ""
    for sn in sents:
        if len(out) + len(sn) > max_chars:
            break
        out += sn + " "
    return (out.strip() or body[:max_chars].rsplit(" ", 1)[0] + "…")


def sentiment(a: Article) -> str:
    if a.two_way and abs(a.score) < 1.5:
        return "Two-way"
    return "Bullish" if a.score > 0.2 else "Bearish" if a.score < -0.2 else "Neutral"


def why_it_matters(a: Article) -> str:
    d = sentiment(a).replace("Neutral", "Watch")
    who = ", ".join(a.symbols) if a.symbols else (a.sectors or "broad market")
    why = ", ".join(a.tags[:3]) or "newsflow"
    c = f"; reported by {len(a.sources)} sources" if len(a.sources) > 1 else ""
    return f"{d} for {who} ({why}){c}."


def gather_news(hours: int = 18, watch: set[str] | None = None, include_filings: bool = True,
                feeds: list[str] | None = None) -> tuple[list[Article], pd.DataFrame]:
    """Fetch all free sources in parallel → link stocks → score → cluster. Returns (articles, source status)."""
    from concurrent.futures import ThreadPoolExecutor
    now = datetime.now(IST)
    jobs = {n: (lambda n=n: fetch_feed(n)) for n in (feeds or FEEDS)}
    if include_filings:
        jobs["NSE filings"] = fetch_nse_filings
        jobs["BSE filings"] = fetch_bse_filings
    arts, status = [], []
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {n: ex.submit(f) for n, f in jobs.items()}
        for n, fu in futs.items():
            try:
                a, st_ = fu.result(timeout=25)
            except Exception as e:
                a, st_ = [], f"failed: {type(e).__name__}"
            status.append({"source": n, "status": st_, "items": len(a)})
            arts += a
    cutoff = now - timedelta(hours=hours)
    arts = [a for a in arts if a.title and (a.published is None or a.published >= cutoff)]
    idx = build_entity_index()
    for a in arts:
        if a.kind == "filing" and a.symbols and a.symbols[0]:
            continue
        a.symbols = link_entities(a.title, idx) or link_entities(a.summary[:200], idx)[:2]
    watch = watch or set()
    arts = [score_article(a, watch, now) for a in arts]
    arts = cluster(arts)                                   # merge same story across outlets
    arts = [score_article(a, watch, now) for a in arts]    # re-score with corroboration
    arts.sort(key=lambda a: a.impact, reverse=True)
    return arts, pd.DataFrame(status)


def articles_df(arts: list[Article], n: int = 20) -> pd.DataFrame:
    rows = []
    for i, a in enumerate(arts[:n], 1):
        rows.append({"#": i, "impact": a.impact,
                     "sentiment": {"Bullish": "🟢 Bullish", "Bearish": "🔴 Bearish",
                                   "Two-way": "🟡 Two-way"}.get(sentiment(a), "⚪ Neutral"),
                     "stocks": ", ".join(a.symbols) or "—", "sectors": a.sectors or "—", "type": a.kind,
                     "headline": a.title, "summary": short_summary(a), "why": why_it_matters(a),
                     "sources": ", ".join(a.sources),
                     "time": a.published.strftime("%d %b %H:%M") if a.published else "", "url": a.url})
    return pd.DataFrame(rows)


def market_brief(arts: list[Article], n: int = 60) -> dict:
    top = arts[:n]
    bull = sum(sentiment(a) == "Bullish" for a in top)
    bear = sum(sentiment(a) == "Bearish" for a in top)
    stock_net: dict[str, float] = {}
    for a in top:
        for s in a.symbols:
            stock_net[s] = stock_net.get(s, 0) + a.score * a.impact
    themes: dict[str, int] = {}
    for a in top:
        if a.kind == "macro":
            for t in a.tags[:2]:
                themes[t] = themes.get(t, 0) + 1
    srt = sorted(stock_net.items(), key=lambda x: x[1])
    return {"bullish": bull, "bearish": bear, "news_tone": round((bull - bear) / max(1, bull + bear), 2),
            "top_positive": [s for s, v in srt[::-1][:6] if v > 0],
            "top_negative": [s for s, v in srt[:6] if v < 0],
            "macro_themes": sorted(themes, key=themes.get, reverse=True)[:6]}


def radar_to_newsitems(arts: list[Article], n: int = 60) -> list[NewsItem]:
    """Collapse top stock-linked articles into one NewsItem per symbol for the ranker."""
    by: dict[str, list[str]] = {}
    for a in arts[:n]:
        if a.kind == "macro":
            continue
        for s in a.symbols[:2]:
            by.setdefault(s, []).append(a.title + ". " + a.summary[:200])
    return [NewsItem(s, " | ".join(t[:3]), derived=False) for s, t in by.items()]


# --------------------------------------------------------------------------- #
# 7b. Long-term screener (free: NSE index lists + yfinance fundamentals)
# --------------------------------------------------------------------------- #
NSE_INDEX_LISTS = {
    "Nifty 50": "https://nsearchives.nseindia.com/content/indices/ind_nifty50list.csv",
    "Nifty Next 50": "https://nsearchives.nseindia.com/content/indices/ind_niftynext50list.csv",
    "Nifty 100": "https://nsearchives.nseindia.com/content/indices/ind_nifty100list.csv",
    "Nifty 200": "https://nsearchives.nseindia.com/content/indices/ind_nifty200list.csv",
    "Nifty Midcap 150": "https://nsearchives.nseindia.com/content/indices/ind_niftymidcap150list.csv",
}
# fallback if NSE blocks the request (edit freely; constituents change twice a year)
FALLBACK_LARGECAPS = (
    "RELIANCE HDFCBANK ICICIBANK INFY TCS BHARTIARTL SBIN LT ITC HINDUNILVR KOTAKBANK AXISBANK "
    "BAJFINANCE M&M MARUTI SUNPHARMA HCLTECH TITAN ULTRACEMCO NTPC POWERGRID ONGC TATASTEEL JSWSTEEL "
    "ADANIENT ADANIPORTS ASIANPAINT NESTLEIND BAJAJFINSV WIPRO TECHM COALINDIA HINDALCO GRASIM CIPLA "
    "DRREDDY EICHERMOT HEROMOTOCO BAJAJ-AUTO BEL TRENT ETERNAL SHRIRAMFIN APOLLOHOSP TATACONSUM INDIGO "
    "SBILIFE HDFCLIFE JIOFIN MAXHEALTH HAL PFC RECLTD DMART PIDILITIND DIVISLAB TVSMOTOR LTIM "
    "HINDCOPPER POLYCAB DIXON PERSISTENT CUMMINSIND").split()

LT_WEIGHTS = {"quality": 30, "growth": 25, "value": 20, "momentum": 10, "upside": 15}


def load_index_symbols(name: str) -> tuple[list[str], str]:
    try:
        df = pd.read_csv(io.BytesIO(_http_get(NSE_INDEX_LISTS[name]).content))
        df.columns = [c.strip() for c in df.columns]
        return [s.strip() for s in df["Symbol"].dropna()], "NSE"
    except Exception:
        return FALLBACK_LARGECAPS, "built-in fallback list"


def fetch_fundamentals(symbol: str) -> dict:
    """yfinance .info + 4-year income statement → quality/growth/value fields."""
    import yfinance as yf
    out = {"symbol": symbol}
    for attempt in range(3):
        try:
            t = yf.Ticker(symbol + ".NS")
            i = t.info or {}
            if not i.get("currentPrice") and not i.get("regularMarketPrice"):
                raise ValueError("empty info")
            pct = lambda k: round(i[k] * 100, 1) if isinstance(i.get(k), (int, float)) else None
            out.update(
                name=i.get("shortName") or symbol, sector=i.get("sector") or "Unknown",
                industry=i.get("industry") or "", price=i.get("currentPrice") or i.get("regularMarketPrice"),
                mcap_cr=round(i["marketCap"] / 1e7) if i.get("marketCap") else None,
                roe=pct("returnOnEquity"), op_margin=pct("operatingMargins"), net_margin=pct("profitMargins"),
                de=i.get("debtToEquity"), eps_growth=pct("earningsGrowth"), rev_growth=pct("revenueGrowth"),
                pe=i.get("trailingPE"), fwd_pe=i.get("forwardPE"), pb=i.get("priceToBook"),
                div_yield=i.get("dividendYield"), target=i.get("targetMeanPrice"),
                analysts=i.get("numberOfAnalystOpinions"), rec=i.get("recommendationMean"),
                high_52w=i.get("fiftyTwoWeekHigh"), dma200=i.get("twoHundredDayAverage"),
                promoter_pct=pct("heldPercentInsiders"),
            )
            try:                                             # multi-year CAGR from annual P&L
                inc = t.income_stmt
                def cagr(row):
                    if row not in inc.index:
                        return None
                    s = inc.loc[row].dropna().sort_index()
                    if len(s) < 3 or s.iloc[0] <= 0 or s.iloc[-1] <= 0:
                        return None
                    yrs = (s.index[-1] - s.index[0]).days / 365.25
                    return round(((s.iloc[-1] / s.iloc[0]) ** (1 / yrs) - 1) * 100, 1) if yrs > 0 else None
                out["rev_cagr"] = cagr("Total Revenue")
                out["profit_cagr"] = cagr("Net Income")
            except Exception:
                pass
            return out
        except Exception as e:
            out["error"] = str(e)[:60]
            time.sleep(1.5 * (attempt + 1))
    return out


def fetch_price_stats(symbols: tuple[str, ...]) -> pd.DataFrame:
    """One batched download: 1y/3y returns, volatility, drawdown, trend."""
    import yfinance as yf
    rows = []
    try:
        data = yf.download([s + ".NS" for s in symbols], period="3y", interval="1d",
                           group_by="ticker", auto_adjust=True, threads=True, progress=False)
    except Exception:
        return pd.DataFrame(columns=["symbol"])
    for s in symbols:
        try:
            c = (data[s + ".NS"]["Close"] if len(symbols) > 1 else data["Close"]).dropna()
            if len(c) < 200:
                continue
            r = c.pct_change().dropna()
            rows.append({"symbol": s,
                         "ret_1y": round((c.iloc[-1] / c.iloc[-min(252, len(c) - 1)] - 1) * 100, 1),
                         "cagr_3y": round(((c.iloc[-1] / c.iloc[0]) ** (252 / len(c)) - 1) * 100, 1),
                         "vol_1y": round(r.tail(252).std() * (252 ** 0.5) * 100, 1),
                         "off_high": round((c.iloc[-1] / c.tail(252).max() - 1) * 100, 1),
                         "above_200dma": round((c.iloc[-1] / c.tail(200).mean() - 1) * 100, 1)})
        except Exception:
            continue
    return pd.DataFrame(rows)


def _pct_rank(s: pd.Series, higher_better: bool = True) -> pd.Series:
    r = s.rank(pct=True, na_option="keep")
    return (r if higher_better else 1 - r + 1 / max(1, s.notna().sum())).fillna(0.5)


def longterm_screen(fund: pd.DataFrame, px: pd.DataFrame, weights: dict | None = None) -> pd.DataFrame:
    """Percentile-rank each metric across the universe → composite 0-100 score + buckets + flags."""
    w = weights or LT_WEIGHTS
    df = fund.merge(px, on="symbol", how="left") if not px.empty else fund.copy()
    for col in ["roe", "op_margin", "de", "eps_growth", "rev_growth", "rev_cagr", "profit_cagr", "pe",
                "fwd_pe", "pb", "target", "price", "ret_1y", "above_200dma", "off_high", "vol_1y", "analysts"]:
        if col not in df:
            df[col] = None
        df[col] = pd.to_numeric(df[col], errors="coerce")
    fin = df["sector"].fillna("").str.contains("Financial", case=False)
    df["upside_pct"] = ((df.target / df.price - 1) * 100).round(1)
    df.loc[df.analysts.fillna(0) < 3, "upside_pct"] = None          # too few analysts → ignore
    # sector-relative PE (vs sector median when ≥3 peers)
    df["pe_use"] = df.fwd_pe.where(df.fwd_pe > 0, df.pe)
    df["sector_pe"] = df.groupby("sector").pe_use.transform(lambda s: s.median() if s.notna().sum() >= 3 else None)
    df["pe_rel"] = (df.pe_use / df.sector_pe.fillna(df.pe_use.median())).round(2)
    g = df[["profit_cagr", "eps_growth"]].mean(axis=1)
    df["peg"] = (df.pe_use / g.where(g > 1)).round(2)

    q_nonfin = (_pct_rank(df.roe) * 0.45 + _pct_rank(df.op_margin) * 0.25
                + _pct_rank(df.de.where(~fin), higher_better=False) * 0.30)
    q_fin = _pct_rank(df.roe) * 0.7 + _pct_rank(df.op_margin) * 0.3      # leverage is their business
    q = q_fin.where(fin, q_nonfin)
    gr = (_pct_rank(df.profit_cagr) * 0.35 + _pct_rank(df.rev_cagr) * 0.25
          + _pct_rank(df.eps_growth) * 0.25 + _pct_rank(df.rev_growth) * 0.15)
    v = _pct_rank(df.pe_rel, False) * 0.5 + _pct_rank(df.peg, False) * 0.5
    m = _pct_rank(df.above_200dma) * 0.5 + _pct_rank(df.ret_1y) * 0.5
    u = _pct_rank(df.upside_pct)
    tot = sum(w.values()) or 1
    df["q_score"], df["g_score"], df["v_score"] = (q * 100).round(), (gr * 100).round(), (v * 100).round()
    df["m_score"], df["u_score"] = (m * 100).round(), (u * 100).round()
    df["score"] = ((q * w["quality"] + gr * w["growth"] + v * w["value"] + m * w["momentum"]
                    + u * w["upside"]) / tot * 100).round(1)

    def flags(r):
        f = []
        if pd.notna(r.roe) and r.roe < 10: f.append("low ROE")
        if pd.notna(r.de) and r.de > 150 and "Financial" not in str(r.sector): f.append("high debt")
        if pd.notna(r.pe_use) and r.pe_use > 80: f.append("very expensive")
        if pd.notna(r.pe) and r.pe < 0: f.append("loss-making")
        if pd.notna(r.eps_growth) and r.eps_growth < -15: f.append("earnings falling")
        if pd.notna(r.above_200dma) and r.above_200dma < -15: f.append("downtrend")
        if pd.notna(r.vol_1y) and r.vol_1y > 45: f.append("high volatility")
        return ", ".join(f)
    df["red_flags"] = df.apply(flags, axis=1)

    def bucket(r):
        if len(r.red_flags.split(",")) >= 2 and r.red_flags:
            return "⚠ Avoid / research more"
        big = pd.notna(r.mcap_cr) and r.mcap_cr >= 50_000
        if r.q_score >= 60 and big and (pd.isna(r.vol_1y) or r.vol_1y <= 35):
            return "🛡 Core compounder"
        if (pd.notna(r.upside_pct) and r.upside_pct >= 25) or r.g_score >= 75:
            return "🚀 High-upside"
        return "👀 Watch"
    df["bucket"] = df.apply(bucket, axis=1)

    def thesis(r):
        bits = []
        if pd.notna(r.roe): bits.append(f"ROE {r.roe:.0f}%")
        if pd.notna(r.profit_cagr): bits.append(f"profit CAGR {r.profit_cagr:.0f}%")
        elif pd.notna(r.eps_growth): bits.append(f"EPS {r.eps_growth:+.0f}% YoY")
        if pd.notna(r.pe_use):
            bits.append(f"PE {r.pe_use:.0f}" + (f" vs sector {r.sector_pe:.0f}" if pd.notna(r.sector_pe) else ""))
        if pd.notna(r.off_high) and r.off_high < -10: bits.append(f"{-r.off_high:.0f}% below 52w high")
        if pd.notna(r.upside_pct): bits.append(f"analysts {r.upside_pct:+.0f}% ({int(r.analysts)})")
        return " · ".join(bits)
    df["thesis"] = df.apply(thesis, axis=1)
    return df.sort_values("score", ascending=False).reset_index(drop=True)


LT_COLS = ["symbol", "name", "sector", "bucket", "score", "q_score", "g_score", "v_score", "m_score",
           "u_score", "roe", "profit_cagr", "rev_cagr", "eps_growth", "pe_use", "sector_pe", "peg", "de",
           "upside_pct", "ret_1y", "off_high", "vol_1y", "mcap_cr", "red_flags", "thesis"]


def run_longterm(symbols: list[str], weights: dict | None = None, progress=None) -> pd.DataFrame:
    from concurrent.futures import ThreadPoolExecutor, as_completed
    symbols = list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))
    rows = []
    workers = int(os.environ.get("LT_WORKERS", "6"))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(fetch_fundamentals, s) for s in symbols]
        for k, f in enumerate(as_completed(futs), 1):
            rows.append(f.result())
            if progress:
                progress(k / len(symbols))
    fund = pd.DataFrame(rows)
    if "price" not in fund:
        return pd.DataFrame()
    fund = fund[fund.price.notna()]
    if fund.empty:
        return pd.DataFrame()
    px = fetch_price_stats(tuple(fund.symbol))
    return longterm_screen(fund, px, weights)


# --------------------------------------------------------------------------- #
# 7c. WhatsApp delivery (CallMeBot free personal API, or Meta WhatsApp Cloud API)
# --------------------------------------------------------------------------- #
WA_CAUTION = "⚠️ _Trading is injurious to financial health. >70% of individual intraday traders lost money (SEBI, FY23). Not investment advice._"


def _wa_emoji(sent: str) -> str:
    return {"Bullish": "🟢", "Bearish": "🔴", "Two-way": "🟡"}.get(sent, "⚪")


def build_whatsapp_report(arts: list[Article] | None, df: pd.DataFrame | None, cues: MarketCues | None,
                          ctx: dict | None, n_news: int = 10) -> str:
    now = datetime.now(IST)
    L = [f"*📈 Premarket Brief: {now:%a %d %b %Y, %H:%M} IST*", WA_CAUTION, ""]
    if cues is not None:
        tone, notes = market_tone(cues, ctx or {})
        L.append(f"*Market tone:* {tone:+.2f} · " + " · ".join(n for n in notes if "OI range" not in n))
    if arts:
        b = market_brief(arts)
        L.append(f"*News tone:* {b['news_tone']:+.2f} ({b['bullish']}🟢 / {b['bearish']}🔴)")
        if b["macro_themes"]:
            L.append("*Macro:* " + " · ".join(b["macro_themes"][:4]))
        L += ["", f"*📰 Top {min(n_news, len(arts))} market-moving news*"]
        for i, a in enumerate(arts[:n_news], 1):
            who = ", ".join(a.symbols) or (a.sectors.split(",")[0] if a.sectors else "Market")
            src = f" _({len(a.sources)} sources)_" if len(a.sources) > 1 else ""
            title = a.title if len(a.title) <= 110 else a.title[:107] + "…"
            L.append(f"{i}. {_wa_emoji(sentiment(a))} *{who}*: {title}{src}")
    if df is not None and not df.empty:
        L += ["", f"*🏆 Intraday watchlist (top {len(df)})*"]
        for i, r in enumerate(df.itertuples(), 1):
            L.append(f"{i}. *{r.symbol}* {r.bias} ({r.conviction}) · {r.tags.split(',')[0] if r.tags else ''}")
            L.append(f"    ↳ {r.plan.split(' | ')[0]}")
        L += ["", "_Skip the first 15 min. Hard stop-loss on every trade. Exit all by 3:10 PM._"]
    return "\n".join(L)


def build_signals_message(df: pd.DataFrame, or_minutes: int = 15) -> str:
    now = datetime.now(IST)
    L = [f"*⏱ Live triggers: {now:%H:%M} IST* _(yfinance ~15 min delayed)_"]
    icon = {"LONG TRIGGERED": "✅", "SHORT TRIGGERED": "🔻", "BIAS FAILED — skip": "❌"}
    for r in df.itertuples():
        s = live_signal(r.symbol, r.bias, or_minutes)
        if "signal" not in s:
            L.append(f"• *{r.symbol}* {r.bias}: {s.get('status', 'no data')}")
            continue
        L.append(f"• *{r.symbol}* {r.bias}: {icon.get(s['signal'], '⏳')} {s['signal']} @ {s['last']} "
                 f"(OR {s['OR_low']}–{s['OR_high']}, VWAP {s['VWAP']}, rVol {s['rel_vol']})")
    L += ["", WA_CAUTION]
    return "\n".join(L)


def wa_chunks(text: str, limit: int = 1500) -> list[str]:
    """Split on line boundaries so each WhatsApp message stays readable."""
    out, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit and cur:
            out.append(cur.rstrip())
            cur = ""
        cur += line + "\n"
    if cur.strip():
        out.append(cur.rstrip())
    if len(out) > 1:
        out = [f"{m}\n_({i}/{len(out)})_" for i, m in enumerate(out, 1)]
    return out


def wa_config(st=None) -> dict:
    """Read from st.secrets['whatsapp'] (app) or environment variables (GitHub Actions / CLI)."""
    cfg = {}
    if st is not None:
        try:
            cfg = dict(st.secrets.get("whatsapp", {}))
        except Exception:
            cfg = {}
    env = os.environ
    cfg.setdefault("provider", env.get("WA_PROVIDER", "callmebot"))
    # CallMeBot: each phone has its own key → "+91XXXXXXXXXX:APIKEY,+91YYYYYYYYYY:APIKEY2"
    cfg.setdefault("callmebot_recipients", env.get("CALLMEBOT_RECIPIENTS", ""))
    if not cfg["callmebot_recipients"] and env.get("CALLMEBOT_PHONE"):
        cfg["callmebot_recipients"] = f"{env['CALLMEBOT_PHONE']}:{env.get('CALLMEBOT_APIKEY', '')}"
    cfg.setdefault("meta_token", env.get("META_WA_TOKEN", ""))
    cfg.setdefault("meta_phone_id", env.get("META_WA_PHONE_ID", ""))
    cfg.setdefault("meta_to", env.get("META_WA_TO", ""))           # comma-separated, e.g. 9198xxxxxxx
    return cfg


def send_callmebot(text: str, recipients: str) -> list[str]:
    import requests
    res = []
    for pair in [p.strip() for p in recipients.split(",") if p.strip()]:
        phone, _, key = pair.rpartition(":")
        for i, chunk in enumerate(wa_chunks(text)):
            if i:
                time.sleep(4)                                       # CallMeBot asks for spacing
            try:
                r = requests.get("https://api.callmebot.com/whatsapp.php",
                                 params={"phone": phone, "text": chunk, "apikey": key}, timeout=30)
                ok = r.status_code == 200 and "error" not in r.text.lower()[:300]
                res.append(f"{phone[-4:].rjust(len(phone), '•')} part {i + 1}: {'sent' if ok else 'FAILED ' + str(r.status_code)}")
            except Exception as e:
                res.append(f"{phone[-4:]} part {i + 1}: FAILED {type(e).__name__}")
    return res


def send_meta_cloud(text: str, token: str, phone_id: str, to: str) -> list[str]:
    """Official Cloud API. Free-form text only delivers inside the 24-h window after the recipient
    last messaged your business number; outside it you must send an approved template."""
    import requests
    res = []
    for num in [n.strip().lstrip("+") for n in to.split(",") if n.strip()]:
        for i, chunk in enumerate(wa_chunks(text, 4000)):
            try:
                r = requests.post(f"https://graph.facebook.com/v21.0/{phone_id}/messages",
                                  headers={"Authorization": f"Bearer {token}"},
                                  json={"messaging_product": "whatsapp", "to": num, "type": "text",
                                        "text": {"preview_url": False, "body": chunk}}, timeout=30)
                res.append(f"…{num[-4:]} part {i + 1}: {'sent' if r.ok else 'FAILED ' + r.text[:120]}")
            except Exception as e:
                res.append(f"…{num[-4:]} part {i + 1}: FAILED {type(e).__name__}")
    return res


def send_whatsapp(text: str, cfg: dict) -> list[str]:
    if cfg.get("provider") == "meta":
        if not (cfg.get("meta_token") and cfg.get("meta_phone_id") and cfg.get("meta_to")):
            return ["Meta Cloud API not configured (META_WA_TOKEN / META_WA_PHONE_ID / META_WA_TO)"]
        return send_meta_cloud(text, cfg["meta_token"], cfg["meta_phone_id"], cfg["meta_to"])
    if not cfg.get("callmebot_recipients"):
        return ["CallMeBot not configured (CALLMEBOT_PHONE + CALLMEBOT_APIKEY)"]
    return send_callmebot(text, cfg["callmebot_recipients"])


# --------------------------------------------------------------------------- #
# 7d. Data pipeline for the Android app (GitHub Actions → JSON → APK)
#     One batched fetch per scheduled run; the phone only reads static JSON,
#     so the app itself never hits Yahoo/NSE rate limits.
# --------------------------------------------------------------------------- #
import json


def _jsonable(v):
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if hasattr(v, "item"):                     # numpy scalars
        return _jsonable(v.item())
    if isinstance(v, datetime):
        return v.isoformat()
    return v


def df_records(df: pd.DataFrame, cols: list[str] | None = None) -> list[dict]:
    if df is None or df.empty:
        return []
    d = df[[c for c in (cols or df.columns) if c in df.columns]]
    return [{k: _jsonable(v) for k, v in r.items()} for r in d.to_dict("records")]


def write_json(path: str, obj: dict):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, default=_jsonable)
    os.replace(tmp, path)


def read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def live_signals_batch(df: pd.DataFrame, or_minutes: int = 15) -> list[dict]:
    """All watchlist symbols in ONE yfinance request (falls back per-symbol)."""
    import yfinance as yf
    syms = list(df.symbol)
    out = []
    try:
        data = yf.download([s + ".NS" for s in syms], period="1d", interval="5m", group_by="ticker",
                           auto_adjust=False, threads=False, progress=False)
    except Exception:
        data = None
    for r in df.itertuples():
        try:
            d = (data[r.symbol + ".NS"] if len(syms) > 1 else data).dropna()
            d = d.tz_convert(IST) if d.index.tz is not None else d.tz_localize("UTC").tz_convert(IST)
            s = live_signal(r.symbol, r.bias, or_minutes, data=d)
        except Exception:
            s = live_signal(r.symbol, r.bias, or_minutes)
        s["bias"] = r.bias
        out.append({k: _jsonable(v) for k, v in s.items()})
    return out


def send_ntfy(title: str, message: str, topic: str, priority: int = 3, tags: str = "chart_with_upwards_trend",
              click: str = "") -> str:
    """Free push notifications via ntfy.sh (install the 'ntfy' app and subscribe to your topic)."""
    import requests
    if not topic:
        return "ntfy: no topic set"
    try:
        r = requests.post("https://ntfy.sh/", timeout=20, json={
            "topic": topic, "title": title[:250], "message": message[:3900], "priority": priority,
            "tags": [t for t in tags.split(",") if t], **({"click": click} if click else {})})
        return "ntfy: sent" if r.ok else f"ntfy: FAILED {r.status_code}"
    except Exception as e:
        return f"ntfy: FAILED {type(e).__name__}"


def _status(arts_status: pd.DataFrame | None) -> list[dict]:
    return df_records(arts_status) if arts_status is not None else []


def pipeline(mode: str, out_dir: str, notify: bool = True, screenshots_text: str = "") -> list[str]:
    """mode: brief | news | signals | longterm. Writes <out_dir>/<mode>.json and sends alerts."""
    log, now = [], datetime.now(IST)
    topic = os.environ.get("NTFY_TOPIC", "")
    app_link = os.environ.get("APP_LINK", "")
    meta = {"generated_at": now.isoformat(), "generated_ist": now.strftime("%a %d %b %Y, %H:%M IST")}

    if mode in ("brief", "news"):
        arts, status = gather_news()
        news = df_records(articles_df(arts, 25))
        brief_info = market_brief(arts) if arts else {}
        if not arts:                                            # keep last good news if all sources failed
            prev = read_json(os.path.join(out_dir, "news.json"))
            if prev.get("news"):
                log.append("news: all sources failed, keeping previous file")
                return log
        write_json(os.path.join(out_dir, "news.json"),
                   {**meta, "brief": brief_info, "news": news, "sources": _status(status)})
        log.append(f"news.json: {len(news)} stories from {(status.status == 'ok').sum()}/{len(status)} sources")

    if mode == "brief":
        df, parsed, cues, ctx, _ = run_pipeline(screenshots_text, fetch=True, radar=arts)
        tone, notes = market_tone(cues, ctx)
        wl = df_records(df, ["symbol", "company", "bias", "conviction", "tags", "plan", "prev_close",
                             "prev_high", "prev_low", "atr", "avg_value_cr", "headline"])
        write_json(os.path.join(out_dir, "brief.json"), {
            **meta, "date": now.strftime("%Y-%m-%d"),
            "market": {"tone": tone, "notes": notes, "gift_nifty": cues.gift_nifty, "gift_chg_pct": cues.gift_chg_pct,
                       "fii_net": cues.fii_net, "dii_net": cues.dii_net, "fii_date": ctx.get("fii_date"),
                       "nasdaq_pct": cues.nasdaq_pct, "sp500_pct": cues.sp500_pct, "fno_ban": cues.fno_ban,
                       "adr": {k: v[1] for k, v in ctx.get("adr", {}).items()}},
            "watchlist": wl})
        log.append(f"brief.json: {len(wl)} watchlist picks")
        if notify:
            msg = build_whatsapp_report(arts, df, cues, ctx)
            if topic:
                short = "\n".join(f"{w['symbol']} {w['bias']} ({w['conviction']})" for w in wl) or "No picks today"
                log.append(send_ntfy(f"📈 Premarket brief {now:%d %b}", short + "\n\n⚠ Trading is injurious to "
                                     "financial health. Not advice.", topic, 4, "chart_with_upwards_trend", app_link))
            cfg = wa_config()
            if cfg.get("callmebot_recipients") or cfg.get("meta_token"):
                log += send_whatsapp(msg, cfg)

    elif mode == "signals":
        brief = read_json(os.path.join(out_dir, "brief.json"))
        if brief.get("date") != now.strftime("%Y-%m-%d") or not brief.get("watchlist"):
            log.append("signals: no brief for today yet, skipping")
            return log
        wl = pd.DataFrame(brief["watchlist"])
        sigs = live_signals_batch(wl)
        prev = read_json(os.path.join(out_dir, "signals.json"))
        prev_map = {s["symbol"]: s.get("signal") for s in prev.get("signals", [])} \
            if prev.get("generated_at", "")[:10] == now.strftime("%Y-%m-%d") else {}
        write_json(os.path.join(out_dir, "signals.json"), {**meta, "signals": sigs})
        changed = [s for s in sigs if s.get("signal") and s.get("signal") != "WAIT"
                   and prev_map.get(s["symbol"]) != s.get("signal")]
        log.append(f"signals.json: {len(sigs)} symbols, {len(changed)} new trigger(s)")
        if notify and changed and topic:
            body = "\n".join(f"{s['symbol']} {s['bias']}: {s['signal']} @ {s.get('last')} "
                             f"(OR {s.get('OR_low')}-{s.get('OR_high')}, VWAP {s.get('VWAP')})" for s in changed)
            log.append(send_ntfy(f"⏱ {len(changed)} trigger(s) {now:%H:%M}", body + "\n(data ~15 min delayed)",
                                 topic, 5, "rotating_light", app_link))
        if notify and "09:40" <= now.strftime("%H:%M") <= "09:55":       # one WhatsApp summary per day
            cfg = wa_config()
            if cfg.get("callmebot_recipients"):
                log += send_whatsapp(build_signals_message(wl), cfg)

    elif mode == "longterm":
        uni = os.environ.get("LT_UNIVERSE", "Nifty 100")
        syms, src = load_index_symbols(uni)
        res = run_longterm(syms)
        prev = read_json(os.path.join(out_dir, "longterm.json"))
        if res.empty or len(res) < 0.5 * len(syms):                # partial/blocked → merge with previous
            old = pd.DataFrame(prev.get("rows", []))
            if not old.empty:
                res = pd.concat([res, old[~old.symbol.isin(res.symbol if not res.empty else [])]]) \
                    .sort_values("score", ascending=False)
                log.append(f"longterm: only partial fresh data, merged with previous ({len(res)} rows)")
        if res.empty:
            log.append("longterm: no data, keeping previous file")
            return log
        write_json(os.path.join(out_dir, "longterm.json"),
                   {**meta, "universe": uni, "source": src, "rows": df_records(res, LT_COLS + ["price", "upside_pct"])})
        log.append(f"longterm.json: {len(res)} stocks ({uni})")
    return log


# --------------------------------------------------------------------------- #
# 8. Pipeline
# --------------------------------------------------------------------------- #
def run_pipeline(text: str, fetch: bool = True, top_n: int = 5, min_value_cr: float = 15.0,
                 symbol_overrides: dict | None = None, radar: list[Article] | None = None):
    news = parse_news(text) if text else []
    cues = parse_cues(text) if text else MarketCues()
    symbols = {n.company: map_symbol(n.company) for n in news}
    symbols.update(symbol_overrides or {})
    if radar:
        have = {symbols.get(n.company) for n in news}
        for item in radar_to_newsitems(radar):
            if item.company in have:                       # same stock: append radar text
                for n in news:
                    if symbols.get(n.company) == item.company:
                        n.text += " | " + item.text
            else:
                news.append(item)
                symbols[item.company] = item.company
    data, ctx = {}, {}
    if fetch:
        ctx = fetch_index_context()
        for s in set(symbols.values()):
            data[s] = fetch_daily(s)
    # no screenshot → fill market cues from free APIs
    if cues.fii_net is None and ctx.get("fii_net") is not None:
        cues.fii_net, cues.dii_net = ctx["fii_net"], ctx.get("dii_net")
    if cues.nasdaq_pct is None:
        cues.nasdaq_pct = ctx.get("nasdaq_pct")
    if cues.sp500_pct is None:
        cues.sp500_pct = ctx.get("sp500_pct")
    df = rank(news, cues, ctx, data, symbols, min_value_cr, top_n)
    return df, news, cues, ctx, symbols


# --------------------------------------------------------------------------- #
# 9. Streamlit UI
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# 9a. Caution + login
# --------------------------------------------------------------------------- #
import hashlib
import hmac
import secrets as _secrets
import time

CAUTION_SHORT = ("⚠️ **CAUTION: Trading is injurious to financial and mental health.** "
                 "As per SEBI studies, over 70% of individual intraday traders in the equity cash segment "
                 "made losses (FY23), and about 9 in 10 individual F&O traders lose money. "
                 "This app is NOT investment advice.")
CAUTION_FULL = """
### ⚠️ Statutory-style caution — please read

**Trading is injurious to financial and mental health.**

- **SEBI's intraday study:** more than **70% of individual intraday traders** in the equity cash
  segment **incurred losses** in FY 2022-23. Among traders under 30, 76% lost money.
- **SEBI's F&O studies:** about **9 out of 10 individual F&O traders lose money.**
- This tool is an **automated research aid**. It is **not** a SEBI-registered investment adviser
  or research analyst, and nothing it shows is a buy or sell recommendation.
- News is pulled automatically from public sources and may be **wrong, late or misread**.
  Market data from yfinance is **delayed about 15 minutes**.
- Never trade money you cannot afford to lose. Always use a stop-loss, size positions small, and
  consult a SEBI-registered adviser before investing.
- You alone are responsible for your trading decisions and their outcomes.
"""

PBKDF2_ITER = 260_000


def hash_password(password: str) -> str:
    salt = _secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ITER)
    return f"pbkdf2_sha256${PBKDF2_ITER}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, it, salt, h = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(it))
        return hmac.compare_digest(dk.hex(), h)
    except Exception:
        return False


def _auth_config(st) -> dict | None:
    """Reads [auth] from st.secrets. Returns None if not configured."""
    try:
        cfg = st.secrets.get("auth")
        if cfg and cfg.get("users"):
            return {"users": {k: dict(v) for k, v in cfg["users"].items()},
                    "session_hours": float(cfg.get("session_hours", 12)),
                    "max_attempts": int(cfg.get("max_attempts", 5)),
                    "lockout_seconds": int(cfg.get("lockout_seconds", 300))}
    except Exception:
        pass
    return None


def login_gate(st) -> bool:
    """Show the login page until a valid user signs in. Fails closed if auth isn't configured."""
    ss = st.session_state
    if os.environ.get("PREMARKET_AUTH_DISABLED") == "1":          # local dev only
        ss.setdefault("user", {"username": "local", "name": "Local dev"})
        return True
    cfg = _auth_config(st)
    if cfg is None:
        st.error("🔒 Login is not configured, so the app is locked.")
        st.markdown(
            "Add users to **Streamlit secrets** (Cloud: *App → Settings → Secrets*; local: "
            "`.streamlit/secrets.toml`). Generate a password hash with:\n\n"
            "```\npython streamlit_app.py --hash-password\n```\n\n"
            "```toml\n[auth]\nsession_hours = 12\n\n[auth.users.shiva]\nname = \"Shiva\"\n"
            "password_hash = \"pbkdf2_sha256$260000$...\"\n```")
        return False
    user = ss.get("user")
    if user and time.time() < ss.get("auth_expires", 0):
        return True
    if user:                                                       # session expired
        ss.pop("user", None)
        st.info("Session expired — please sign in again.")

    st.title("📈 Premarket Intraday Agent")
    st.warning(CAUTION_FULL)
    locked_until = ss.get("locked_until", 0)
    if time.time() < locked_until:
        st.error(f"Too many failed attempts. Try again in {int(locked_until - time.time())} s.")
        return False
    with st.form("login", clear_on_submit=False):
        st.subheader("🔐 Sign in")
        u = st.text_input("Username").strip().lower()
        p = st.text_input("Password", type="password")
        ack = st.checkbox("I have read the caution above and understand that trading can cause "
                          "financial loss. I will not treat this app's output as investment advice.")
        ok = st.form_submit_button("Sign in", type="primary")
    if ok:
        if not ack:
            st.error("Please acknowledge the caution to continue.")
            return False
        rec = {k.lower(): v for k, v in cfg["users"].items()}.get(u)
        # always run a hash so timing doesn't reveal whether the user exists
        good = verify_password(p, rec["password_hash"]) if rec else (verify_password(p, hash_password("x")) and False)
        if good:
            ss.user = {"username": u, "name": rec.get("name", u)}
            ss.auth_expires = time.time() + cfg["session_hours"] * 3600
            ss.failed = 0
            st.rerun()
        else:
            ss.failed = ss.get("failed", 0) + 1
            left = cfg["max_attempts"] - ss.failed
            if left <= 0:
                ss.locked_until = time.time() + cfg["lockout_seconds"]
                ss.failed = 0
                st.error("Too many failed attempts — locked temporarily.")
            else:
                st.error(f"Invalid username or password. {left} attempt(s) left.")
    return False


def logout_button(st):
    u = st.session_state.get("user")
    if not u:
        return
    st.caption(f"Signed in as **{u['name']}**")
    if st.button("Log out"):
        for k in ("user", "auth_expires", "radar", "result", "ocr"):
            st.session_state.pop(k, None)
        st.rerun()


def _enable_cache(st):
    """Wrap network/OCR calls in st.cache_data so reruns & multiple users don't refetch."""
    g = globals()
    if g.get("_CACHED"):
        return
    g["ocr_image"] = st.cache_data(show_spinner=False, max_entries=64)(ocr_image)
    g["fetch_daily"] = st.cache_data(ttl=3 * 3600, show_spinner=False)(fetch_daily)
    g["fetch_index_context"] = st.cache_data(ttl=1800, show_spinner=False)(fetch_index_context)
    g["fetch_intraday"] = st.cache_data(ttl=120, show_spinner=False)(fetch_intraday)
    g["fetch_feed"] = st.cache_data(ttl=600, show_spinner=False)(fetch_feed)
    g["fetch_nse_filings"] = st.cache_data(ttl=600, show_spinner=False)(fetch_nse_filings)
    g["fetch_bse_filings"] = st.cache_data(ttl=600, show_spinner=False)(fetch_bse_filings)
    g["fetch_stock_headlines"] = st.cache_data(ttl=900, show_spinner=False)(fetch_stock_headlines)
    g["load_nse_list"] = st.cache_resource(show_spinner=False)(load_nse_list)
    g["fetch_fundamentals"] = st.cache_data(ttl=24 * 3600, show_spinner=False)(fetch_fundamentals)
    g["fetch_price_stats"] = st.cache_data(ttl=6 * 3600, show_spinner=False)(fetch_price_stats)
    g["load_index_symbols"] = st.cache_data(ttl=24 * 3600, show_spinner=False)(load_index_symbols)
    g["_CACHED"] = True


def _news_card(st, r):
    with st.container(border=True):
        st.markdown(f"**{r['#']}. {r['headline']}**")
        st.caption(f"{r['sentiment']} · impact {r['impact']:.2f} · {r['stocks']} · {r['time']} · {r['sources']}")
        if r["summary"] != r["headline"]:
            st.write(r["summary"])
        st.markdown(f"*{r['why']}*" + (f" — [source]({r['url']})" if r["url"] else ""))


def longterm_tab(st):
    st.markdown("Ranks stocks on **quality** (ROE, margins, debt), **growth** (3–4 yr profit and revenue CAGR, "
                "latest YoY), **value** (PE vs sector, PEG), **momentum** (trend, 1-yr return) and "
                "**analyst upside**. Scores are percentiles within the chosen universe (0–100).")
    st.info("A screen is only a starting point. Read the annual report, check management and governance, "
            "and invest gradually. Past returns and analyst targets don't guarantee future results.")
    c1, c2 = st.columns([1, 2])
    uni = c1.selectbox("Universe", list(NSE_INDEX_LISTS) + ["Custom list"], index=2)
    custom = c2.text_input("Custom symbols (comma-separated NSE symbols)", "",
                           disabled=uni != "Custom list", placeholder="HDFCBANK, BEL, DIXON, POLYCAB")
    with st.expander("Scoring weights"):
        cols = st.columns(5)
        w = {k: cols[i].slider(k.title(), 0, 50, v, 5, key="w_" + k) for i, (k, v) in enumerate(LT_WEIGHTS.items())}
    if st.button("💎 Run long-term screen", type="primary"):
        if uni == "Custom list":
            syms, src = [x for x in re.split(r"[,\s]+", custom.upper()) if x], "custom"
        else:
            syms, src = load_index_symbols(uni)
        if not syms:
            st.warning("No symbols to screen.")
        else:
            bar = st.progress(0.0, text=f"Fetching fundamentals for {len(syms)} stocks ({src})…")
            res = run_longterm(syms, w, progress=lambda f: bar.progress(f, text=f"Fundamentals… {f:.0%}"))
            bar.empty()
            st.session_state.lt = (res, src, uni, datetime.now(IST))
    if "lt" not in st.session_state:
        return
    res, src, uni_name, at = st.session_state.lt
    if res.empty:
        st.warning("No data returned. Yahoo may be rate-limiting; wait a minute and retry.")
        return
    st.caption(f"{len(res)} stocks scored · universe: {uni_name} ({src}) · {at:%d %b %H:%M} IST · "
               "fundamentals cached 24 h")
    counts = res.bucket.value_counts()
    m = st.columns(4)
    for i, b in enumerate(["🛡 Core compounder", "🚀 High-upside", "👀 Watch", "⚠ Avoid / research more"]):
        m[i].metric(b, int(counts.get(b, 0)))
    sectors = ["All"] + sorted(res.sector.dropna().unique())
    f1, f2, f3 = st.columns(3)
    sec = f1.selectbox("Sector", sectors)
    bk = f2.multiselect("Bucket", list(counts.index), default=[b for b in counts.index if "Avoid" not in b])
    top = f3.slider("Show top", 5, 50, 15)
    view = res[(res.sector == sec) | (sec == "All")]
    view = view[view.bucket.isin(bk)] if bk else view
    for b in ["🛡 Core compounder", "🚀 High-upside"]:
        sub = view[view.bucket == b].head(5)
        if not sub.empty:
            st.markdown(f"**Top {b}s**")
            for _, r in sub.iterrows():
                st.markdown(f"- **{r.symbol}** ({r.sector}), score {r.score:.0f}: {r.thesis}"
                            + (f"  ⚠ {r.red_flags}" if r.red_flags else ""))
    st.dataframe(view[[c for c in LT_COLS if c in view]].head(top), width="stretch", hide_index=True,
                 column_config={"score": st.column_config.ProgressColumn("score", min_value=0, max_value=100,
                                                                          format="%.0f")})
    st.download_button("⬇ Long-term screen CSV", res[[c for c in LT_COLS if c in res]].to_csv(index=False).encode(),
                       f"longterm_{datetime.now(IST):%Y%m%d}.csv", "text/csv")
    st.caption("Banks/NBFCs: debt-to-equity is ignored (borrowing is their business). Analyst upside is used only "
               "when 3 or more analysts cover the stock. Data: yfinance (free); some fields can be missing or stale.")


def streamlit_app():
    import streamlit as st

    st.set_page_config("Premarket Intraday Agent", "📈", layout="wide")
    if not login_gate(st):
        st.stop()
    _enable_cache(st)
    st.title("📈 Premarket Intraday Agent — NSE")
    st.error(CAUTION_SHORT)
    st.caption("Free news + filings + premarket screenshots → impact-scored news → ranked intraday "
               "watchlist → live OR/VWAP triggers. Research aid only; not investment advice. No orders are placed.")

    with st.sidebar:
        logout_button(st)
        st.divider()
        top_n = st.slider("Watchlist picks", 3, 10, 5)
        n_news = st.slider("Top news to summarise", 10, 40, 20)
        hours = st.slider("News look-back (hours)", 6, 48, 18)
        min_val = st.number_input("Min avg traded value (₹ cr/day)", 0.0, 500.0, 15.0, 5.0)
        fetch = st.toggle("Fetch market data (yfinance)", True)
        use_radar = st.toggle("Use news radar in ranking", True)
        filings = st.toggle("Include NSE/BSE filings", True)
        with st.expander("News sources"):
            feeds = [f for f in FEEDS if st.checkbox(f, True, key="feed_" + f)]
        st.divider()
        st.markdown("**Manual overrides** (colour-coded signs are lost in OCR)")
        gift_ovr = st.text_input("GIFT Nifty change % (e.g. -0.19)", "")
        fii_ovr = st.text_input("FII net ₹ cr", "")

    tab_news, tab_in, tab_watch, tab_lt = st.tabs(
        ["📰 Top news", "🖼 Screenshots", "🏆 Watchlist & triggers", "💎 Long-term"])

    # ---------------- Screenshots ----------------
    with tab_in:
        files = st.file_uploader("Premarket screenshots", type=["jpg", "jpeg", "png"],
                                 accept_multiple_files=True)
        pasted = st.text_area("…or paste the report text", height=120)
        if "ocr" not in st.session_state:
            st.session_state.ocr = ""
        if files and st.button("🔍 OCR screenshots", type="primary"):
            with st.spinner("Reading screenshots…"):
                try:
                    st.session_state.ocr = f"\n{IMG_SEP}\n".join(ocr_image(f.getvalue()) for f in files)
                except Exception as e:
                    st.error(f"OCR unavailable ({type(e).__name__}). Install Tesseract "
                             "(packages.txt on Streamlit Cloud) or paste the text instead.")
        text = (st.session_state.ocr + "\n\n" + pasted).strip()
        overrides = {}
        if text:
            with st.expander("Raw OCR text (edit to fix mistakes)"):
                text = st.text_area("text", text, height=300, label_visibility="collapsed")
            parsed = parse_news(text)
            if parsed:
                st.markdown(f"**Parsed {len(parsed)} news items — check symbols**")
                sym_df = pd.DataFrame({"company": [n.company for n in parsed],
                                       "symbol": [map_symbol(n.company) for n in parsed],
                                       "headline": [n.text[:110] for n in parsed]})
                sym_df = st.data_editor(sym_df, width="stretch", hide_index=True,
                                        disabled=["company", "headline"], key="syms")
                overrides = dict(zip(sym_df.company, sym_df.symbol))
            else:
                st.warning("No 'STOCKS IN NEWS' items found in the text.")
        else:
            st.info("Optional: upload the premarket carousel. The news radar works without it.")

    # ---------------- News radar ----------------
    with tab_news:
        c1, c2 = st.columns([1, 3])
        if c1.button("📡 Gather news", type="primary"):
            with st.spinner(f"Fetching {len(feeds) + 2 * filings} free sources…"):
                arts, status = gather_news(hours, set(overrides.values()), filings, feeds)
                st.session_state.radar = (arts, status, datetime.now(IST))
        if "radar" not in st.session_state:
            c2.info("Pulls ET, Moneycontrol, Mint, Business Standard, BusinessLine, RBI, Google News "
                    "and NSE/BSE filings, links stories to NSE stocks and ranks them by likely price impact.")
        else:
            arts, status, at = st.session_state.radar
            ok = (status.status == "ok").sum()
            c2.caption(f"{len(arts)} unique stories from {ok}/{len(status)} sources · fetched {at:%H:%M} IST")
            if not arts:
                st.warning("No stories fetched — check the source status below (network or blocked host).")
            else:
                b = market_brief(arts)
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("News tone", b["news_tone"], help="(bullish − bearish) / total among top stories")
                m2.metric("Bullish / Bearish", f"{b['bullish']} / {b['bearish']}")
                m3.metric("Most positive", ", ".join(b["top_positive"][:3]) or "—")
                m4.metric("Most negative", ", ".join(b["top_negative"][:3]) or "—")
                if b["macro_themes"]:
                    st.caption("Macro themes: " + " · ".join(b["macro_themes"]))
                df_news = articles_df(arts, n_news)
                st.subheader(f"Top {len(df_news)} market-moving stories")
                view = st.radio("View", ["Cards", "Table"], horizontal=True, label_visibility="collapsed")
                if view == "Cards":
                    for _, r in df_news.iterrows():
                        _news_card(st, r)
                else:
                    st.dataframe(df_news.drop(columns=["url"]), width="stretch", hide_index=True)
                st.download_button("⬇ Top news CSV", df_news.to_csv(index=False).encode(),
                                   f"top_news_{datetime.now(IST):%Y%m%d_%H%M}.csv", "text/csv")
                if st.button("📲 Send top news to WhatsApp"):
                    res = st.session_state.get("result")
                    msg = build_whatsapp_report(arts, res[0] if res else None, res[1] if res else None,
                                                res[2] if res else None)
                    st.code(msg, language=None)
                    for line in send_whatsapp(msg, wa_config(st)):
                        (st.success if "sent" in line else st.error)(line)
            with st.expander("Source status"):
                st.dataframe(status, width="stretch", hide_index=True)

    # ---------------- Watchlist ----------------
    with tab_watch:
        radar = st.session_state.get("radar", (None,))[0] if use_radar else None
        if not text and not radar:
            st.info("Gather news (📰 tab) and/or add screenshots (🖼 tab) first.")
        elif st.button("⚡ Build watchlist", type="primary"):
            with st.spinner("Scoring & fetching market data…"):
                df, news, cues, ctx, symbols = run_pipeline(text, fetch, top_n, min_val, overrides, radar)
                if gift_ovr or fii_ovr:
                    if gift_ovr:
                        cues.gift_chg_pct = float(gift_ovr)
                    if fii_ovr:
                        cues.fii_net = float(fii_ovr)
                    data = {s: fetch_daily(s) for s in set(symbols.values())} if fetch else {}
                    df = rank(news, cues, ctx, data, symbols, min_val, top_n)
                st.session_state.result = (df, cues, ctx)

        if "result" in st.session_state:
            df, cues, ctx = st.session_state.result
            tone, notes = market_tone(cues, ctx)
            st.subheader("Market tone")
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Tone (-1..+1)", tone)
            c2.metric("GIFT Nifty", f"{cues.gift_nifty or '—'}",
                      f"{cues.gift_chg_pct:+.2f}%" if cues.gift_chg_pct is not None else None)
            c3.metric("FII net ₹cr", f"{cues.fii_net:+,.0f}" if cues.fii_net is not None else "—")
            c4.metric("F&O ban", ", ".join(cues.fno_ban) or "—")
            st.caption(" · ".join(notes))
            if ctx.get("adr"):
                st.caption("ADRs: " + ", ".join(f"{k} {v[1]:+.2f}%" for k, v in ctx["adr"].items()))

            st.subheader(f"Top {len(df)} intraday watchlist")
            if df.empty:
                st.warning("Nothing passed the filters.")
            else:
                show = ["symbol", "bias", "conviction", "tags", "deal_cr", "deal_pct_mcap",
                        "avg_value_cr", "atr_pct", "prev_close", "plan"]
                st.dataframe(df[show], width="stretch", hide_index=True)
                for _, r in df.iterrows():
                    with st.expander(f"{r.symbol} — {r.bias} ({r.conviction})"):
                        st.write(r.headline[:600])
                        st.write("**Plan:**", r.plan)
                        heads = fetch_stock_headlines(r.company if not r.company.isupper() else r.symbol)
                        if heads:
                            st.markdown("**Latest headlines**")
                            for h in heads:
                                st.markdown(f"- {h['time']} · [{h['headline']}]({h['url']}) — {h['source']}")
                st.download_button("⬇ Watchlist CSV", df.to_csv(index=False).encode(),
                                   f"watchlist_{datetime.now(IST):%Y%m%d}.csv", "text/csv")
                if st.button("📲 Send brief to WhatsApp"):
                    radar_now = st.session_state.get("radar", (None,))[0]
                    msg = build_whatsapp_report(radar_now, df, cues, ctx)
                    for line in send_whatsapp(msg, wa_config(st)):
                        (st.success if "sent" in line else st.error)(line)
                if all_rows := df.attrs.get("all"):
                    with st.expander("All scored items"):
                        st.dataframe(pd.DataFrame(all_rows).sort_values("conviction", ascending=False),
                                     width="stretch", hide_index=True)

                st.subheader("Live triggers (after 09:30 IST)")
                or_min = st.select_slider("Opening range (min)", [5, 15, 30], 15)
                if st.button("🔄 Check live signals"):
                    sigs = [live_signal(r.symbol, r.bias, or_min) for _, r in df.iterrows()]
                    st.dataframe(pd.DataFrame(sigs), width="stretch", hide_index=True)
                    st.caption("yfinance intraday is ~15 min delayed — confirm on your broker chart.")

    # ---------------- Long-term screener ----------------
    with tab_lt:
        longterm_tab(st)

    st.divider()
    with st.expander("⚠️ Caution & disclaimer", expanded=False):
        st.markdown(CAUTION_FULL)
    st.caption("Trading is injurious to financial health. Not investment advice. "
               "Data: public RSS feeds, NSE/BSE announcements, yfinance (delayed).")


# --------------------------------------------------------------------------- #
def _cli(paths: list[str], fetch: bool = True, news: bool = False):
    text = ""
    for p in paths:
        if p.lower().endswith((".jpg", ".jpeg", ".png")):
            with open(p, "rb") as f:
                text += ocr_image(f.read()) + f"\n{IMG_SEP}\n"
        else:
            with open(p, encoding="utf-8") as f:
                text += f.read() + "\n\n"
    radar = None
    pd.set_option("display.width", 220, "display.max_colwidth", 90)
    if news:
        radar, status = gather_news()
        print(status.to_string(index=False), "\n")
        print(articles_df(radar, 20)[["#", "impact", "sentiment", "stocks", "headline", "why"]].to_string(index=False))
        print("\nBrief:", market_brief(radar), "\n")
    df, parsed, cues, ctx, _ = run_pipeline(text, fetch=fetch, radar=radar)
    tone, notes = market_tone(cues, ctx)
    print(f"Parsed {len(parsed)} items | tone {tone} | " + " · ".join(notes))
    print(f"F&O ban: {cues.fno_ban}\n")
    print("CAUTION: Trading is injurious to financial health. >70% of individual intraday traders "
          "lost money in FY23 (SEBI). Not investment advice.\n")
    if not df.empty:
        print(df[["symbol", "bias", "conviction", "tags", "deal_pct_mcap", "plan"]].to_string(index=False))


def _in_streamlit() -> bool:
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        return get_script_run_ctx() is not None
    except Exception:
        return False


if _in_streamlit():
    streamlit_app()
elif __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if "--pipeline" in sys.argv:                   # used by .github/workflows/data-pipeline.yml
        mode = sys.argv[sys.argv.index("--pipeline") + 1]
        out = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else "data"
        for line in pipeline(mode, out, notify="--no-notify" not in sys.argv):
            print(line)
    elif "--signals" in sys.argv:                    # live triggers for today's watchlist → WhatsApp
        radar, _ = gather_news()
        df, *_ = run_pipeline("", fetch=True, radar=radar)
        msg = build_signals_message(df) if not df.empty else "No watchlist today."
        print(msg)
        if "--whatsapp" in sys.argv:
            print("\n".join(send_whatsapp(msg, wa_config())))
    elif "--whatsapp" in sys.argv:                 # morning brief → WhatsApp
        text = ""
        for p_ in args:
            if p_.lower().endswith((".jpg", ".jpeg", ".png")):
                with open(p_, "rb") as f:
                    text += ocr_image(f.read()) + f"\n{IMG_SEP}\n"
            elif os.path.exists(p_):
                with open(p_, encoding="utf-8") as f:
                    text += f.read()
        radar, status = gather_news()
        print(status.to_string(index=False))
        df, parsed, cues, ctx, _ = run_pipeline(text, fetch=True, radar=radar)
        msg = build_whatsapp_report(radar, df, cues, ctx)
        print("\n" + msg + "\n")
        print("\n".join(send_whatsapp(msg, wa_config())))
    elif "--longterm" in sys.argv:
        syms, src = load_index_symbols("Nifty 100") if not args else (args, "custom")
        res = run_longterm(syms)
        pd.set_option("display.width", 220, "display.max_colwidth", 80)
        print(f"Universe: {src}, {len(res)} scored\n")
        if not res.empty:
            print(res[["symbol", "bucket", "score", "red_flags", "thesis"]].head(25).to_string(index=False))
    elif "--hash-password" in sys.argv:
        import getpass
        pw = getpass.getpass("New password: ")
        if pw != getpass.getpass("Repeat: ") or len(pw) < 8:
            sys.exit("Passwords don't match or are shorter than 8 characters.")
        print("\nPaste into secrets.toml:\npassword_hash = \"" + hash_password(pw) + "\"")
    elif not args and "--news" not in sys.argv:
        print(__doc__)
    else:
        _cli(args, fetch="--offline" not in sys.argv, news="--news" in sys.argv)
