"""
Step 1: Hybrid EOD Momentum Screener (Nifty 500 + NSE F&O, with Sector Cap)
Combines:
  1. Official NSE Nifty 500 constituent CSV (with Industry sector labels)
     + Official NSE F&O permitted lot-size CSV (fo_mktlots.csv) / NSE API fallback
  2. yfinance chunked 1Y adjusted OHLCV + fundamental ratios (for capped survivors only)
  3. Official NSE sec_bhavdata_full CSV for delivery surge (10-day baseline, cached)
  4. Official NSE MCP server (nse-bhavcopy) for market breadth, corporate actions & EOD check

Research & educational screener only -- not investment advice.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import time
from collections import Counter
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

try:
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    MCP_AVAILABLE = True
except ImportError:
    MCP_AVAILABLE = False

IST = ZoneInfo("Asia/Kolkata")

# Official NSE constituent CSVs (primary + archive/index fallbacks)
NIFTY500_CSV_URLS = [
    "https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://archives.nseindia.com/content/indices/ind_nifty500list.csv",
    "https://niftyindices.com/IndexConstituent/ind_nifty500list.csv",
]
NIFTY200_CSV_URLS = [
    "https://nsearchives.nseindia.com/content/indices/ind_nifty200list.csv",
    "https://archives.nseindia.com/content/indices/ind_nifty200list.csv",
    "https://niftyindices.com/IndexConstituent/ind_nifty200list.csv",
]
FNO_MKTLOTS_URLS = [
    "https://nsearchives.nseindia.com/content/fo/fo_mktlots.csv",
    "https://archives.nseindia.com/content/fo/fo_mktlots.csv",
]
FNO_API_URL = "https://www.nseindia.com/api/equity-stockIndices?index=SECURITIES%20IN%20F%26O"
NSE_HOME_URL = "https://www.nseindia.com/"

BHAVDATA_URL_TMPL = (
    "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{ddmmyyyy}.csv"
)
NSE_BHAVCOPY_MCP_URL = "https://mcp.nseindia.in/bhavcopy/cm/mcp"

CACHE_DIR = Path("data/bhavcopy_cache")
UNIVERSE_CACHE_DIR = Path("data/universe_cache")
OUTPUT_DIR = Path("output")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/json,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

EXCLUDED_FNO_INDICES = {
    "NIFTY",
    "BANKNIFTY",
    "FINNIFTY",
    "MIDCPNIFTY",
    "NIFTYNXT50",
    "NIFTYNEXT50",
    "NIFTYIT",
}
SYMBOL_RE = re.compile(r"^[A-Z0-9&-]{1,20}$")

# Map Yahoo Finance sector strings into NSE Industry-aligned buckets
# so F&O-only stocks (outside Nifty 500 CSV) share the same sector cap buckets.
YAHOO_TO_NSE_SECTOR = {
    "technology": "Information Technology",
    "information technology": "Information Technology",
    "financial services": "Financial Services",
    "financials": "Financial Services",
    "healthcare": "Healthcare",
    "consumer cyclical": "Consumer Discretionary",
    "consumer defensive": "Fast Moving Consumer Goods",
    "industrials": "Capital Goods",
    "basic materials": "Metals & Mining",
    "energy": "Oil Gas & Consumable Fuels",
    "utilities": "Power",
    "real estate": "Realty",
    "communication services": "Telecommunication",
}

# Environment-overridable defaults (easy to tune via GitHub Actions vars without editing code)
def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


DEFAULT_UNIVERSE = (os.getenv("SCAN_UNIVERSE") or "combined").strip().lower() or "combined"
DEFAULT_MAX_PER_SECTOR = _env_int("MAX_PER_SECTOR", 2)
DEFAULT_MAX_SHORTLIST = _env_int("MAX_SHORTLIST", 12)
DEFAULT_MAX_FUND_CHECKS = _env_int("MAX_FUND_CHECKS", 45)
YF_CHUNK_SIZE = 100
MCP_TIMEOUT_SEC = 90

STRICT_CFG: dict[str, Any] = {
    "min_rsi": 55.0,
    "max_rsi": 74.0,
    "min_atr_pct": 1.8,
    "min_avg_turnover_cr": 5.0,  # Liquidity guard for Nifty 500 small/mid caps
    "min_vol_ratio": 1.3,
    "min_deliv_ratio": 1.3,
    "max_dist_20d_high_pct": -3.0,
    "require_above_ema200": True,
    "min_rev_growth_pct": 10.0,
    "min_eps_growth_pct": 10.0,
    "min_roe_pct": 12.0,
    "max_de_ratio": 1.0,
    "delivery_lookback_days": 11,
    "max_per_sector": DEFAULT_MAX_PER_SECTOR,
    "max_shortlist": DEFAULT_MAX_SHORTLIST,
    "max_fund_checks": DEFAULT_MAX_FUND_CHECKS,
}

RELAXED_CFG: dict[str, Any] = {
    **STRICT_CFG,
    "min_rsi": 50.0,
    "max_rsi": 76.0,
    "min_atr_pct": 1.5,
    "min_avg_turnover_cr": 2.0,
    "min_vol_ratio": 1.1,
    "min_deliv_ratio": 1.1,
    "max_dist_20d_high_pct": -6.0,
    "min_rev_growth_pct": 0.0,
    "min_eps_growth_pct": 0.0,
    "min_roe_pct": 8.0,
    "max_de_ratio": 1.5,
}

VALID_UNIVERSES = ("combined", "nifty500", "fno", "nifty200")
logging.getLogger("mcp.client.streamable_http").setLevel(logging.ERROR)


def now_ist() -> datetime:
    return datetime.now(IST)


def _normalize_universe_name(name: str | None) -> str:
    val = (name or DEFAULT_UNIVERSE).strip().lower().replace("&", "").replace(" ", "").replace("_", "")
    aliases = {
        "combined": "combined",
        "all": "combined",
        "nifty500fo": "combined",
        "nifty500andfo": "combined",
        "nifty500fno": "combined",
        "nifty500": "nifty500",
        "n500": "nifty500",
        "fno": "fno",
        "fo": "fno",
        "nsefo": "fno",
        "nifty200": "nifty200",
        "n200": "nifty200",
    }
    return aliases.get(val, "combined")


def _universe_display_label(universe: str) -> str:
    return {
        "combined": "NIFTY 500 + NSE F&O",
        "nifty500": "NIFTY 500",
        "fno": "NSE F&O",
        "nifty200": "NIFTY 200",
    }.get(universe, universe.upper())


# ---------------------------------------------------------------------------
# 1. Universe Loaders & Parsers (Nifty 500 + Nifty 200 + NSE F&O)
# ---------------------------------------------------------------------------
def _parse_index_csv(raw_text: str) -> tuple[list[str], dict[str, str]]:
    """Parse NSE constituent CSV into sorted symbols and symbol -> Industry map."""
    df = pd.read_csv(StringIO(raw_text), dtype=str)
    df.columns = [c.strip() for c in df.columns]
    if "Symbol" not in df.columns:
        raise ValueError("Missing 'Symbol' column in index CSV")

    industry_col = "Industry" if "Industry" in df.columns else None
    symbols: set[str] = set()
    industry_map: dict[str, str] = {}

    for _, row in df.iterrows():
        sym = str(row["Symbol"]).strip().upper()
        if not sym or sym == "NAN" or not SYMBOL_RE.match(sym):
            continue
        symbols.add(sym)
        if industry_col:
            ind = str(row[industry_col]).strip()
            if ind and ind.upper() != "NAN":
                industry_map[sym] = ind

    return sorted(symbols), industry_map


def _parse_fo_mktlots_csv(raw_text: str) -> list[str]:
    """Parse NSE fo_mktlots.csv into sorted unique equity F&O underlying symbols."""
    symbols: set[str] = set()
    sym_col_idx: int | None = None

    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        upper_parts = [p.upper() for p in parts]

        # Detect header row dynamically (format can include banner lines above it)
        if "SYMBOL" in upper_parts and any(h in upper_parts for h in ("UNDERLYING", "SERIAL NUMBER", "SL.NO")):
            sym_col_idx = upper_parts.index("SYMBOL")
            continue
        if upper_parts and upper_parts[0] == "UNDERLYING" and len(upper_parts) >= 2 and upper_parts[1] == "SYMBOL":
            sym_col_idx = 1
            continue

        if sym_col_idx is None:
            continue
        if any("DERIVATIVES ON INDIVIDUAL" in p for p in upper_parts):
            continue
        if len(parts) <= sym_col_idx:
            continue

        sym = upper_parts[sym_col_idx]
        if (
            not sym
            or sym in EXCLUDED_FNO_INDICES
            or sym.startswith(("SYMBOL", "DERIVATIVES", "UNDERLYING"))
            or not SYMBOL_RE.match(sym)
        ):
            continue
        symbols.add(sym)

    return sorted(symbols)


def _download_with_cache(
    urls: list[str],
    cache_name: str,
    parser_fn: Any,
    min_count: int,
    label: str,
) -> Any:
    UNIVERSE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path = UNIVERSE_CACHE_DIR / cache_name

    for url in urls:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            if resp.status_code != 200 or not resp.text.strip():
                continue
            parsed = parser_fn(resp.text)
            count = len(parsed[0]) if isinstance(parsed, tuple) else len(parsed)
            if count >= min_count:
                cache_path.write_text(resp.text, encoding="utf-8")
                print(f"[Universe] Loaded {count} {label} symbols from {url}")
                return parsed
        except Exception as exc:
            print(f"[Universe] Warning: {label} fetch failed from {url} ({exc}).")

    if cache_path.exists():
        try:
            parsed = parser_fn(cache_path.read_text(encoding="utf-8", errors="ignore"))
            count = len(parsed[0]) if isinstance(parsed, tuple) else len(parsed)
            if count >= min_count:
                print(f"[Universe] Using cached {label} list ({count} symbols) from {cache_path}.")
                return parsed
        except Exception:
            pass

    return ([], {}) if label.startswith("Nifty") else []


def fetch_fno_symbols() -> list[str]:
    """Load active NSE F&O equity underlyings via fo_mktlots.csv with NSE API fallback."""
    symbols = _download_with_cache(
        FNO_MKTLOTS_URLS,
        "fo_mktlots.csv",
        _parse_fo_mktlots_csv,
        min_count=100,
        label="NSE F&O",
    )
    if symbols:
        return symbols

    # Secondary fallback: NSE public API with warm-up session cookie
    try:
        sess = requests.Session()
        sess.headers.update(HEADERS)
        sess.get(NSE_HOME_URL, timeout=15)
        resp = sess.get(FNO_API_URL, timeout=20)
        resp.raise_for_status()
        rows = (resp.json() or {}).get("data", [])
        parsed = sorted(
            {
                str(r.get("symbol", "")).strip().upper()
                for r in rows
                if r.get("symbol")
                and str(r.get("symbol")).strip().upper() not in EXCLUDED_FNO_INDICES
                and SYMBOL_RE.match(str(r.get("symbol")).strip().upper())
            }
        )
        if len(parsed) >= 100:
            print(f"[Universe] Loaded {len(parsed)} NSE F&O symbols via NSE API fallback.")
            return parsed
    except Exception as exc:
        print(f"[Universe] Warning: NSE F&O API fallback failed ({exc}).")

    return []


def fetch_universe(universe: str = "combined") -> dict[str, Any]:
    """
    Build the requested symbol universe and NSE industry map.
    Returns dict with:
      symbols, nifty500_set, fno_set, nse_industry_map, universe, counts
    """
    u = _normalize_universe_name(universe)

    nifty500_syms: list[str] = []
    nifty200_syms: list[str] = []
    fno_syms: list[str] = []
    industry_map: dict[str, str] = {}

    if u in ("combined", "nifty500"):
        nifty500_syms, ind500 = _download_with_cache(
            NIFTY500_CSV_URLS,
            "ind_nifty500list.csv",
            _parse_index_csv,
            min_count=400,
            label="Nifty 500",
        )
        industry_map.update(ind500)

    if u == "nifty200" or (u == "combined" and not nifty500_syms):
        nifty200_syms, ind200 = _download_with_cache(
            NIFTY200_CSV_URLS,
            "ind_nifty200list.csv",
            _parse_index_csv,
            min_count=150,
            label="Nifty 200",
        )
        for k, v in ind200.items():
            industry_map.setdefault(k, v)

    if u in ("combined", "fno"):
        fno_syms = fetch_fno_symbols()
        # Pull Nifty 500 CSV solely for sector labels if running F&O-only
        if u == "fno" and not industry_map:
            _, ind500 = _download_with_cache(
                NIFTY500_CSV_URLS,
                "ind_nifty500list.csv",
                _parse_index_csv,
                min_count=400,
                label="Nifty 500 (industry lookup)",
            )
            industry_map.update(ind500)

    nifty500_set = set(nifty500_syms)
    fno_set = set(fno_syms)

    if u == "nifty500":
        combined_syms = sorted(nifty500_set)
    elif u == "fno":
        combined_syms = sorted(fno_set)
    elif u == "nifty200":
        combined_syms = sorted(nifty200_syms)
    else:
        combined_syms = sorted(nifty500_set | fno_set | set(nifty200_syms))

    if not combined_syms:
        fallback = [
            "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK",
            "SBIN", "BHARTIARTL", "LT", "BAJFINANCE", "MARUTI",
            "BEL", "HAL", "NTPC", "SUNPHARMA", "M&M",
            "BDL", "BHEL", "MAZDOCK", "TATASTEEL", "RVNL",
        ]
        print(f"[Universe] Warning: all live downloads failed; using {len(fallback)}-stock fallback list.")
        combined_syms = sorted(fallback)

    counts = {
        "total_unique": len(combined_syms),
        "nifty500": len(nifty500_set),
        "fno": len(fno_set),
        "fno_only_outside_nifty500": len(fno_set - nifty500_set) if nifty500_set else 0,
    }
    print(
        f"[Universe] Mode={_universe_display_label(u)} | Total unique={counts['total_unique']} "
        f"(Nifty 500={counts['nifty500']}, F&O={counts['fno']}, "
        f"F&O-only={counts['fno_only_outside_nifty500']})"
    )
    return {
        "universe": u,
        "universe_label": _universe_display_label(u),
        "symbols": combined_syms,
        "nifty500_set": nifty500_set,
        "fno_set": fno_set,
        "nse_industry_map": industry_map,
        "counts": counts,
    }


# ---------------------------------------------------------------------------
# 2. NSE Delivery Bhavcopy Downloader & Cache (sec_bhavdata_full)
# ---------------------------------------------------------------------------
def _parse_bhavdata_csv(raw_text: str, expected_date: date) -> pd.DataFrame | None:
    """Parse sec_bhavdata_full CSV, keep EQ series, and verify DATE1 matches expected_date."""
    try:
        df = pd.read_csv(StringIO(raw_text), dtype=str)
    except Exception:
        return None

    df.columns = [c.strip() for c in df.columns]
    required = {"SYMBOL", "SERIES", "DATE1", "TTL_TRD_QNTY", "DELIV_QTY", "DELIV_PER"}
    if not required.issubset(df.columns):
        return None

    for col in ["SYMBOL", "SERIES", "DATE1", "TTL_TRD_QNTY", "DELIV_QTY", "DELIV_PER"]:
        df[col] = df[col].astype(str).str.strip()

    df = df[df["SERIES"] == "EQ"].copy()
    if df.empty:
        return None

    sample_dates = pd.to_datetime(df["DATE1"], format="%d-%b-%Y", errors="coerce").dt.date
    if sample_dates.dropna().empty or sample_dates.mode().iloc[0] != expected_date:
        return None

    df["TRADE_DATE"] = expected_date
    for col in ["TTL_TRD_QNTY", "DELIV_QTY", "DELIV_PER"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")

    return df[["SYMBOL", "TRADE_DATE", "TTL_TRD_QNTY", "DELIV_QTY", "DELIV_PER"]].dropna(
        subset=["SYMBOL", "DELIV_QTY"]
    )


def build_delivery_baseline(lookback_sessions: int = 11) -> pd.DataFrame:
    """Fetch & cache latest `lookback_sessions` trading days of NSE delivery data."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    frames: list[pd.DataFrame] = []
    seen_dates: set[date] = set()

    d = now_ist().date()
    attempts = 0
    while len(frames) < lookback_sessions and attempts < 35:
        attempts += 1
        if d.weekday() >= 5:
            d -= timedelta(days=1)
            continue

        ddmmyyyy = d.strftime("%d%m%Y")
        cache_path = CACHE_DIR / f"sec_bhavdata_full_{ddmmyyyy}.csv"
        raw_text: str | None = None

        if cache_path.exists():
            raw_text = cache_path.read_text(encoding="utf-8", errors="ignore")
        else:
            url = BHAVDATA_URL_TMPL.format(ddmmyyyy=ddmmyyyy)
            try:
                resp = requests.get(url, headers=HEADERS, timeout=20)
                if resp.status_code == 200 and "SYMBOL" in resp.text[:300]:
                    parsed_check = _parse_bhavdata_csv(resp.text, d)
                    if parsed_check is not None:
                        cache_path.write_text(resp.text, encoding="utf-8")
                        frames.append(parsed_check)
                        seen_dates.add(d)
                time.sleep(0.35)
            except requests.RequestException:
                pass
            d -= timedelta(days=1)
            continue

        if raw_text and d not in seen_dates:
            parsed = _parse_bhavdata_csv(raw_text, d)
            if parsed is not None:
                frames.append(parsed)
                seen_dates.add(d)
        d -= timedelta(days=1)

    if not frames:
        print("[Delivery] Warning: no sec_bhavdata_full files available; delivery filter skipped.")
        return pd.DataFrame()

    combined = pd.concat(frames, ignore_index=True).sort_values(["SYMBOL", "TRADE_DATE"])
    latest_date = combined["TRADE_DATE"].max()
    print(f"[Delivery] Loaded {len(frames)} trading sessions (latest: {latest_date}).")

    rows = []
    for sym, grp in combined.groupby("SYMBOL"):
        if grp["TRADE_DATE"].iloc[-1] != latest_date or len(grp) < 4:
            continue
        latest = grp.iloc[-1]
        prior = grp.iloc[:-1].tail(10)
        avg_deliv = prior["DELIV_QTY"].mean()
        avg_deliv_per = prior["DELIV_PER"].mean()
        deliv_ratio = (latest["DELIV_QTY"] / avg_deliv) if avg_deliv > 0 else np.nan
        rows.append(
            {
                "symbol": sym,
                "deliv_date": str(latest_date),
                "deliv_qty": int(latest["DELIV_QTY"]),
                "deliv_avg_10d": round(float(avg_deliv), 0),
                "deliv_ratio": round(float(deliv_ratio), 2) if pd.notna(deliv_ratio) else None,
                "deliv_pct": round(float(latest["DELIV_PER"]), 1) if pd.notna(latest["DELIV_PER"]) else None,
                "deliv_pct_avg_10d": round(float(avg_deliv_per), 1) if pd.notna(avg_deliv_per) else None,
            }
        )
    return pd.DataFrame(rows).set_index("symbol")


# ---------------------------------------------------------------------------
# 3. Indicators & Sector Normalization Helpers
# ---------------------------------------------------------------------------
def compute_rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    valid = avg_gain.notna() & avg_loss.notna()
    rsi = rsi.where(avg_loss != 0, 100.0)
    rsi = rsi.where(~((avg_gain == 0) & (avg_loss == 0)), 50.0)
    return rsi.where(valid, np.nan)


def compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    prev_close = df["Close"].shift(1)
    tr = pd.concat(
        [
            df["High"] - df["Low"],
            (df["High"] - prev_close).abs(),
            (df["Low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1 / period, min_periods=period, adjust=False).mean()


def normalize_sector(nse_industry: str | None, yahoo_sector: str | None = None) -> str:
    """Resolve a consistent sector bucket, preferring official NSE Industry."""
    ind = (nse_industry or "").strip()
    if ind and ind.lower() not in ("unknown", "nan", "none"):
        return ind
    ys = (yahoo_sector or "").strip()
    if ys and ys.lower() not in ("unknown", "nan", "none"):
        return YAHOO_TO_NSE_SECTOR.get(ys.lower(), ys)
    return "Unknown"


def _candidate_sort_key(row: dict[str, Any]) -> tuple[float, float, float]:
    return (
        float(row.get("tech_score") or 0.0),
        float(row.get("deliv_ratio") or 0.0),
        float(row.get("rs_3m_vs_nifty") or 0.0),
    )


def pre_cap_for_fundamentals(
    candidates: list[dict[str, Any]],
    max_per_sector: int,
    max_fund_checks: int,
) -> list[dict[str, Any]]:
    """
    Limit how many technical survivors hit Yahoo Finance .info so Nifty 500 scans
    stay fast and avoid 429 rate limits, keeping a 3x buffer per sector.
    """
    if not candidates:
        return []
    ordered = sorted(candidates, key=_candidate_sort_key, reverse=True)
    per_sector_buffer = max_per_sector * 3 if max_per_sector > 0 else 0
    counts: Counter[str] = Counter()
    selected: list[dict[str, Any]] = []

    for row in ordered:
        sec = row.get("sector_bucket") or normalize_sector(row.get("nse_industry"), row.get("sector"))
        if per_sector_buffer > 0 and counts[sec] >= per_sector_buffer:
            continue
        selected.append(row)
        counts[sec] += 1
        if max_fund_checks > 0 and len(selected) >= max_fund_checks:
            break

    if len(selected) < len(ordered):
        print(
            f"[Fund] Pre-capped {len(ordered)} tech hits -> {len(selected)} "
            f"(buffer={per_sector_buffer or 'unlimited'}/sector, max_checks={max_fund_checks})."
        )
    return selected


def apply_sector_cap(
    candidates: list[dict[str, Any]],
    max_per_sector: int,
    max_shortlist: int,
) -> tuple[list[dict[str, Any]], dict[str, int], int]:
    """
    Enforce per-sector diversification cap and overall shortlist size cap.
    Returns (capped_list, sector_distribution_dict, dropped_by_cap_count).
    """
    if not candidates:
        return [], {}, 0

    ordered = sorted(candidates, key=_candidate_sort_key, reverse=True)
    counts: Counter[str] = Counter()
    kept: list[dict[str, Any]] = []
    dropped_by_sector_cap = 0

    for row in ordered:
        sec = row.get("sector_bucket") or normalize_sector(row.get("nse_industry"), row.get("sector"))
        if max_per_sector > 0 and counts[sec] >= max_per_sector:
            dropped_by_sector_cap += 1
            continue
        kept.append(row)
        counts[sec] += 1
        if max_shortlist > 0 and len(kept) >= max_shortlist:
            break

    return kept, dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))), dropped_by_sector_cap


# ---------------------------------------------------------------------------
# 4. Chunked OHLCV Download (reliable for 500+ tickers)
# ---------------------------------------------------------------------------
def _extract_ticker_df(raw_chunk: pd.DataFrame, ticker: str, single_ticker: bool) -> pd.DataFrame | None:
    if raw_chunk is None or raw_chunk.empty:
        return None
    if isinstance(raw_chunk.columns, pd.MultiIndex):
        lvl0 = set(raw_chunk.columns.get_level_values(0))
        if ticker in lvl0:
            return raw_chunk[ticker]
        lvl1 = set(raw_chunk.columns.get_level_values(1))
        if ticker in lvl1:
            return raw_chunk.xs(ticker, level=1, axis=1)
        return None
    return raw_chunk if single_ticker else None


def download_market_data(
    symbols: list[str],
    chunk_size: int = YF_CHUNK_SIZE,
) -> tuple[dict[str, float], dict[str, pd.DataFrame]]:
    """Download Nifty 50 benchmark returns and 1Y adjusted OHLCV in safe batches."""
    print(f"[Tech] Downloading 1Y adjusted daily OHLCV for {len(symbols)} symbols + Nifty 50...")
    nifty_stats = {"last_close": 0.0, "ret_1m": 0.0, "ret_3m": 0.0}
    try:
        nifty = yf.download("^NSEI", period="1y", auto_adjust=True, progress=False)
        if isinstance(nifty.columns, pd.MultiIndex):
            nifty.columns = nifty.columns.get_level_values(0)
        nifty_close = nifty["Close"].dropna()
        if len(nifty_close) >= 2:
            nifty_stats["last_close"] = round(float(nifty_close.iloc[-1]), 2)
        if len(nifty_close) >= 22:
            nifty_stats["ret_1m"] = round(float((nifty_close.iloc[-1] / nifty_close.iloc[-22] - 1) * 100), 2)
        if len(nifty_close) >= 64:
            nifty_stats["ret_3m"] = round(float((nifty_close.iloc[-1] / nifty_close.iloc[-64] - 1) * 100), 2)
    except Exception as exc:
        print(f"[Tech] Warning: Nifty benchmark download failed ({exc}).")

    ticker_frames: dict[str, pd.DataFrame] = {}
    chunks = [symbols[i : i + chunk_size] for i in range(0, len(symbols), chunk_size)]

    for idx, chunk in enumerate(chunks, start=1):
        yf_tickers = [f"{s}.NS" for s in chunk]
        raw_chunk: pd.DataFrame | None = None
        for attempt in (1, 2):
            try:
                raw_chunk = yf.download(
                    yf_tickers,
                    period="1y",
                    auto_adjust=True,
                    group_by="ticker",
                    threads=True,
                    progress=False,
                )
                if raw_chunk is not None and not raw_chunk.empty:
                    break
            except Exception as exc:
                print(f"[Tech] Warning: chunk {idx}/{len(chunks)} attempt {attempt} failed ({exc}).")
            time.sleep(1.0)

        loaded_here = 0
        single = len(yf_tickers) == 1
        if raw_chunk is not None and not raw_chunk.empty:
            for sym in chunk:
                tdf = _extract_ticker_df(raw_chunk, f"{sym}.NS", single)
                if tdf is not None and not tdf.empty:
                    ticker_frames[sym] = tdf
                    loaded_here += 1

        print(f"[Tech] Chunk {idx}/{len(chunks)}: loaded {loaded_here}/{len(chunk)} symbols.")
        if idx < len(chunks):
            time.sleep(0.5)

    return nifty_stats, ticker_frames


# ---------------------------------------------------------------------------
# 5. Technical Screening Stage
# ---------------------------------------------------------------------------
def apply_technical_filter(
    symbols: list[str],
    raw_or_frames: pd.DataFrame | dict[str, pd.DataFrame],
    available_tickers: set[str] | None,
    nifty_stats: dict[str, float],
    delivery_df: pd.DataFrame,
    cfg: dict[str, Any],
    nifty500_set: set[str] | None = None,
    fno_set: set[str] | None = None,
    nse_industry_map: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """
    Screen symbols for Stage 2 uptrend, liquidity, relative strength, and volume/delivery surge.
    Accepts either a dict[symbol -> DataFrame] (chunked mode) or legacy MultiIndex DataFrame.
    """
    candidates: list[dict[str, Any]] = []
    n_ret_1m = nifty_stats["ret_1m"]
    n_ret_3m = nifty_stats["ret_3m"]
    min_turnover_cr = float(cfg.get("min_avg_turnover_cr", 0.0))

    n500 = nifty500_set or set()
    fno = fno_set or set()
    ind_map = nse_industry_map or {}

    for sym in symbols:
        if isinstance(raw_or_frames, dict):
            raw_df = raw_or_frames.get(sym)
            if raw_df is None:
                continue
        else:
            tkr = f"{sym}.NS"
            if available_tickers is not None and tkr not in available_tickers:
                continue
            raw_df = raw_or_frames[tkr]

        df = raw_df.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
        if len(df) < 210:
            continue

        close = df["Close"]
        vol = df["Volume"]

        ema20 = float(close.ewm(span=20, adjust=False).mean().iloc[-1])
        ema50 = float(close.ewm(span=50, adjust=False).mean().iloc[-1])
        ema200 = float(close.ewm(span=200, adjust=False).mean().iloc[-1])
        rsi14 = float(compute_rsi(close, 14).iloc[-1])
        atr14 = float(compute_atr(df, 14).iloc[-1])

        last_close = float(close.iloc[-1])
        prev_high = float(df["High"].iloc[-2])
        prev_low = float(df["Low"].iloc[-2])
        high_20d_prior = float(df["High"].iloc[-21:-1].max())
        high_52w = float(df["High"].tail(252).max())
        vol_avg_20 = float(vol.iloc[-21:-1].mean())
        vol_ratio = float(vol.iloc[-1] / vol_avg_20) if vol_avg_20 > 0 else 0.0
        avg_turnover_cr = float((close.iloc[-21:-1] * vol.iloc[-21:-1]).mean() / 1e7)
        atr_pct = (atr14 / last_close) * 100 if last_close > 0 else 0.0

        ret_1m = (last_close / float(close.iloc[-22]) - 1) * 100
        ret_3m = (last_close / float(close.iloc[-64]) - 1) * 100
        rs_1m = ret_1m - n_ret_1m
        rs_3m = ret_3m - n_ret_3m

        dist_20d_high_pct = (last_close / high_20d_prior - 1) * 100
        dist_52w_high_pct = (last_close / high_52w - 1) * 100

        if avg_turnover_cr < min_turnover_cr:
            continue
        if cfg["require_above_ema200"] and not (last_close > ema50 > ema200):
            continue
        if not (cfg["min_rsi"] <= rsi14 <= cfg["max_rsi"]):
            continue
        if atr_pct < cfg["min_atr_pct"]:
            continue
        if rs_1m <= 0 and rs_3m <= 0:
            continue
        if dist_20d_high_pct < cfg["max_dist_20d_high_pct"]:
            continue

        deliv_info: dict[str, Any] = {}
        deliv_ratio = None
        if not delivery_df.empty and sym in delivery_df.index:
            deliv_info = delivery_df.loc[sym].to_dict()
            deliv_ratio = deliv_info.get("deliv_ratio")

        has_vol_surge = vol_ratio >= cfg["min_vol_ratio"]
        has_deliv_surge = (deliv_ratio is not None) and (deliv_ratio >= cfg["min_deliv_ratio"])
        if not (has_vol_surge or has_deliv_surge):
            continue

        stop_ref = round(max(last_close - 1.5 * atr14, prev_low * 0.99), 2)
        if stop_ref >= last_close * 0.98:
            stop_ref = round(last_close - 1.5 * atr14, 2)
        risk_pct = round((last_close - stop_ref) / last_close * 100, 2)
        target_12_ref = round(last_close * 1.12, 2)
        target_20_ref = round(last_close * 1.20, 2)

        score = 0.0
        score += 20 if last_close > high_20d_prior else 12
        score += min(20.0, max(0.0, (rs_3m + rs_1m) * 1.0))
        score += min(20.0, max(0.0, (vol_ratio - 1.0) * 15.0))
        score += min(20.0, max(0.0, ((deliv_ratio or 1.0) - 1.0) * 18.0))
        score += 10 if last_close > ema20 > ema50 else 5
        score += 10 if dist_52w_high_pct >= -12 else 4

        nse_ind = ind_map.get(sym, "")
        sec_bucket = normalize_sector(nse_ind, None)
        tags = []
        if sym in n500:
            tags.append("NIFTY500")
        if sym in fno:
            tags.append("F&O")

        candidates.append(
            {
                "symbol": sym,
                "tradingview": f"NSE:{sym}",
                "as_of_date": str(df.index[-1].date()),
                "in_nifty500": bool(sym in n500),
                "is_fno": bool(sym in fno),
                "universe_tags": ",".join(tags) if tags else "NSE",
                "nse_industry": nse_ind or None,
                "sector_bucket": sec_bucket,
                "sector": sec_bucket,
                "close": round(last_close, 2),
                "pdh": round(prev_high, 2),
                "pdl": round(prev_low, 2),
                "high_20d_prior": round(high_20d_prior, 2),
                "ema20": round(ema20, 2),
                "ema50": round(ema50, 2),
                "ema200": round(ema200, 2),
                "rsi14": round(rsi14, 1),
                "atr_pct": round(atr_pct, 2),
                "avg_turnover_20d_cr": round(avg_turnover_cr, 2),
                "vol_ratio_20d": round(vol_ratio, 2),
                "ret_1m_pct": round(ret_1m, 2),
                "ret_3m_pct": round(ret_3m, 2),
                "rs_1m_vs_nifty": round(rs_1m, 2),
                "rs_3m_vs_nifty": round(rs_3m, 2),
                "breakout_20d": bool(last_close > high_20d_prior),
                "dist_20d_high_pct": round(dist_20d_high_pct, 2),
                "dist_52w_high_pct": round(dist_52w_high_pct, 2),
                "stop_ref_1_5atr": stop_ref,
                "risk_to_stop_pct": risk_pct,
                "target_12pct_ref": target_12_ref,
                "target_20pct_ref": target_20_ref,
                "tech_score": round(score, 1),
                **deliv_info,
            }
        )

    candidates.sort(key=_candidate_sort_key, reverse=True)
    print(f"[Tech] {len(candidates)} stocks passed the technical + liquidity + volume/delivery filter.")
    return candidates


# ---------------------------------------------------------------------------
# 6. Fundamental Filter Stage (yfinance — pre-capped survivors only)
# ---------------------------------------------------------------------------
def enrich_and_filter_fundamentals(
    candidates: list[dict[str, Any]],
    cfg: dict[str, Any],
    apply_final_cap: bool = True,
) -> list[dict[str, Any]]:
    survivors: list[dict[str, Any]] = []
    if not candidates:
        return survivors

    max_per_sector = int(cfg.get("max_per_sector", DEFAULT_MAX_PER_SECTOR))
    max_fund_checks = int(cfg.get("max_fund_checks", DEFAULT_MAX_FUND_CHECKS))
    to_check = pre_cap_for_fundamentals(candidates, max_per_sector, max_fund_checks)

    print(f"[Fund] Checking fundamentals for {len(to_check)} technical survivors...")
    for row in to_check:
        sym = row["symbol"]
        try:
            info = yf.Ticker(f"{sym}.NS").info or {}
        except Exception:
            info = {}

        yahoo_sector = info.get("sector") or ""
        industry = info.get("industry") or row.get("nse_industry") or "Unknown"
        nse_ind = row.get("nse_industry")
        sector_bucket = normalize_sector(nse_ind, yahoo_sector)

        combined_sec_text = f"{nse_ind or ''} {yahoo_sector} {industry}".lower()
        is_financial = any(k in combined_sec_text for k in ("financial", "bank", "insurance"))

        rev_g = info.get("revenueGrowth")
        eps_g = info.get("earningsGrowth")
        roe = info.get("returnOnEquity")
        de_raw = info.get("debtToEquity")
        pe = info.get("trailingPE")
        mcap_cr = round(info["marketCap"] / 1e7, 0) if info.get("marketCap") else None

        rev_g_pct = round(rev_g * 100, 1) if rev_g is not None else None
        eps_g_pct = round(eps_g * 100, 1) if eps_g is not None else None
        roe_pct = round(roe * 100, 1) if roe is not None else None
        de_ratio = round(de_raw / 100.0, 2) if de_raw is not None else None

        flags: list[str] = []
        reject = False

        if rev_g_pct is not None and rev_g_pct < cfg["min_rev_growth_pct"]:
            reject = True
        if eps_g_pct is not None and eps_g_pct < cfg["min_eps_growth_pct"]:
            reject = True
        if roe_pct is not None and roe_pct < cfg["min_roe_pct"]:
            reject = True
        if (not is_financial) and de_ratio is not None and de_ratio > cfg["max_de_ratio"]:
            reject = True

        if reject:
            continue

        missing = sum(v is None for v in (rev_g_pct, eps_g_pct, roe_pct))
        if missing >= 2:
            flags.append("Verify fundamentals on Screener.in (missing Yahoo fields)")

        row_copy = dict(row)
        row_copy.update(
            {
                "sector": sector_bucket,
                "sector_bucket": sector_bucket,
                "yahoo_sector": yahoo_sector or None,
                "industry": industry,
                "mcap_cr": mcap_cr,
                "trailing_pe": round(pe, 1) if pe else None,
                "rev_growth_yoy_pct": rev_g_pct,
                "eps_growth_yoy_pct": eps_g_pct,
                "roe_pct": roe_pct,
                "debt_to_equity": "N/A (Fin)" if is_financial else de_ratio,
                "fundamental_flags": flags,
            }
        )
        survivors.append(row_copy)
        time.sleep(0.12)

    print(f"[Fund] {len(survivors)} stocks passed the fundamental screen.")
    if apply_final_cap:
        capped, _, _ = apply_sector_cap(
            survivors,
            max_per_sector=max_per_sector,
            max_shortlist=int(cfg.get("max_shortlist", DEFAULT_MAX_SHORTLIST)),
        )
        return capped
    return survivors


# ---------------------------------------------------------------------------
# 7. Official NSE MCP Verification (with timeout guard)
# ---------------------------------------------------------------------------
def _extract_mcp_text(result: Any) -> str:
    parts = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if text:
            parts.append(text)
    return "\n".join(parts).strip()


async def _enrich_via_nse_mcp_inner(
    shortlist: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    breadth_text = "Unavailable"
    async with streamablehttp_client(NSE_BHAVCOPY_MCP_URL) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()

            try:
                br = await session.call_tool("get_market_breadth", arguments={"date": "today"})
                breadth_text = _extract_mcp_text(br) or "Empty response"
            except Exception as exc:
                breadth_text = f"MCP breadth check skipped ({exc})"

            for row in shortlist:
                sym = row["symbol"]
                try:
                    ca = await session.call_tool(
                        "get_corporate_actions", arguments={"symbol": sym}
                    )
                    row["nse_corporate_actions"] = _extract_mcp_text(ca)[:500]
                except Exception:
                    row["nse_corporate_actions"] = "Unavailable"

                try:
                    hist = await session.call_tool(
                        "get_stock_history",
                        arguments={"symbol": sym, "months": 1, "endDate": "today"},
                    )
                    row["nse_mcp_latest_eod_excerpt"] = _extract_mcp_text(hist)[-450:]
                except Exception:
                    row["nse_mcp_latest_eod_excerpt"] = "Unavailable"
    return breadth_text, shortlist


async def enrich_via_nse_mcp(
    shortlist: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Connect to NSE's official public nse-bhavcopy MCP server with a hard timeout."""
    if not MCP_AVAILABLE:
        return "MCP SDK not installed; skipped.", shortlist
    try:
        return await asyncio.wait_for(
            _enrich_via_nse_mcp_inner(shortlist), timeout=MCP_TIMEOUT_SEC
        )
    except Exception as exc:
        print(f"[MCP] Warning: could not finish MCP enrichment ({exc}).")
        return f"MCP unreachable/timed out ({exc}); continued with yfinance + Bhavcopy CSV.", shortlist


# ---------------------------------------------------------------------------
# 8. Main Pipeline Runner (backwards-compatible with run_daily.py)
# ---------------------------------------------------------------------------
def run_screener(
    mode: str = "STRICT",
    auto_fallback: bool = False,
    save_outputs: bool = True,
    universe: str | None = None,
    max_per_sector: int | None = None,
    max_shortlist: int | None = None,
    max_fund_checks: int | None = None,
) -> dict[str, Any]:
    """Run full Step 1 pipeline and return payload dict."""
    u_info = fetch_universe(universe or DEFAULT_UNIVERSE)
    symbols = u_info["symbols"]
    nifty500_set = u_info["nifty500_set"]
    fno_set = u_info["fno_set"]
    industry_map = u_info["nse_industry_map"]

    eff_sector_cap = DEFAULT_MAX_PER_SECTOR if max_per_sector is None else max(0, int(max_per_sector))
    eff_max_shortlist = DEFAULT_MAX_SHORTLIST if max_shortlist is None else max(1, int(max_shortlist))
    eff_fund_checks = DEFAULT_MAX_FUND_CHECKS if max_fund_checks is None else max(0, int(max_fund_checks))

    def _cfg_for(base: dict[str, Any]) -> dict[str, Any]:
        return {
            **base,
            "max_per_sector": eff_sector_cap,
            "max_shortlist": eff_max_shortlist,
            "max_fund_checks": eff_fund_checks,
        }

    delivery_df = build_delivery_baseline(lookback_sessions=STRICT_CFG["delivery_lookback_days"])
    nifty_stats, ticker_frames = download_market_data(symbols)

    selected_mode = mode.upper()
    active_cfg = _cfg_for(RELAXED_CFG if selected_mode == "RELAXED" else STRICT_CFG)

    print(
        f"=== Screening [{u_info['universe_label']}] in {selected_mode} mode "
        f"(sector cap={eff_sector_cap or 'OFF'}, max shortlist={eff_max_shortlist}) ==="
    )
    tech_hits = apply_technical_filter(
        symbols,
        ticker_frames,
        None,
        nifty_stats,
        delivery_df,
        active_cfg,
        nifty500_set=nifty500_set,
        fno_set=fno_set,
        nse_industry_map=industry_map,
    )
    survivors = enrich_and_filter_fundamentals(tech_hits, active_cfg, apply_final_cap=False)

    if not survivors and selected_mode == "STRICT" and auto_fallback:
        print("[Fallback] 0 STRICT matches -- automatically retrying in RELAXED mode...")
        selected_mode = "RELAXED (AUTO-FALLBACK)"
        relaxed_cfg = _cfg_for(RELAXED_CFG)
        tech_hits = apply_technical_filter(
            symbols,
            ticker_frames,
            None,
            nifty_stats,
            delivery_df,
            relaxed_cfg,
            nifty500_set=nifty500_set,
            fno_set=fno_set,
            nse_industry_map=industry_map,
        )
        survivors = enrich_and_filter_fundamentals(tech_hits, relaxed_cfg, apply_final_cap=False)

    shortlist, sector_dist, dropped_by_cap = apply_sector_cap(
        survivors,
        max_per_sector=eff_sector_cap,
        max_shortlist=eff_max_shortlist,
    )
    print(
        f"[Cap] Final shortlist={len(shortlist)} (dropped {dropped_by_cap} by sector cap={eff_sector_cap or 'OFF'}) "
        f"| Sectors={sector_dist}"
    )

    breadth_summary, shortlist = asyncio.run(enrich_via_nse_mcp(shortlist))

    run_dt = now_ist()
    run_date = run_dt.strftime("%Y-%m-%d")
    payload: dict[str, Any] = {
        "generated_at_ist": run_dt.isoformat(timespec="seconds"),
        "run_date": run_date,
        "mode": selected_mode,
        "universe": u_info["universe_label"],
        "universe_counts": u_info["counts"],
        "sector_cap": eff_sector_cap,
        "max_shortlist": eff_max_shortlist,
        "dropped_by_sector_cap": dropped_by_cap,
        "sector_distribution": sector_dist,
        "nifty50_context": nifty_stats,
        "nse_market_breadth": breadth_summary,
        "count": len(shortlist),
        "candidates": shortlist,
    }

    if save_outputs:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        json_path = OUTPUT_DIR / f"shortlist_{run_date}.json"
        latest_json = OUTPUT_DIR / "latest_shortlist.json"
        csv_path = OUTPUT_DIR / f"shortlist_{run_date}.csv"

        text = json.dumps(payload, indent=2, default=str)
        json_path.write_text(text, encoding="utf-8")
        latest_json.write_text(text, encoding="utf-8")

        if shortlist:
            pd.DataFrame(shortlist).to_csv(csv_path, index=False)
            print(f"[Output] Saved {len(shortlist)} candidates -> {json_path}, {latest_json}, {csv_path}")
        else:
            print(f"[Output] 0 candidates matched; saved breadth snapshot -> {latest_json}")

    return payload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Step 1: Hybrid EOD Momentum Screener (Nifty 500 + NSE F&O with sector cap)"
    )
    parser.add_argument(
        "--universe",
        choices=VALID_UNIVERSES,
        default=DEFAULT_UNIVERSE if DEFAULT_UNIVERSE in VALID_UNIVERSES else "combined",
        help="Universe to scan (default: combined = Nifty 500 union NSE F&O).",
    )
    parser.add_argument(
        "--max-per-sector",
        type=int,
        default=DEFAULT_MAX_PER_SECTOR,
        help="Max shortlisted stocks per sector (0 disables cap, default: 2).",
    )
    parser.add_argument(
        "--max-shortlist",
        type=int,
        default=DEFAULT_MAX_SHORTLIST,
        help="Max total stocks in final shortlist (default: 12).",
    )
    parser.add_argument(
        "--max-fund-checks",
        type=int,
        default=DEFAULT_MAX_FUND_CHECKS,
        help="Max technical survivors sent to Yahoo fundamental lookup (default: 45).",
    )
    parser.add_argument("--relaxed", action="store_true", help="Run directly in RELAXED mode.")
    parser.add_argument(
        "--auto-fallback",
        action="store_true",
        help="Retry in RELAXED mode automatically if STRICT returns 0 stocks.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    payload = run_screener(
        mode="RELAXED" if args.relaxed else "STRICT",
        auto_fallback=args.auto_fallback,
        save_outputs=True,
        universe=args.universe,
        max_per_sector=args.max_per_sector,
        max_shortlist=args.max_shortlist,
        max_fund_checks=args.max_fund_checks,
    )

    print("\n--- NSE Market Breadth (from Official MCP) ---")
    print(str(payload["nse_market_breadth"])[:500])

    shortlist = payload["candidates"]
    if shortlist:
        df_out = pd.DataFrame(shortlist)
        cols = [
            "symbol", "universe_tags", "sector_bucket", "close", "tech_score",
            "rsi14", "atr_pct", "vol_ratio_20d", "deliv_ratio", "deliv_pct",
            "rs_1m_vs_nifty", "rs_3m_vs_nifty", "breakout_20d",
            "rev_growth_yoy_pct", "eps_growth_yoy_pct", "roe_pct",
            "stop_ref_1_5atr", "risk_to_stop_pct", "target_20pct_ref",
        ]
        cols_present = [c for c in cols if c in df_out.columns]
        print(f"\n--- Top {len(shortlist)} Momentum Shortlist [{payload['universe']} | {payload['mode']}] ---")
        print(f"Sector distribution: {payload['sector_distribution']} (dropped by cap: {payload['dropped_by_sector_cap']})")
        print(df_out[cols_present].to_string(index=False))


if __name__ == "__main__":
    main()
