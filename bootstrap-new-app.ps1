<#
.SYNOPSIS
  One-command onboarding for a new Flutter app onto the universal-mobile-cicd
  platform. Creates the private GitHub repo (if needed), detects the app's
  real identifiers from its source, generates the two consumer files
  (.github/cicd.yml + .github/workflows/ci-cd.yml) from this repo's own
  templates/schema, provisions repository secrets from a local credential
  store, wires up git, and optionally triggers a real validation run.

.DESCRIPTION
  This script does NOT reimplement the platform. It only automates the
  onboarding steps documented in docs/app-onboarding.md:
    1. private repo create-or-verify
    2. Flutter app detection (pubspec.yaml, Android applicationId, iOS
       bundle id, canonical Firebase project mapping)
    3. .github/cicd.yml generation from templates/cicd.yml + detected values
    4. .github/workflows/ci-cd.yml generation from templates/ci-cd.yml
    5. repository secret provisioning from a local credential store
       (never reads a secret value back from GitHub — local files only)
    6. schema validation via scripts/validate_config.py
    7. git wiring (init/remote/commit of only the generated files)
    8. optional real GitHub Actions validation run

  Idempotent: safe to run twice. An existing repo/file/secret is detected
  and left alone unless it's genuinely missing. Never deletes a repository,
  never flips a private repo to public, never rotates a secret that's
  already set, never touches unrelated application files.

.PARAMETER AppName
  Human app name, e.g. "DuaSphere". Used for app_name in cicd.yml and as
  the default repo/credential-folder name.

.PARAMETER RepoName
  GitHub repo name, if different from AppName. Default: AppName.

.PARAMETER Org
  GitHub organization to own the repo. Default: Shakhawat-Apps.

.PARAMETER SourcePath
  Local path to the Flutter app's source (containing pubspec.yaml). If
  omitted, a few conventional locations are tried
  ("<AppName>", "..\<AppName>", "$HOME\Desktop\<AppName>"); if none are
  found, the script stops with an actionable error rather than guessing.

.PARAMETER CredentialStorePath
  Local credential staging root. Default: the existing
  C:\Users\USER\Desktop\CI-CD-Credentials\credentials folder (same
  shared\ + <app>\ layout and canonical file names as that tool's
  bootstrap.ps1 — not a new taxonomy).

.PARAMETER CentralRepo / CentralRef
  The platform repo/ref the generated caller workflow points at. Default:
  Shakhawat-Apps/universal-mobile-cicd @ v1.5.0 (immutable release tag).

.PARAMETER CreateRepo / ProvisionSecrets / ConnectCICD
  Bool switches to skip a mutation phase. All default to $true. The legacy
  Validate parameter is retained for compatibility, but mandatory safety
  validation can no longer be disabled.

.PARAMETER TriggerValidation
  Also dispatch ci-cd.yml on the new repo and poll a real run to
  completion. Off by default (slower, needs pushed source).

.PARAMETER DryRun
  Print the full plan (repo action, detected values, files that would be
  written, secrets that would be provisioned, validation plan) without
  creating anything, writing anything, uploading anything, or pushing
  anything.

.EXAMPLE
  .\bootstrap-new-app.ps1 -AppName "DuaSphere" -SourcePath "C:\Users\USER\Desktop\DuaSphere" -DryRun
  .\bootstrap-new-app.ps1 -AppName "DuaSphere" -SourcePath "C:\Users\USER\Desktop\DuaSphere"
  .\bootstrap-new-app.ps1 -AppName "DuaSphere" -SourcePath "C:\Users\USER\Desktop\DuaSphere" -TriggerValidation
#>

param(
    [Parameter(Mandatory = $true)]
    [string]$AppName,

    [string]$RepoName = $AppName,

    [string]$Org = "Shakhawat-Apps",

    [string]$SourcePath = "",

    [string]$CredentialStorePath = "C:\Users\USER\Desktop\CI-CD-Credentials\credentials",

    [string]$CentralRepo = "Shakhawat-Apps/universal-mobile-cicd",

    [string]$CentralRef = "v1.5.0",

    [bool]$CreateRepo = $true,
    [bool]$ProvisionSecrets = $true,
    [bool]$ConnectCICD = $true,
    [bool]$Validate = $true,

    [switch]$TriggerValidation,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$PlatformRoot = $PSScriptRoot
$RepoFull = "$Org/$RepoName"
$AppSlug = ($AppName.ToLowerInvariant() -replace '[^a-z0-9]', '')

# ---------------------------------------------------------------------
# Output helpers (same convention as CI-CD-Credentials\bootstrap.ps1)
# ---------------------------------------------------------------------
function Write-Section($title) { Write-Host ""; Write-Host "== $title ==" -ForegroundColor Cyan }
function Write-Ok($msg)     { Write-Host "  [ok]      $msg" -ForegroundColor Green }
function Write-Warn($msg)   { Write-Host "  [warn]    $msg" -ForegroundColor Yellow }
function Write-Bad($msg)    { Write-Host "  [missing] $msg" -ForegroundColor DarkYellow }
function Write-ErrLine($msg){ Write-Host "  [error]   $msg" -ForegroundColor Red }
function Write-Plan($msg)   { Write-Host "  [would]   $msg" -ForegroundColor Magenta }
function Write-Skip($msg)   { Write-Host "  [skip]    $msg" -ForegroundColor DarkGray }

$Report = [ordered]@{
    app_name              = $AppName
    repo                  = $RepoFull
    overall_status        = "IN_PROGRESS"
    dry_run               = [bool]$DryRun
    repo_action           = $null
    repo_visibility       = $null
    default_branch        = $null
    origin_repository     = $null
    detection             = $null
    files_generated       = @()
    files_reconciled      = @()
    files_unchanged       = @()
    secrets_uploaded      = @()
    secrets_skipped_present = @()
    secrets_missing       = @()
    secrets_invalid       = @()
    android_signing_certificate_sha256 = $null
    schema_validation     = $null
    caller_validation     = $null
    git_action            = $null
    provider_matrix       = [ordered]@{}
    actions_run_id        = $null
    actions_run_conclusion = $null
    errors                = @()
}

function Fail($msg) {
    Write-ErrLine $msg
    $Report.errors += $msg
    $Report.overall_status = "FAILED"
    Write-Host ""
    Write-Host "STOPPED — see error above. No further phases ran." -ForegroundColor Red
    $Report | ConvertTo-Json -Depth 6 | Write-Host
    exit 1
}

function Get-GitHubRemoteIdentity($url) {
    if ([string]::IsNullOrWhiteSpace($url)) { return $null }
    $value = $url.Trim()
    $match = [regex]::Match($value, '^(?:https?://(?:[^/@]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)(?<owner>[^/]+)/(?<repo>[^/]+?)(?:\.git)?/?$', [System.Text.RegularExpressions.RegexOptions]::IgnoreCase)
    if (-not $match.Success) { return $null }
    return "$($match.Groups['owner'].Value)/$($match.Groups['repo'].Value)"
}

function Assert-OriginMatchesTarget($sourcePath, $expectedRepo) {
    $inside = git -C $sourcePath rev-parse --is-inside-work-tree 2>$null
    $isRepo = $LASTEXITCODE -eq 0 -and $inside.Trim() -eq 'true'
    if (-not $isRepo) { return @{ IsRepo = $false; Identity = $null } }

    $remoteNames = @(git -C $sourcePath remote 2>$null)
    if ($LASTEXITCODE -ne 0) { Fail "Could not inspect git remotes at $sourcePath." }
    if ($remoteNames -notcontains 'origin') { return @{ IsRepo = $true; Identity = $null } }

    $urls = @()
    $urls += @(git -C $sourcePath remote get-url --all origin 2>$null)
    if ($LASTEXITCODE -ne 0) { Fail "Could not inspect origin fetch URL at $sourcePath." }
    $urls += @(git -C $sourcePath remote get-url --push --all origin 2>$null)
    if ($LASTEXITCODE -ne 0) { Fail "Could not inspect origin push URL at $sourcePath." }

    $identities = @()
    foreach ($url in ($urls | Select-Object -Unique)) {
        $identity = Get-GitHubRemoteIdentity $url
        if (-not $identity) {
            Fail "Existing origin is not a recognized GitHub repository URL. Refusing to modify or push; expected $expectedRepo."
        }
        $identities += $identity
        if ($identity -ine $expectedRepo) {
            Fail "Existing origin targets $identity, not $expectedRepo. Refusing to modify or push to an unexpected repository."
        }
    }
    Write-Ok "Existing origin ownership/repository verified: $expectedRepo"
    return @{ IsRepo = $true; Identity = $expectedRepo }
}

function Read-JsonFile($path, $label) {
    try {
        $value = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json -ErrorAction Stop
    } catch {
        Fail "$label is present but is not valid JSON: $path"
    }
    if ($null -eq $value) { Fail "$label is present but empty: $path" }
    return $value
}

function Get-PlistValue($path, $key) {
    try { [xml]$plist = Get-Content -LiteralPath $path -Raw -ErrorAction Stop } catch { Fail "GoogleService-Info.plist is not valid XML: $path" }
    $nodes = @($plist.plist.dict.ChildNodes)
    for ($i = 0; $i -lt ($nodes.Count - 1); $i++) {
        if ($nodes[$i].Name -eq 'key' -and $nodes[$i].InnerText -eq $key) { return $nodes[$i + 1].InnerText }
    }
    return $null
}

function Get-FirebaseState($sourcePath) {
    $firebaseJsonPath = Join-Path $sourcePath 'firebase.json'
    $firebaseRcPath = Join-Path $sourcePath '.firebaserc'
    $androidPath = Join-Path $sourcePath 'android\app\google-services.json'
    $iosPath = Join-Path $sourcePath 'ios\Runner\GoogleService-Info.plist'
    $hasFirebaseJson = Test-Path -LiteralPath $firebaseJsonPath
    $hasFirebaseRc = Test-Path -LiteralPath $firebaseRcPath
    $hasAndroidConfig = Test-Path -LiteralPath $androidPath
    $hasIosConfig = Test-Path -LiteralPath $iosPath
    $androidProject = $null
    $iosProject = $null

    if ($hasAndroidConfig) {
        $androidConfig = Read-JsonFile $androidPath 'google-services.json'
        $androidProject = [string]$androidConfig.project_info.project_id
        if ([string]::IsNullOrWhiteSpace($androidProject)) { Fail "google-services.json has no project_info.project_id: $androidPath" }
    }
    if ($hasIosConfig) {
        $iosProject = [string](Get-PlistValue $iosPath 'PROJECT_ID')
        if ([string]::IsNullOrWhiteSpace($iosProject)) { Fail "GoogleService-Info.plist has no PROJECT_ID: $iosPath" }
    }

    if ($hasFirebaseJson -xor $hasFirebaseRc) {
        Fail "Firebase deploy configuration is incomplete: firebase.json and .firebaserc with projects.default must either both be present or both be absent."
    }

    $projectId = $null
    $enabled = $false
    if ($hasFirebaseJson -and $hasFirebaseRc) {
        $firebaseConfig = Read-JsonFile $firebaseJsonPath 'firebase.json'
        if (-not ($firebaseConfig -is [pscustomobject])) { Fail "firebase.json must contain a JSON object: $firebaseJsonPath" }
        $firebaseRc = Read-JsonFile $firebaseRcPath '.firebaserc'
        $projectId = [string]$firebaseRc.projects.default
        if ([string]::IsNullOrWhiteSpace($projectId)) { Fail ".firebaserc must define a non-empty projects.default Firebase project id: $firebaseRcPath" }
        foreach ($mapping in @(@{ Label = 'google-services.json'; Project = $androidProject }, @{ Label = 'GoogleService-Info.plist'; Project = $iosProject })) {
            if ($mapping.Project -and $mapping.Project -ne $projectId) {
                Fail "$($mapping.Label) maps to Firebase project '$($mapping.Project)' but .firebaserc projects.default is '$projectId'."
            }
        }
        $enabled = $true
    }

    return [ordered]@{
        enabled = $enabled
        project_id = $projectId
        has_firebase_json = $hasFirebaseJson
        has_firebaserc = $hasFirebaseRc
        has_google_services_json = $hasAndroidConfig
        has_google_service_info_plist = $hasIosConfig
    }
}

# ---------------------------------------------------------------------
# Canonical secret catalog — names taken verbatim from
# universal-mobile-cicd's reusable-*.yml `secrets:` blocks. Never invent
# a different name here. Classification per section 9 of the onboarding
# spec: A=app-specific, B=account-shareable, D=non-secret config (not
# uploaded — lives in cicd.yml). No secret today is C (environment-
# specific); target_environment is derived, not a distinct credential.
# ---------------------------------------------------------------------
$SecretCatalog = @(
    @{ Provider = "android";  Classification = "A"; File = "android-keystore.jks";                         Secret = "ANDROID_KEYSTORE_BASE64";             Kind = "binary-base64"; Scope = "app" }
    @{ Provider = "android";  Classification = "A"; File = "android-keystore-password.txt";                 Secret = "ANDROID_KEYSTORE_PASSWORD";           Kind = "text";          Scope = "app" }
    @{ Provider = "android";  Classification = "A"; File = "android-key-alias.txt";                         Secret = "ANDROID_KEY_ALIAS";                   Kind = "text";          Scope = "app" }
    @{ Provider = "android";  Classification = "A"; File = "android-key-password.txt";                      Secret = "ANDROID_KEY_PASSWORD";                Kind = "text";          Scope = "app" }
    @{ Provider = "apple";    Classification = "A"; File = "ios-provisioning-profile.mobileprovision";       Secret = "IOS_PROVISIONING_PROFILE_BASE64";     Kind = "binary-base64"; Scope = "app" }
    @{ Provider = "firebase"; Classification = "A"; File = "google-service-info.plist";                     Secret = "IOS_GOOGLESERVICE_INFO_PLIST_BASE64"; Kind = "binary-base64"; Scope = "app" }
    @{ Provider = "firebase"; Classification = "A"; File = "firebase-service-account.json";                 Secret = "FIREBASE_SERVICE_ACCOUNT_JSON";       Kind = "json";          Scope = "app"; RequiredKeys = @("type","project_id","private_key","client_email") }
    @{ Provider = "google_play"; Classification = "B"; File = "google-play-service-account.json";           Secret = "GOOGLE_PLAY_SERVICE_ACCOUNT_JSON";    Kind = "json";          Scope = "shared"; RequiredKeys = @("type","project_id","private_key","client_email") }
    @{ Provider = "google_play"; Classification = "B"; File = "google-play-wif-provider.txt";               Secret = "GOOGLE_PLAY_WIF_PROVIDER";            Kind = "text";          Scope = "shared"; Alt = $true }
    @{ Provider = "google_play"; Classification = "B"; File = "google-play-wif-service-account.txt";        Secret = "GOOGLE_PLAY_WIF_SERVICE_ACCOUNT";     Kind = "text";          Scope = "shared"; Alt = $true }
    @{ Provider = "apple";    Classification = "B"; File = "asc-key-id.txt";                                 Secret = "ASC_KEY_ID";                          Kind = "text";          Scope = "shared" }
    @{ Provider = "apple";    Classification = "B"; File = "asc-issuer-id.txt";                              Secret = "ASC_ISSUER_ID";                       Kind = "text";          Scope = "shared" }
    @{ Provider = "apple";    Classification = "B"; File = "asc-api-key.p8";                                 Secret = "ASC_KEY_CONTENT_BASE64";              Kind = "pem-base64";    Scope = "shared" }
    @{ Provider = "apple";    Classification = "B"; File = "ios-team-id.txt";                                Secret = "IOS_TEAM_ID";                         Kind = "text";          Scope = "shared" }
    @{ Provider = "apple";    Classification = "B"; File = "ios-distribution.p12";                           Secret = "IOS_DISTRIBUTION_CERTIFICATE_BASE64"; Kind = "binary-base64"; Scope = "shared" }
    @{ Provider = "apple";    Classification = "B"; File = "ios-distribution-password.txt";                  Secret = "IOS_DISTRIBUTION_CERTIFICATE_PASSWORD"; Kind = "text";        Scope = "shared" }
    @{ Provider = "samsung";  Classification = "B"; File = "samsung-service-account-id.txt";                 Secret = "SAMSUNG_SERVICE_ACCOUNT_ID";          Kind = "text";          Scope = "shared" }
    @{ Provider = "samsung";  Classification = "B"; File = "samsung-service-account-private-key.pem";        Secret = "SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY"; Kind = "pem";           Scope = "shared" }
    @{ Provider = "samsung";  Classification = "B"; File = "samsung-seller-id.txt";                          Secret = "SAMSUNG_SELLER_ID";                   Kind = "text";          Scope = "shared" }
    @{ Provider = "huawei";   Classification = "B"; File = "huawei-client-id.txt";                           Secret = "HUAWEI_CLIENT_ID";                    Kind = "text";          Scope = "shared" }
    @{ Provider = "huawei";   Classification = "B"; File = "huawei-client-secret.txt";                       Secret = "HUAWEI_CLIENT_SECRET";                Kind = "text";          Scope = "shared" }
    @{ Provider = "amazon";   Classification = "B"; File = "amazon-client-id.txt";                           Secret = "AMAZON_CLIENT_ID";                    Kind = "text";          Scope = "shared" }
    @{ Provider = "amazon";   Classification = "B"; File = "amazon-client-secret.txt";                       Secret = "AMAZON_CLIENT_SECRET";                Kind = "text";          Scope = "shared" }
)

function Test-CredentialFormat($path, $kind, $requiredKeys) {
    if (-not (Test-Path $path)) { return @{ Present = $false } }
    $bytes = (Get-Item $path).Length
    if ($bytes -eq 0) { return @{ Present = $true; Valid = $false; Reason = "file is empty" } }
    switch ($kind) {
        "json" {
            try { $obj = Get-Content $path -Raw | ConvertFrom-Json } catch { return @{ Present = $true; Valid = $false; Reason = "not valid JSON" } }
            $missing = @()
            foreach ($k in $requiredKeys) { if (-not ($obj.PSObject.Properties.Name -contains $k)) { $missing += $k } }
            if ($missing.Count -gt 0) { return @{ Present = $true; Valid = $false; Reason = "JSON missing key(s): $($missing -join ', ')" } }
            return @{ Present = $true; Valid = $true; Reason = "valid JSON, $bytes bytes" }
        }
        "pem" {
            $first = Get-Content $path -TotalCount 1
            if ($first -notmatch "-----BEGIN") { return @{ Present = $true; Valid = $false; Reason = "no PEM header" } }
            return @{ Present = $true; Valid = $true; Reason = "PEM header found, $bytes bytes" }
        }
        "pem-base64" {
            $first = Get-Content $path -TotalCount 1
            if ($first -notmatch "-----BEGIN") { return @{ Present = $true; Valid = $false; Reason = "no PEM header (expected raw .p8)" } }
            return @{ Present = $true; Valid = $true; Reason = "PEM header found, $bytes bytes" }
        }
        "binary-base64" { return @{ Present = $true; Valid = $true; Reason = "$bytes bytes" } }
        "text" {
            $content = (Get-Content $path -Raw).Trim()
            if ($content.Length -eq 0) { return @{ Present = $true; Valid = $false; Reason = "file is empty" } }
            return @{ Present = $true; Valid = $true; Reason = "$($content.Length) characters" }
        }
        default { return @{ Present = $true; Valid = $true; Reason = "$bytes bytes" } }
    }
}

function Test-AndroidSigningCredentialSet($keystorePath, $storePasswordPath, $aliasPath, $keyPasswordPath) {
    foreach ($commandName in @('keytool', 'jar', 'jarsigner')) {
        if (-not (Get-Command $commandName -ErrorAction SilentlyContinue)) {
            return @{ Valid = $false; Reason = "$commandName is required to validate Android signing credentials" }
        }
    }

    $storePassword = (Get-Content -LiteralPath $storePasswordPath -Raw).Trim()
    $keyAlias = (Get-Content -LiteralPath $aliasPath -Raw).Trim()
    $keyPassword = (Get-Content -LiteralPath $keyPasswordPath -Raw).Trim()
    if ([string]::IsNullOrWhiteSpace($storePassword) -or [string]::IsNullOrWhiteSpace($keyAlias) -or [string]::IsNullOrWhiteSpace($keyPassword)) {
        return @{ Valid = $false; Reason = 'one or more Android signing text credentials are empty' }
    }

    $payload = New-TemporaryFile
    $probeJar = "$($payload.FullName).jar"
    try {
        $env:BOOTSTRAP_ANDROID_STORE_PASSWORD = $storePassword
        $env:BOOTSTRAP_ANDROID_KEY_PASSWORD = $keyPassword
        Set-Content -LiteralPath $payload.FullName -Value 'android signing validation' -NoNewline
        jar --create --file $probeJar -C $payload.DirectoryName $payload.Name 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0) { return @{ Valid = $false; Reason = 'could not create an in-memory signing probe' } }
        jarsigner -keystore $keystorePath -storepass:env BOOTSTRAP_ANDROID_STORE_PASSWORD -keypass:env BOOTSTRAP_ANDROID_KEY_PASSWORD $probeJar $keyAlias 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0) { return @{ Valid = $false; Reason = 'keystore, alias, store password, or key password cannot produce a signature' } }
        $verifyOutput = jarsigner -verify $probeJar 2>&1
        if ($LASTEXITCODE -ne 0 -or ($verifyOutput | Out-String) -notmatch '(?i)jar verified') {
            return @{ Valid = $false; Reason = 'the supplied key cannot produce a verifiable signature' }
        }
        $keytoolOutput = keytool -list -v -keystore $keystorePath -alias $keyAlias -storepass:env BOOTSTRAP_ANDROID_STORE_PASSWORD 2>&1
        if ($LASTEXITCODE -ne 0) { return @{ Valid = $false; Reason = 'keytool could not read the requested private-key entry' } }
        $fingerprintMatch = [regex]::Match(($keytoolOutput | Out-String), '(?im)^\s*SHA256:\s*((?:[0-9A-F]{2}:){31}[0-9A-F]{2})\s*$')
        if (-not $fingerprintMatch.Success) { return @{ Valid = $false; Reason = 'could not derive the signing certificate SHA-256 fingerprint' } }
        if (($keytoolOutput | Out-String) -match '(?im)^\s*Owner:.*\bCN=Android Debug(?:,|$)') {
            return @{ Valid = $false; Reason = 'the certificate identifies itself as an Android Debug certificate' }
        }
        return @{ Valid = $true; Fingerprint = $fingerprintMatch.Groups[1].Value; Reason = 'keystore and private-key credentials cryptographically verified' }
    } finally {
        Remove-Item Env:BOOTSTRAP_ANDROID_STORE_PASSWORD -ErrorAction SilentlyContinue
        Remove-Item Env:BOOTSTRAP_ANDROID_KEY_PASSWORD -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $payload.FullName -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $probeJar -Force -ErrorAction SilentlyContinue
    }
}

# ---------------------------------------------------------------------
# 0. Preconditions
# ---------------------------------------------------------------------
Write-Section "Preconditions"
gh --version 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { Fail "GitHub CLI (gh) not found or not working. Install/authenticate gh before running this script." }
gh auth status 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { Fail "gh is not authenticated. Run 'gh auth login' first." }
Write-Ok "gh authenticated"

if (-not (Test-Path (Join-Path $PlatformRoot "schemas\app-cicd.schema.json"))) {
    Fail "This script must be run from inside a universal-mobile-cicd checkout (schemas\app-cicd.schema.json not found next to it)."
}
Write-Ok "Running from platform checkout: $PlatformRoot"

if ([string]::IsNullOrWhiteSpace($SourcePath)) {
    $candidates = @(
        (Join-Path (Get-Location) $AppName),
        (Join-Path (Split-Path $PlatformRoot -Parent) $AppName),
        (Join-Path "$HOME\Desktop" $AppName)
    )
    $found = $candidates | Where-Object { Test-Path (Join-Path $_ "pubspec.yaml") } | Select-Object -First 1
    if ($found) {
        $SourcePath = $found
        Write-Ok "Auto-detected source at $SourcePath"
    } else {
        Fail "No -SourcePath given and no pubspec.yaml found at any of: $($candidates -join '; '). Pass -SourcePath explicitly — this script never invents a source location."
    }
}
if (-not (Test-Path (Join-Path $SourcePath "pubspec.yaml"))) {
    Fail "No pubspec.yaml at $SourcePath — this does not look like a Flutter app root. Not proceeding without a real source."
}
$SourcePath = (Resolve-Path -LiteralPath $SourcePath).Path
Write-Ok "Source path: $SourcePath"

# This is deliberately before repo creation, file writes, secret uploads, or
# pushes. A copied app directory that still points at another app's origin is
# an invalid onboarding target, not something the bootstrap may warn past.
$originState = Assert-OriginMatchesTarget $SourcePath $RepoFull
$hasGitRepo = [bool]$originState.IsRepo
$Report.origin_repository = $originState.Identity

# ---------------------------------------------------------------------
# 1. Repository — create or verify (idempotent, never deletes, never
#    flips private->public)
# ---------------------------------------------------------------------
Write-Section "Repository: $RepoFull"
$repoResponse = gh api "repos/$RepoFull" 2>&1
$repoCode = $LASTEXITCODE
$repoExists = $repoCode -eq 0
if (-not $repoExists -and (($repoResponse | Out-String) -notmatch 'HTTP 404')) {
    Fail "Could not safely determine whether $RepoFull exists. GitHub returned a non-404 error; repository creation is not attempted."
}

if ($repoExists) {
    try { $repoObj = $repoResponse | ConvertFrom-Json -ErrorAction Stop } catch { Fail "GitHub returned invalid repository metadata for $RepoFull." }
    Write-Ok "Repository already exists (owner=$($repoObj.owner.login), private=$($repoObj.private))"
    if ($repoObj.full_name -ine $RepoFull -or $repoObj.owner.login -ine $Org -or $repoObj.name -ine $RepoName) {
        Fail "Repository identity returned by GitHub does not exactly match requested target $RepoFull. Refusing to continue."
    }
    if ($repoObj.private -ne $true) {
        Fail "Existing repository $RepoFull is not private (visibility=$($repoObj.visibility)). Refusing to onboard or change its visibility automatically."
    }
    $Report.repo_action = "verified-existing"
    $Report.repo_visibility = $repoObj.visibility
} else {
    if (-not $CreateRepo) {
        Fail "Repository $RepoFull does not exist and -CreateRepo is `$false. Nothing to do."
    }
    if ($DryRun) {
        Write-Plan "create private repository $RepoFull"
        $Report.repo_action = "would-create"
    } else {
        gh repo create $RepoFull --private --description "Flutter app onboarded onto universal-mobile-cicd" 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0) { Fail "Failed to create $RepoFull via gh repo create." }
        $repoResponse = gh api "repos/$RepoFull" 2>&1
        if ($LASTEXITCODE -ne 0) { Fail "Created $RepoFull, but could not verify its repository metadata. No files, secrets, or pushes were attempted." }
        try { $repoObj = $repoResponse | ConvertFrom-Json -ErrorAction Stop } catch { Fail "Created $RepoFull, but GitHub returned invalid repository metadata." }
        if ($repoObj.full_name -ine $RepoFull -or $repoObj.private -ne $true) { Fail "Created repository metadata did not match the requested private target $RepoFull." }
        Write-Ok "Created private repository $RepoFull"
        $Report.repo_action = "created"
        $Report.repo_visibility = "private"
    }
}

if ($DryRun -and -not $repoExists) {
    $orgResponse = gh api "orgs/$Org" 2>&1
    $orgDefaultBranch = if ($LASTEXITCODE -eq 0) { [string](($orgResponse | ConvertFrom-Json).default_repository_branch) } else { $null }
    $defaultBranch = if ([string]::IsNullOrWhiteSpace($orgDefaultBranch)) { 'main' } else { $orgDefaultBranch }
} else {
    $defaultBranch = [string]$repoObj.default_branch
    if ([string]::IsNullOrWhiteSpace($defaultBranch)) { Fail "GitHub did not report a default branch for $RepoFull; refusing to guess." }
}
git check-ref-format --branch $defaultBranch 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { Fail "GitHub reported an invalid default branch name for $RepoFull." }
$Report.default_branch = $defaultBranch
Write-Ok "Repository default branch: $defaultBranch"

$remoteDefaultHasHistory = $false
if (-not $DryRun -or $repoExists) {
    $encodedDefaultBranch = [uri]::EscapeDataString($defaultBranch)
    $branchResponse = gh api "repos/$RepoFull/branches/$encodedDefaultBranch" 2>&1
    $branchCode = $LASTEXITCODE
    if ($branchCode -eq 0) {
        $remoteDefaultHasHistory = $true
    } elseif (($branchResponse | Out-String) -notmatch 'HTTP 404') {
        Fail "Could not safely determine whether $RepoFull's default branch has history."
    }
}

# Reusable-workflow access sanity check. This setting is NOT per-consumer:
# `actions/permissions/access` lives on the repo that HOSTS shareable
# workflows/actions (i.e. $CentralRepo), controlling which outside repos
# may call them — it does not exist meaningfully on a fresh consumer repo
# like $RepoFull, which hosts none of its own. Check the central repo once.
if (-not $DryRun) {
    $centralAccessJson = gh api "repos/$CentralRepo/actions/permissions/access" 2>$null
    if ($LASTEXITCODE -eq 0) {
        $centralAccessLevel = ($centralAccessJson | ConvertFrom-Json).access_level
        if ($centralAccessLevel -ne "organization" -and $centralAccessLevel -ne "enterprise") {
            Write-Warn "$CentralRepo's actions/permissions/access = '$centralAccessLevel', not 'organization' — $RepoFull will NOT be able to call its reusable workflows until this is fixed on the CENTRAL repo (one-time, not per-app): gh api --method PUT repos/$CentralRepo/actions/permissions/access -f access_level=organization"
        } else {
            Write-Ok "$CentralRepo actions access level: $centralAccessLevel (already correct — every repo in $Org can call its reusable workflows, no per-app action needed)"
        }
    } else {
        Write-Skip "$CentralRepo is public or the access-level check doesn't apply — no per-app action needed either way."
    }
}

# ---------------------------------------------------------------------
# 2. Flutter app detection — never invent IDs
# ---------------------------------------------------------------------
Write-Section "Flutter app detection"
$pubspec = Get-Content (Join-Path $SourcePath "pubspec.yaml") -Raw
$pubspecName = if ($pubspec -match '(?m)^name:\s*(\S+)') { $matches[1] } else { $null }
$pubspecVersion = if ($pubspec -match '(?m)^version:\s*(\S+)') { $matches[1] } else { $null }
Write-Ok "pubspec: name=$pubspecName version=$pubspecVersion"

$androidAppId = $null
$gradleKts = Join-Path $SourcePath "android\app\build.gradle.kts"
$gradle = Join-Path $SourcePath "android\app\build.gradle"
foreach ($g in @($gradleKts, $gradle)) {
    if (Test-Path $g) {
        $content = Get-Content $g -Raw
        if ($content -match 'applicationId\s*=?\s*"([^"]+)"') { $androidAppId = $matches[1]; break }
    }
}
if ($androidAppId) { Write-Ok "Android applicationId: $androidAppId" }
else { Write-Warn "Could not detect Android applicationId from android\app\build.gradle(.kts) — android_application_id will be left blank in cicd.yml; fill it in manually." }

$iosBundleId = $null
$pbxproj = Join-Path $SourcePath "ios\Runner.xcodeproj\project.pbxproj"
if (Test-Path $pbxproj) {
    $pbx = Get-Content $pbxproj -Raw
    if ($pbx -match 'PRODUCT_BUNDLE_IDENTIFIER\s*=\s*([^;]+);') { $iosBundleId = $matches[1].Trim(' "') }
}
if ($iosBundleId) { Write-Ok "iOS bundle id: $iosBundleId" }
else { Write-Warn "Could not detect iOS bundle id from ios\Runner.xcodeproj\project.pbxproj — ios_bundle_id will be left blank; fill it in manually." }

$hasAndroidDir = Test-Path (Join-Path $SourcePath "android")
$hasIosDir = Test-Path (Join-Path $SourcePath "ios")
$hasCicdYml = Test-Path (Join-Path $SourcePath ".github\cicd.yml")
$hasCallerWorkflow = Test-Path (Join-Path $SourcePath ".github\workflows\ci-cd.yml")
$firebaseState = Get-FirebaseState $SourcePath

Write-Ok "android/: $hasAndroidDir   ios/: $hasIosDir   google-services.json: $($firebaseState.has_google_services_json)   GoogleService-Info.plist: $($firebaseState.has_google_service_info_plist)   firebase.json: $($firebaseState.has_firebase_json)   .firebaserc: $($firebaseState.has_firebaserc)"
Write-Ok "Existing .github/cicd.yml: $hasCicdYml   Existing .github/workflows/ci-cd.yml: $hasCallerWorkflow   git repo already initialized: $hasGitRepo"

$Report.detection = [ordered]@{
    pubspec_name = $pubspecName
    pubspec_version = $pubspecVersion
    android_application_id = $androidAppId
    ios_bundle_id = $iosBundleId
    has_android = $hasAndroidDir
    has_ios = $hasIosDir
    has_google_services_json = $firebaseState.has_google_services_json
    has_google_service_info_plist = $firebaseState.has_google_service_info_plist
    has_firebase_json = $firebaseState.has_firebase_json
    has_firebaserc = $firebaseState.has_firebaserc
    firebase_project_id = $firebaseState.project_id
}

$enabledPlatforms = @()
if ($hasAndroidDir) { $enabledPlatforms += "android" }
if ($hasIosDir) { $enabledPlatforms += "ios" }
if ($enabledPlatforms.Count -eq 0) { Fail "Neither android/ nor ios/ found under $SourcePath — not a buildable Flutter app." }

$firebaseEnabled = [bool]$firebaseState.enabled

# ---------------------------------------------------------------------
# 3. Generate .github/cicd.yml (from templates/cicd.yml shape, filled
#    in). Never overwrite an existing one — reconcile only if missing.
# ---------------------------------------------------------------------
Write-Section "App config: .github/cicd.yml"
$cicdYmlPath = Join-Path $SourcePath ".github\cicd.yml"
if ($hasCicdYml) {
    Write-Skip ".github/cicd.yml already exists — leaving it untouched (existing app config is preserved)."
    $Report.files_unchanged += ".github/cicd.yml"
} else {
    if ($hasAndroidDir -and -not $androidAppId) { Fail "Android is enabled by source layout, but android applicationId could not be detected. No config was generated; fix build.gradle(.kts) or provide a valid existing .github/cicd.yml." }
    if ($hasIosDir -and -not $iosBundleId) { Fail "iOS is enabled by source layout, but PRODUCT_BUNDLE_IDENTIFIER could not be detected. No config was generated; fix project.pbxproj or provide a valid existing .github/cicd.yml." }
    $platformsYaml = ($enabledPlatforms | ForEach-Object { "  - $_" }) -join "`n"
    $quotedAppName = $AppName | ConvertTo-Json -Compress
    $cicdContent = @"
# Generated by bootstrap-new-app.ps1 on $(Get-Date -Format 'yyyy-MM-dd'). Edit freely —
# this file is never overwritten by re-running the bootstrap script.
# Full field reference: schemas/app-cicd.schema.json in $CentralRepo.

app_name: $quotedAppName
working_directory: "."
flutter_version: "3.44.6"

$(if ($androidAppId) { "android_application_id: $androidAppId" } else { "# android_application_id is omitted because Android is not enabled" })
$(if ($iosBundleId) { "ios_bundle_id: $iosBundleId" } else { "# ios_bundle_id is omitted because iOS is not enabled" })

build_mode: release

enabled_platforms:
$platformsYaml

# Nothing deploys until you list stores here AND configure their secrets.
enabled_stores: []
# enabled_stores:
#   - google_play
#   - app_store

release_track: internal   # Google Play track (internal|alpha|beta|production), or app-store/production for a full public iOS release
version_strategy: pubspec
build_apk: false

deployment_mode: build-only # ci-only | build-only | deploy-only | full
artifact_retention_days: 14
production_environment: production

testing_enabled: true

firebase_enabled: $($firebaseEnabled.ToString().ToLower())
$(if ($firebaseEnabled) { "firebase_project_id: $($firebaseState.project_id)" })
"@
    if ($DryRun) {
        Write-Plan "write .github/cicd.yml ($($cicdContent.Length) chars)"
    } else {
        New-Item -ItemType Directory -Force -Path (Split-Path $cicdYmlPath) | Out-Null
        Set-Content -Path $cicdYmlPath -Value $cicdContent -NoNewline
        Write-Ok "Wrote .github/cicd.yml"
    }
    $Report.files_generated += ".github/cicd.yml"
}

# ---------------------------------------------------------------------
# 4. Generate .github/workflows/ci-cd.yml (canonical caller — copies
#    templates/ci-cd.yml, pinning the central repo/ref). Never
#    overwrite; warn (don't force-fix) if an existing one points
#    somewhere unexpected.
# ---------------------------------------------------------------------
Write-Section "Caller workflow: .github/workflows/ci-cd.yml"
$callerPath = Join-Path $SourcePath ".github\workflows\ci-cd.yml"
$expectedUsesValue = "$CentralRepo/.github/workflows/mobile-pipeline.yml@$CentralRef"
$expectedUses = "uses: $expectedUsesValue"
if ($hasCallerWorkflow) {
    $existing = Get-Content $callerPath -Raw
    if ($existing -match [regex]::Escape($expectedUses)) {
        Write-Ok "Existing caller workflow already points at $CentralRepo@$CentralRef"
    } else {
        Write-Warn "Existing .github/workflows/ci-cd.yml does NOT reference '$expectedUses' — left untouched. Check it manually; this script never overwrites a customized caller workflow."
    }
    $Report.files_unchanged += ".github/workflows/ci-cd.yml"
} else {
    $templatePath = Join-Path $PlatformRoot "templates\ci-cd.yml"
    $quotedDefaultBranch = $defaultBranch | ConvertTo-Json -Compress
    $callerContent = (Get-Content $templatePath -Raw) `
        -replace [regex]::Escape("uses: Shakhawat-Apps/universal-mobile-cicd/.github/workflows/mobile-pipeline.yml@v1.5.0"), $expectedUses `
        -replace '(?m)^\s*branches:\s*\[main\]\s*$', "    branches: [$quotedDefaultBranch]"
    if ($DryRun) {
        Write-Plan "write .github/workflows/ci-cd.yml (from templates/ci-cd.yml, pinned to $CentralRepo@$CentralRef)"
    } else {
        New-Item -ItemType Directory -Force -Path (Split-Path $callerPath) | Out-Null
        Set-Content -Path $callerPath -Value $callerContent -NoNewline
        Write-Ok "Wrote .github/workflows/ci-cd.yml"
    }
    $Report.files_generated += ".github/workflows/ci-cd.yml"
}

# ---------------------------------------------------------------------
# 5. Mandatory config + caller validation
# ---------------------------------------------------------------------
Write-Section "Mandatory onboarding validation"
if (-not $Validate) { Write-Warn "-Validate:`$false cannot bypass bootstrap safety gates; config and caller validation still run." }
$tempValidationFiles = @()
try {
    $configToValidate = $cicdYmlPath
    if ($DryRun -and -not $hasCicdYml) {
        $configToValidate = New-TemporaryFile
        $tempValidationFiles += $configToValidate
        Set-Content -LiteralPath $configToValidate -Value $cicdContent -NoNewline
    }
    $validator = Join-Path $PlatformRoot "scripts\validate_config.py"
    $out = python $validator $configToValidate 2>&1
    $code = $LASTEXITCODE
    Write-Host "  $out"
    $Report.schema_validation = if ($code -eq 0) { "valid" } else { "INVALID" }
    if ($code -ne 0) { Fail ".github/cicd.yml failed schema validation; no secrets, commits, or pushes were attempted." }

    $configJson = python $validator --json $configToValidate 2>&1
    if ($LASTEXITCODE -ne 0) { Fail "Could not read the validated .github/cicd.yml." }
    try { $effectiveConfig = $configJson | ConvertFrom-Json -ErrorAction Stop } catch { Fail "Validated .github/cicd.yml could not be decoded for readiness checks." }
    $enabledPlatforms = @($effectiveConfig.enabled_platforms)
    $enabledStores = @($effectiveConfig.enabled_stores)
    $firebaseEnabled = [bool]$effectiveConfig.firebase_enabled
    $configuredFirebaseProject = [string]$effectiveConfig.firebase_project_id
    $iosCodesign = [bool]$effectiveConfig.ios_codesign
    if ($firebaseEnabled) {
        if (-not $firebaseState.enabled) { Fail "cicd.yml enables Firebase, but the source does not have a valid firebase.json + .firebaserc projects.default mapping." }
        if ([string]::IsNullOrWhiteSpace($configuredFirebaseProject)) { Fail "cicd.yml enables Firebase but firebase_project_id is empty." }
        if ($configuredFirebaseProject -ne $firebaseState.project_id) { Fail "cicd.yml firebase_project_id '$configuredFirebaseProject' does not match .firebaserc projects.default '$($firebaseState.project_id)'." }
    }

    $callerToValidate = $callerPath
    if ($DryRun -and -not $hasCallerWorkflow) {
        $callerToValidate = New-TemporaryFile
        $tempValidationFiles += $callerToValidate
        Set-Content -LiteralPath $callerToValidate -Value $callerContent -NoNewline
    }
    $workflowValidator = Join-Path $PlatformRoot "scripts\validate_caller_workflow.py"
    $workflowOut = python $workflowValidator $callerToValidate --default-branch $defaultBranch --expected-uses $expectedUsesValue 2>&1
    $workflowCode = $LASTEXITCODE
    Write-Host "  $workflowOut"
    $Report.caller_validation = if ($workflowCode -eq 0) { 'valid' } else { 'INVALID' }
    if ($workflowCode -ne 0) { Fail ".github/workflows/ci-cd.yml is invalid or does not target the actual default branch/reusable workflow; no secrets, commits, or pushes were attempted." }
    Write-Ok "Config and caller workflow are valid"
} finally {
    foreach ($tempValidationFile in $tempValidationFiles) { Remove-Item -LiteralPath $tempValidationFile -Force -ErrorAction SilentlyContinue }
}

# ---------------------------------------------------------------------
# 6. Secret provisioning — local files only, never repo-to-repo
#    read-back, never printed, never rotated if already present.
# ---------------------------------------------------------------------
Write-Section "Secret provisioning plan"
$existingSecrets = @()
if ($repoExists -or $Report.repo_action -eq "created") {
    $existingSecrets = @(gh secret list --repo $RepoFull --json name --jq '.[].name' 2>$null)
    if ($LASTEXITCODE -ne 0) { Fail "Could not inventory existing secrets on $RepoFull. Refusing to risk overwriting or rotating an unknown existing secret." }
}
$effectiveSecrets = @($existingSecrets)
$stagedButUnavailableSecrets = @()
$credentialsToUpload = @()
$appCredDir = Join-Path $CredentialStorePath $AppSlug
$sharedCredDir = Join-Path $CredentialStorePath "shared"
$androidSigningLocallyVerified = $false
$androidFiles = [ordered]@{
    keystore = Join-Path $appCredDir 'android-keystore.jks'
    store_password = Join-Path $appCredDir 'android-keystore-password.txt'
    alias = Join-Path $appCredDir 'android-key-alias.txt'
    key_password = Join-Path $appCredDir 'android-key-password.txt'
}
$androidPresentCount = @($androidFiles.Values | Where-Object { Test-Path -LiteralPath $_ }).Count
if ($androidPresentCount -gt 0 -and $androidPresentCount -lt $androidFiles.Count) {
    $Report.provider_matrix['android_signing'] = 'FAILED'
    Fail "Android signing credentials are incomplete in $appCredDir. All four canonical files are required together; no secrets were uploaded."
}
if ($androidPresentCount -eq $androidFiles.Count) {
    $androidValidation = Test-AndroidSigningCredentialSet $androidFiles.keystore $androidFiles.store_password $androidFiles.alias $androidFiles.key_password
    if (-not $androidValidation.Valid) {
        $Report.secrets_invalid += @('ANDROID_KEYSTORE_BASE64','ANDROID_KEYSTORE_PASSWORD','ANDROID_KEY_ALIAS','ANDROID_KEY_PASSWORD')
        $Report.provider_matrix['android_signing'] = 'FAILED'
        Fail "Android signing credentials failed cryptographic validation: $($androidValidation.Reason). No secrets were uploaded."
    }
    $androidSigningLocallyVerified = $true
    $Report.android_signing_certificate_sha256 = $androidValidation.Fingerprint
    Write-Ok "Android keystore, alias, and passwords cryptographically verified (certificate SHA-256: $($androidValidation.Fingerprint))"
}

foreach ($c in $SecretCatalog) {
    $dir = if ($c.Scope -eq "app") { $appCredDir } else { $sharedCredDir }
    $path = Join-Path $dir $c.File
    $already = $existingSecrets -contains $c.Secret

    if ($already) {
        Write-Skip "$($c.Secret) [$($c.Provider)/$($c.Classification)] already set on $RepoFull — not touched (never rotated by this script)"
        $Report.secrets_skipped_present += $c.Secret
        continue
    }

    $check = Test-CredentialFormat $path $c.Kind $c.RequiredKeys
    if (-not $check.Present) {
        Write-Bad "$($c.Secret) [$($c.Provider)/$($c.Classification)]: no local file at $path"
        $Report.secrets_missing += $c.Secret
        continue
    }
    if (-not $check.Valid) {
        Write-ErrLine "$($c.Secret): local file present but invalid — $($check.Reason)"
        $Report.secrets_missing += $c.Secret
        $Report.secrets_invalid += $c.Secret
        continue
    }

    if ($c.Secret -eq 'FIREBASE_SERVICE_ACCOUNT_JSON' -and $firebaseState.enabled) {
        $serviceAccount = Read-JsonFile $path 'firebase-service-account.json'
        if ([string]$serviceAccount.project_id -ne [string]$firebaseState.project_id) {
            Write-ErrLine "FIREBASE_SERVICE_ACCOUNT_JSON project_id does not match the canonical .firebaserc project mapping."
            $Report.secrets_missing += $c.Secret
            $Report.secrets_invalid += $c.Secret
            continue
        }
    }

    if (-not $ProvisionSecrets) {
        Write-Skip "$($c.Secret): valid local file found, but -ProvisionSecrets is `$false — not uploaded"
        $Report.secrets_missing += $c.Secret
        $stagedButUnavailableSecrets += $c.Secret
        continue
    }
    if ($DryRun) {
        Write-Plan "upload $($c.Secret) -> $RepoFull (from $path, $($check.Reason))"
        $Report.secrets_uploaded += "$($c.Secret) (dry-run)"
        $Report.secrets_missing += $c.Secret
        $stagedButUnavailableSecrets += $c.Secret
        continue
    }

    $credentialsToUpload += @{ Catalog = $c; Path = $path }
}

if ($Report.secrets_invalid.Count -gt 0) {
    foreach ($invalidSecret in $Report.secrets_invalid) {
        $invalidEntry = $SecretCatalog | Where-Object { $_.Secret -eq $invalidSecret } | Select-Object -First 1
        if ($invalidEntry) {
            $providerKey = if ($invalidEntry.Provider -eq 'android') { 'android_signing' } else { $invalidEntry.Provider }
            $Report.provider_matrix[$providerKey] = 'FAILED'
        }
    }
    Fail "Invalid local credential file(s) were found for: $($Report.secrets_invalid -join ', '). No secrets were uploaded."
}

foreach ($item in $credentialsToUpload) {
    $c = $item.Catalog
    $path = $item.Path

    $tmp = $null
    try {
        if ($c.Kind -eq "binary-base64" -or $c.Kind -eq "pem-base64") {
            $tmp = New-TemporaryFile
            [System.Convert]::ToBase64String([System.IO.File]::ReadAllBytes($path)) | Set-Content -NoNewline -Path $tmp
            $srcPath = $tmp
        } else {
            $srcPath = $path
        }
        Get-Content $srcPath -Raw | gh secret set $c.Secret --repo $RepoFull 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0) { Fail "Failed to upload $($c.Secret) to $RepoFull. Secret value was not logged." }
        Write-Ok "Uploaded $($c.Secret) -> $RepoFull (value not shown, not logged)"
        $Report.secrets_uploaded += $c.Secret
    } finally {
        if ($tmp) { Remove-Item $tmp -Force -ErrorAction SilentlyContinue }
    }
}

if ($credentialsToUpload.Count -gt 0) {
    $effectiveSecrets = @(gh secret list --repo $RepoFull --json name --jq '.[].name' 2>$null)
    if ($LASTEXITCODE -ne 0) { Fail "Secrets were submitted, but post-upload inventory failed; readiness cannot be established." }
    $notVerified = @($credentialsToUpload | ForEach-Object { $_.Catalog.Secret } | Where-Object { $effectiveSecrets -notcontains $_ })
    if ($notVerified.Count -gt 0) { Fail "Secret upload verification failed for: $($notVerified -join ', ')." }
}

# ---------------------------------------------------------------------
# 7. Provider readiness matrix
# ---------------------------------------------------------------------
Write-Section "Provider readiness matrix"
function Get-ProviderStatus($providerSecrets, $altSecrets, $enabled) {
    if (-not $enabled) { return "DISABLED" }
    $have = $providerSecrets.Count -gt 0 -and ($providerSecrets | Where-Object { $effectiveSecrets -notcontains $_ }).Count -eq 0
    $haveAlt = $altSecrets -and $altSecrets.Count -gt 0 -and ($altSecrets | Where-Object { $effectiveSecrets -notcontains $_ }).Count -eq 0
    if ($have -or $haveAlt) { return "READY" }
    $anyPresent = ($providerSecrets + $altSecrets) | Where-Object { $effectiveSecrets -contains $_ -or $stagedButUnavailableSecrets -contains $_ }
    if ($anyPresent) { return "BLOCKED" }
    return "NOT_CONFIGURED"
}

$androidEnabled = $enabledPlatforms -contains "android"
$iosEnabled = $enabledPlatforms -contains "ios"
$matrix = [ordered]@{
    "android_signing" = if (-not $androidEnabled) {
        'DISABLED'
    } elseif ((@('ANDROID_KEYSTORE_BASE64','ANDROID_KEYSTORE_PASSWORD','ANDROID_KEY_ALIAS','ANDROID_KEY_PASSWORD') | Where-Object { $effectiveSecrets -notcontains $_ }).Count -eq 0) {
        if ($androidSigningLocallyVerified) { 'READY' } else { 'BLOCKED' }
    } else {
        Get-ProviderStatus @("ANDROID_KEYSTORE_BASE64","ANDROID_KEYSTORE_PASSWORD","ANDROID_KEY_ALIAS","ANDROID_KEY_PASSWORD") @() $true
    }
    "google_play"     = Get-ProviderStatus @("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON") @("GOOGLE_PLAY_WIF_PROVIDER","GOOGLE_PLAY_WIF_SERVICE_ACCOUNT") ($enabledStores -contains 'google_play')
    "apple"           = Get-ProviderStatus @("ASC_KEY_ID","ASC_ISSUER_ID","ASC_KEY_CONTENT_BASE64","IOS_DISTRIBUTION_CERTIFICATE_BASE64","IOS_DISTRIBUTION_CERTIFICATE_PASSWORD","IOS_PROVISIONING_PROFILE_BASE64") @() (($enabledStores -contains 'app_store') -or $iosCodesign)
    "firebase"        = Get-ProviderStatus @("FIREBASE_SERVICE_ACCOUNT_JSON") @() $firebaseEnabled
    "samsung"         = Get-ProviderStatus @("SAMSUNG_SERVICE_ACCOUNT_ID","SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY","SAMSUNG_SELLER_ID") @() ($enabledStores -contains 'samsung')
    "huawei"          = Get-ProviderStatus @("HUAWEI_CLIENT_ID","HUAWEI_CLIENT_SECRET") @() ($enabledStores -contains 'huawei')
    "amazon"          = Get-ProviderStatus @("AMAZON_CLIENT_ID","AMAZON_CLIENT_SECRET") @() ($enabledStores -contains 'amazon')
}
foreach ($k in $matrix.Keys) {
    $v = $matrix[$k]
    switch ($v) {
        "READY" { Write-Ok "$k -> READY" }
        "DISABLED" { Write-Skip "$k -> DISABLED (not in enabled_platforms/enabled_stores/firebase_enabled)" }
        "NOT_CONFIGURED" { Write-Bad "$k -> NOT_CONFIGURED (no local credential file yet)" }
        default { Write-ErrLine "$k -> BLOCKED" }
    }
}
$Report.provider_matrix = $matrix

# ---------------------------------------------------------------------
# 8. Git wiring — stage/commit ONLY the generated files, never touches
#    any other file in the working tree.
# ---------------------------------------------------------------------
if ($ConnectCICD) {
    Write-Section "Git wiring"
    if ($DryRun) {
        Write-Plan "git init/remote/commit/push of exactly the generated .github files in $SourcePath"
        $Report.git_action = "dry-run"
    } else {
        Push-Location $SourcePath
        try {
            if (-not $hasGitRepo) {
                git init -q -b $defaultBranch
                if ($LASTEXITCODE -ne 0) { Fail "git init failed in $SourcePath." }
                Write-Ok "git init -b $defaultBranch"
            }
            $remotes = git remote 2>$null
            if ($LASTEXITCODE -ne 0) { Fail "Could not inspect git remotes in $SourcePath." }
            $cloneUrl = "https://github.com/$RepoFull.git"
            if ($remotes -notcontains "origin") {
                git remote add origin $cloneUrl
                if ($LASTEXITCODE -ne 0) { Fail "Could not add the verified origin for $RepoFull." }
                Write-Ok "git remote add origin $cloneUrl"
            }
            $verifiedOrigin = Assert-OriginMatchesTarget $SourcePath $RepoFull
            $Report.origin_repository = $verifiedOrigin.Identity
            $filesToStage = @(".github/cicd.yml", ".github/workflows/ci-cd.yml") | Where-Object {
                ($Report.files_generated -contains $_) -or ($Report.files_reconciled -contains $_)
            }
            if ($filesToStage.Count -gt 0) {
                if ($remoteDefaultHasHistory) {
                    # Branch BEFORE committing, so the onboarding commit never
                    # lands on the local default-branch ref at all.
                    $onboardBranch = "cicd-onboarding"
                    git show-ref --verify --quiet "refs/heads/$onboardBranch"
                    if ($LASTEXITCODE -eq 0) {
                        $currentBranch = git branch --show-current
                        if ($currentBranch -ne $onboardBranch) { Fail "Local branch '$onboardBranch' already exists while another branch is checked out. Refusing to switch or reset an unrelated working tree." }
                        Write-Ok "Reusing existing local onboarding branch '$onboardBranch'"
                    } else {
                        git switch -q -c $onboardBranch 2>$null
                        if ($LASTEXITCODE -ne 0) { Fail "Could not create isolated onboarding branch '$onboardBranch'; unrelated working-tree changes were not reset or cleaned." }
                    }
                } else {
                    $currentBranch = git branch --show-current
                    if ($LASTEXITCODE -ne 0) { Fail "Could not determine the local branch before the first push." }
                    if ($currentBranch -ne $defaultBranch) {
                        git branch -M $defaultBranch
                        if ($LASTEXITCODE -ne 0) { Fail "Could not align the local branch with GitHub's default branch '$defaultBranch'." }
                    }
                }
                git add -- $filesToStage
                if ($LASTEXITCODE -ne 0) { Fail "Could not stage the generated onboarding files." }
                git commit -q -m "ci: onboard $AppName onto universal-mobile-cicd ($CentralRepo@$CentralRef)"
                if ($LASTEXITCODE -ne 0) { Fail "Could not commit the generated onboarding files." }
                Write-Ok "Committed: $($filesToStage -join ', ')"
                if (-not $remoteDefaultHasHistory) {
                    git push -u origin "HEAD:refs/heads/$defaultBranch" 2>&1 | Out-Null
                    if ($LASTEXITCODE -ne 0) { Fail "Push to the verified origin $RepoFull failed; bootstrap did not report success." }
                    Write-Ok "Pushed $defaultBranch directly (remote repo had no prior history)"
                    $Report.git_action = "pushed-$defaultBranch"
                } else {
                    git push -u origin $onboardBranch 2>&1 | Out-Null
                    if ($LASTEXITCODE -ne 0) { Fail "Push of '$onboardBranch' to the verified origin $RepoFull failed; bootstrap did not report success." }
                    Write-Ok "Pushed onboarding commit to branch '$onboardBranch' (repo already had history — not pushing straight to its default branch, and the local default branch was never touched). Open a PR when ready: gh pr create --repo $RepoFull --head $onboardBranch"
                    $Report.git_action = "pushed-$onboardBranch (PR needed)"
                }
            } else {
                Write-Skip "Nothing new to commit — cicd.yml and caller workflow already existed."
                $Report.git_action = "no-op"
            }
        } finally {
            Pop-Location
        }
    }
}

# ---------------------------------------------------------------------
# 9. Optional: real GitHub Actions validation
# ---------------------------------------------------------------------
if ($TriggerValidation -and -not $DryRun) {
    Write-Section "GitHub Actions validation"
    $branchForRun = if ($Report.git_action -match "^pushed-(\S+)") { $matches[1] } else { $defaultBranch }
    $workflowReady = $false
    for ($attempt = 1; $attempt -le 12; $attempt++) {
        $priorRunIds = @(gh run list --repo $RepoFull --workflow=ci-cd.yml --branch $branchForRun --event workflow_dispatch --limit 20 --json databaseId --jq '.[].databaseId' 2>$null)
        if ($LASTEXITCODE -eq 0) { $workflowReady = $true; break }
        Start-Sleep -Seconds 5
    }
    if (-not $workflowReady) { Fail "Could not find ci-cd.yml on GitHub after 60 seconds; validation was not dispatched." }
    $dispatched = $false
    for ($attempt = 1; $attempt -le 12; $attempt++) {
        gh workflow run ci-cd.yml --repo $RepoFull --ref $branchForRun 2>&1 | Out-Null
        if ($LASTEXITCODE -eq 0) { $dispatched = $true; break }
        Start-Sleep -Seconds 5
    }
    if (-not $dispatched) { Fail "Failed to dispatch ci-cd.yml on $RepoFull@$branchForRun after 60 seconds." }
    $runId = $null
    $elapsed = 0
    do {
        Start-Sleep -Seconds 5
        $elapsed += 5
        $candidateIds = @(gh run list --repo $RepoFull --workflow=ci-cd.yml --branch $branchForRun --event workflow_dispatch --limit 20 --json databaseId --jq '.[].databaseId' 2>$null)
        if ($LASTEXITCODE -ne 0) { Fail "Workflow was dispatched, but its run id could not be queried." }
        $runId = $candidateIds | Where-Object { $priorRunIds -notcontains $_ } | Select-Object -First 1
    } while (-not $runId -and $elapsed -lt 60)
    if (-not $runId) { Fail "Workflow dispatch returned success, but no new Actions run appeared within 60 seconds." }
    Write-Ok "Dispatched run $runId — polling..."
    do {
        Start-Sleep -Seconds 15
        $elapsed += 15
        $runOutput = gh run view $runId --repo $RepoFull --json status,conclusion 2>&1
        if ($LASTEXITCODE -ne 0) { Fail "Could not inspect dispatched Actions run $runId." }
        $runJson = $runOutput | ConvertFrom-Json
    } while ($runJson.status -ne "completed" -and $elapsed -lt 600)
    $Report.actions_run_id = $runId
    $Report.actions_run_conclusion = $runJson.conclusion
    if ($runJson.status -ne 'completed') { Fail "Actions run $runId did not complete within 10 minutes." }
    if ($runJson.conclusion -ne 'success') { Fail "Actions run $runId completed with conclusion '$($runJson.conclusion)', not success." }
    Write-Ok "Run $runId -> status=$($runJson.status) conclusion=$($runJson.conclusion)"
}

# ---------------------------------------------------------------------
# Final report
# ---------------------------------------------------------------------
Write-Section "Final report (JSON)"
$Report.overall_status = "SUCCESS"
$Report | ConvertTo-Json -Depth 6
exit 0
