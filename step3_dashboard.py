"""
Step 3: Mobile-Friendly Streamlit Review Dashboard
Displays Nifty 500 + NSE F&O universe tags, sector-cap distribution,
20D liquidity turnover, Gemini AI scorecards, and Signal Journal.

Loads output/latest_report.json locally OR directly from REPORT_JSON_URL
(e.g. GitHub Raw URL) so scheduled updates appear automatically.
Backwards-compatible with older Nifty 200 reports.
"""

from __future__ import annotations

import json
import os
from io import StringIO
from pathlib import Path
from typing import Any

import pandas as pd
import requests
import streamlit as st

st.set_page_config(
    page_title="NSE EOD Swing Momentum Agent",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="collapsed",
)

LOCAL_REPORT = Path("output/latest_report.json")
LOCAL_HISTORY = Path("output/history_log.csv")


def _get_config(key: str) -> str:
    try:
        if key in st.secrets:
            return str(st.secrets[key]).strip()
    except Exception:
        pass
    return os.getenv(key, "").strip()


@st.cache_data(ttl=300, show_spinner=False)
def load_report(remote_url: str) -> tuple[dict[str, Any] | None, str]:
    if remote_url:
        try:
            resp = requests.get(remote_url, timeout=15)
            resp.raise_for_status()
            return resp.json(), "GitHub Live Sync"
        except Exception as exc:
            st.warning(f"Remote fetch failed ({exc}); falling back to local file.")

    if LOCAL_REPORT.exists():
        try:
            return json.loads(LOCAL_REPORT.read_text(encoding="utf-8")), "Local repository file"
        except Exception as exc:
            return None, f"Error reading {LOCAL_REPORT}: {exc}"
    return None, "No report found yet."


@st.cache_data(ttl=300, show_spinner=False)
def load_history(remote_csv_url: str) -> pd.DataFrame:
    if remote_csv_url:
        try:
            resp = requests.get(remote_csv_url, timeout=15)
            resp.raise_for_status()
            return pd.read_csv(StringIO(resp.text))
        except Exception:
            pass
    if LOCAL_HISTORY.exists():
        try:
            return pd.read_csv(LOCAL_HISTORY)
        except Exception:
            return pd.DataFrame()
    return pd.DataFrame()


def _tier_badge(tier: str) -> str:
    return {
        "A_HIGH": "🟢 A_HIGH",
        "B_WATCH": "🟡 B_WATCH",
        "C_AVOID": "🔴 C_AVOID",
    }.get(tier, tier)


def _posture_badge(posture: str) -> str:
    return {
        "RISK_ON": "🟢 RISK_ON",
        "SELECTIVE": "🟡 SELECTIVE",
        "DEFENSIVE": "🔴 DEFENSIVE",
    }.get(posture, posture)


def _fmt(val: Any, suffix: str = "") -> str:
    if val is None or val == "" or (isinstance(val, float) and pd.isna(val)):
        return "N/A"
    return f"{val}{suffix}"


def _universe_badge_text(card: dict[str, Any]) -> str:
    tags = str(card.get("universe_tags") or "").strip()
    if tags:
        return " • ".join(t.strip() for t in tags.split(",") if t.strip())
    parts = []
    if card.get("is_fno") is True:
        parts.append("F&O")
    if card.get("in_nifty500") is True:
        parts.append("NIFTY500")
    return " • ".join(parts)


def _resolve_sector_bucket(card: dict[str, Any]) -> str:
    return str(card.get("sector_bucket") or card.get("sector") or "Unknown").strip()


def _compute_sector_distribution(report: dict[str, Any], cards: list[dict[str, Any]]) -> dict[str, int]:
    dist = report.get("sector_distribution")
    if isinstance(dist, dict) and dist:
        return {str(k): int(v) for k, v in dist.items()}
    derived: dict[str, int] = {}
    for c in cards:
        sec = _resolve_sector_bucket(c)
        derived[sec] = derived.get(sec, 0) + 1
    return dict(sorted(derived.items(), key=lambda kv: (-kv[1], kv[0])))


def main() -> None:
    report_url = _get_config("REPORT_JSON_URL")
    history_url = _get_config("HISTORY_CSV_URL")

    col_title, col_refresh = st.columns([4, 1])
    with col_title:
        st.title("📈 NSE EOD Swing Momentum Agent")
        st.caption("Nifty 500 + NSE F&O • Sector Cap • NSE Delivery Surge • Fundamentals • Gemini AI Review")
    with col_refresh:
        st.write("")
        if st.button("🔄 Refresh"):
            st.cache_data.clear()
            st.rerun()

    report, source_label = load_report(report_url)
    if not report:
        st.info(
            "No daily report exists yet. Once GitHub Actions runs (weekday ~6:47 PM IST) "
            "or you run `python run_daily.py` locally, shortlisted stocks will appear here automatically."
        )
        st.stop()

    cards: list[dict[str, Any]] = report.get("scorecards", []) or []
    nifty = report.get("nifty50_context", {}) or {}
    u_counts = report.get("universe_counts") or {}
    sector_cap = report.get("sector_cap")
    dropped_by_cap = int(report.get("dropped_by_sector_cap") or 0)
    ai_status = str(report.get("ai_status", "N/A"))

    # Top KPI strip
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Run Date", report.get("run_date", "N/A"))
    m2.metric("Market Posture", _posture_badge(report.get("risk_posture", "SELECTIVE")))
    m3.metric("Scan Mode", report.get("mode", "N/A"))
    m4.metric("Shortlisted", f"{report.get('count', len(cards))} stocks")

    # Universe & AI Status Summary
    universe_line = f"**Universe:** `{report.get('universe', 'NIFTY 200')}`"
    if u_counts:
        universe_line += (
            f" (Total `{u_counts.get('total_unique', 'N/A')}` | "
            f"Nifty 500 `{u_counts.get('nifty500', 'N/A')}` | "
            f"F&O `{u_counts.get('fno', 'N/A')}` | "
            f"F&O-only `{u_counts.get('fno_only_outside_nifty500', 0)}`)"
        )

    st.info(
        f"**Market Regime:** {report.get('market_regime_summary', 'N/A')}  \n"
        f"{universe_line}  \n"
        f"*Nifty 50 Close:* `{_fmt(nifty.get('last_close'))}` | "
        f"*1M:* `{_fmt(nifty.get('ret_1m'), '%')}` | "
        f"*3M:* `{_fmt(nifty.get('ret_3m'), '%')}` | "
        f"*AI:* `{report.get('ai_model_used', 'N/A')}` (`{ai_status}`)"
    )

    if ai_status.startswith("FALLBACK"):
        st.warning(
            f"Gemini AI did not complete this run (`{ai_status}`). "
            "Showing deterministic rule-based ranking — check GitHub Actions logs & `GEMINI_API_KEY` secret."
        )

    # Sector-Cap Distribution Bar
    sector_dist = _compute_sector_distribution(report, cards)
    if sector_dist:
        cap_label = (
            f"Max **{sector_cap}/sector**" if (sector_cap is not None and int(sector_cap) > 0)
            else "No sector cap"
        )
        drop_note = f" • Dropped **{dropped_by_cap}** excess pick(s) by cap" if dropped_by_cap > 0 else ""
        with st.expander(f"📊 Sector Distribution ({cap_label}{drop_note})", expanded=len(cards) > 1):
            dist_df = pd.DataFrame(
                [{"Sector": k, "Picks": v} for k, v in sector_dist.items()]
            ).set_index("Sector")
            st.bar_chart(dist_df, height=190)

    with st.expander("View Raw NSE MCP Market Breadth"):
        st.text(str(report.get("nse_market_breadth", "Unavailable")))

    tab_picks, tab_table, tab_history = st.tabs(["🎯 Daily Scorecards", "📊 Summary Table", "📒 Signal Journal"])

    with tab_picks:
        if not cards:
            st.warning("Zero stocks qualified today. Staying selective protects capital.")
        else:
            all_sectors = sorted({_resolve_sector_bucket(c) for c in cards})
            has_universe_flags = any(
                ("is_fno" in c) or ("in_nifty500" in c) or bool(c.get("universe_tags"))
                for c in cards
            )
            has_turnover = any(c.get("avg_turnover_20d_cr") is not None for c in cards)

            with st.sidebar:
                st.header("Filter Setups")
                tier_opts = ["A_HIGH", "B_WATCH", "C_AVOID"]
                selected_tiers = st.multiselect(
                    "Conviction Tier", tier_opts, default=["A_HIGH", "B_WATCH", "C_AVOID"]
                )
                universe_filter = "All"
                if has_universe_flags:
                    universe_filter = st.radio(
                        "Universe Filter",
                        ["All", "F&O Only", "Nifty 500 Only", "F&O Outside Nifty 500"],
                        index=0,
                    )
                selected_sectors = st.multiselect(
                    "Sector", all_sectors, default=all_sectors
                )
                min_score = st.slider("Min Combined Score", 0, 100, 0, step=5)
                breakout_only = st.checkbox("20D Breakouts Only", value=False)
                min_deliv = st.slider("Min Delivery Ratio (x 10D avg)", 0.0, 3.0, 0.0, step=0.1)
                min_turnover = 0.0
                if has_turnover:
                    min_turnover = st.slider("Min 20D Avg Turnover (₹ Cr)", 0.0, 50.0, 0.0, step=2.5)

            filtered = []
            for c in cards:
                if c.get("conviction_tier") not in selected_tiers:
                    continue
                if _resolve_sector_bucket(c) not in selected_sectors:
                    continue
                if universe_filter == "F&O Only" and not c.get("is_fno"):
                    continue
                if universe_filter == "Nifty 500 Only" and not c.get("in_nifty500"):
                    continue
                if universe_filter == "F&O Outside Nifty 500" and not (
                    c.get("is_fno") and not c.get("in_nifty500")
                ):
                    continue
                if (c.get("combined_score") or 0) < min_score:
                    continue
                if breakout_only and not c.get("breakout_20d"):
                    continue
                if min_deliv > 0 and ((c.get("deliv_ratio") or 0) < min_deliv):
                    continue
                if min_turnover > 0 and ((c.get("avg_turnover_20d_cr") or 0) < min_turnover):
                    continue
                filtered.append(c)

            st.caption(
                f"Showing **{len(filtered)}** of {len(cards)} setups • Source: *{source_label}* • "
                f"Updated: `{report.get('generated_at_ist', '')}`"
            )

            for idx, c in enumerate(filtered):
                sym = c.get("symbol", "UNKNOWN")
                tier_txt = _tier_badge(c.get("conviction_tier", ""))
                u_badge = _universe_badge_text(c)
                badge_seg = f"  [{u_badge}]" if u_badge else ""
                sec_label = _resolve_sector_bucket(c)
                header = (
                    f"{tier_txt}  **{sym}**{badge_seg}  •  Score **{c.get('combined_score', 0)}/100**  •  "
                    f"₹{c.get('close', 'N/A')}  •  {sec_label}  •  {c.get('setup_type', '')}"
                )
                with st.expander(header, expanded=(idx < 3)):
                    if u_badge:
                        st.caption(f"Universe: **{u_badge}** | Sector Bucket: **{sec_label}**")
                    st.markdown(f"**Verdict:** {c.get('action_verdict', '')}")

                    r1, r2, r3, r4 = st.columns(4)
                    r1.metric("Close", f"₹{_fmt(c.get('close'))}")
                    r2.metric(
                        "Stop Loss",
                        f"₹{_fmt(c.get('stop_loss_price'))}",
                        f"-{_fmt(c.get('risk_pct'), '%')}",
                        delta_color="inverse",
                    )
                    r3.metric("Target 1 (~12%)", f"₹{_fmt(c.get('target_1_price'))}")
                    r4.metric("Target 2 (~20%)", f"₹{_fmt(c.get('target_2_price'))}")

                    st.markdown(f"**Entry Trigger:** {c.get('entry_trigger', 'N/A')}")
                    st.markdown(f"**Thesis:** {c.get('upside_thesis', 'N/A')}")

                    t1, t2 = st.columns(2)
                    with t1:
                        st.markdown("**Technicals, Liquidity & Delivery**")
                        turnover_txt = (
                            f"₹{c.get('avg_turnover_20d_cr')} Cr"
                            if c.get("avg_turnover_20d_cr") is not None
                            else "N/A"
                        )
                        st.markdown(
                            f"- Tech Score: **{c.get('technical_score', 'N/A')}** | RSI(14): `{_fmt(c.get('rsi14'))}` | ATR%: `{_fmt(c.get('atr_pct'), '%')}`\n"
                            f"- Vol vs 20D: `{_fmt(c.get('vol_ratio_20d'), 'x')}` | 20D Avg Turnover: `{turnover_txt}`\n"
                            f"- Delivery vs 10D: `{_fmt(c.get('deliv_ratio'), 'x')}` (`{_fmt(c.get('deliv_pct'), '%')}`)\n"
                            f"- RS vs Nifty: 1M `{_fmt(c.get('rs_1m_vs_nifty'), '%')}` | 3M `{_fmt(c.get('rs_3m_vs_nifty'), '%')}`\n"
                            f"- EMAs: 20 `{_fmt(c.get('ema20'))}` / 50 `{_fmt(c.get('ema50'))}` / 200 `{_fmt(c.get('ema200'))}`"
                        )
                    with t2:
                        st.markdown("**Fundamentals & Risks**")
                        st.markdown(
                            f"- Fund Score: **{c.get('fundamental_score', 'N/A')}** | Sector: `{sec_label}`\n"
                            f"- Rev YoY: `{_fmt(c.get('rev_growth_yoy_pct'), '%')}` | EPS YoY: `{_fmt(c.get('eps_growth_yoy_pct'), '%')}`\n"
                            f"- ROE: `{_fmt(c.get('roe_pct'), '%')}` | D/E: `{_fmt(c.get('debt_to_equity'))}` | PE: `{_fmt(c.get('trailing_pe'))}`\n"
                            f"- Corp Actions: {c.get('corporate_action_note', 'None')}"
                        )

                    risks = c.get("key_risks") or []
                    if risks:
                        st.warning("**Key Risks / Checks:** " + " • ".join(risks))

                    tv_url = f"https://www.tradingview.com/chart/?symbol=NSE%3A{sym}"
                    st.link_button(f"📊 Open {sym} on TradingView", tv_url)

    with tab_table:
        if cards:
            df = pd.DataFrame(cards)
            cols = [
                "symbol", "universe_tags", "sector_bucket", "conviction_tier",
                "combined_score", "technical_score", "fundamental_score",
                "close", "stop_loss_price", "risk_pct",
                "target_1_price", "target_2_price", "rsi14", "atr_pct",
                "avg_turnover_20d_cr", "vol_ratio_20d", "deliv_ratio", "deliv_pct",
                "rs_1m_vs_nifty", "rs_3m_vs_nifty", "rev_growth_yoy_pct",
                "eps_growth_yoy_pct", "roe_pct", "sector",
            ]
            present = [col for col in cols if col in df.columns]
            st.dataframe(df[present], hide_index=True)
            st.download_button(
                "⬇️ Download Today's Report CSV",
                df[present].to_csv(index=False).encode("utf-8"),
                file_name=f"nse_swing_report_{report.get('run_date', 'latest')}.csv",
                mime="text/csv",
            )
        else:
            st.write("No data to display.")

    with tab_history:
        hist_df = load_history(history_url)
        if hist_df.empty:
            st.info("No historical signals logged yet. A_HIGH & B_WATCH picks auto-log here after each run.")
        else:
            hist_df = hist_df.sort_values(["run_date", "combined_score"], ascending=[False, False])
            st.dataframe(hist_df, hide_index=True)
            st.download_button(
                "⬇️ Download Full Signal Journal CSV",
                hist_df.to_csv(index=False).encode("utf-8"),
                file_name="nse_swing_signal_journal.csv",
                mime="text/csv",
            )

    st.divider()
    st.caption(
        "Disclaimer: Automated research & educational dashboard only — not personalized financial advice "
        "or a guarantee of returns. Always verify live prices, earnings dates, and risk sizing before trading."
    )


if __name__ == "__main__":
    main()
