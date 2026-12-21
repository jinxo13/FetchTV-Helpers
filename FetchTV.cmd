@echo off
setlocal DisableDelayedExpansion
set "interactive="
if "%~1"=="" set "interactive=yes"
pushd "%~dp0" || exit /b 1
set "venv=.venv\Scripts\python.exe"
set "stamp=.venv\fetchtv-requirements.txt"
if exist "%venv%" goto dependencies

set "localpy=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
set "probe=import sys; sys.exit(sys.version_info < (3,12))"
py -3 -c "%probe%" >nul 2>&1
if not errorlevel 1 goto launcher
if exist "%localpy%" goto local
if exist "%LOCALAPPDATA%\Programs\Python\Python314\python.exe" (
    set "localpy=%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
    goto local
)
rem Avoid opening the Microsoft Store placeholder on a fresh Windows PC.
for /f "delims=" %%P in ('where.exe python.exe 2^>nul ^| findstr.exe /i /v /l /c:"\Microsoft\WindowsApps\python.exe"') do (
    "%%P" -c "%probe%" >nul 2>&1
    if not errorlevel 1 (
        "%%P" -m venv .venv
        goto created
    )
)
where.exe winget.exe >nul 2>&1
if errorlevel 1 goto direct
choice /c YN /n /m "Python 3.12+ was not found. Install Python 3.13 for your account with WinGet? [Y/N] " 1>&2
if not "%errorlevel%"=="1" goto failed
winget.exe install --id Python.Python.3.13 --exact --source winget --scope user --silent --accept-source-agreements --accept-package-agreements 1>&2
if errorlevel 1 goto direct
if exist "%localpy%" goto local
py -3 -c "%probe%" >nul 2>&1
if errorlevel 1 goto direct
:launcher
py -3 -m venv .venv
goto created
:local
"%localpy%" -m venv .venv
goto created
:direct
set "localpy=%LOCALAPPDATA%\Programs\Python\Python314\python.exe"
if exist "%localpy%" goto local
choice /c YN /n /m "WinGet unavailable or unsuccessful. Download Python 3.14.11 from python.org and install for your account? [Y/N] " 1>&2
if not "%errorlevel%"=="1" goto failed
echo Downloading and verifying Python... 1>&2
powershell.exe -NoProfile -NonInteractive -Command ^
    "$ErrorActionPreference = 'Stop';" ^
    "$arch = $env:PROCESSOR_ARCHITEW6432; if (!$arch) { $arch = $env:PROCESSOR_ARCHITECTURE };" ^
    "$suffix = switch ($arch) { 'AMD64' { '-amd64' } 'ARM64' { '-arm64' } 'x86' { '' } default { throw 'Unsupported processor' } };" ^
    "$url = 'https://www.python.org/ftp/python/3.14.11/python-3.14.11' + $suffix + '.exe';" ^
    "$exe = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString() + '.exe');" ^
    "try {" ^
    "  [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12;" ^
    "  Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $exe;" ^
    "  $sig = Get-AuthenticodeSignature -LiteralPath $exe;" ^
    "  if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.GetNameInfo('SimpleName', $false) -ne 'Python Software Foundation') { throw 'Python installer signature check failed' };" ^
    "  $argsList = '/quiet InstallAllUsers=0 Include_launcher=0 Include_test=0 Include_pip=1 PrependPath=0 TargetDir=' + [char]34 + (Split-Path $env:localpy) + [char]34;" ^
    "  $proc = Start-Process -FilePath $exe -ArgumentList $argsList -Wait -PassThru;" ^
    "  if ($proc.ExitCode -ne 0) { throw ('Python installer exit code ' + $proc.ExitCode) }" ^
    "} finally { Remove-Item -LiteralPath $exe -Force -ErrorAction SilentlyContinue }" 1>&2
if errorlevel 1 goto manual
if exist "%localpy%" goto local
:manual
echo Python is required. Install Python 3.12 or newer from https://www.python.org/downloads/windows/ then reopen FetchTV.cmd. 1>&2
goto failed
:created
if errorlevel 1 goto failed
:dependencies
"%venv%" -c "import sys; sys.exit(sys.version_info < (3,12))"
if errorlevel 1 (
    echo Rename the broken or outdated .venv folder and try again with Python 3.12 or newer. 1>&2
    goto failed
)
fc /b requirements.txt "%stamp%" >nul 2>&1
if not errorlevel 1 goto run
"%venv%" -m pip install -r requirements.txt 1>&2
if errorlevel 1 goto failed
copy /y requirements.txt "%stamp%" >nul
if errorlevel 1 goto failed

:run
if defined interactive goto browse
"%venv%" fetchtv_upnp.py %*
goto finish
:browse
"%venv%" fetchtv_upnp.py --recordings
goto finish
:failed
set "result=1"
goto close
:finish
set "result=%errorlevel%"
:close
popd
if defined interactive pause
exit /b %result%
