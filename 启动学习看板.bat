@echo off
setlocal
set "ZJU_APP_DIR=%~dp0"
set PYTHONUTF8=1

set "ZJU_PRELAUNCHED="
set "ZJU_PYW="
echo "%ZJU_APP_DIR%" | findstr /I /R "\\Temp\\Rar\. \\Temp\\7z \\Temp\\Temp[0-9]*_ \\Temp\\wz \\Temp\\BNZ" >nul
if errorlevel 1 if exist "%ZJU_APP_DIR%server.py" (
    for /f "delims=" %%P in ('where pythonw 2^>nul') do (
        if not defined ZJU_PYW (
            echo "%%~P" | findstr /I /C:"WindowsApps" >nul
            if errorlevel 1 if exist "%%~P" set "ZJU_PYW=%%~P"
        )
    )
)
if defined ZJU_PYW (
    start "" /D "%ZJU_APP_DIR:~0,-1%" "%ZJU_PYW%" "%ZJU_APP_DIR%server.py"
    set "ZJU_PRELAUNCHED=1"
)

powershell -NoProfile -ExecutionPolicy Bypass -Command "$dir=$env:ZJU_APP_DIR.TrimEnd('\'); if($dir -imatch '\\Temp\\(Rar.|7z|Temp\d+_|wz|BNZ)'){ exit 102 }; $py=Join-Path $dir 'server.py'; if(-not (Test-Path -LiteralPath $py)){ $cands=Get-ChildItem -LiteralPath $dir -File -Filter '*.py' | Sort-Object Name; $hit=$cands | Where-Object { try{ (Get-Content -LiteralPath $_.FullName -Raw -Encoding UTF8) -match 'StudyPlannerHandler' }catch{ $false } } | Select-Object -First 1; if(-not $hit){ $hit=$cands | Select-Object -First 1 }; if($hit){ $py=$hit.FullName } }; if(-not (Test-Path -LiteralPath $py)){ exit 102 }; if($env:ZJU_PRELAUNCHED -ne '1'){ $gui=Get-Command pythonw -ErrorAction SilentlyContinue; if(-not $gui){ $gui=Get-Command pyw -ErrorAction SilentlyContinue }; if(-not $gui){ exit 103 }; $psi=New-Object System.Diagnostics.ProcessStartInfo; $psi.FileName=$gui.Source; $psi.Arguments=([char]34 + $py + [char]34); $psi.WorkingDirectory=$dir; $psi.UseShellExecute=$false; [System.Diagnostics.Process]::Start($psi) | Out-Null }; $want=(Get-FileHash -LiteralPath $py -Algorithm SHA256).Hash.Substring(0,16).ToLower(); $ipProps=[System.Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties(); $deadline=(Get-Date).AddSeconds(10); $ok=$false; while((Get-Date) -lt $deadline){ $ports=$ipProps.GetActiveTcpListeners() | Where-Object { $_.Port -ge 8765 -and $_.Port -le 8784 } | Select-Object -ExpandProperty Port -Unique; foreach($p in $ports){ $req=$null; $resp=$null; $sr=$null; try{ $req=[System.Net.WebRequest]::Create('http://127.0.0.1:'+$p+'/api/health'); $req.Proxy=$null; $req.Timeout=800; $resp=$req.GetResponse(); if([int]$resp.StatusCode -eq 200){ $sr=New-Object System.IO.StreamReader($resp.GetResponseStream(),[Text.Encoding]::UTF8); $h=($sr.ReadToEnd() | ConvertFrom-Json); if($h.serverHash -eq $want){ $ok=$true; break } } }catch{} finally{ if($sr){ $sr.Dispose() }; if($resp){ $resp.Dispose() } } }; if($ok){ break }; Start-Sleep -Milliseconds 50 }; if(-not $ok){ exit 1 }"
set "BG_RC=%ERRORLEVEL%"
if "%BG_RC%"=="0" exit /b 0
if "%BG_RC%"=="103" goto :foreground
if "%BG_RC%"=="102" goto :failed_missing

chcp 65001 >nul
echo.
echo [ERROR] Background server did not become ready within 10s. Recent log:
powershell -NoProfile -Command "$log=Join-Path $env:ZJU_APP_DIR 'data\server.log'; if(Test-Path -LiteralPath $log){ Get-Content -LiteralPath $log -Encoding UTF8 -Tail 25 } else { Write-Host '(data\server.log not found)' }"
echo.
echo Falling back to foreground console...

:foreground
chcp 65001 >nul
title ZJU Study Planner Server
powershell -NoProfile -ExecutionPolicy Bypass -Command "$dir=$env:ZJU_APP_DIR.TrimEnd('\'); if($dir -imatch '\\Temp\\(Rar.|7z|Temp\d+_|wz|BNZ)'){ exit 102 }; $py=Join-Path $dir 'server.py'; if(-not (Test-Path -LiteralPath $py)){ $cands=Get-ChildItem -LiteralPath $dir -File -Filter '*.py' | Sort-Object Name; $hit=$cands | Where-Object { try{ (Get-Content -LiteralPath $_.FullName -Raw -Encoding UTF8) -match 'StudyPlannerHandler' }catch{ $false } } | Select-Object -First 1; if(-not $hit){ $hit=$cands | Select-Object -First 1 }; if($hit){ $py=$hit.FullName } }; if(-not (Test-Path -LiteralPath $py)){ exit 102 }; $cli=Get-Command python -ErrorAction SilentlyContinue; if(-not $cli){ $cli=Get-Command py -ErrorAction SilentlyContinue }; if(-not $cli){ exit 104 }; Set-Location -LiteralPath $dir; & $cli.Source $py; exit $LASTEXITCODE"
set "FG_RC=%ERRORLEVEL%"
if "%FG_RC%"=="104" goto :failed_python
if "%FG_RC%"=="102" goto :failed_missing
if not "%FG_RC%"=="0" (
    echo.
    echo [ERROR] Server exited unexpectedly.
    pause
)
exit /b %FG_RC%

:failed_missing
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -Command "$t=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('6K+35YWI5YWo6YOo6Kej5Y6L5ZCO5YaN5ZCv5Yqo')); $m=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('5qOA5rWL5Yiw5oKo5b2T5YmN5piv5Zyo5Y6L57yp5YyF5YaF55u05o6l5Y+M5Ye76L+Q6KGM77yI5oiW57y65bCR5ZCM57qn5ZCO56uv6ISa5pys77yJ77yBCgrmraPnoa7miZPlvIDmlrnlvI/vvJoKMS4g5Y+z6ZSu54K55Ye7IC56aXAg5Y6L57yp5YyFIC0+IOmAieaLqeOAjOWFqOmDqOino+WOi+e8qeOAjeWIsOahjOmdouaIluaZrumAmuaWh+S7tuWkue+8mwoyLiDmiZPlvIDop6PljovlkI7nmoTmlofku7blpLnvvIjnoa7orqTph4zpnaLlkIzml7bmnIkgLmJhdOOAgS5weSDlkowgLmh0bWzvvInvvJsKMy4g5YaN5Y+M5Ye76YeM6Z2i55qE44CM5ZCv5Yqo5a2m5Lmg55yL5p2/LmJhdOOAjeOAggoK5o+Q56S677ya5LuF5Y+M5Ye75omT5byAIC5odG1sIOS5n+iDveeUqOWfuuehgOiusOW9leWKn+iDve+8jOS9hiBBSSDmibnmlLnkuI7miavnoIHkvKDlm77pnIDopoHlrozmlbTop6PljovlkK/liqjjgII=')); Write-Host ''; Write-Host $t; Write-Host $m; try{(New-Object -ComObject WScript.Shell).Popup($m,0,$t,48)|Out-Null}catch{}"
pause
exit /b 1

:failed_python
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -Command "$t=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('5pyq5qOA5rWL5YiwIFB5dGhvbiDov5DooYznjq/looM=')); $m=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('5ZCv5Yqo5pys5py65ZCO56uv5pyN5Yqh6ZyA6KaBIFB5dGhvbiAzLjEwIOWPiuS7peS4iueJiOacrOOAggoK6K+35YmN5b6AIHB5dGhvbi5vcmcg5oiWIE1pY3Jvc29mdCBTdG9yZSDlronoo4UgUHl0aG9uIDPvvIjlronoo4Xml7bor7fli77pgIkgQWRkIFB5dGhvbiB0byBQQVRI77yJ77yM5a6J6KOF5a6M5oiQ5ZCO5YaN6YeN5paw5Y+M5Ye75pys6ISa5pys44CCCgrlpoLmnpzlj6rmg7PkuLTml7borrDml6XnqIsv566XIEdQQe+8jOS5n+WPr+ebtOaOpeWPjOWHu+WQjOebruW9leS4i+eahCAuaHRtbCDmlofku7bmiZPlvIDjgII=')); Write-Host ''; Write-Host $t; Write-Host $m; try{(New-Object -ComObject WScript.Shell).Popup($m,0,$t,48)|Out-Null}catch{}"
pause
exit /b 1
