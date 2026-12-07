@echo off
echo ========================================
echo   PayShield WhatsApp Backend Starter
echo ========================================
echo.

:: ============================================================
:: PASTE YOUR CREDENTIALS HERE
:: ============================================================
set GREEN_API_INSTANCE_ID=710722721695
set GREEN_API_TOKEN=PASTE_YOUR_apiTokenInstance_HERE
set GREEN_API_URL=https://7107.api.greenapi.com
set MONGO_URI=PASTE_YOUR_MONGODB_ATLAS_URI_HERE
set MONGO_DB_NAME=payshield
:: ============================================================

echo Starting Flask backend on http://127.0.0.1:5000 ...
echo.
echo  Webhook URL for Green API = http://YOUR_PUBLIC_IP:5000/webhook
echo  Dashboard API             = http://127.0.0.1:5000/api/transactions
echo  Stats API                 = http://127.0.0.1:5000/api/stats
echo.
echo Press Ctrl+C to stop the server.
echo.

cd /d "%~dp0backend"
python app.py
pause
