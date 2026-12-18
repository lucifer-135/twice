<#
.SYNOPSIS
Uploads a folder to the Twice report site and clears the CloudFront cache.

.DESCRIPTION
With -Prefix, files under that prefix that are no longer in the folder are deleted.
Without it nothing is deleted, because the root also holds report/ and app-report/.

.EXAMPLE
scripts/publish_site.ps1 -Dir twice-report -Prefix report
#>
param(
    [Parameter(Mandatory = $true)]
    [string]$Dir,

    [string]$Prefix = ""
)

$ErrorActionPreference = "Stop"

function Invoke-Aws {
    & aws @args
    if ($LASTEXITCODE -ne 0) {
        throw "aws $($args[0]) $($args[1]) failed with exit code $LASTEXITCODE."
    }
}

# An empty folder would delete the report that is online, and a wrong one, such as the
# repository itself, would publish files that are not meant for the site.
if (-not (Test-Path -LiteralPath (Join-Path $Dir "index.html"))) {
    throw "$Dir has no index.html, so it is not a site folder."
}

$region = "ap-southeast-2"
$site = @{}
$json = Invoke-Aws cloudformation describe-stacks --stack-name twice-site `
    --region $region --query "Stacks[0].Outputs" --output json
foreach ($output in ($json | Out-String | ConvertFrom-Json)) {
    $site[$output.OutputKey] = $output.OutputValue
}

$path = $Prefix.Trim("/")
if ($path) { $path += "/" }

# Browsers ask for a new version on every visit, and CloudFront keeps its copy until
# the invalidation below.
$options = @("--region", $region, "--no-progress")
$options += @("--cache-control", "max-age=0,s-maxage=86400")
if ($path) { $options += "--delete" }
Invoke-Aws s3 sync $Dir "s3://$($site.BucketName)/$path" @options

Invoke-Aws cloudfront create-invalidation --distribution-id $site.DistributionId `
    --paths "/*" --query "Invalidation.Status" --output text

Write-Output "Published $Dir to $($site.SiteUrl)/${path}index.html"
