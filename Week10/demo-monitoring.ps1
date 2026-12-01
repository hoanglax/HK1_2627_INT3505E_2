param(
    [string]$Api = 'http://127.0.0.1:8000',
    [string]$Prometheus = 'http://127.0.0.1:9090',
    [string]$Grafana = 'http://127.0.0.1:3000',
    [ValidateRange(30, 180)][int]$DurationSeconds = 60
)

$ErrorActionPreference = 'Stop'

function Get-Metric([string]$Query, [string]$BaseUrl = $Prometheus) {
    $encoded = [Uri]::EscapeDataString($Query)
    $response = Invoke-RestMethod "$BaseUrl/api/v1/query?query=$encoded" -TimeoutSec 10
    if ($response.status -ne 'success' -or @($response.data.result).Count -ne 1) {
        throw "Expected one Prometheus sample for $Query"
    }
    $value = [double]::Parse($response.data.result[0].value[1],
        [Globalization.CultureInfo]::InvariantCulture)
    if ([double]::IsNaN($value) -or [double]::IsInfinity($value)) {
        throw "Expected a finite sample for $Query"
    }
    return $value
}

function Test-HttpStatus([string]$Path, [string]$Expected, [string]$Token) {
    $options = @('--silent', '--show-error', '--max-time', '10', '--output', 'NUL',
                 '--write-out', '%{http_code}', "$Api$Path")
    if ($Token) { $options += @('--header', "Authorization: Bearer $Token") }
    $status = & curl.exe @options
    if ($LASTEXITCODE -ne 0 -or $status -ne $Expected) {
        throw "GET $Path expected $Expected, received $status"
    }
}

Test-HttpStatus '/healthz' '200'
Test-HttpStatus '/metrics' '404'
$target = (Invoke-RestMethod "$Prometheus/api/v1/targets" -TimeoutSec 10).data.activeTargets |
    Where-Object { $_.labels.job -eq 'social-api' }
if ($target.health -ne 'up' -or (Get-Metric 'up{job="social-api"}') -ne 1) {
    throw 'Wait for social-api to be UP in Prometheus before running traffic.'
}
Write-Output "Target UP at $($target.scrapeUrl); public API /metrics returned 404"

$loginBody = '{"email":"alice@example.com","password":"DemoPassword123"}'
$login = Invoke-RestMethod "$Api/auth/login" -Method Post -TimeoutSec 10 -ContentType 'application/json' -Body $loginBody
Test-HttpStatus '/posts/post_alice_public' '200' $login.access_token
Test-HttpStatus '/posts' '401'

$counter = 'sum(flask_http_request_total{job="social-api",method="GET"})'
$histogram = 'sum(flask_http_request_duration_seconds_count{job="social-api",method="GET"})'
Start-Sleep -Seconds 12
$beforeCounter = Get-Metric $counter
$beforeHistogram = Get-Metric $histogram

$started = [DateTimeOffset]::UtcNow
$rounds = 0
while (([DateTimeOffset]::UtcNow - $started).TotalSeconds -lt $DurationSeconds) {
    Test-HttpStatus '/posts/post_alice_public' '200' $login.access_token
    Test-HttpStatus '/posts' '401'
    $rounds++
    Start-Sleep -Seconds 2
}
Start-Sleep -Seconds 12
$afterCounter = Get-Metric $counter
$afterHistogram = Get-Metric $histogram
if ($afterCounter - $beforeCounter -lt (2 * $rounds) -or
    $afterHistogram - $beforeHistogram -lt (2 * $rounds)) {
    throw 'Counter and histogram did not increase for all demo requests.'
}
Write-Output "Traffic sent $rounds GET 200 and $rounds GET 401 with security active"
Write-Output "GET counter $beforeCounter -> $afterCounter"
Write-Output "GET histogram count $beforeHistogram -> $afterHistogram"

$dashboard = (Invoke-RestMethod "$Grafana/api/dashboards/uid/week10-red" -TimeoutSec 10).dashboard
if ($dashboard.panels.Count -ne 4) { throw 'Expected four provisioned RED panels.' }
$proxy = "$Grafana/api/datasources/proxy/uid/week10-prometheus"
foreach ($panel in $dashboard.panels) {
    $value = Get-Metric $panel.targets[0].expr $proxy
    if ($value -lt 0 -or ($panel.id -ne 2 -and $value -eq 0)) {
        throw "Unexpected panel value for $($panel.title)"
    }
    Write-Output ('{0} = {1:F4}' -f $panel.title, $value)
}

$rule = (Invoke-RestMethod "$Prometheus/api/v1/rules?type=alert" -TimeoutSec 10).data.groups.rules |
    Where-Object { $_.name -eq 'ApiP95High' }
if ($rule.health -ne 'ok' -or $rule.duration -ne 300) { throw 'ApiP95High was not loaded correctly.' }
Write-Output "ApiP95High loaded; evaluation health=$($rule.health); state=$($rule.state); for=$($rule.duration)s"
$from = $started.AddSeconds(-15).ToUnixTimeMilliseconds()
$to = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
Write-Output "Dashboard evidence URL $Grafana/d/week10-red/social-network-api-red?from=$from&to=$to"
