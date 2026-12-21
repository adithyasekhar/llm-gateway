# Deploy the gateway to AWS Lambda: ECR + DynamoDB + Secrets Manager + Lambda function URL (deploy/terraform).
#
#   aws login                         # or any AWS credentials; check with: aws sts get-caller-identity
#   .\scripts\deploy.ps1
#
# Steps: (1) create the registry, table and secrets only; (2) build and push the image tagged with the git SHA;
# (3) create the function and its URL. Re-running is safe. Then issue a key with scripts/new_key.py, and put any
# provider credentials (ANTHROPIC_API_KEY, DATABRICKS_HOST, DATABRICKS_TOKEN) in the provider-env secret.
param(
    [string]$Region = "us-east-2",
    [switch]$NoBedrock
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$tfDir = Join-Path $root "deploy\terraform"
if (-not (Get-Command terraform -ErrorAction SilentlyContinue)) {
    $wg = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\Hashicorp.Terraform*\terraform.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $wg) { throw "terraform not found: install it (winget install Hashicorp.Terraform)" }
    Set-Alias terraform $wg.FullName -Scope Script
}
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    $dd = "C:\Program Files\Docker\Docker\resources\bin"
    if (-not (Test-Path "$dd\docker.exe")) { throw "docker not found: install and start Docker Desktop" }
    $env:PATH = "$dd;$env:PATH"
}

function Invoke-Checked([string]$what, [scriptblock]$cmd) {
    & $cmd
    if ($LASTEXITCODE -ne 0) { throw "$what failed (exit $LASTEXITCODE)" }
}

$sha = (git -C $root rev-parse --short=12 HEAD).Trim()
if (git -C $root status --porcelain) { $sha = "$sha-dirty-$(Get-Date -Format yyyyMMddHHmmss)" }
$tfVars = @("-var=region=$Region", "-var=image_tag=$sha", "-var=enable_bedrock=$(-not $NoBedrock)".ToLower())

Push-Location $tfDir
try {
    Invoke-Checked "terraform init" { terraform init -input=false }
    Write-Host "== 1/3 registry, table, secrets"
    Invoke-Checked "terraform apply (base)" { terraform apply -input=false -auto-approve @tfVars "-var=create_function=false" }
    $repo = (terraform output -raw ecr_repository_url)
} finally { Pop-Location }

Write-Host "== 2/3 image $repo`:$sha"
$registry = $repo.Split("/")[0]
Invoke-Checked "ecr login" { aws ecr get-login-password --region $Region | docker login --username AWS --password-stdin $registry }
# Lambda needs a single-platform image manifest: no provenance attestation, linux/amd64 to match the function.
Invoke-Checked "docker build" { docker build --provenance=false --platform linux/amd64 -t "$repo`:$sha" $root }
Invoke-Checked "docker push" { docker push "$repo`:$sha" }

Write-Host "== 3/3 function + URL"
Push-Location $tfDir
try {
    Invoke-Checked "terraform apply" { terraform apply -input=false -auto-approve @tfVars "-var=create_function=true" }
    $url = terraform output -raw function_url
    $keys = terraform output -raw keys_secret_arn
} finally { Pop-Location }
Write-Host "`nGateway: $url"
Write-Host "Issue a key: python scripts/new_key.py --team research --secret-arn $keys --region $Region"
Write-Host "Try:  curl.exe -s ${url}healthz"
