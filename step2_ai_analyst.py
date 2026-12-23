"""
Step 2: Gemini AI Analyst Agent & Structured Swing Scorecard
Uses the google-genai Interactions API (client.interactions.create) with
structured JSON output to rank Step 1 Nifty 500 + NSE F&O candidates.

Preserves sector-cap metadata, universe tags (NIFTY500 / F&O), and liquidity
metrics for Step 3 Streamlit dashboard display.

Research & educational tool only -- not investment advice.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pandas as pd
from pydantic import BaseModel, Field

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

IST = ZoneInfo("Asia/Kolkata")
OUTPUT_DIR = Path("output")

# Verified active free-tier Gemini models (late 2026) with fallback order
DEFAULT_MODEL = (os.getenv("GEMINI_MODEL") or "gemini-3.8-flash").strip() or "gemini-3.8-flash"
FALLBACK_MODELS = ["gemini-3.8-flash", "gemini-4-hydrogen", "gemini-3.5-flash-lite"]

SYSTEM_PROMPT = """You are a disciplined Indian equity swing-trading research analyst.
Your job is to evaluate shortlisted NSE Nifty 500 and NSE F&O EOD candidates (already capped per sector for diversification) for potential 2-to-6 week upside momentum (12% to 20%+ target zone) using ONLY the quantitative data, delivery data, turnover/liquidity, universe tags, fundamentals, Nifty context, market breadth, and corporate action excerpts provided in the user input.

Strict grounding rules:
1. NEVER invent news, earnings dates, order wins, broker targets, or financial numbers that are not in the input.
2. If a fundamental field is null/missing, explicitly mention "Verify on Screener.in" in key_risks.
3. Use exact spot prices, EMAs, RSI, ATR%, volume/delivery ratios, 20D avg turnover (Cr), and stop-loss reference prices from the input.
4. Flag recent/upcoming splits, bonuses, dividends, extreme RSI (>70), wide stop risk (>8%), or lower liquidity (20D avg turnover below 10 Cr) as risks.
5. Be selective: assign A_HIGH only to clean high-conviction breakouts/coils with solid volume or delivery accumulation and supportive fundamentals. Weak/mixed setups go to B_WATCH; flawed/extended/red-flag setups go to C_AVOID.
6. Include a concise, sober overall market_regime_summary using the NSE breadth and Nifty 1M/3M returns. Mention if the shortlist is sparse or sector-diversified.
7. Output must strictly follow the requested JSON schema. No guarantees of returns.
"""


class StockScorecard(BaseModel):
    symbol: str = Field(description="Exact NSE symbol from input.")
    sector: str = Field(description="Sector name from input (sector_bucket or sector).")
    conviction_tier: Literal["A_HIGH", "B_WATCH", "C_AVOID"] = Field(
        description="A_HIGH for top clean setups, B_WATCH for secondary setups, C_AVOID for weak/flagged setups."
    )
    setup_type: str = Field(description="Short label e.g. '20D Breakout', 'Near-High Coil', 'Delivery Surge'.")
    technical_score: int = Field(description="Score from 0 to 100 based on trend, RSI, RS, volume & delivery.")
    fundamental_score: int = Field(description="Score from 0 to 100 based on rev/EPS growth, ROE, D/E & data completeness.")
    combined_score: int = Field(description="Weighted overall score from 0 to 100 (60% technical, 40% fundamental).")
    entry_trigger: str = Field(description="Actionable EOD/next-session price trigger using exact input levels.")
    stop_loss_price: float = Field(description="Invalidation/stop-loss price anchored near stop_ref_1_5atr or PDL/EMA20.")
    risk_pct: float = Field(description="Approximate % distance from input close to stop_loss_price.")
    target_1_price: float = Field(description="Conservative swing target (~10-12% upside or near resistance).")
    target_2_price: float = Field(description="Momentum target (~20% upside zone).")
    upside_thesis: str = Field(description="2 concise sentences tying price structure, delivery surge, and growth metrics.")
    key_risks: list[str] = Field(description="2 to 4 concrete risks or missing-data verification flags.")
    corporate_action_note: str = Field(description="Brief note from nse_corporate_actions or 'None flagged'.")
    action_verdict: str = Field(description="One short line e.g. 'Review for breakout buy above PDH' or 'Wait for pullback to EMA20'.")


class DailyAnalysisReport(BaseModel):
    market_regime_summary: str = Field(description="2-3 sentence summary of market breadth and swing risk appetite.")
    risk_posture: Literal["RISK_ON", "SELECTIVE", "DEFENSIVE"] = Field(
        description="Overall environment posture for swing momentum buying."
    )
    scorecards: list[StockScorecard] = Field(
        description="One scorecard per candidate in input, ordered from highest to lowest combined_score."
    )


def _build_fallback_report(shortlist_payload: dict[str, Any], reason: str) -> dict[str, Any]:
    """Deterministic fallback if GEMINI_API_KEY is unset or API call fails."""
    candidates = shortlist_payload.get("candidates", [])
    cards: list[dict[str, Any]] = []
    for row in candidates:
        tech_s = int(round(min(100, max(0, float(row.get("tech_score", 50))))))
        fund_pts = 50
        if (row.get("rev_growth_yoy_pct") or 0) >= 15:
            fund_pts += 15
        if (row.get("eps_growth_yoy_pct") or 0) >= 15:
            fund_pts += 15
        if (row.get("roe_pct") or 0) >= 15:
            fund_pts += 15
        if row.get("fundamental_flags"):
            fund_pts -= 10
        fund_s = max(20, min(100, fund_pts))
        comb = int(round(0.6 * tech_s + 0.4 * fund_s))
        tier = "A_HIGH" if comb >= 75 else ("B_WATCH" if comb >= 55 else "C_AVOID")

        risks = list(row.get("fundamental_flags") or [])
        if (row.get("rsi14") or 0) >= 70:
            risks.append(f"Extended RSI ({row.get('rsi14')}) -- watch for pullback")
        if (row.get("risk_to_stop_pct") or 0) >= 8:
            risks.append(f"Wide stop distance ({row.get('risk_to_stop_pct')}%)")
        turnover = row.get("avg_turnover_20d_cr")
        if turnover is not None and float(turnover) < 10.0:
            risks.append(f"Moderate liquidity (20D avg turnover Rs {turnover} Cr)")
        if not risks:
            risks.append("Confirm live order book, earnings date & sector trend before entry")

        close_p = float(row.get("close", 0.0))
        pdh = float(row.get("pdh", close_p))
        sector_label = row.get("sector_bucket") or row.get("sector") or "Unknown"
        cards.append(
            {
                "symbol": row["symbol"],
                "sector": sector_label,
                "conviction_tier": tier,
                "setup_type": "20D Breakout" if row.get("breakout_20d") else "Near-High Coil",
                "technical_score": tech_s,
                "fundamental_score": fund_s,
                "combined_score": comb,
                "entry_trigger": f"Sustained move above PDH ({pdh}) or close ({close_p})",
                "stop_loss_price": float(row.get("stop_ref_1_5atr", round(close_p * 0.93, 2))),
                "risk_pct": float(row.get("risk_to_stop_pct", 7.0)),
                "target_1_price": float(row.get("target_12pct_ref", round(close_p * 1.12, 2))),
                "target_2_price": float(row.get("target_20pct_ref", round(close_p * 1.20, 2))),
                "upside_thesis": (
                    f"Trading in Stage 2 uptrend with RSI {row.get('rsi14')}, "
                    f"volume {row.get('vol_ratio_20d')}x avg, and delivery {row.get('deliv_ratio', 'N/A')}x avg. "
                    f"Relative strength vs Nifty: 1M {row.get('rs_1m_vs_nifty')}%, 3M {row.get('rs_3m_vs_nifty')}%."
                ),
                "key_risks": risks,
                "corporate_action_note": str(row.get("nse_corporate_actions") or "None fetched")[:140],
                "action_verdict": "Quantitative shortlist ready -- AI review unavailable, review chart manually",
            }
        )

    cards.sort(key=lambda c: c["combined_score"], reverse=True)
    return {
        "market_regime_summary": (
            f"Automated rule-based ranking ({reason}). "
            f"Universe: {shortlist_payload.get('universe', 'NIFTY 200')}. "
            f"Scan mode: {shortlist_payload.get('mode')}. "
            f"Nifty 1M: {shortlist_payload.get('nifty50_context', {}).get('ret_1m', 0)}%, "
            f"3M: {shortlist_payload.get('nifty50_context', {}).get('ret_3m', 0)}%."
        ),
        "risk_posture": "SELECTIVE",
        "scorecards": cards,
        "ai_status": f"FALLBACK: {reason}",
        "ai_model_used": "deterministic-fallback",
    }


def _call_gemini(prompt_json: str) -> tuple[dict[str, Any], str]:
    from google import genai

    client = genai.Client()  # Reads GEMINI_API_KEY from environment
    schema = DailyAnalysisReport.model_json_schema()

    models_to_try = [DEFAULT_MODEL] + [m for m in FALLBACK_MODELS if m != DEFAULT_MODEL]
    last_err: Exception | None = None

    for model_id in models_to_try:
        t0 = time.monotonic()
        try:
            print(f"[AI] Calling Gemini Interactions API using model '{model_id}'...")
            prompt_input = (
                "Analyze the following NSE EOD screener output and return the structured JSON report.\n\n"
                + prompt_json
            )
            resp_fmt = {
                "type": "text",
                "mime_type": "application/json",
                "schema": schema,
            }
            try:
                interaction = client.interactions.create(
                    model=model_id,
                    system_instruction=SYSTEM_PROMPT,
                    input=prompt_input,
                    response_format=resp_fmt,
                    generation_config={"max_output_tokens": 8192, "thinking_level": "low"},
                )
            except Exception as first_exc:
                if "thinking" in str(first_exc).lower():
                    interaction = client.interactions.create(
                        model=model_id,
                        system_instruction=SYSTEM_PROMPT,
                        input=prompt_input,
                        response_format=resp_fmt,
                        generation_config={"max_output_tokens": 8192},
                    )
                else:
                    raise

            raw_text = (interaction.output_text or "").strip()
            parsed = DailyAnalysisReport.model_validate_json(raw_text)
            print(f"[AI] Success with '{model_id}' in {time.monotonic() - t0:.1f}s.")
            return parsed.model_dump(), model_id
        except Exception as exc:
            last_err = exc
            print(
                f"[AI] Warning: model '{model_id}' failed after {time.monotonic() - t0:.1f}s "
                f"({type(exc).__name__}: {exc}). Trying next fallback..."
            )

    raise RuntimeError(f"All Gemini models failed. Last error: {last_err}")


def merge_scorecards_with_metrics(
    report_data: dict[str, Any], shortlist_payload: dict[str, Any]
) -> list[dict[str, Any]]:
    """Attach raw quantitative & universe/sector-cap metrics onto each AI scorecard."""
    raw_by_sym = {c["symbol"]: c for c in shortlist_payload.get("candidates", [])}
    merged: list[dict[str, Any]] = []
    for card in report_data.get("scorecards", []):
        sym = card["symbol"]
        metrics = raw_by_sym.get(sym, {})
        combined = {**metrics, **card}
        # Preserve deterministic Step 1 sector_bucket & universe tags for dashboard filters
        if metrics.get("sector_bucket"):
            combined["sector_bucket"] = metrics["sector_bucket"]
        elif not combined.get("sector_bucket"):
            combined["sector_bucket"] = combined.get("sector", "Unknown")
        if metrics.get("universe_tags"):
            combined["universe_tags"] = metrics["universe_tags"]
        merged.append(combined)
    merged.sort(key=lambda x: x.get("combined_score", 0), reverse=True)
    return merged


def analyze_shortlist(
    input_path: Path | None = None,
    shortlist_payload: dict[str, Any] | None = None,
    save_outputs: bool = True,
) -> dict[str, Any]:
    if shortlist_payload is None:
        path = input_path or (OUTPUT_DIR / "latest_shortlist.json")
        if not path.exists():
            raise FileNotFoundError(f"Shortlist file not found: {path}. Run step1_screener.py first.")
        shortlist_payload = json.loads(path.read_text(encoding="utf-8"))

    candidates = shortlist_payload.get("candidates", [])
    run_dt = datetime.now(IST)
    run_date = shortlist_payload.get("run_date") or run_dt.strftime("%Y-%m-%d")

    if not candidates:
        ai_result = {
            "market_regime_summary": (
                "No stocks passed the momentum and fundamental filters today. "
                "Sitting in cash or reducing swing exposure is often prudent during weak breadth."
            ),
            "risk_posture": "DEFENSIVE",
            "scorecards": [],
            "ai_status": "NO_CANDIDATES",
            "ai_model_used": "none",
        }
    elif not os.getenv("GEMINI_API_KEY"):
        print("[AI] GEMINI_API_KEY not set -- generating deterministic fallback scorecard.")
        ai_result = _build_fallback_report(shortlist_payload, "GEMINI_API_KEY not configured")
    else:
        compact_input = {
            "run_date": run_date,
            "mode": shortlist_payload.get("mode"),
            "universe": shortlist_payload.get("universe"),
            "universe_counts": shortlist_payload.get("universe_counts"),
            "sector_cap": shortlist_payload.get("sector_cap"),
            "sector_distribution": shortlist_payload.get("sector_distribution"),
            "dropped_by_sector_cap": shortlist_payload.get("dropped_by_sector_cap"),
            "nifty50_context": shortlist_payload.get("nifty50_context"),
            "nse_market_breadth": str(shortlist_payload.get("nse_market_breadth", ""))[:1000],
            "candidates": candidates,
        }
        try:
            parsed_dict, model_used = _call_gemini(json.dumps(compact_input, indent=2, default=str))
            ai_result = {
                **parsed_dict,
                "ai_status": "OK",
                "ai_model_used": model_used,
            }
        except Exception as exc:
            print(f"[AI] Falling back to rule-based ranking ({exc}).")
            ai_result = _build_fallback_report(shortlist_payload, str(exc)[:180])

    merged_cards = merge_scorecards_with_metrics(ai_result, shortlist_payload)

    final_report: dict[str, Any] = {
        "generated_at_ist": run_dt.isoformat(timespec="seconds"),
        "run_date": run_date,
        "mode": shortlist_payload.get("mode", "UNKNOWN"),
        "universe": shortlist_payload.get("universe", "NIFTY 200"),
        "universe_counts": shortlist_payload.get("universe_counts"),
        "sector_cap": shortlist_payload.get("sector_cap"),
        "max_shortlist": shortlist_payload.get("max_shortlist"),
        "dropped_by_sector_cap": shortlist_payload.get("dropped_by_sector_cap", 0),
        "sector_distribution": shortlist_payload.get("sector_distribution", {}),
        "nifty50_context": shortlist_payload.get("nifty50_context", {}),
        "nse_market_breadth": shortlist_payload.get("nse_market_breadth", "Unavailable"),
        "market_regime_summary": ai_result.get("market_regime_summary", ""),
        "risk_posture": ai_result.get("risk_posture", "SELECTIVE"),
        "ai_status": ai_result.get("ai_status", "UNKNOWN"),
        "ai_model_used": ai_result.get("ai_model_used", "unknown"),
        "count": len(merged_cards),
        "disclaimer": "Educational research output only -- not personalized financial advice.",
        "scorecards": merged_cards,
    }

    if save_outputs:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        dated_json = OUTPUT_DIR / f"report_{run_date}.json"
        latest_json = OUTPUT_DIR / "latest_report.json"
        latest_csv = OUTPUT_DIR / "latest_report.csv"

        text = json.dumps(final_report, indent=2, default=str)
        dated_json.write_text(text, encoding="utf-8")
        latest_json.write_text(text, encoding="utf-8")

        if merged_cards:
            df = pd.DataFrame(merged_cards)
            flat_cols = [
                "symbol", "universe_tags", "sector_bucket", "sector",
                "conviction_tier", "setup_type",
                "combined_score", "technical_score", "fundamental_score",
                "close", "entry_trigger", "stop_loss_price", "risk_pct",
                "target_1_price", "target_2_price", "rsi14", "atr_pct",
                "avg_turnover_20d_cr", "vol_ratio_20d", "deliv_ratio", "deliv_pct",
                "rs_1m_vs_nifty", "rs_3m_vs_nifty",
                "rev_growth_yoy_pct", "eps_growth_yoy_pct", "roe_pct",
                "action_verdict", "tradingview",
            ]
            present = [c for c in flat_cols if c in df.columns]
            df[present].to_csv(latest_csv, index=False)

        print(f"[AI Output] Saved -> {dated_json}, {latest_json}")

    return final_report


def main() -> None:
    in_path = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    report = analyze_shortlist(input_path=in_path, save_outputs=True)
    print(f"\nRisk Posture: {report['risk_posture']} | AI Status: {report['ai_status']} ({report['ai_model_used']})")
    print(f"Universe: {report['universe']} | Sectors: {report.get('sector_distribution', {})}")
    print(f"Market Regime: {report['market_regime_summary']}")
    print(f"Scorecards: {report['count']}")
    for c in report["scorecards"][:5]:
        print(
            f"  [{c['conviction_tier']}] {c['symbol']} ({c.get('universe_tags', 'NSE')}) "
            f"| {c.get('sector_bucket', c.get('sector'))} | Combined {c['combined_score']} "
            f"| Close {c.get('close')} | SL {c['stop_loss_price']} | T2 {c['target_2_price']} "
            f"| {c['action_verdict']}"
        )


if __name__ == "__main__":
    main()
