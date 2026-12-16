@echo off
REM Opens the sharing port in Windows Firewall for devices on your local network only.
net session >nul 2>&1
if errorlevel 1 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
set PORT=8080
set /p PORT=Port to allow [8080]: 
netsh advfirewall firewall delete rule name="Linkuu" >nul 2>&1
netsh advfirewall firewall delete rule name="Linkuu discovery" >nul 2>&1
netsh advfirewall firewall add rule name="Linkuu" dir=in action=allow protocol=TCP localport=%PORT% remoteip=localsubnet profile=any
REM mDNS (UDP 5353) lets phones/PCs find this PC as linkuu.local
netsh advfirewall firewall add rule name="Linkuu discovery" dir=in action=allow protocol=UDP localport=5353 remoteip=localsubnet profile=any
echo.
echo Firewall rules added: TCP port %PORT% and UDP 5353 (auto-discovery), local network only.
pause
