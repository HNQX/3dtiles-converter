@echo off
setlocal
set "DIR=%~dp0"
set "PROJ_DATA=%DIR%proj"
set "PROJ_LIB=%DIR%proj"
set "GDAL_DATA=%DIR%gdal"
"%DIR%_3dtile.exe" %*
