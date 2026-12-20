<#
.SYNOPSIS
Instala Robot Runner y el gestor RDP como servicios automáticos de Windows.

.DESCRIPTION
Ejecutar desde PowerShell como Administrador. Las credenciales RDP no se
incluyen aquí: deben registrarse previamente con register_credentials.py.
#>
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$PythonExe = (Get-Command python).Source

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "Ejecuta este script desde PowerShell como Administrador."
}

Push-Location $ProjectRoot
try {
    & $PythonExe -m service.application_service install --startup auto
    if ($LASTEXITCODE -ne 0) { throw "No se pudo instalar RobotRunner." }
    Start-Service RobotRunner

    Get-Service RobotRunner | Select-Object Name, Status, StartType
}
finally {
    Pop-Location
}
