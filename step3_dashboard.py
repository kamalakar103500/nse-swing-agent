"""
Step 3: Mobile-Friendly Streamlit Review Dashboard
Loads output/latest_report.json locally OR directly from REPORT_JSON_URL
(e.g. GitHub raw URL) so daily scheduled updates appear automatically
without needing manual Streamlit reboots.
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
            return resp.json(), f"GitHub Live Sync ({remote_url})"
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
    mapping = {
        "A_HIGH": "🟢 A_HIGH",
        "B_WATCH": "🟡 B_WATCH",
        "C_AVOID": "🔴 C_AVOID",
    }
    return mapping.get(tier, tier)


def _posture_badge(posture: str) -> str:
    mapping = {
        "RISK_ON": "🟢 RISK_ON",
        "SELECTIVE": "🟡 SELECTIVE",
        "DEFENSIVE": "🔴 DEFENSIVE",
    }
    return mapping.get(posture, posture)


def _fmt(val: Any, suffix: str = "") -> str:
    if val is None or val == "" or (isinstance(val, float) and pd.isna(val)):
        return "N/A"
    return f"{val}{suffix}"


def main() -> None:
    report_url = _get_config("REPORT_JSON_URL")
    history_url = _get_config("HISTORY_CSV_URL")

    col_title, col_refresh = st.columns([4, 1])
    with col_title:
        st.title("📈 NSE EOD Swing Momentum Agent")
        st.caption("Automated Nifty 200 EOD • NSE Delivery Surge • Fundamentals • Gemini AI Review")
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

    # Market Regime Header
    nifty = report.get("nifty50_context", {}) or {}
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Run Date", report.get("run_date", "N/A"))
    m2.metric("Market Posture", _posture_badge(report.get("risk_posture", "SELECTIVE")))
    m3.metric("Scan Mode", report.get("mode", "N/A"))
    m4.metric("Shortlisted", f"{report.get('count', 0)} stocks")

    st.info(
        f"**Market Regime:** {report.get('market_regime_summary', 'N/A')}  \n"
        f"*Nifty 50 Close:* `{_fmt(nifty.get('last_close'))}` | "
        f"*1M:* `{_fmt(nifty.get('ret_1m'), '%')}` | "
        f"*3M:* `{_fmt(nifty.get('ret_3m'), '%')}` | "
        f"*AI:* `{report.get('ai_model_used', 'N/A')}` (`{report.get('ai_status', 'N/A')}`)"
    )

    with st.expander("View Raw NSE MCP Market Breadth"):
        st.text(str(report.get("nse_market_breadth", "Unavailable")))

    tab_picks, tab_table, tab_history = st.tabs(["🎯 Daily Scorecards", "📊 Summary Table", "📒 Signal Journal"])

    cards: list[dict[str, Any]] = report.get("scorecards", []) or []

    with tab_picks:
        if not cards:
            st.warning("Zero stocks qualified today. Staying selective protects capital.")
        else:
            with st.sidebar:
                st.header("Filter Setups")
                tier_opts = ["A_HIGH", "B_WATCH", "C_AVOID"]
                selected_tiers = st.multiselect("Conviction Tier", tier_opts, default=["A_HIGH", "B_WATCH", "C_AVOID"])
                min_score = st.slider("Min Combined Score", 0, 100, 0, step=5)
                breakout_only = st.checkbox("20D Breakouts Only", value=False)
                min_deliv = st.slider("Min Delivery Ratio (x 10D avg)", 0.0, 3.0, 0.0, step=0.1)

            filtered = []
            for c in cards:
                if c.get("conviction_tier") not in selected_tiers:
                    continue
                if (c.get("combined_score") or 0) < min_score:
                    continue
                if breakout_only and not c.get("breakout_20d"):
                    continue
                if min_deliv > 0 and ((c.get("deliv_ratio") or 0) < min_deliv):
                    continue
                filtered.append(c)

            st.caption(f"Showing **{len(filtered)}** of {len(cards)} setups • Source: *{source_label}* • Updated: `{report.get('generated_at_ist', '')}`")

            for idx, c in enumerate(filtered):
                sym = c.get("symbol", "UNKNOWN")
                tier_txt = _tier_badge(c.get("conviction_tier", ""))
                header = (
                    f"{tier_txt}  **{sym}**  •  Score **{c.get('combined_score', 0)}/100**  •  "
                    f"₹{c.get('close', 'N/A')}  •  {c.get('setup_type', '')}"
                )
                with st.expander(header, expanded=(idx < 3)):
                    st.markdown(f"**Verdict:** {c.get('action_verdict', '')}")

                    r1, r2, r3, r4 = st.columns(4)
                    r1.metric("Close", f"₹{_fmt(c.get('close'))}")
                    r2.metric("Stop Loss", f"₹{_fmt(c.get('stop_loss_price'))}", f"-{_fmt(c.get('risk_pct'), '%')}", delta_color="inverse")
                    r3.metric("Target 1 (~12%)", f"₹{_fmt(c.get('target_1_price'))}")
                    r4.metric("Target 2 (~20%)", f"₹{_fmt(c.get('target_2_price'))}")

                    st.markdown(f"**Entry Trigger:** {c.get('entry_trigger', 'N/A')}")
                    st.markdown(f"**Thesis:** {c.get('upside_thesis', 'N/A')}")

                    t1, t2 = st.columns(2)
                    with t1:
                        st.markdown("**Technicals & Delivery**")
                        st.markdown(
                            f"- Tech Score: **{c.get('technical_score', 'N/A')}** | RSI(14): `{_fmt(c.get('rsi14'))}` | ATR%: `{_fmt(c.get('atr_pct'), '%')}`\n"
                            f"- Vol vs 20D: `{_fmt(c.get('vol_ratio_20d'), 'x')}` | Delivery vs 10D: `{_fmt(c.get('deliv_ratio'), 'x')}` (`{_fmt(c.get('deliv_pct'), '%')}`)\n"
                            f"- RS vs Nifty: 1M `{_fmt(c.get('rs_1m_vs_nifty'), '%')}` | 3M `{_fmt(c.get('rs_3m_vs_nifty'), '%')}`\n"
                            f"- EMAs: 20 `{_fmt(c.get('ema20'))}` / 50 `{_fmt(c.get('ema50'))}` / 200 `{_fmt(c.get('ema200'))}`"
                        )
                    with t2:
                        st.markdown("**Fundamentals & Risks**")
                        st.markdown(
                            f"- Fund Score: **{c.get('fundamental_score', 'N/A')}** | Sector: `{c.get('sector', 'Unknown')}`\n"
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
                "symbol", "conviction_tier", "combined_score", "technical_score",
                "fundamental_score", "close", "stop_loss_price", "risk_pct",
                "target_1_price", "target_2_price", "rsi14", "atr_pct",
                "vol_ratio_20d", "deliv_ratio", "deliv_pct",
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
