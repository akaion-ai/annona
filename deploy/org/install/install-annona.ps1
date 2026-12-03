<#
.SYNOPSIS
  Installa Annona su un PC Windows di un'organizzazione (per utente, senza admin).

.DESCRIPTION
  Una volta per persona, sul suo PC, con il suo utente:
    - Annona (uv + pip), Ollama e il modello locale adatto alla memoria del PC
    - la chiave dell'organizzazione e la policy centrale (scaricata da akaion.com)
    - l'avvio automatico al login: daemon, aggiornamento della policy ogni 6 ore,
      report settimanale
    - il comando claude-annona (Claude Code attraverso Annona, una sessione alla
      volta; `claude` resta diretto ed e' la strada per tornare indietro)
  Si puo' rilanciare: aggiorna senza rompere. -Uninstall toglie l'avvio e il
  comando, e lascia registro e policy per l'audit.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File install-annona.ps1 -Org nome-org -Email mario.rossi@example.com
  (la chiave dell'organizzazione la chiede a video, oppure sta in org.key accanto allo script)
#>
[CmdletBinding()]
param(
  [string]$Email,
  [Parameter(Mandatory)] [string]$Org,
  [string]$OrgKey,
  [string]$Server = "https://api.website.prod.akaion.com/api/v1",
  [string]$AnnonaSpec = "annona[formats,anthropic,google]>=0.1.5",
  [string]$LocalModel,          # vuoto = scelto in base alla RAM
  [switch]$InstallClaudeCode,
  [switch]$Uninstall
)
$ErrorActionPreference = "Stop"
$Home_   = Join-Path $env:USERPROFILE ".annona"
$Bin     = Join-Path $Home_ "bin"
$Startup = Join-Path ([Environment]::GetFolderPath("Startup")) "Annona.lnk"
function Say($m) { Write-Host "  $m" }
function Step($m) { Write-Host "`n== $m" -ForegroundColor Cyan }

if ($Uninstall) {
  Step "Disinstallazione (registro e policy restano in $Home_)"
  Remove-Item $Startup -ErrorAction SilentlyContinue
  Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" |
    Where-Object { $_.CommandLine -like "*annona-start.ps1*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
  Get-Process annona -ErrorAction SilentlyContinue | Stop-Process -Force
  $p = [Environment]::GetEnvironmentVariable("Path", "User")
  [Environment]::SetEnvironmentVariable("Path", (($p -split ';') | Where-Object { $_ -and $_ -ne $Bin }) -join ';', "User")
  Remove-Item $Bin -Recurse -Force -ErrorAction SilentlyContinue
  Say "Fatto. Claude Code si apre con: claude"
  exit 0
}

if (-not $Email) { $Email = Read-Host "Email di chi usa questo PC" }
if ($Email -notmatch '^[^@\s]+@[^@\s]+\.[^@\s]+$') { throw "Email non valida: $Email" }
New-Item -ItemType Directory -Force -Path $Home_, $Bin | Out-Null

# ── 1. Chiave dell'organizzazione ─────────────────────────────────────────────
Step "Chiave dell'organizzazione ($Org)"
$KeyFile = Join-Path $Home_ "org.key"
$Beside  = Join-Path $PSScriptRoot "org.key"
if (-not $OrgKey -and (Test-Path $Beside)) { $OrgKey = (Get-Content $Beside -Raw).Trim() }
if (-not $OrgKey -and (Test-Path $KeyFile)) { $OrgKey = (Get-Content $KeyFile -Raw).Trim() }
if (-not $OrgKey) {
  $s = Read-Host "Chiave dell'organizzazione (la da' Akaion)" -AsSecureString
  $OrgKey = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($s))
}
Set-Content -Path $KeyFile -Value $OrgKey -NoNewline
# Solo questo utente la legge.
icacls $KeyFile /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null
$r = try { Invoke-WebRequest "$Server/annona/policy" -Headers @{ "X-Annona-Key" = $OrgKey } -UseBasicParsing } catch { $_.Exception.Response }
if ([int]$r.StatusCode -ne 200) { throw "akaion.com non accetta la chiave (HTTP $([int]$r.StatusCode)). Controlla la chiave." }
Say "chiave accettata"

# ── 2. Annona ─────────────────────────────────────────────────────────────────
Step "Annona"
$LocalBin = Join-Path $env:USERPROFILE ".local\bin"
$env:Path = "$LocalBin;$env:Path"
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
  Say "installo uv (per utente)"
  powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex" | Out-Null
}
uv tool install --python 3.11 --upgrade "$AnnonaSpec" | Out-Null
$Annona = (Get-Command annona -ErrorAction Stop).Source
Say "annona: $(& $Annona version 2>$null)"

# ── 3. Modello locale ─────────────────────────────────────────────────────────
Step "Modello locale"
$ramGb = [math]::Round((Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory / 1GB)
if (-not $LocalModel) { $LocalModel = if ($ramGb -ge 15) { "qwen2.5:7b" } else { "qwen2.5:3b" } }
Say "RAM $ramGb GB -> $LocalModel"
$Ollama = Get-Command ollama -ErrorAction SilentlyContinue
if (-not $Ollama) {
  $exe = Join-Path $env:LOCALAPPDATA "Programs\Ollama\ollama.exe"
  if (-not (Test-Path $exe)) {
    Say "installo Ollama (per utente)"
    $setup = Join-Path $env:TEMP "OllamaSetup.exe"
    Invoke-WebRequest "https://ollama.com/download/OllamaSetup.exe" -OutFile $setup -UseBasicParsing
    Start-Process $setup -ArgumentList "/VERYSILENT", "/NORESTART", "/SUPPRESSMSGBOXES" -Wait
  }
  $Ollama = $exe
} else { $Ollama = $Ollama.Source }
for ($i = 0; $i -lt 30; $i++) {
  try { Invoke-WebRequest "http://127.0.0.1:11434/api/version" -UseBasicParsing -TimeoutSec 2 | Out-Null; break }
  catch { if ($i -eq 0) { Start-Process $Ollama -ArgumentList "serve" -WindowStyle Hidden }; Start-Sleep 2 }
}
& $Ollama pull $LocalModel
Set-Content -Path (Join-Path $Home_ "machine.yaml") -Value "local_model: $LocalModel"

# ── 4. Policy centrale ────────────────────────────────────────────────────────
Step "Policy di $Org"
$env:ANNONA_ORG_KEY = $OrgKey
& $Annona policy pull "$Server/annona/policy"
if ($LASTEXITCODE -ne 0) { throw "Policy non scaricata o non valida: niente e' stato cambiato." }

# ── 5. Segreto del proxy (DPAPI: lo legge solo questo utente su questo PC) ────
$SecretFile = Join-Path $Home_ "proxy.secret"
if (-not (Test-Path $SecretFile)) {
  $bytes = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
  $plain = [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
  $ss = New-Object Security.SecureString; $plain.ToCharArray() | ForEach-Object { $ss.AppendChar($_) }
  $ss | ConvertFrom-SecureString | Set-Content $SecretFile
}

# ── 6. Avvio al login: daemon + policy ogni 6 ore + report settimanale ────────
Step "Avvio automatico"
$Machine = ($env:COMPUTERNAME -replace '[^\w.\-]', '-')
@"
# Generato da install-annona.ps1. Parte al login, nascosto.
`$ErrorActionPreference = 'Continue'
`$h = '$Home_'
`$env:Path = '$LocalBin;' + `$env:Path
`$env:ANNONA_PROXY_SECRET = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR((Get-Content "`$h\proxy.secret" | ConvertTo-SecureString)))
`$env:ANNONA_ORG_KEY = (Get-Content "`$h\org.key" -Raw).Trim()
`$env:ANNONA_REPORT_KEY = `$env:ANNONA_ORG_KEY
`$log = "`$h\logs"; New-Item -ItemType Directory -Force `$log | Out-Null
`$lastPull = [datetime]::MinValue
while (`$true) {
  if (((Get-Date) - `$lastPull).TotalHours -ge 6) {
    & '$Annona' policy pull '$Server/annona/policy' *>> "`$log\pull.log"; `$lastPull = Get-Date
    `$stamp = "`$h\report.last"
    if (-not (Test-Path `$stamp) -or ((Get-Date) - (Get-Item `$stamp).LastWriteTime).TotalDays -ge 7) {
      & '$Annona' report --days 7 --machine '$Machine' --push '$Server/annona/reports' *>> "`$log\report.log"
      if (`$LASTEXITCODE -eq 0) { Set-Content `$stamp (Get-Date -Format o) }
    }
  }
  `$d = Get-Process annona -ErrorAction SilentlyContinue
  if (-not `$d) { Start-Process '$Annona' -ArgumentList 'run','--no-cloud' -WindowStyle Hidden -RedirectStandardError "`$log\daemon.err.log" -RedirectStandardOutput "`$log\daemon.out.log" }
  Start-Sleep 30
}
"@ | Set-Content (Join-Path $Bin "annona-start.ps1") -Encoding UTF8

$sh = (New-Object -ComObject WScript.Shell).CreateShortcut($Startup)
$sh.TargetPath = "powershell.exe"
$sh.Arguments = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Bin\annona-start.ps1`""
$sh.WindowStyle = 7
$sh.Save()
Say "al login: $Startup"

# ── 7. claude-annona ──────────────────────────────────────────────────────────
Step "Comando claude-annona"
@"
# Claude Code attraverso Annona, per UNA sessione. Non cambia nessuna
# configurazione: per tornare indietro chiudi e apri ``claude``.
`$h = '$Home_'
try { Invoke-WebRequest 'http://127.0.0.1:7070/' -UseBasicParsing -TimeoutSec 2 | Out-Null } catch {
  if (-not `$_.Exception.Response) {
    Write-Host 'Annona non risponde. Non apro una sessione diretta da solo.'
    Write-Host 'Riavvia il PC, oppure lavora senza Annona sapendolo: claude'
    exit 1 } }
`$secret = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR((Get-Content "`$h\proxy.secret" | ConvertTo-SecureString)))
`$env:ANTHROPIC_BASE_URL = 'http://127.0.0.1:7070'
`$env:ANTHROPIC_CUSTOM_HEADERS = "X-Forwarded-Email: $Email``nX-Annona-Proxy-Secret: `$secret"
Write-Host 'Claude Code attraverso Annona. Per uscire: chiudi e apri claude.'
& claude @args
"@ | Set-Content (Join-Path $Bin "claude-annona.ps1") -Encoding UTF8
"@powershell -NoProfile -ExecutionPolicy Bypass -File `"%~dp0claude-annona.ps1`" %*" |
  Set-Content (Join-Path $Bin "claude-annona.cmd") -Encoding ASCII
$p = [Environment]::GetEnvironmentVariable("Path", "User")
if (($p -split ';') -notcontains $Bin) { [Environment]::SetEnvironmentVariable("Path", "$p;$Bin", "User") }

if ($InstallClaudeCode -and -not (Get-Command claude -ErrorAction SilentlyContinue)) {
  Step "Claude Code"
  powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://claude.ai/install.ps1 | iex"
}

# ── 8. Avvio e controllo ──────────────────────────────────────────────────────
Step "Avvio e controllo"
Start-Process powershell.exe -ArgumentList "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$Bin\annona-start.ps1`"" -WindowStyle Hidden
Start-Sleep 8
& $Annona doctor
$ok = $LASTEXITCODE -eq 0
Write-Host ""
if ($ok) {
  Write-Host "Pronto. $Email su $Machine ($Org, modello locale $LocalModel)." -ForegroundColor Green
  Write-Host "Apri un terminale nuovo e usa: claude-annona"
} else {
  Write-Host "Installato, ma il controllo ha trovato un problema: vedi sopra." -ForegroundColor Yellow
  exit 1
}
