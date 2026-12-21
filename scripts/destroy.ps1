# Remove everything deploy.ps1 created. The two secrets enter a 7-day recovery window (restore-secret undoes it).
param([string]$Region = "us-east-2")
$ErrorActionPreference = "Stop"
$tfDir = Join-Path (Split-Path -Parent $PSScriptRoot) "deploy\terraform"
if (-not (Get-Command terraform -ErrorAction SilentlyContinue)) {
    $wg = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\Hashicorp.Terraform*\terraform.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $wg) { throw "terraform not found: install it (winget install Hashicorp.Terraform)" }
    Set-Alias terraform $wg.FullName -Scope Script
}
terraform -chdir="$tfDir" destroy -input=false "-var=region=$Region" "-var=create_function=true"
if ($LASTEXITCODE -ne 0) { throw "terraform destroy failed (exit $LASTEXITCODE)" }
