"""
Step 1: Hybrid EOD Momentum Screener (Nifty 200)
Combines:
  1. yfinance adjusted 1Y OHLCV + fundamental ratios (for technical survivors only)
  2. Official NSE sec_bhavdata_full CSV for delivery surge (10-day baseline, cached)
  3. Official NSE MCP server (nse-bhavcopy) for market breadth, corporate actions & EOD check

Research & educational screener only -- not investment advice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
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

NIFTY200_CSV_URL = "https://archives.nseindia.com/content/indices/ind_nifty200list.csv"
BHAVDATA_URL_TMPL = (
    "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{ddmmyyyy}.csv"
)
NSE_BHAVCOPY_MCP_URL = "https://mcp.nseindia.in/bhavcopy/cm/mcp"

CACHE_DIR = Path("data/bhavcopy_cache")
OUTPUT_DIR = Path("output")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

STRICT_CFG: dict[str, Any] = {
    "min_rsi": 55.0,
    "max_rsi": 74.0,
    "min_atr_pct": 1.8,
    "min_vol_ratio": 1.3,
    "min_deliv_ratio": 1.3,
    "max_dist_20d_high_pct": -3.0,
    "require_above_ema200": True,
    "min_rev_growth_pct": 10.0,
    "min_eps_growth_pct": 10.0,
    "min_roe_pct": 12.0,
    "max_de_ratio": 1.0,
    "delivery_lookback_days": 11,
    "max_shortlist": 15,
}

RELAXED_CFG: dict[str, Any] = {
    **STRICT_CFG,
    "min_rsi": 50.0,
    "max_rsi": 76.0,
    "min_atr_pct": 1.5,
    "min_vol_ratio": 1.1,
    "min_deliv_ratio": 1.1,
    "max_dist_20d_high_pct": -6.0,
    "min_rev_growth_pct": 0.0,
    "min_eps_growth_pct": 0.0,
    "min_roe_pct": 8.0,
    "max_de_ratio": 1.5,
}

logging.getLogger("mcp.client.streamable_http").setLevel(logging.ERROR)


def now_ist() -> datetime:
    return datetime.now(IST)


def fetch_nifty200_symbols() -> list[str]:
    """Download official Nifty 200 constituent symbols from NSE archives."""
    try:
        resp = requests.get(NIFTY200_CSV_URL, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        df = pd.read_csv(StringIO(resp.text))
        df.columns = [c.strip() for c in df.columns]
        symbols = sorted(df["Symbol"].astype(str).str.strip().unique().tolist())
        if symbols:
            print(f"[Universe] Loaded {len(symbols)} Nifty 200 symbols.")
            return symbols
    except Exception as exc:
        print(f"[Universe] Warning: failed to fetch Nifty 200 CSV ({exc}).")

    fallback = [
        "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK",
        "SBIN", "BHARTIARTL", "LT", "BAJFINANCE", "MARUTI",
        "BEL", "HAL", "NTPC", "SUNPHARMA", "M&M",
        "BDL", "BHEL", "MAZDOCK", "TATASTEEL", "RVNL",
    ]
    print(f"[Universe] Using {len(fallback)}-stock fallback list.")
    return fallback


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


def download_market_data(symbols: list[str]) -> tuple[dict[str, float], pd.DataFrame, set[str]]:
    """Download Nifty 50 benchmark returns and 1Y adjusted OHLCV for universe."""
    print("[Tech] Downloading 1Y adjusted daily OHLCV for Nifty 200 + Nifty 50...")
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

    yf_tickers = [f"{s}.NS" for s in symbols]
    raw = yf.download(
        yf_tickers,
        period="1y",
        auto_adjust=True,
        group_by="ticker",
        threads=True,
        progress=False,
    )
    available = set(raw.columns.get_level_values(0)) if isinstance(raw.columns, pd.MultiIndex) else set()
    return nifty_stats, raw, available


def apply_technical_filter(
    symbols: list[str],
    raw: pd.DataFrame,
    available_tickers: set[str],
    nifty_stats: dict[str, float],
    delivery_df: pd.DataFrame,
    cfg: dict[str, Any],
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    n_ret_1m = nifty_stats["ret_1m"]
    n_ret_3m = nifty_stats["ret_3m"]

    for sym in symbols:
        tkr = f"{sym}.NS"
        if tkr not in available_tickers:
            continue

        df = raw[tkr].dropna(subset=["Open", "High", "Low", "Close", "Volume"])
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
        atr_pct = (atr14 / last_close) * 100 if last_close > 0 else 0.0

        ret_1m = (last_close / float(close.iloc[-22]) - 1) * 100
        ret_3m = (last_close / float(close.iloc[-64]) - 1) * 100
        rs_1m = ret_1m - n_ret_1m
        rs_3m = ret_3m - n_ret_3m

        dist_20d_high_pct = (last_close / high_20d_prior - 1) * 100
        dist_52w_high_pct = (last_close / high_52w - 1) * 100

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
        # Keep stop-loss meaningfully below close (between 2% and 10%)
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

        candidates.append(
            {
                "symbol": sym,
                "tradingview": f"NSE:{sym}",
                "as_of_date": str(df.index[-1].date()),
                "close": round(last_close, 2),
                "pdh": round(prev_high, 2),
                "pdl": round(prev_low, 2),
                "high_20d_prior": round(high_20d_prior, 2),
                "ema20": round(ema20, 2),
                "ema50": round(ema50, 2),
                "ema200": round(ema200, 2),
                "rsi14": round(rsi14, 1),
                "atr_pct": round(atr_pct, 2),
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

    candidates.sort(key=lambda x: x["tech_score"], reverse=True)
    print(f"[Tech] {len(candidates)} stocks passed the technical + volume/delivery filter.")
    return candidates


def enrich_and_filter_fundamentals(
    candidates: list[dict[str, Any]], cfg: dict[str, Any]
) -> list[dict[str, Any]]:
    survivors: list[dict[str, Any]] = []
    if not candidates:
        return survivors

    print(f"[Fund] Checking fundamentals for {len(candidates)} technical survivors...")
    for row in candidates:
        sym = row["symbol"]
        try:
            info = yf.Ticker(f"{sym}.NS").info or {}
        except Exception:
            info = {}

        sector = info.get("sector") or "Unknown"
        industry = info.get("industry") or "Unknown"
        is_financial = any(k in (sector + " " + industry).lower() for k in ("financial", "bank", "insurance"))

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
                "sector": sector,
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

    print(f"[Fund] {len(survivors)} stocks passed the fundamental screen.")
    return survivors[: cfg["max_shortlist"]]


def _extract_mcp_text(result: Any) -> str:
    parts = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if text:
            parts.append(text)
    return "\n".join(parts).strip()


async def enrich_via_nse_mcp(
    shortlist: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Connect to NSE's official public nse-bhavcopy MCP server."""
    if not MCP_AVAILABLE:
        return "MCP SDK not installed; skipped.", shortlist

    breadth_text = "Unavailable"
    try:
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

    except Exception as exc:
        print(f"[MCP] Warning: could not reach {NSE_BHAVCOPY_MCP_URL} ({exc}).")
        breadth_text = f"MCP unreachable ({exc}); continued with yfinance + Bhavcopy CSV."

    return breadth_text, shortlist


def run_screener(
    mode: str = "STRICT",
    auto_fallback: bool = False,
    save_outputs: bool = True,
) -> dict[str, Any]:
    """Run full Step 1 pipeline and return payload dict."""
    symbols = fetch_nifty200_symbols()
    delivery_df = build_delivery_baseline(lookback_sessions=STRICT_CFG["delivery_lookback_days"])
    nifty_stats, raw, available = download_market_data(symbols)

    selected_mode = mode.upper()
    cfg = RELAXED_CFG if selected_mode == "RELAXED" else STRICT_CFG

    print(f"=== Screening in {selected_mode} mode ===")
    tech_hits = apply_technical_filter(symbols, raw, available, nifty_stats, delivery_df, cfg)
    shortlist = enrich_and_filter_fundamentals(tech_hits, cfg)

    if not shortlist and selected_mode == "STRICT" and auto_fallback:
        print("[Fallback] 0 STRICT matches -- automatically retrying in RELAXED mode...")
        selected_mode = "RELAXED (AUTO-FALLBACK)"
        tech_hits = apply_technical_filter(symbols, raw, available, nifty_stats, delivery_df, RELAXED_CFG)
        shortlist = enrich_and_filter_fundamentals(tech_hits, RELAXED_CFG)

    breadth_summary, shortlist = asyncio.run(enrich_via_nse_mcp(shortlist))

    run_dt = now_ist()
    run_date = run_dt.strftime("%Y-%m-%d")
    payload: dict[str, Any] = {
        "generated_at_ist": run_dt.isoformat(timespec="seconds"),
        "run_date": run_date,
        "mode": selected_mode,
        "universe": "NIFTY 200",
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


def main() -> None:
    mode = "RELAXED" if "--relaxed" in sys.argv else "STRICT"
    auto_fallback = "--auto-fallback" in sys.argv
    payload = run_screener(mode=mode, auto_fallback=auto_fallback, save_outputs=True)

    print("\n--- NSE Market Breadth (from Official MCP) ---")
    print(str(payload["nse_market_breadth"])[:500])

    shortlist = payload["candidates"]
    if shortlist:
        df_out = pd.DataFrame(shortlist)
        cols = [
            "symbol", "close", "tech_score", "rsi14", "atr_pct",
            "vol_ratio_20d", "deliv_ratio", "deliv_pct",
            "rs_1m_vs_nifty", "rs_3m_vs_nifty", "breakout_20d",
            "rev_growth_yoy_pct", "eps_growth_yoy_pct", "roe_pct",
            "stop_ref_1_5atr", "risk_to_stop_pct", "target_20pct_ref",
        ]
        cols_present = [c for c in cols if c in df_out.columns]
        print(f"\n--- Top {len(shortlist)} Momentum Shortlist [{payload['mode']}] ---")
        print(df_out[cols_present].to_string(index=False))


if __name__ == "__main__":
    main()
