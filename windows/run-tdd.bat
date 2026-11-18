@rem 调用TDD框架执行测试。
@echo off
setlocal

set "PYTHONUTF8=1"

set "PATH=D:\Path\hdc;%PATH%"
cd /d "D:\rk3568\TDD\developer_test\src" || exit /b 1
"D:\Path\python\python3.7.9\python.exe" -B -m main %*
exit /b %errorlevel%
