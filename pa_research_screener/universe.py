"""Curated US liquid stock universes (160 core / 350+ expanded), sector ETFs, and watchlist importer."""

from __future__ import annotations

from pathlib import Path
import re


MARKET_BENCHMARK_ETFS: tuple[str, ...] = ("SPY", "QQQ", "IWM")

SECTOR_ETFS: dict[str, str] = {
    "Semiconductors": "SMH",
    "Technology": "XLK",
    "Communication": "XLC",
    "Consumer Discretionary": "XLY",
    "Consumer Staples": "XLP",
    "Industrials": "XLI",
    "Financials": "XLF",
    "Healthcare": "XLV",
    "Energy": "XLE",
    "Materials": "XLB",
    "Utilities": "XLU",
    "Real Estate": "XLRE",
}

ALL_CONTEXT_ETFS: tuple[str, ...] = tuple(
    dict.fromkeys([*MARKET_BENCHMARK_ETFS, *SECTOR_ETFS.values()])
)

# Sector-grouped liquid US equity universe (~360 tickers spanning $3B-$100B core mid/large caps
# plus major S&P 500 / Nasdaq 100 leaders for high-recall Stage 1 PA screening).
SECTOR_UNIVERSE: dict[str, tuple[str, ...]] = {
    "Semiconductors": (
        "NVDA", "AVGO", "AMD", "QCOM", "TXN", "AMAT", "LRCX", "KLAC", "MU", "ADI",
        "MRVL", "MPWR", "ON", "ENTG", "TER", "SNPS", "CDNS", "COHR", "LITE", "FN",
        "LSCC", "RMBS", "SWKS", "NXPI", "MCHP", "QRVO", "CRDO", "ALAB", "ARM", "TSM",
        "ASML", "SMCI", "WDC", "STX", "PSTG", "MKSI", "ACLS", "CAMT", "ONTO", "AMKR",
    ),
    "Technology": (
        "AAPL", "MSFT", "ORCL", "CRM", "ADBE", "NOW", "INTU", "IBM", "ACN", "PLTR",
        "ANET", "CRWD", "PANW", "FTNT", "ZS", "NET", "DDOG", "SNOW", "MDB", "TEAM",
        "HUBS", "WDAY", "VEEV", "APP", "IOT", "GTLB", "CFLT", "OKTA", "DOCU", "ESTC",
        "CYBR", "S", "MNDY", "TOST", "BILL", "DT", "GWRE", "TYL", "PCOR", "FICO",
        "DELL", "HPE", "NTAP", "CSCO", "MSI", "KEYS", "ZBRA", "TRMB", "PTC", "ANSS",
        "CDW", "EPAM", "GEN", "AKAM", "FFIV", "JNPR", "CRWV", "PATH", "BRZE", "DOCN",
    ),
    "Communication": (
        "META", "GOOGL", "NFLX", "DIS", "TMUS", "VZ", "T", "CMCSA", "CHTR", "EA",
        "TTWO", "RBLX", "SPOT", "TTD", "PINS", "SNAP", "ROKU", "RDDT", "LYV", "OMC",
        "IPG", "WBD", "FOXA", "NYT", "MTCH", "ZG", "CARG",
    ),
    "Consumer Discretionary": (
        "AMZN", "TSLA", "HD", "LOW", "MCD", "SBUX", "NKE", "TJX", "BKNG", "ABNB",
        "EXPE", "MAR", "HLT", "RCL", "CCL", "NCLH", "CMG", "CAVA", "DPZ", "YUM",
        "TXRH", "WING", "DRI", "DECK", "ONON", "LULU", "ULTA", "WSM", "RH", "ETSY",
        "ANF", "BURL", "FIVE", "ROST", "ORLY", "AZO", "TSCO", "GM", "F", "RIVN",
        "DHI", "LEN", "PHM", "TOL", "NVR", "DKNG", "WYNN", "LVS", "MGM", "DASH",
        "DUOL", "CVNA", "EBAY", "CHWY", "BROS", "SHAK",
    ),
    "Consumer Staples": (
        "WMT", "COST", "PG", "KO", "PEP", "PM", "MO", "MDLZ", "CL", "KMB",
        "GIS", "HSY", "SJM", "KHC", "KR", "TGT", "DG", "DLTR", "EL", "MNST",
        "CELH", "STZ", "BF.B", "SYY", "ADM", "BG", "TSN", "CHD", "CLX", "CASY",
    ),
    "Industrials": (
        "GE", "CAT", "RTX", "HON", "UNP", "DE", "LMT", "BA", "NOC", "GD",
        "VRT", "ETN", "PWR", "EME", "FIX", "URI", "TDG", "HEI", "AXON", "LHX",
        "LDOS", "KTOS", "CARR", "TT", "GWW", "FAST", "ODFL", "JBHT", "CSX", "NSC",
        "FDX", "UPS", "DAL", "UAL", "AAL", "LUV", "GEV", "AOS", "XYL", "IR",
        "ROK", "PH", "CMI", "PCAR", "EMR", "ITW", "DOV", "AME", "ROP", "HUBB",
        "BLDR", "MAS", "WSO", "SAIA", "XPO", "RSG", "WM", "WCN", "HWM", "CPRT",
    ),
    "Financials": (
        "JPM", "BAC", "WFC", "C", "GS", "MS", "BLK", "SCHW", "AXP", "V",
        "MA", "PYPL", "FI", "FIS", "GPN", "HOOD", "COIN", "SOFI", "XYZ", "AFRM",
        "LPLA", "IBKR", "RJF", "NDAQ", "ICE", "CME", "CBOE", "MSCI", "SPGI", "MCO",
        "KNSL", "PGR", "CB", "TRV", "ALL", "AIG", "MET", "PRU", "AFL", "MMC",
        "AON", "AJG", "BRO", "COF", "DFS", "SYF", "USB", "PNC", "TFC", "FITB",
        "APO", "KKR", "BX", "ARES", "CG", "TROW",
    ),
    "Healthcare": (
        "LLY", "UNH", "JNJ", "ABBV", "MRK", "TMO", "ABT", "DHR", "AMGN", "GILD",
        "ISRG", "SYK", "BSX", "MDT", "EW", "DXCM", "PODD", "IDXX", "ALGN", "HOLX",
        "RMD", "STE", "VRTX", "REGN", "BIIB", "ALNY", "ARGX", "PCVX", "EXAS", "NTRA",
        "MEDP", "IQV", "BBIO", "SMMT", "INSM", "NBIX", "SRPT", "UTHR", "CI", "ELV",
        "HUM", "CVS", "MCK", "COR", "CAH", "HCA", "ZTS", "BDX", "GEHC", "WAT",
        "A", "MTD", "RGEN", "RVTY", "BIO",
    ),
    "Energy": (
        "XOM", "CVX", "COP", "EOG", "SLB", "MPC", "PSX", "VLO", "OXY", "FANG",
        "DVN", "HAL", "BKR", "TRGP", "OKE", "WMB", "KMI", "LNG", "EQT", "CTRA",
        "APA", "PR", "MTDR", "CHRD", "SM", "OVV", "FTI", "NOV", "EXE",
    ),
    "Materials": (
        "LIN", "SHW", "APD", "ECL", "FCX", "NEM", "NUE", "STLD", "RS", "CLF",
        "AA", "SCCO", "MLM", "VMC", "CRH", "EXP", "MP", "ALB", "CF", "MOS",
        "NTR", "DD", "DOW", "LYB", "PPG", "RPM", "AVY", "PKG", "IP", "CCJ",
    ),
    "Utilities": (
        "NEE", "SO", "DUK", "CEG", "VST", "NRG", "AEP", "SRE", "D", "EXC",
        "PEG", "XEL", "ED", "ETR", "PCG", "WEC", "AWK", "DTE", "EIX", "TLN",
    ),
    "Real Estate": (
        "PLD", "AMT", "EQIX", "DLR", "WELL", "SPG", "O", "PSA", "EXR", "AVB",
        "EQR", "VICI", "IRM", "SBAC", "CCI", "CBRE", "CSGP", "BXP", "WY",
    ),
}

# Preserve backward-compatible 160-symbol core focus universe.
DEFAULT_US_LIQUID_UNIVERSE: tuple[str, ...] = (
    # Semiconductors & Hardware
    "COHR", "MRVL", "MPWR", "ON", "ENTG", "TER", "SNPS", "CDNS", "ANET", "SMCI",
    "LITE", "FN", "LSCC", "RMBS", "SWKS", "NXPI", "MCHP", "WDC", "STX", "PSTG",
    # Software, Cloud & Cybersecurity
    "CRWD", "PANW", "FTNT", "ZS", "NET", "DDOG", "SNOW", "MDB", "TEAM", "HUBS",
    "WDAY", "VEEV", "TTD", "APP", "IOT", "GTLB", "CFLT", "OKTA", "DOCU", "ESTC",
    "CYBR", "S", "MNDY", "TOST", "BILL", "DT", "GWRE", "TYL", "PCOR", "FICO",
    # Internet, Consumer & Media
    "RBLX", "DUOL", "DASH", "ABNB", "EXPE", "MAR", "HLT", "RCL", "CCL", "CMG",
    "CAVA", "DECK", "ONON", "LULU", "ULTA", "WSM", "RH", "ETSY", "PINS", "SNAP",
    "SPOT", "ROKU", "DKNG", "WYNN", "LVS", "DPZ", "TXRH", "WING", "BURL", "FIVE",
    # Industrials, Aerospace, Defense & Power
    "VRT", "ETN", "PWR", "EME", "FIX", "URI", "TDG", "HEI", "AXON", "LHX",
    "LDOS", "KTOS", "CARR", "TT", "GWW", "FAST", "ODFL", "JBHT", "CSX", "NSC",
    "GEV", "CEG", "VST", "NRG", "FSLR", "ENPH", "AOS", "XYL", "IR", "ROK",
    # Financials & Fintech
    "HOOD", "COIN", "SOFI", "XYZ", "AFRM", "PYPL", "FI", "FIS", "GPN", "LPLA",
    "IBKR", "RJF", "NDAQ", "ICE", "CME", "CBOE", "MSCI", "SPGI", "MCO", "KNSL",
    # Healthcare & MedTech
    "ISRG", "DXCM", "PODD", "IDXX", "ALGN", "HOLX", "RMD", "STE", "EW", "BSX",
    "VRTX", "REGN", "BIIB", "ALNY", "ARGX", "PCVX", "EXAS", "NTRA", "MEDP", "IQV",
    # Energy & Materials
    "FANG", "DVN", "EOG", "SLB", "HAL", "BKR", "TRGP", "OKE", "LNG", "EQT",
    "FCX", "NEM", "NUE", "STLD", "MLM", "VMC", "MP", "ALB", "CF", "CCJ",
)


def _build_expanded_universe() -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for tickers in SECTOR_UNIVERSE.values():
        for sym in tickers:
            if sym not in seen:
                seen.add(sym)
                ordered.append(sym)
    for sym in DEFAULT_US_LIQUID_UNIVERSE:
        if sym not in seen:
            seen.add(sym)
            ordered.append(sym)
    return tuple(ordered)


EXPANDED_US_LIQUID_UNIVERSE: tuple[str, ...] = _build_expanded_universe()

SYMBOL_SECTOR_MAP: dict[str, tuple[str, str]] = {
    sym: (sector, SECTOR_ETFS[sector])
    for sector, tickers in SECTOR_UNIVERSE.items()
    for sym in tickers
}

_EXCHANGE_PREFIX_RE = re.compile(r"^(?:NASDAQ|NYSE|AMEX|ARCA|BATS|US|CBOE)[:.]", re.IGNORECASE)


def normalize_watchlist_token(raw_token: str) -> str:
    """Parse plain tickers or TradingView-exported tokens like 'NASDAQ:NVDA' or 'US.AAPL'."""
    token = raw_token.strip().strip('"').strip("'").upper()
    if not token or token in {"SYMBOL", "TICKER", "EXCHANGE:SYMBOL"}:
        return ""
    token = _EXCHANGE_PREFIX_RE.sub("", token)
    # Reject obvious non-ticker strings/headings
    if not re.fullmatch(r"[A-Z]{1,6}(?:[.-][A-Z])?", token):
        return ""
    return token


def get_symbol_sector(symbol: str) -> tuple[str, str]:
    """Return (sector_name, sector_etf) for a US ticker, or ('unknown', '')."""
    return SYMBOL_SECTOR_MAP.get(symbol.strip().upper(), ("unknown", ""))


def load_universe_symbols(
    *,
    symbols: list[str] | None = None,
    universe_file: str | Path | None = None,
    preset: str = "core160",
    include_benchmarks: bool = False,
) -> list[str]:
    """Resolve target symbols from CLI list, TradingView/CSV file, or built-in preset."""
    if symbols:
        raw = [normalize_watchlist_token(s) for s in symbols]
    elif universe_file is not None:
        path = Path(universe_file).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"universe file does not exist: {path}")
        raw = []
        text = path.read_text(encoding="utf-8-sig")
        for line in text.splitlines():
            clean = line.strip()
            if not clean or clean.startswith("#"):
                continue
            # Support both comma-separated TradingView exports (single-line or CSV rows)
            parts = [p.strip() for p in clean.split(",") if p.strip()]
            if len(parts) > 1 and all(normalize_watchlist_token(p) for p in parts[:3]):
                raw.extend(normalize_watchlist_token(p) for p in parts)
            else:
                tok = normalize_watchlist_token(parts[0])
                if tok:
                    raw.append(tok)
    else:
        preset_key = preset.strip().lower()
        if preset_key == "expanded":
            raw = list(EXPANDED_US_LIQUID_UNIVERSE)
        elif preset_key == "benchmarks":
            raw = list(ALL_CONTEXT_ETFS)
        elif preset_key == "core160":
            raw = list(DEFAULT_US_LIQUID_UNIVERSE)
        else:
            raise ValueError(f"unsupported universe preset: {preset!r} (use core160, expanded, benchmarks)")

    if include_benchmarks:
        raw = [*raw, *ALL_CONTEXT_ETFS]

    seen: set[str] = set()
    ordered: list[str] = []
    for sym in raw:
        if sym and sym not in seen:
            seen.add(sym)
            ordered.append(sym)
    return ordered
