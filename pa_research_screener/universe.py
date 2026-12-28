"""Curated US liquid stock universe ($3B-$100B focus + liquid sector leaders) for Stage 1 scanning."""

from __future__ import annotations

from pathlib import Path


# Diversified US liquid mid/large-cap equities spanning key sectors (focus on $3B-$100B range
# with high daily dollar volume >= $50M). Users can override via --symbols or --universe-file.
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


def load_universe_symbols(
    *,
    symbols: list[str] | None = None,
    universe_file: str | Path | None = None,
) -> list[str]:
    """Resolve target symbols from CLI list, local text/CSV file, or built-in US universe."""
    if symbols:
        raw = symbols
    elif universe_file is not None:
        path = Path(universe_file).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"universe file does not exist: {path}")
        raw = []
        for line in path.read_text(encoding="utf-8").splitlines():
            clean = line.strip()
            if not clean or clean.startswith("#"):
                continue
            token = clean.split(",")[0].strip().upper()
            if token and token not in {"SYMBOL", "TICKER"}:
                raw.append(token)
    else:
        raw = list(DEFAULT_US_LIQUID_UNIVERSE)

    seen: set[str] = set()
    ordered: list[str] = []
    for item in raw:
        sym = item.strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            ordered.append(sym)
    return ordered
