"""
Zero-Touch Daily Orchestrator
Runs Step 1 (Nifty 500 + NSE F&O EOD screener with sector cap & auto RELAXED fallback)
-> Step 2 (Gemini AI Analyst) -> idempotent append to output/history_log.csv.
Logs per-step runtime to diagnose slow GitHub Actions runs.
"""

from __future__ import annotations

import csv
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from step1_screener import run_screener
from step2_ai_analyst import analyze_shortlist

IST = ZoneInfo("Asia/Kolkata")
OUTPUT_DIR = Path("output")
HISTORY_CSV = OUTPUT_DIR / "history_log.csv"

# Keep exact schema so existing history_log.csv rows stay aligned without migration
HISTORY_FIELDS = [
    "run_date", "mode", "risk_posture", "symbol", "sector",
    "conviction_tier", "setup_type", "combined_score",
    "technical_score", "fundamental_score",
    "close", "stop_loss_price", "risk_pct",
    "target_1_price", "target_2_price",
    "rsi14", "vol_ratio_20d", "deliv_ratio", "deliv_pct",
    "action_verdict",
]


def append_history(report: dict) -> None:
    """Append daily A_HIGH and B_WATCH picks once per run_date (idempotent)."""
    cards = [
        c for c in report.get("scorecards", [])
        if c.get("conviction_tier") in ("A_HIGH", "B_WATCH")
    ]
    if not cards:
        return

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    run_date = report.get("run_date", "")

    existing_keys: set[tuple[str, str]] = set()
    file_exists = HISTORY_CSV.exists()
    if file_exists:
        with HISTORY_CSV.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                existing_keys.add((row.get("run_date", ""), row.get("symbol", "")))

    new_rows = []
    for c in cards:
        key = (run_date, c.get("symbol", ""))
        if key in existing_keys:
            continue
        new_rows.append(
            {
                "run_date": run_date,
                "mode": report.get("mode", ""),
                "risk_posture": report.get("risk_posture", ""),
                "symbol": c.get("symbol", ""),
                "sector": c.get("sector_bucket") or c.get("sector", ""),
                "conviction_tier": c.get("conviction_tier", ""),
                "setup_type": c.get("setup_type", ""),
                "combined_score": c.get("combined_score", ""),
                "technical_score": c.get("technical_score", ""),
                "fundamental_score": c.get("fundamental_score", ""),
                "close": c.get("close", ""),
                "stop_loss_price": c.get("stop_loss_price", ""),
                "risk_pct": c.get("risk_pct", ""),
                "target_1_price": c.get("target_1_price", ""),
                "target_2_price": c.get("target_2_price", ""),
                "rsi14": c.get("rsi14", ""),
                "vol_ratio_20d": c.get("vol_ratio_20d", ""),
                "deliv_ratio": c.get("deliv_ratio", ""),
                "deliv_pct": c.get("deliv_pct", ""),
                "action_verdict": c.get("action_verdict", ""),
            }
        )

    if not new_rows:
        print("[History] No new rows to append (already logged for today).")
        return

    with HISTORY_CSV.open("a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=HISTORY_FIELDS)
        if not file_exists:
            writer.writeheader()
        writer.writerows(new_rows)
    print(f"[History] Appended {len(new_rows)} signal(s) -> {HISTORY_CSV}")


def main() -> None:
    now = datetime.now(IST)
    force = "--force" in sys.argv
    relaxed = "--relaxed" in sys.argv

    if now.weekday() >= 5 and not force:
        print(f"[Skip] Today is {now.strftime('%A')} (weekend). Use --force to run manually.")
        return

    t_total = time.monotonic()
    print(f"=== Daily EOD Swing Agent Run | {now.strftime('%Y-%m-%d %H:%M IST')} ===")

    t1 = time.monotonic()
    shortlist_payload = run_screener(
        mode="RELAXED" if relaxed else "STRICT",
        auto_fallback=not relaxed,
        save_outputs=True,
    )
    print(
        f"[Timing] Step 1 finished in {time.monotonic() - t1:.1f}s "
        f"(universe={shortlist_payload.get('universe')}, count={shortlist_payload.get('count')})"
    )

    t2 = time.monotonic()
    report = analyze_shortlist(shortlist_payload=shortlist_payload, save_outputs=True)
    print(
        f"[Timing] Step 2 finished in {time.monotonic() - t2:.1f}s "
        f"(ai_status={report.get('ai_status')}, model={report.get('ai_model_used')})"
    )

    append_history(report)
    print(f"=== Done | Total elapsed: {time.monotonic() - t_total:.1f}s ===")


if __name__ == "__main__":
    main()
