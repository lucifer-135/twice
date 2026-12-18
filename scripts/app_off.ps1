<#
.SYNOPSIS
Switches the API of the blanket app off, or on again with -On.

.DESCRIPTION
Nothing is deleted. While the API is off, the page says so and links to the report.

.EXAMPLE
scripts/app_off.ps1
scripts/app_off.ps1 -On
#>
param([switch]$On)

$ErrorActionPreference = "Stop"

function Invoke-Aws {
    & aws @args
    if ($LASTEXITCODE -ne 0) {
        throw "aws $($args[0]) $($args[1]) failed with exit code $LASTEXITCODE."
    }
}

$region = "ap-southeast-2"
$json = Invoke-Aws cloudformation describe-stacks --stack-name twice-app `
    --region $region --query "Stacks[0].Outputs" --output json
$outputs = $json | Out-String | ConvertFrom-Json
$apiId = ($outputs | Where-Object { $_.OutputKey -eq "ApiId" }).OutputValue

if ($On) {
    $option = "--no-disable-execute-api-endpoint"
    $state = "on"
} else {
    $option = "--disable-execute-api-endpoint"
    $state = "off"
}
Invoke-Aws apigatewayv2 update-api --api-id $apiId $option --region $region `
    --query "Name" --output text

Write-Output "The API is $state."
