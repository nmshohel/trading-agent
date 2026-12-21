<#
.SYNOPSIS
  Start the Exness MT5 terminal (if needed) and keep the trading worker running.

.DESCRIPTION
  Meant to run at Windows log-on (see register-autostart.ps1), hidden, in the same
  user session as the MT5 terminal: the MetaTrader5 Python API can only attach to a
  terminal running in the caller's desktop session, so a Windows service (session 0)
  cannot be used.

  1. Exits if a worker (python -m app.main) is already running: two workers would
     act on the same signals twice.
  2. Starts MT5 from MT5_TERMINAL_PATH in apps\worker\.env unless it is running,
     then waits for the terminal to settle.
  3. Runs the worker and restarts it 15 s after any exit, forever.
  Logs: <ProjectRoot>\logs\worker-<start time>.out.log / .err.log (kept 14 days),
  launcher.log for launcher events.
#>

param(
  [string]$ProjectRoot = "D:\AI-Project\trading-agent",
  [int]$Mt5WarmupSeconds = 30,
  [int]$RestartDelaySeconds = 15
)

$ErrorActionPreference = "Stop"
$WorkerDir = Join-Path $ProjectRoot "apps\worker"
$PythonExe = Join-Path $WorkerDir ".venv\Scripts\python.exe"
$EnvFile = Join-Path $WorkerDir ".env"
$LogDir = Join-Path $ProjectRoot "logs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$LauncherLog = Join-Path $LogDir "launcher.log"

function Write-LauncherLog([string]$Message) {
  $line = "{0:yyyy-MM-dd HH:mm:ss} {1}" -f (Get-Date), $Message
  Add-Content -Path $LauncherLog -Value $line -Encoding utf8
}

function Get-WorkerProcesses {
  Get-CimInstance Win32_Process -Filter "name='python.exe'" |
    Where-Object { $_.CommandLine -match '-m app\.main' }
}

function Get-Mt5Path {
  $default = "C:\Program Files\MetaTrader 5\terminal64.exe"
  if (-not (Test-Path $EnvFile)) { return $default }
  $line = Get-Content $EnvFile | Where-Object { $_ -match '^\s*MT5_TERMINAL_PATH\s*=' } |
    Select-Object -First 1
  if (-not $line) { return $default }
  return ($line -split '=', 2)[1].Trim().Trim('"').Trim("'")
}

# One launcher per session
$mutex = New-Object System.Threading.Mutex($false, "Local\TradingAgentLauncher")
if (-not $mutex.WaitOne(0)) {
  Write-LauncherLog "Another launcher is already running - exiting."
  exit 0
}

try {
  if (-not (Test-Path $PythonExe)) {
    Write-LauncherLog "Worker virtualenv not found at $PythonExe - exiting."
    exit 1
  }
  if (Get-WorkerProcesses) {
    Write-LauncherLog "A worker is already running - exiting (no duplicate worker)."
    exit 0
  }

  $mt5Exe = Get-Mt5Path
  $mt5Name = [System.IO.Path]::GetFileNameWithoutExtension($mt5Exe)
  $running = Get-Process -Name $mt5Name -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -eq $mt5Exe }
  if (-not $running) {
    if (Test-Path $mt5Exe) {
      Write-LauncherLog "Starting MT5 terminal: $mt5Exe"
      Start-Process -FilePath $mt5Exe
      Start-Sleep -Seconds $Mt5WarmupSeconds
    } else {
      Write-LauncherLog "MT5 terminal not found at $mt5Exe - the worker will retry connecting."
    }
  } else {
    Write-LauncherLog "MT5 terminal already running (PID $($running.Id -join ', '))."
  }

  while ($true) {
    # Drop logs older than 14 days
    Get-ChildItem $LogDir -Filter "worker-*.log" -ErrorAction SilentlyContinue |
      Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-14) } |
      Remove-Item -Force -ErrorAction SilentlyContinue

    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $out = Join-Path $LogDir "worker-$stamp.out.log"
    $err = Join-Path $LogDir "worker-$stamp.err.log"
    Write-LauncherLog "Starting worker (log worker-$stamp.*.log)."
    $proc = Start-Process -FilePath $PythonExe `
      -ArgumentList "-u", "-m", "app.main", "--poll-interval", "2.0" `
      -WorkingDirectory $WorkerDir `
      -RedirectStandardOutput $out -RedirectStandardError $err `
      -WindowStyle Hidden -PassThru -Wait
    Write-LauncherLog "Worker exited with code $($proc.ExitCode); restarting in $RestartDelaySeconds s."
    Start-Sleep -Seconds $RestartDelaySeconds
    if (Get-WorkerProcesses) {
      Write-LauncherLog "Another worker appeared meanwhile - launcher exiting."
      exit 0
    }
  }
} finally {
  $mutex.ReleaseMutex()
}
