[CmdletBinding()]
param([switch]$Activate)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root
$python = Join-Path $root '.venv/Scripts/python.exe'
$data = Join-Path $root 'data/nextgen'
$release = [DateTime]::UtcNow.ToString('yyyyMMdd-HHmmss', [Globalization.CultureInfo]::InvariantCulture)
$releases = Join-Path $data 'releases'
$dest = Join-Path $releases $release
$builds = Join-Path $data 'build'
$build = Join-Path $builds $release
$stage = Join-Path $build 'dist'

function Assert-RuntimeDirectory([string]$Path) {
  if (Test-Path -LiteralPath $Path) {
    $attributes = [IO.File]::GetAttributes($Path)
    if (($attributes -band [IO.FileAttributes]::ReparsePoint) -or
        -not ($attributes -band [IO.FileAttributes]::Directory)) {
      throw 'Runtime build and release roots must be ordinary directories.'
    }
  }
}
Assert-RuntimeDirectory $builds
Assert-RuntimeDirectory $releases
if (Test-Path -LiteralPath $dest) { throw 'Release already exists. Choose a fresh build time.' }
New-Item -ItemType Directory -Path $build -ErrorAction Stop | Out-Null
$argsBuild = @('run','--frozen','--with','pyinstaller==6.22.3','pyinstaller','--onedir',
  '--name','ForesightLab','--distpath',$stage,'--workpath',$build,'--specpath',$build,
  '--paths','src','--paths','scripts','--collect-all','duckdb','--collect-data','predictor',
  '--collect-submodules','predictor.nextgen','--collect-all','psycopg_binary',
  '--add-data',"${root}/src/predictor/nextgen/event_challenger.py:predictor/nextgen",
  '--add-data',"${root}/src/predictor/nextgen/numeric_challenger.py:predictor/nextgen",
  '--add-data',"${root}/src/predictor/nextgen/delivery_model.py:predictor/nextgen",
  '--collect-all','tzdata','--collect-all','uvicorn','--collect-all','pydantic_core',
  '--hidden-import','dotenv','--hidden-import','xlrd','--hidden-import','private_postgres',
  '--hidden-import','service','scripts/release_entry.py')
$previousTemp = $env:TEMP, $env:TMP, $env:TMPDIR, $env:PYTHONUTF8
try {
  $env:TEMP = $env:TMP = $env:TMPDIR = $build
  $env:PYTHONUTF8 = '1'
  & uv @argsBuild
  if ($LASTEXITCODE -ne 0) { throw 'Packaging failed. The active version is unchanged.' }
} finally {
  $env:TEMP, $env:TMP, $env:TMPDIR, $env:PYTHONUTF8 = $previousTemp
}
& $python -X utf8 -I -S -B 'scripts/switch_runtime.py' --prepare $release
if ($LASTEXITCODE -ne 0) { throw 'Release preparation failed. The active version is unchanged.' }

# A same-volume rename publishes both manifests and the payload together. Directory.Move
# also refuses an existing destination if another builder won after the check above.
Assert-RuntimeDirectory $releases
[IO.Directory]::CreateDirectory($releases) | Out-Null
[IO.Directory]::Move($stage, $dest)
if ($Activate) {
  & $python -X utf8 -I -S -B 'scripts/switch_runtime.py' $release
  if ($LASTEXITCODE -ne 0) { throw 'Activation failed.' }
}
Write-Output "Verified private release $release"
