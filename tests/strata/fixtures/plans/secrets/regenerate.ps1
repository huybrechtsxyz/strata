# Records plan.json, the real `terraform show -json` output test_review_redaction.py reads.
# Needs Terraform (or OpenTofu: -Tool tofu) and no network: main.tf uses only the built-in terraform_data.
# Runs in a temporary folder, so no state or plan file is left here.
param([string]$Tool = "terraform")
$ErrorActionPreference = "Stop"

function Invoke-Tool {
    & $Tool @args | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "$Tool $($args[0]) failed" }
}

$here = $PSScriptRoot
$work = Join-Path ([System.IO.Path]::GetTempPath()) ("strata-plan-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $work | Out-Null
Push-Location $work
try {
    Copy-Item (Join-Path $here "main.tf") $work
    $secret = "-var=db_password=Fixture-Secret-7d2c9e"
    Invoke-Tool "init" "-input=false" "-no-color"
    Invoke-Tool "apply" "-auto-approve" "-input=false" "-no-color" $secret "-var=generation=1" "-var=keep_old=true"
    Invoke-Tool "plan" "-input=false" "-no-color" "-out=plan.tfplan" $secret "-var=generation=2" "-var=keep_old=false"
    $json = & $Tool show -json "plan.tfplan"
    if ($LASTEXITCODE -ne 0) { throw "$Tool show failed" }
    [System.IO.File]::WriteAllText((Join-Path $here "plan.json"), ($json -join "`n") + "`n")
}
finally {
    Pop-Location
    Remove-Item -Recurse -Force $work
}
