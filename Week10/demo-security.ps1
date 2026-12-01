param([string]$Api = 'http://127.0.0.1:8000')

$ErrorActionPreference = 'Stop'

function Test-ApiResponse {
    param(
        [string]$Label, [string]$Method, [string]$Path, [int]$Expected,
        [hashtable]$Body, [string]$Token, [string]$ErrorCode,
        [int]$Limit, [int]$ForwardedAttempt
    )
    $options = @('--silent', '--show-error', '--include', '--max-time', '10',
                 '--request', $Method, "$Api$Path")
    if ($Token) { $options += @('--header', "Authorization: Bearer $Token") }
    if ($ForwardedAttempt) {
        $options += @('--header', "X-Forwarded-For: 192.0.2.$ForwardedAttempt")
    }
    if ($null -ne $Body) {
        $options += @('--header', 'Content-Type: application/json', '--data-binary', '@-')
        $raw = ConvertTo-Json -InputObject $Body -Compress | & curl.exe @options
    } else {
        $raw = & curl.exe @options
    }
    if ($LASTEXITCODE -ne 0) { throw "curl.exe failed for $Label" }

    $parts = ($raw -join [char]10) -split '\r?\n\r?\n', 2
    if ($parts[0] -notmatch '^HTTP/\S+ (\d{3})' -or [int]$Matches[1] -ne $Expected) {
        throw "$Label expected HTTP $Expected. Received $($raw[0])"
    }
    $headers = @{}
    foreach ($line in ($parts[0] -split '\r?\n' | Select-Object -Skip 1 | Where-Object { $_ })) {
        $name, $value = $line -split ':', 2
        $headers[$name] = $value.Trim()
    }
    $bodyJson = if ($parts.Count -gt 1 -and $parts[1].Trim()) {
        ConvertFrom-Json -InputObject $parts[1]
    }
    $checks = @{
        'Content-Security-Policy' = "default-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        'X-Content-Type-Options' = 'nosniff'
        'X-Frame-Options' = 'DENY'
    }
    if ($Path -ne '/healthz') { $checks['Cache-Control'] = 'no-store' }
    if ($Limit) { $checks['X-RateLimit-Limit'] = "$Limit" }
    if ($Expected -eq 429) { $checks['X-RateLimit-Remaining'] = '0' }
    foreach ($name in $checks.Keys) {
        if ($headers[$name] -ne $checks[$name]) { throw "$Label invalid $name" }
    }
    foreach ($name in @('X-RateLimit-Limit', 'X-RateLimit-Remaining', 'X-RateLimit-Reset', 'Retry-After')) {
        if ($headers[$name] -notmatch '^\d+$') { throw "$Label missing or invalid $name" }
    }
    if ($Expected -eq 429 -and [int]$headers['Retry-After'] -le 0) {
        throw "$Label invalid Retry-After"
    }
    if ($Api.StartsWith('http://') -and $headers.ContainsKey('Strict-Transport-Security')) {
        throw "$Label unexpectedly returned HSTS over HTTP"
    }
    if ($ErrorCode -and ($bodyJson.code -ne $ErrorCode -or -not $bodyJson.message)) {
        throw "$Label expected JSON error $ErrorCode"
    }

    Write-Information "$Label | HTTP $Expected $ErrorCode" -InformationAction Continue
    foreach ($name in ($headers.Keys | Sort-Object)) {
        if ($checks.ContainsKey($name) -or $name -match '^(X-RateLimit-|Retry-After$)') {
            Write-Information ("  {0}: {1}" -f $name, $headers[$name]) -InformationAction Continue
        }
    }
    return $bodyJson
}

$null = Test-ApiResponse 'Health' GET '/healthz' 200
$alice = Test-ApiResponse 'Login Alice' POST '/auth/login' 200 -Limit 5 -Body @{email='alice@example.com'; password='DemoPassword123'}
$bob = Test-ApiResponse 'Login Bob' POST '/auth/login' 200 -Limit 5 -Body @{email='bob@example.com'; password='DemoPassword123'}
$rotated = Test-ApiResponse 'Refresh Alice' POST '/auth/refresh' 200 -Limit 10 -Body @{refresh_token=$alice.refresh_token}
$null = Test-ApiResponse 'Reject reused refresh token' POST '/auth/refresh' 401 -Body @{refresh_token=$alice.refresh_token} -ErrorCode INVALID_REFRESH_TOKEN
$null = Test-ApiResponse 'Reject missing JWT' GET '/posts' 401 -ErrorCode INVALID_ACCESS_TOKEN

$created = Test-ApiResponse 'Create private post' POST '/posts' 201 -Token $rotated.access_token -Body @{content='Week10 security demo'; visibility='private'}
$path = "/posts/$($created.id)"
$null = Test-ApiResponse 'Owner reads private post' GET $path 200 -Token $rotated.access_token
$visible = @(Test-ApiResponse 'List visible posts as Bob' GET '/posts' 200 -Token $bob.access_token)
if ($visible.id -contains $created.id) { throw 'Private post is visible in the list' }
Write-Information 'Bob list excludes Alice private post' -InformationAction Continue
$null = Test-ApiResponse 'Reject non-owner private read' GET $path 403 -Token $bob.access_token -ErrorCode FORBIDDEN
foreach ($method in @('PATCH', 'PUT')) {
    $null = Test-ApiResponse "Reject non-owner $method of public post" $method '/posts/post_alice_public' 403 -Token $bob.access_token -Body @{content='Changed'} -ErrorCode FORBIDDEN
}
$null = Test-ApiResponse 'Reject non-owner DELETE of public post' DELETE '/posts/post_alice_public' 403 -Token $bob.access_token -ErrorCode FORBIDDEN
$null = Test-ApiResponse 'Reject author_id update by owner' PATCH $path 400 -Token $rotated.access_token -Body @{author_id='user_bob'} -ErrorCode INVALID_REQUEST
$null = Test-ApiResponse 'Owner deletes demo post' DELETE $path 204 -Token $rotated.access_token

foreach ($attempt in 3..5) {
    $null = Test-ApiResponse "Login request $attempt" POST '/auth/login' 400 -Limit 5 -Body @{email='invalid'} -ErrorCode INVALID_REQUEST -ForwardedAttempt $attempt
}
$null = Test-ApiResponse 'Sixth login request with different X-Forwarded-For' POST '/auth/login' 429 -Limit 5 -Body @{email='invalid'} -ErrorCode RATE_LIMIT_EXCEEDED -ForwardedAttempt 6

# Invalid bodies count toward the user quota without creating extra posts.
foreach ($attempt in 2..10) {
    $null = Test-ApiResponse "Alice create request $attempt" POST '/posts' 400 -Token $rotated.access_token -Body @{content=''} -ErrorCode INVALID_REQUEST
}
$null = Test-ApiResponse 'Eleventh create request by Alice' POST '/posts' 429 -Limit 10 -Token $rotated.access_token -Body @{content=''} -ErrorCode RATE_LIMIT_EXCEEDED
$null = Test-ApiResponse 'Bob still has a separate create quota' POST '/posts' 400 -Token $bob.access_token -Body @{content=''} -ErrorCode INVALID_REQUEST
