@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

rem ==========================================================
rem  SQL Coverage Finder - 設定介面
rem  雙擊本檔，用全螢幕介面新增／刪除資料夾與欄位、調整參數，
rem  不用自己編輯 config.toml。選 r 可存檔並直接執行搜尋。
rem
rem    setup.bat              → 編輯 config.toml
rem    setup.bat loan.toml    → 編輯（或新建）指定的設定檔
rem ==========================================================

set "CFG=%~1"
if "%CFG%"=="" set "CFG=config.toml"

where python >nul 2>nul
if errorlevel 1 (
    echo [錯誤] 找不到 python，請先安裝 Python 3.11 以上並加入 PATH。
    pause
    exit /b 1
)

rem -I：隔離模式，不從本資料夾或 PYTHONPATH 載入模組（避免被放入同名 .py 劫持）
python -I sql_coverage_finder.py --setup --config "%CFG%" --open
pause
endlocal
