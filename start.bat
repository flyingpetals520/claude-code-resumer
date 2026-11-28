@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

set "URL=http://127.0.0.1:8765/"

rem --- If the server is already running, just open the browser ---
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "try { $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 '%URL%api/status'; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; exit 1"
if not errorlevel 1 (
  echo 服务已在运行，正在打开浏览器...
  start "" "%URL%"
  timeout /t 1 >nul
  exit /b 0
)

rem --- Locate Python ---
where python >nul 2>nul
if errorlevel 1 (
  echo.
  echo [错误] 未找到 Python。请安装 Python 3.10+ 并加入 PATH。
  echo.
  pause
  exit /b 1
)

echo.
echo 正在启动 Claude Sessions 可视化器...
echo 浏览器会自动打开；关闭本窗口将停止服务。
echo.

python server.py
if errorlevel 1 (
  echo.
  echo 服务异常退出，请查看上方错误信息。
  pause
)
endlocal
