/**
 * OPTIONAL: Sync output/latest_report.json straight into a Google Sheet tab
 * automatically every weekday evening (no Python or manual copy-paste needed).
 *
 * How to use (only if you want Google Sheets in addition to the Streamlit web app):
 * 1. Open any Google Sheet -> Extensions -> Apps Script -> paste this file.
 * 2. Replace REPORT_URL below with your public GitHub Raw URL.
 * 3. Run syncLatestReportToSheet() once to authorize.
 * 4. Triggers (clock icon) -> Add Trigger -> syncLatestReportToSheet
 *    -> Time-driven -> Week timer -> Every Monday-Friday at 7:00 PM IST.
 */
const REPORT_URL = "https://raw.githubusercontent.com/YOUR_USERNAME/YOUR_REPO/main/output/latest_report.json";
const SHEET_NAME = "EOD_Swing_Report";

function syncLatestReportToSheet() {
  const resp = UrlFetchApp.fetch(REPORT_URL, { muteHttpExceptions: true });
  if (resp.getResponseCode() !== 200) {
    throw new Error("Failed to fetch report JSON: HTTP " + resp.getResponseCode());
  }
  const data = JSON.parse(resp.getContentText());
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  let sh = ss.getSheetByName(SHEET_NAME);
  if (!sh) sh = ss.insertSheet(SHEET_NAME);
  sh.clearContents();

  sh.getRange("A1:F1").setValues([[
    "Run Date", data.run_date || "",
    "Mode", data.mode || "",
    "Posture", data.risk_posture || ""
  ]]);
  sh.getRange("A2:B2").setValues([["Market Regime", data.market_regime_summary || ""]]);

  const headers = [
    "Symbol", "Tier", "Combined", "Tech", "Fund", "Setup",
    "Close", "Entry Trigger", "Stop Loss", "Risk %", "Target 1", "Target 2",
    "RSI(14)", "ATR %", "Vol Ratio", "Deliv Ratio", "Deliv %",
    "RS 1M", "RS 3M", "Rev YoY %", "EPS YoY %", "ROE %",
    "Verdict", "TradingView"
  ];
  const rows = [headers];
  (data.scorecards || []).forEach(c => {
    rows.push([
      c.symbol || "", c.conviction_tier || "", c.combined_score ?? "",
      c.technical_score ?? "", c.fundamental_score ?? "", c.setup_type || "",
      c.close ?? "", c.entry_trigger || "", c.stop_loss_price ?? "", c.risk_pct ?? "",
      c.target_1_price ?? "", c.target_2_price ?? "",
      c.rsi14 ?? "", c.atr_pct ?? "", c.vol_ratio_20d ?? "",
      c.deliv_ratio ?? "", c.deliv_pct ?? "",
      c.rs_1m_vs_nifty ?? "", c.rs_3m_vs_nifty ?? "",
      c.rev_growth_yoy_pct ?? "", c.eps_growth_yoy_pct ?? "", c.roe_pct ?? "",
      c.action_verdict || "",
      c.symbol ? ("https://www.tradingview.com/chart/?symbol=NSE%3A" + c.symbol) : ""
    ]);
  });

  sh.getRange(4, 1, rows.length, headers.length).setValues(rows);
  sh.setFrozenRows(4);
}
