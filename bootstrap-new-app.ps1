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
  onboarding steps documented in docs/onboarding.md:
    1. private repo create-or-verify
    2. Flutter app detection (pubspec.yaml, Android applicationId, iOS
       bundle id, Firebase config presence)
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
  Shakhawat-Apps/universal-mobile-cicd @ v1.

.PARAMETER CreateRepo / ProvisionSecrets / ConnectCICD / Validate
  Bool switches to skip a phase. All default to $true.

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

    [string]$CentralRef = "v1",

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
    dry_run               = [bool]$DryRun
    repo_action           = $null
    repo_visibility       = $null
    detection             = $null
    files_generated       = @()
    files_reconciled      = @()
    files_unchanged       = @()
    secrets_uploaded      = @()
    secrets_skipped_present = @()
    secrets_missing       = @()
    schema_validation     = $null
    git_action            = $null
    provider_matrix       = [ordered]@{}
    actions_run_id        = $null
    actions_run_conclusion = $null
    errors                = @()
}

function Fail($msg) {
    Write-ErrLine $msg
    $Report.errors += $msg
    Write-Host ""
    Write-Host "STOPPED — see error above. No further phases ran." -ForegroundColor Red
    $Report | ConvertTo-Json -Depth 6 | Write-Host
    exit 1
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
Write-Ok "Source path: $SourcePath"

# ---------------------------------------------------------------------
# 1. Repository — create or verify (idempotent, never deletes, never
#    flips private->public)
# ---------------------------------------------------------------------
Write-Section "Repository: $RepoFull"
$repoJson = gh api "repos/$RepoFull" 2>$null
$repoExists = ($LASTEXITCODE -eq 0)

if ($repoExists) {
    $repoObj = $repoJson | ConvertFrom-Json
    Write-Ok "Repository already exists (owner=$($repoObj.owner.login), private=$($repoObj.private))"
    if ($repoObj.owner.login -ne $Org) {
        Write-Warn "Repo exists but is owned by '$($repoObj.owner.login)', not '$Org' — leaving ownership untouched. Update -Org or transfer manually if this is wrong."
    }
    if ($repoObj.private -ne $true) {
        Write-Warn "Repo is NOT private (visibility=$($repoObj.visibility)). This script will never change visibility automatically — flip it back to private yourself if unintended."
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
        Write-Ok "Created private repository $RepoFull"
        $Report.repo_action = "created"
        $Report.repo_visibility = "private"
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
$hasGoogleServicesJson = Test-Path (Join-Path $SourcePath "android\app\google-services.json")
$hasGoogleServiceInfoPlist = Test-Path (Join-Path $SourcePath "ios\Runner\GoogleService-Info.plist")
$hasFirebaseJson = Test-Path (Join-Path $SourcePath "firebase.json")
$hasCicdYml = Test-Path (Join-Path $SourcePath ".github\cicd.yml")
$hasCallerWorkflow = Test-Path (Join-Path $SourcePath ".github\workflows\ci-cd.yml")
$hasGitRepo = Test-Path (Join-Path $SourcePath ".git")

Write-Ok "android/: $hasAndroidDir   ios/: $hasIosDir   google-services.json: $hasGoogleServicesJson   GoogleService-Info.plist: $hasGoogleServiceInfoPlist   firebase.json: $hasFirebaseJson"
Write-Ok "Existing .github/cicd.yml: $hasCicdYml   Existing .github/workflows/ci-cd.yml: $hasCallerWorkflow   git repo already initialized: $hasGitRepo"

$Report.detection = [ordered]@{
    pubspec_name = $pubspecName
    pubspec_version = $pubspecVersion
    android_application_id = $androidAppId
    ios_bundle_id = $iosBundleId
    has_android = $hasAndroidDir
    has_ios = $hasIosDir
    has_google_services_json = $hasGoogleServicesJson
    has_google_service_info_plist = $hasGoogleServiceInfoPlist
    has_firebase_json = $hasFirebaseJson
}

$enabledPlatforms = @()
if ($hasAndroidDir) { $enabledPlatforms += "android" }
if ($hasIosDir) { $enabledPlatforms += "ios" }
if ($enabledPlatforms.Count -eq 0) { Fail "Neither android/ nor ios/ found under $SourcePath — not a buildable Flutter app." }

$firebaseEnabled = $hasFirebaseJson -or $hasGoogleServicesJson -or $hasGoogleServiceInfoPlist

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
    $platformsYaml = ($enabledPlatforms | ForEach-Object { "  - $_" }) -join "`n"
    $cicdContent = @"
# Generated by bootstrap-new-app.ps1 on $(Get-Date -Format 'yyyy-MM-dd'). Edit freely —
# this file is never overwritten by re-running the bootstrap script.
# Full field reference: schemas/app-cicd.schema.json in $CentralRepo.

app_name: $AppName
working_directory: "."
flutter_version: "stable"

android_application_id: $(if ($androidAppId) { $androidAppId } else { "# TODO: set your Android applicationId" })
ios_bundle_id: $(if ($iosBundleId) { $iosBundleId } else { "# TODO: set your iOS bundle id" })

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
$(if ($firebaseEnabled) { "# firebase_project_id: <fill in from .firebaserc>" })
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
$expectedUses = "uses: $CentralRepo/.github/workflows/mobile-pipeline.yml@$CentralRef"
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
    $callerContent = (Get-Content $templatePath -Raw) -replace [regex]::Escape("uses: Shakhawat-Apps/universal-mobile-cicd/.github/workflows/mobile-pipeline.yml@v1"), $expectedUses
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
# 5. Schema validation
# ---------------------------------------------------------------------
if ($Validate) {
    Write-Section "Schema validation"
    if ($DryRun -and -not $hasCicdYml) {
        Write-Plan "validate the generated .github/cicd.yml against schemas/app-cicd.schema.json"
        $Report.schema_validation = "skipped-dry-run"
    } else {
        $validator = Join-Path $PlatformRoot "scripts\validate_config.py"
        $out = python $validator $cicdYmlPath 2>&1
        $code = $LASTEXITCODE
        Write-Host "  $out"
        $Report.schema_validation = if ($code -eq 0) { "valid" } else { "INVALID" }
        if ($code -ne 0) { Write-ErrLine "cicd.yml failed schema validation — fix before deploying." }
        else { Write-Ok "cicd.yml is schema-valid" }
    }
}

# ---------------------------------------------------------------------
# 6. Secret provisioning — local files only, never repo-to-repo
#    read-back, never printed, never rotated if already present.
# ---------------------------------------------------------------------
Write-Section "Secret provisioning plan"
$existingSecrets = @()
if (-not $DryRun -and ($repoExists -or $Report.repo_action -eq "created")) {
    $existingSecrets = @(gh secret list --repo $RepoFull --json name --jq '.[].name' 2>$null)
}
$appCredDir = Join-Path $CredentialStorePath $AppSlug
$sharedCredDir = Join-Path $CredentialStorePath "shared"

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
        continue
    }

    if (-not $ProvisionSecrets) {
        Write-Skip "$($c.Secret): valid local file found, but -ProvisionSecrets is `$false — not uploaded"
        continue
    }
    if ($DryRun) {
        Write-Plan "upload $($c.Secret) -> $RepoFull (from $path, $($check.Reason))"
        $Report.secrets_uploaded += "$($c.Secret) (dry-run)"
        continue
    }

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
        Write-Ok "Uploaded $($c.Secret) -> $RepoFull (value not shown, not logged)"
        $Report.secrets_uploaded += $c.Secret
    } catch {
        Write-ErrLine "Failed to upload $($c.Secret): $($_.Exception.Message)"
    } finally {
        if ($tmp) { Remove-Item $tmp -Force -ErrorAction SilentlyContinue }
    }
}

# ---------------------------------------------------------------------
# 7. Provider readiness matrix
# ---------------------------------------------------------------------
Write-Section "Provider readiness matrix"
function Get-ProviderStatus($providerSecrets, $altSecrets, $enabled) {
    if (-not $enabled) { return "DISABLED" }
    $have = $providerSecrets.Count -gt 0 -and ($providerSecrets | Where-Object { $Report.secrets_missing -contains $_ }).Count -eq 0
    $haveAlt = $altSecrets -and $altSecrets.Count -gt 0 -and ($altSecrets | Where-Object { $Report.secrets_missing -contains $_ }).Count -eq 0
    if ($have -or $haveAlt) { return "READY" }
    $anyPresent = ($providerSecrets + $altSecrets) | Where-Object { $Report.secrets_uploaded -contains $_ -or $Report.secrets_skipped_present -contains $_ }
    if ($anyPresent) { return "BLOCKED" }
    return "NOT_CONFIGURED"
}

$androidEnabled = $enabledPlatforms -contains "android"
$iosEnabled = $enabledPlatforms -contains "ios"
$matrix = [ordered]@{
    "android_signing" = Get-ProviderStatus @("ANDROID_KEYSTORE_BASE64","ANDROID_KEYSTORE_PASSWORD","ANDROID_KEY_ALIAS","ANDROID_KEY_PASSWORD") @() $androidEnabled
    "google_play"     = Get-ProviderStatus @("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON") @("GOOGLE_PLAY_WIF_PROVIDER","GOOGLE_PLAY_WIF_SERVICE_ACCOUNT") $androidEnabled
    "apple"           = Get-ProviderStatus @("ASC_KEY_ID","ASC_ISSUER_ID","ASC_KEY_CONTENT_BASE64","IOS_DISTRIBUTION_CERTIFICATE_BASE64","IOS_DISTRIBUTION_CERTIFICATE_PASSWORD","IOS_PROVISIONING_PROFILE_BASE64") @() $iosEnabled
    "firebase"        = Get-ProviderStatus @("FIREBASE_SERVICE_ACCOUNT_JSON") @() $firebaseEnabled
    "samsung"         = Get-ProviderStatus @("SAMSUNG_SERVICE_ACCOUNT_ID","SAMSUNG_SERVICE_ACCOUNT_PRIVATE_KEY","SAMSUNG_SELLER_ID") @() $false
    "huawei"          = Get-ProviderStatus @("HUAWEI_CLIENT_ID","HUAWEI_CLIENT_SECRET") @() $false
    "amazon"          = Get-ProviderStatus @("AMAZON_CLIENT_ID","AMAZON_CLIENT_SECRET") @() $false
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
                git init -q
                Write-Ok "git init"
            }
            $remotes = git remote 2>$null
            $cloneUrl = "https://github.com/$RepoFull.git"
            if ($remotes -notcontains "origin") {
                git remote add origin $cloneUrl
                Write-Ok "git remote add origin $cloneUrl"
            } else {
                $curUrl = git remote get-url origin
                if ($curUrl -ne $cloneUrl) {
                    Write-Warn "origin already points at $curUrl (not $cloneUrl) — left untouched."
                }
            }
            $filesToStage = @(".github/cicd.yml", ".github/workflows/ci-cd.yml") | Where-Object {
                ($Report.files_generated -contains $_) -or ($Report.files_reconciled -contains $_)
            }
            if ($filesToStage.Count -gt 0) {
                $priorCommitCount = (git rev-list --count HEAD 2>$null)
                $hasPriorHistory = -not ([string]::IsNullOrWhiteSpace($priorCommitCount)) -and [int]$priorCommitCount -gt 0
                if ($hasPriorHistory) {
                    # Branch BEFORE committing, so the onboarding commit never
                    # lands on the local default-branch ref at all.
                    $onboardBranch = "cicd-onboarding"
                    git checkout -q -b $onboardBranch 2>$null
                }
                git add -- $filesToStage
                git commit -q -m "ci: onboard $AppName onto universal-mobile-cicd ($CentralRepo@$CentralRef)"
                Write-Ok "Committed: $($filesToStage -join ', ')"
                if (-not $hasPriorHistory) {
                    $branch = git rev-parse --abbrev-ref HEAD
                    git push -u origin $branch 2>&1 | Out-Null
                    Write-Ok "Pushed $branch directly (repo had no prior history)"
                    $Report.git_action = "pushed-$branch"
                } else {
                    git push -u origin $onboardBranch 2>&1 | Out-Null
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
    $branchForRun = if ($Report.git_action -match "^pushed-(\S+)") { $matches[1] } else { "main" }
    gh workflow run ci-cd.yml --repo $RepoFull --ref $branchForRun 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-ErrLine "Failed to dispatch ci-cd.yml on $RepoFull@$branchForRun — repo may not have the workflow pushed yet, or Actions may still be propagating."
    } else {
        Start-Sleep -Seconds 8
        $runId = gh run list --repo $RepoFull --workflow=ci-cd.yml --branch $branchForRun --limit 1 --json databaseId --jq '.[0].databaseId'
        Write-Ok "Dispatched run $runId — polling..."
        $elapsed = 0
        do {
            Start-Sleep -Seconds 15
            $elapsed += 15
            $runJson = gh run view $runId --repo $RepoFull --json status,conclusion | ConvertFrom-Json
        } while ($runJson.status -ne "completed" -and $elapsed -lt 600)
        Write-Ok "Run $runId -> status=$($runJson.status) conclusion=$($runJson.conclusion)"
        $Report.actions_run_id = $runId
        $Report.actions_run_conclusion = $runJson.conclusion
    }
}

# ---------------------------------------------------------------------
# Final report
# ---------------------------------------------------------------------
Write-Section "Final report (JSON)"
$Report | ConvertTo-Json -Depth 6
exit 0
