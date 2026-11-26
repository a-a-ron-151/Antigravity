@echo off
setlocal

REM Locate ArcGIS Pro's standalone Python launcher (propy.bat)
if defined PROPY_BAT (
    if exist "%PROPY_BAT%" (
        set "PROPY=%PROPY_BAT%"
    )
)

if not defined PROPY (
    if exist "C:\Program Files\ArcGIS\Pro\bin\Python\Scripts\propy.bat" (
        set "PROPY=C:\Program Files\ArcGIS\Pro\bin\Python\Scripts\propy.bat"
    ) else if exist "%LOCALAPPDATA%\Programs\ArcGIS\Pro\bin\Python\Scripts\propy.bat" (
        set "PROPY=%LOCALAPPDATA%\Programs\ArcGIS\Pro\bin\Python\Scripts\propy.bat"
    )
)

if not defined PROPY (
    echo [ERROR] Could not locate ArcGIS Pro propy.bat.
    echo Set PROPY_BAT environment variable to your propy.bat path and retry.
    exit /b 2
)

call "%PROPY%" "%~dp0run_headless_arcpy.py" %*
exit /b %ERRORLEVEL%
