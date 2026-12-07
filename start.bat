
@echo off
echo ========================================
echo   PayShield WhatsApp Backend Starter
echo ========================================
echo.

:: Credentials must be configured in Windows environment variables

if "%GREEN_API_INSTANCE_ID%"=="" (
    echo ERROR: Green API Instance ID is missing
    pause
    exit /b 1
)

if "%GREEN_API_TOKEN%"=="" (
    echo ERROR: Green API Token is missing
    pause
    exit /b 1
)

if "%MONGO_URI%"=="" (
    echo ERROR: MongoDB URI is missing
    pause
    exit /b 1
)

set MONGO_DB_NAME=payshield

echo Starting Flask backend...
echo.
echo Dashboard API: http://127.0.0.1:5000/api/transactions
echo Stats API: http://127.0.0.1:5000/api/stats
echo.
echo Press Ctrl+C to stop the server.
echo.

cd /d "%~dp0backend"
python app.py

pause
