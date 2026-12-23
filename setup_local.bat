@echo off
echo === Setting up NSE EOD Swing Momentum Agent ===
python -m venv .venv
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
if not exist .env copy .env.example .env
echo.
echo Setup complete! Edit .env to add GEMINI_API_KEY, then run:
echo   .venv\Scripts\python.exe run_daily.py --force
echo   .venv\Scripts\streamlit.exe run step3_dashboard.py
pause
