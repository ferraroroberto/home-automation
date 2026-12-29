#Requires -Version 5.1
<#
.SYNOPSIS
    Pre-ship verification gate for this repo. One pass/fail pipeline.

.DESCRIPTION
    Runs, fail-fast:
      1. byte-compile     — every .py under app/ src/ tests/ scripts/ assets/ parses
      2. ratchets + unit  — fleet_ratchets.run_ratchets runs every enabled
                            .fleet.toml [<name>_ratchet] table in stage order
                            (whole tree, never routed; all of them run before the
                            verdict), then the fast backend suite (tests/,
                            excluding tests/e2e) inside the runtime write probe.
                            A stage that exits 3 is NOT CONFIRMED and fails,
                            never a pass or a skip. Each rule: docs/<name>-ratchet.md.
                            The test run is recorded in the unit ledger by
                            scripts/unit_ledger.py.
      2b. test value      — fleet_ratchets.test_value_ratchet reads that run and fails when
                            a test module new in the diff shows no value (the
                            `new-test-value` rule alone; .fleet.toml [test_value_ratchet]).
                            A NOT CONFIRMED result (exit 3) fails.
      3. pytest (e2e)     — diff-proportionate: the browser slice is routed by
                            scripts/classify_e2e.py against the .fleet.toml [e2e]
                            rules (skip / static / full), fail-safe to full
                            (the [e2e] table in .fleet.toml owns the rules)
                            Boots its own disposable instance per tests/e2e/conftest.py.
                            Stages 3-4 run inside their own runtime write probe
                            (--snapshot before, --probe after), which fails on any
                            untracked or ignored file they leave under a code folder.
      4. shot baseline    — scripts/shot_baseline.py: compares the screenshots the e2e
                            slice recaptured (tests/e2e/webapp/test_shot_baseline.py: phone +
                            desktop, light + dark) with the committed PNGs under
                            tests/e2e/shots, fails on a visible change, restores the
                            tree; runs the capture itself when the slice did not;
                            skipped with the browser suite and on CI; exit 3 is
                            NOT CONFIRMED and fails, never a pass.

    Anchors to the repo root, so run it from anywhere:  & .\scripts\verify-before-ship.ps1

    Verdict line: the last line on stdout is `GATE-RESULT: PASS` or
    `GATE-RESULT: FAIL`, on every path that can still run code. Never pipe the
    gate when its exit code matters (a pipeline reports its last command's
    status, so `... | tail -40` turns a red run green); a caller that cannot
    avoid a pipe asserts on that line. A run with no such line is not a pass.
#>
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"

# gate-verdict:begin
# The verdict is the last stdout line of every path that can still run code. A
# terminating error under the "Stop" preference above would otherwise print to
# stderr only and exit 1, leaving a piped caller an empty, apparently clean run,
# so the trap reports it on stdout first. Exit codes stay 0 (pass) and 1 (fail).
function Write-GateResult($verdict) {
    Write-Host "GATE-RESULT: $verdict"
}

function Complete-Gate([int]$Code) {
    Write-GateResult $(if ($Code -eq 0) { "PASS" } else { "FAIL" })
    exit $Code
}

trap {
    Write-Host ""
    Write-Host "[FAIL] the gate aborted on an unhandled error:" -ForegroundColor Red
    Write-Host ("       {0}" -f $_.Exception.Message) -ForegroundColor Red
    Complete-Gate 1
}

function Invoke-Stage {
    param([string]$Name, [scriptblock]$Body)
    Write-Host ""
    Write-Host ">> $Name" -ForegroundColor Cyan
    Log-Progress "==> phase: $Name"
    & $Body
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[FAIL] $Name (exit $LASTEXITCODE)" -ForegroundColor Red
        Log-Progress "FAILED: $Name (exit $LASTEXITCODE)"
        Complete-Gate 1
    }
    Write-Host "[PASS] $Name" -ForegroundColor Green
}
# gate-verdict:end

Set-Location (Join-Path $PSScriptRoot "..")

$py = ".\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Host "[FAIL] .venv not found at $py" -ForegroundColor Red
    Write-Host "       Create it and run: $py -m pip install -r requirements.txt -r requirements-dev.txt" -ForegroundColor Red
    Complete-Gate 1
}

. (Join-Path $PSScriptRoot "box_lock_gate.ps1"); Enter-BoxLockGate

# ---------------------------------------------------------- progress log
# Per-test timings on disk: phase markers from this
# script, START/DONE/FAILED lines from the pytest plugin tests/_progress_log.py
# (loaded with -p on the e2e run, enabled by HA_VERIFY_PROGRESS_LOG).
#
#   webapp/verify-progress.run.log  this checkout's live run, overwritten each
#                                   time -- names the active test if a run wedges.
#   webapp/verify-progress.log      in the PRIMARY checkout: every run that
#                                   reached the browser phase, appended, last
#                                   $progressHistoryRuns kept. .fleet.toml [e2e]
#                                   progress_log declares it, so /e2e-audit ranks
#                                   the suite by seconds and reads its red history.
#
# Only browser runs are appended, so a skip-tier run never displaces the
# last e2e timing; the history lives in the primary because a worktree is
# deleted when its issue ships. Both gitignored (webapp/*.log).
$progressHistoryRuns = 20
$progressHeader = "verify-before-ship run started"
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$progressLog = Join-Path (Get-Location) "webapp\verify-progress.run.log"
[void][System.IO.Directory]::CreateDirectory((Split-Path -Parent $progressLog))
[System.IO.File]::WriteAllText($progressLog, (
    "{0} {1}`n" -f $progressHeader, (Get-Date -Format "yyyy-MM-dd HH:mm:ss")
), $utf8NoBom)
$env:HA_VERIFY_PROGRESS_LOG = $progressLog
# The plugin's elapsed column counts from here, not from each pytest process.
$env:HA_VERIFY_PROGRESS_T0 = [string][DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
$e2eRan = $false

# Invariant culture: a comma-decimal locale would write "+  12,3s" next to the
# plugin's "+  12.3s".
function Format-Seconds([double]$Seconds) {
    $Seconds.ToString("0.0", [System.Globalization.CultureInfo]::InvariantCulture)
}

function Log-Progress([string]$Message) {
    [System.IO.File]::AppendAllText($progressLog, (
        "[{0} +{1,7}s] {2}`n" -f (Get-Date -Format "HH:mm:ss"), (Format-Seconds $sw.Elapsed.TotalSeconds), $Message
    ), $utf8NoBom)
}

# Append this run to the primary checkout's history, trimmed to the last
# $progressHistoryRuns runs. A named mutex serialises gates finishing at once
# in sibling worktrees, so neither append nor trim loses the other's run.
function Publish-ProgressLog {
    $commonDir = (& git rev-parse --path-format=absolute --git-common-dir 2>$null)
    if (-not $commonDir) { return }
    $historyLog = Join-Path (Split-Path -Parent $commonDir) "webapp\verify-progress.log"
    $run = [System.IO.File]::ReadAllText($progressLog, $utf8NoBom)
    # term-app-exempt: this app's fixed identifier
    $mutex = New-Object System.Threading.Mutex($false, "home-automation-verify-progress-log")
    $owned = $false
    try {
        $owned = $mutex.WaitOne(30000)
        if (-not $owned) { throw "another gate held the history lock for 30 s" }
        $old = if (Test-Path $historyLog) { [System.IO.File]::ReadAllText($historyLog, $utf8NoBom) } else { "" }
        $runs = [regex]::Split($old + $run, "(?m)^(?=$progressHeader )") | Where-Object { $_.Trim() }
        $kept = @($runs | Select-Object -Last $progressHistoryRuns)
        [void][System.IO.Directory]::CreateDirectory((Split-Path -Parent $historyLog))
        [System.IO.File]::WriteAllText($historyLog, ($kept -join ""), $utf8NoBom)
    } finally {
        if ($owned) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

$gateResult = "FAIL"
try {
    Invoke-Stage "byte-compile" { & $py -m compileall -q app src tests scripts assets }
    # The unit run is recorded in the run ledger, which the test value ratchet reads right
    # after. The ledger is this machine's history, shared by every worktree, so it sits
    # outside the tree.
    # term-app-exempt: the runtime-data folder slug every store here resolves its file under
    $tvState = & $py -c "from src.runtime_data import runtime_data_dir; print(runtime_data_dir('home-automation') / 'test-value')"
    if ($LASTEXITCODE -ne 0 -or -not $tvState) {
        Write-Host "[FAIL] the test value state folder could not be resolved (src.runtime_data)" -ForegroundColor Red
        Complete-Gate 1
    }
    $tvLedger = Join-Path $tvState "gate-unit-ledger.jsonl"
    $tvMap = Join-Path $tvState "test-value-coverage-map.json"
    $tvRun = [guid]::NewGuid().ToString("N")
    # --tests comes last: the runner takes everything after it as the test command.
    Invoke-Stage "ratchets + pytest (unit, non-e2e)" {
        & $py -m fleet_ratchets.run_ratchets --tests $py "scripts/unit_ledger.py" run --ledger $tvLedger --label gate --run-id $tvRun $py -m pytest -p scripts.unit_ledger_pytest tests -p no:cacheprovider --ignore=tests/e2e
    }
    Invoke-Stage "test value ratchet" {
        & $py -m fleet_ratchets.test_value_ratchet --rules new-test-value --ledger $tvLedger --run-id $tvRun --coverage-map $tvMap --probe-dir "scripts/spawn_probe"
    }
    # Runtime write probe for the browser phase, first half: what already sits
    # untracked or ignored under the code folders, so the probe after the e2e and
    # shot runs names only what they wrote.
    $runtimeWrite = "fleet_ratchets.runtime_write_ratchet"
    $runtimeSnapshot = Join-Path ([IO.Path]::GetTempPath()) "runtime-write-snapshot-$PID.json"
    Invoke-Stage "runtime write probe (snapshot)" { & $py -m $runtimeWrite --snapshot $runtimeSnapshot }

    # ---------------------------------------------------------------- e2e routing
    # Diff-proportionate e2e routing.
    # Instead of always running the whole tests/e2e
    # dual-projection suite, classify the branch's changed files vs main and run
    # a browser slice proportionate to the diff: backend/docs-only -> skip the
    # browser suite, inert static assets -> the narrow smoke target, real
    # UI/behaviour -> the full suite. Fail-safe: a mixed/ambiguous/unrecognized
    # diff (or no [e2e] table declared) runs the full suite. The path->tier rules
    # live in .fleet.toml [e2e]; scripts/classify_e2e.py is the mechanism. On CI
    # the full suite always runs -- the local gate is where routing is proven first.
    $tier = "full"; $e2eTarget = "tests/e2e"; $e2eBrowsers = ""; $routeReason = ""
    if ($env:CI -eq "true") {
        # Chromium only: WebKit runs nightly on the real Mac (project-scaffolding
        # nightly-mac), a more faithful engine than WebKit on a hosted Windows runner.
        $e2eBrowsers = "chromium"
        $routeReason = "CI always runs the full e2e suite, Chromium only"
    } else {
        $classifyOut = & $py "scripts/classify_e2e.py"
        $kv = @{}
        foreach ($line in $classifyOut) {
            if ($line -match '^(E2E_[A-Z_]+)=(.*)$') { $kv[$matches[1]] = $matches[2] }
        }
        if ($kv.ContainsKey("E2E_TIER") -and $kv["E2E_TIER"]) {
            $tier = $kv["E2E_TIER"]
            $e2eTarget = $kv["E2E_PYTEST_TARGET"]
            $e2eBrowsers = $kv["E2E_BROWSERS"]
            $routeReason = $kv["E2E_REASON"]
        } else {
            $routeReason = "classifier gave no verdict -- defaulting to full (fail-safe)"
        }
    }

    Log-Progress "e2e routing: tier=$tier reason=$routeReason"
    if ($tier -eq "skip") {
        Write-Host ""
        Write-Host ">> e2e routing: SKIP browser suite (no e2e surface touched)" -ForegroundColor Cyan
        Write-Host "   reason: $routeReason" -ForegroundColor DarkGray
        Write-Host "[PASS] pytest (e2e) - skipped, diff touches no e2e surface" -ForegroundColor Green
        Write-Host "[SKIP] shot baseline - no e2e surface touched, so no screen was recaptured or compared" -ForegroundColor DarkGray
    } else {
        Write-Host ""
        Write-Host ">> e2e routing: $tier" -ForegroundColor Cyan
        Write-Host "   reason: $routeReason" -ForegroundColor DarkGray
        # A surface slice over several modules arrives space-joined; pytest
        # needs each as its own argument.
        $e2eArgs = @($e2eTarget -split '\s+' | Where-Object { $_ }) + @("-p", "tests._progress_log")
        foreach ($b in ($e2eBrowsers -split ',' | Where-Object { $_ })) {
            $e2eArgs += @("--browser", $b)
        }
        # Browser-suite parallelism: every tier but the static smoke runs
        # on pytest-xdist workers, each booting its own disposable instance.
        # E2E_WORKERS overrides the count (0 or 1 = serial). `loadgroup` hands
        # tests out one at a time and keeps an xdist_group on one worker.
        $e2eWorkers = 4
        if ($env:E2E_WORKERS) {
            if ($env:E2E_WORKERS -notmatch '^\d+$') {
                throw "E2E_WORKERS must be a whole number of workers (0 or 1 = serial), got '$($env:E2E_WORKERS)'"
            }
            $e2eWorkers = [int]$env:E2E_WORKERS
        }
        # E2E_LIVE=1 adopts the running tray, which one browser at a time reads.
        if ($tier -eq "static" -or $env:E2E_LIVE -eq "1") { $e2eWorkers = 1 }
        if ($e2eWorkers -gt 1) { $e2eArgs += @("-n", "$e2eWorkers", "--dist", "loadgroup") }
        Log-Progress "e2e workers: $e2eWorkers"
        $label = if ($e2eBrowsers) { $e2eBrowsers } else { "suite-default" }
        $label += ", $e2eWorkers worker(s)"
        $e2eRan = $true
        # Taken before the run: a shot written after it was recaptured by it.
        $shotSince = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
        Invoke-Stage "pytest e2e (${tier}: $e2eTarget, $label)" { & $py -m pytest @e2eArgs }

        if ($tier -eq "static") {
            Write-Host "[SKIP] request budget on webkit - an inert-asset diff runs only the smoke target" -ForegroundColor DarkGray
        } else {
            # The Mac nightly runs the request-budget tests on WebKit, which the Chromium
            # slice above never does. 0 passed; 4 (WebKit not installed) and 5 (the repo
            # has no budget test) are "not run", printed as such and never as a pass;
            # anything else, 3 (not confirmed) included, fails the gate.
            Write-Host ""
            Write-Host ">> request budget on webkit" -ForegroundColor Cyan
            & $py "scripts/tools/webkit_budget_check.py"
            $webkitBudget = $LASTEXITCODE
            if ($webkitBudget -eq 0) {
                Write-Host "[PASS] request budget on webkit" -ForegroundColor Green
            } elseif ($webkitBudget -eq 4) {
                Write-Host "[NOT RUN] request budget on webkit - WebKit is not installed here, so the nightly's engine was not checked" -ForegroundColor Yellow
            } elseif ($webkitBudget -eq 5) {
                Write-Host "[NOT RUN] request budget on webkit - no request-budget test in this repo" -ForegroundColor Yellow
            } else {
                Write-Host "[FAIL] request budget on webkit (exit $webkitBudget)" -ForegroundColor Red
                Complete-Gate 1
            }
        }

        # Browser helpers this run left wedged mid-exit: its own state,
        # advisory, never folded into the PASS above — a wedge is unkillable
        # residue, not a test failure. Written by tests/e2e/conftest.py.
        $wedgedLine = Select-String -Path $progressLog -SimpleMatch "browser helpers newly wedged during this run:" |
            Select-Object -Last 1
        if (-not $wedgedLine) {
            Write-Host "[WARN] browser helpers newly wedged during this run: UNKNOWN (no count reported)" -ForegroundColor Yellow
        } elseif ($wedgedLine.Line -match "during this run: 0$") {
            Write-Host "[INFO] browser helpers newly wedged during this run: 0" -ForegroundColor DarkGray
        } else {
            $count = ($wedgedLine.Line -split "during this run: ", 2)[1]
            Write-Host "[WARN] browser helpers newly wedged during this run: $count - advisory, see #971" -ForegroundColor Yellow
        }

        # Screenshot baseline, last: compare what the slice just captured, or run
        # the capture itself when the slice did not reach it. Either way the
        # tree is restored. The baseline is this machine's rasteriser, so a
        # CI runner (different fonts) does not compare.
        if ($env:CI -eq "true") {
            Write-Host "[SKIP] shot baseline - the baseline is this machine's pixels, not a CI runner's" -ForegroundColor DarkGray
        } else {
            $sliceCaptured = ($e2eArgs -contains "tests/e2e") -or ($e2eArgs -contains "tests/e2e/webapp/test_shot_baseline.py")
            if ($sliceCaptured) {
                $since = $shotSince.ToString([Globalization.CultureInfo]::InvariantCulture)
                Invoke-Stage "shot baseline (compare)" { & $py "scripts/shot_baseline.py" --check-tree --since $since }
            } else {
                Invoke-Stage "shot baseline (capture + compare)" { & $py "scripts/shot_baseline.py" --baseline }
            }
        }
    }

    # Runtime write probe, second half: any file the e2e and shot runs left under a code folder.
    Invoke-Stage "runtime write probe" { & $py -m $runtimeWrite --probe $runtimeSnapshot }

    $gateResult = "PASS"
    Write-Host ""
    Write-Host "[PASS] all checks green - safe to ship." -ForegroundColor Green
} finally {
    Log-Progress ("gate finished ({0}) after {1}s" -f $gateResult, (Format-Seconds $sw.Elapsed.TotalSeconds))
    Remove-Item Env:\HA_VERIFY_PROGRESS_LOG, Env:\HA_VERIFY_PROGRESS_T0 -ErrorAction SilentlyContinue
    if ($e2eRan) {
        # Stderr, not stdout: this finally also runs after Complete-Gate's exit, and the
        # verdict must stay the last stdout line.
        try { Publish-ProgressLog } catch { [Console]::Error.WriteLine("   progress log not published: $($_.Exception.Message)") }
    }
}
Complete-Gate 0
