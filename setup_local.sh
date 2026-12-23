#!/usr/bin/env bash
set -e
echo "=== Setting up NSE EOD Swing Momentum Agent ==="
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
[ -f .env ] || cp .env.example .env
echo ""
echo "Setup complete! Edit .env to add GEMINI_API_KEY, then run:"
echo "  .venv/bin/python run_daily.py --force"
echo "  .venv/bin/streamlit run step3_dashboard.py"
