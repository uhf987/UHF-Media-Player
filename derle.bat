@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
py -3.12 -c "import sys; sys.exit(0 if sys.maxsize.bit_length()==63 else 1)" >nul 2>&1
if errorlevel 1 (
  echo Derleme icin 64 bit Python 3.12 gerekli. Yalnizca bu bilgisayara kurulur.
  echo Kurmak icin:  winget install Python.Python.3.12
  echo Kurduktan sonra derle.bat dosyasini yeniden calistir.
  goto :son
)
if not exist ".venv-derleme\Scripts\python.exe" py -3.12 -m venv .venv-derleme
if errorlevel 1 goto :hata
".venv-derleme\Scripts\python.exe" -m pip install -r requirements-exe.txt
if errorlevel 1 goto :hata
".venv-derleme\Scripts\python.exe" derle.py %*
if errorlevel 1 goto :hata
goto :son
:hata
echo.
echo Derleme tamamlanamadi. Yukaridaki hata mesajina bak.
:son
pause
