@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ==========================================================
rem  SQL Coverage Finder - 一鍵執行
rem  所有設定都在 config.toml，改完存檔後雙擊本檔即可。
rem  html = true 時，產生的 report.html 會自動用瀏覽器開啟。
rem
rem  進階用法：
rem    run.bat                       → 使用 config.toml
rem    run.bat bank.toml             → 使用指定的設定檔
rem    run.bat config.toml --top 10  → 臨時覆蓋設定檔中的值
rem  不想手動編輯 config.toml：雙擊 setup.bat 用選單設定。
rem ==========================================================

set "CFG=%~1"
if "%CFG%"=="" set "CFG=config.toml"

where python >nul 2>nul
if errorlevel 1 (
    echo [錯誤] 找不到 python，請先安裝 Python 3.11 以上並加入 PATH。
    pause
    exit /b 1
)

if not exist "%CFG%" (
    echo 找不到設定檔 %CFG%，開啟設定選單建立一個 ...
    python -I sql_coverage_finder.py --setup --config "%CFG%" --open
    pause
    exit /b
)

rem -I：隔離模式，不從本資料夾或 PYTHONPATH 載入模組（資料夾放在共用磁碟時，避免被放入同名 .py 劫持）
python -I sql_coverage_finder.py --config "%CFG%" --open %2 %3 %4 %5 %6 %7 %8 %9
if errorlevel 1 echo [錯誤] 程式執行失敗，請檢查上面的訊息與 %CFG%。
pause
endlocal
