#Requires -Version 5.1
<#
.SYNOPSIS
    Pre-ship verification gate for home-automation. One pass/fail pipeline.

.DESCRIPTION
    Runs, fail-fast:
      1. byte-compile     — every .py under app/ src/ tests/ scripts/ assets/ parses
      2. static ratchet   — no new duplicate block (jscpd via npx), unused
                            import/variable (ruff F401,F841) or ruff bug (B) /
                            security (S) finding (S113 strict) beyond
                            .static-ratchet-baseline.json. Whole tree, never
                            routed; exit 3 (a detector could not run) is
                            NOT CONFIRMED and fails, never a pass or a skip.
      3. docs ratchet     — README.md within its byte budget and no new history
                            marker (issue reference, dated or changelog heading)
                            in README.md / docs/**/*.md beyond
                            .docs-ratchet-baseline.json. Whole tree, never
                            routed; exit 3 is NOT CONFIRMED and fails.
      4. comment ratchet  — no product-code file's count of #NNN issue-reference
                            comments rises beyond .comment-ratchet-baseline.json.
                            Whole tree, never routed; exit 3 is NOT CONFIRMED
                            and fails.
      5. structure ratchet — no new file over 1,000 lines, function over 100 lines
                            or directory over 40 modules, no baselined one growing
                            past .structure-ratchet-baseline.json, no src -> app
                            import, and the root folders match .fleet.toml `shape`
                            plus `extra_roots`. Whole tree, never routed; exit 3
                            is NOT CONFIRMED and fails.
      6. instruction ratchet — no instruction file (CLAUDE.md, AGENTS.md, skills) gains
                            a prompt-audit lint hit or passes its size cap beyond
                            .instruction-ratchet-baseline.json. Whole tree, never
                            routed; exit 3 is NOT CONFIRMED and fails.
      7. doc refs ratchet — no README.md / CLAUDE.md / docs/**/*.md reference to a
                            repo path, python -m module, relative link or loopback
                            port that does not exist, beyond
                            .doc-refs-ratchet-baseline.json. Whole tree, never
                            routed; exit 3 is NOT CONFIRMED and fails.
      8. dead code ratchet — no new function, class or method that nothing in the
                            tree references, beyond .dead-code-ratchet-baseline.json.
                            Whole tree, never routed; exit 3 is NOT CONFIRMED and
                            fails.
      9. conventions ratchet — no file's count of a no-window, logging-not-print,
                            no-drive-path or secret-compare hit rises beyond
                            .conventions-ratchet-baseline.json. Whole tree, never
                            routed; exit 3 is NOT CONFIRMED and fails.
     10b. runtime write ratchet — no file's count of write targets resolving under a
                            code folder (src, app, scripts, assets) rises
                            beyond .runtime-write-ratchet-baseline.json. Whole tree,
                            never routed; exit 3 is NOT CONFIRMED and fails.
     10c. usage track ratchet — no file's count of untracked controls, untracked
                            sheets or built ids rises beyond
                            .usage-track-ratchet-baseline.json, and the usage log is
                            wired. Whole tree, never routed; exit 3 is NOT CONFIRMED
                            and fails.
     10d. ux surface ratchet — no surface root without a constant data-surface id, no
                            id without an entry in docs/ux-surfaces.yaml, no entry no
                            element carries, no id on two surfaces, no link to an id
                            with no entry, and a docs/ux-surface-map.md page that is
                            what the map generates, beyond
                            .ux-surface-ratchet-baseline.json. Whole tree, never
                            routed; exit 3 is NOT CONFIRMED and fails.
     10e. request budget ratchet — no file's count of a fixed-rate browser poll, a poll
                            under the 2 s floor, an undeclared fast server loop, a
                            directory walk in a request handler, a submit to the shared
                            default pool, or a web app without the request-timing
                            middleware rises beyond .request-budget-ratchet-baseline.json.
                            Whole tree, never routed; exit 3 is NOT CONFIRMED and fails.
     10f. probe fake ratchet — no declared process or port probe without a test faking
                            each platform, beyond .ratchets/probe-fake.json, and no
                            probe changed with no change to a test that imports it.
                            Prints MAC_NIGHTLY: unverified when the diff touches a
                            probe. Exit 3 is NOT CONFIRMED and fails.
     10g. personal data ratchet — no tracked file's count of absolute local paths,
                            personal email addresses, owner-handle values or
                            machine-local term-list hits rises beyond
                            .ratchets/personal-data.json (LICENSE excluded). Whole
                            tree, never routed; exit 3 (a rule unknown, as with no
                            term list, or a file unreadable) is NOT CONFIRMED and
                            fails.
     11. pytest (non-e2e) — the fast backend suite (tests/, excluding tests/e2e);
                            stages 11-13 run inside the runtime write probe
                            (--snapshot before, --probe after), which fails on any
                            untracked or ignored file they leave under a code folder
     12. pytest (e2e)    — diff-proportionate: the browser slice is routed by
                            scripts/classify_e2e.py against the .fleet.toml [e2e]
                            rules (skip / static / full), fail-safe to full
                            (the [e2e] table in .fleet.toml owns the rules)
                            Boots its own disposable instance per tests/e2e/conftest.py.
     13. shot baseline   — scripts/shot_baseline.py: compares the screenshots the e2e
                            slice recaptured (tests/e2e/test_shot_baseline.py: phone +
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
    # The wrapper maps the script's exit 3 to NOT CONFIRMED (tests/ratchets/test_static_ratchet_gate.py
    # pins it); call it, never scripts/static_ratchet.py directly.
    Invoke-Stage "static ratchet" { & $py -m scripts.static_ratchet_gate }
    # Same exit-3 mapping for the docs ratchet (tests/ratchets/test_docs_ratchet_gate.py).
    Invoke-Stage "docs ratchet" { & $py -m scripts.docs_ratchet_gate }
    # Same exit-3 mapping for the comment ratchet (tests/ratchets/test_comment_ratchet_gate.py).
    Invoke-Stage "comment ratchet" { & $py -m scripts.comment_ratchet_gate }
    # Same exit-3 mapping for the structure ratchet (tests/ratchets/test_structure_ratchet_gate.py).
    Invoke-Stage "structure ratchet" { & $py -m scripts.structure_ratchet_gate }
    # Same exit-3 mapping for the instruction ratchet (tests/ratchets/test_instruction_ratchet_gate.py).
    Invoke-Stage "instruction ratchet" { & $py -m scripts.instruction_ratchet_gate }
    # Same exit-3 mapping for the doc-refs ratchet (tests/ratchets/test_doc_refs_ratchet_gate.py).
    Invoke-Stage "doc refs ratchet" { & $py -m scripts.doc_refs_ratchet_gate }
    # Same exit-3 mapping for the dead-code ratchet (tests/ratchets/test_dead_code_ratchet_gate.py).
    Invoke-Stage "dead code ratchet" { & $py -m scripts.dead_code_ratchet_gate }
    # Same exit-3 mapping for the conventions ratchet (tests/ratchets/test_conventions_ratchet_gate.py).
    Invoke-Stage "conventions ratchet" { & $py -m scripts.conventions_ratchet_gate }
    # Same exit-3 mapping for the runtime write ratchet (tests/ratchets/test_runtime_write_ratchet_gate.py).
    Invoke-Stage "runtime write ratchet" { & $py -m scripts.runtime_write_ratchet_gate }
    # Same exit-3 mapping for the usage track ratchet (tests/ratchets/test_usage_track_ratchet_gate.py).
    Invoke-Stage "usage track ratchet" { & $py -m scripts.usage_track_ratchet_gate }
    # Same exit-3 mapping for the UX surface ratchet (tests/ratchets/test_ux_surface_ratchet_gate.py).
    Invoke-Stage "ux surface ratchet" { & $py -m scripts.ux_surface_ratchet_gate }
    # Same exit-3 mapping for the request budget ratchet (tests/ratchets/test_request_budget_ratchet_gate.py).
    Invoke-Stage "request budget ratchet" { & $py -m scripts.request_budget_ratchet_gate }
    # Same exit-3 mapping for the windows-only ratchet (tests/ratchets/test_windows_only_ratchet_gate.py).
    Invoke-Stage "windows only ratchet" { & $py -m scripts.windows_only_ratchet_gate }
    # Same exit-3 mapping for the probe fake ratchet (tests/ratchets/test_probe_fake_ratchet_gate.py).
    Invoke-Stage "probe fake ratchet" { & $py -m scripts.probe_fake_ratchet_gate }
    # Design lint: a new design-system contract finding, or a vendored UI file edited here, fails the ship; exit 3 (not confirmed) fails too.
    Invoke-Stage "design lint ratchet" { & $py "scripts/design_lint_ratchet.py" }
    Invoke-Stage "glossary ratchet" { & $py "scripts/glossary_ratchet.py" }
    # Exit 3 (a rule unknown or a file unreadable) is non-zero, so the stage fails on it.
    Invoke-Stage "personal data ratchet" { & $py "scripts/personal_data_ratchet.py" }
    Invoke-Stage "security ratchet" { & $py "scripts/security_ratchet.py" }
    # Runtime write probe, first half: what already sits untracked or ignored under the
    # code folders, so the probe after the test runs names only what they wrote. The
    # script's own --snapshot/--probe modes; the static stage above goes through the wrapper.
    $runtimeWrite = "scripts/runtime_write_ratchet.py"
    $runtimeSnapshot = Join-Path ([IO.Path]::GetTempPath()) "runtime-write-snapshot-$PID.json"
    Invoke-Stage "runtime write probe (snapshot)" { & $py $runtimeWrite --snapshot $runtimeSnapshot }
    Invoke-Stage "pytest (unit, non-e2e)" { & $py -m pytest tests -p no:cacheprovider --ignore=tests/e2e }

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
            Write-Host "[WARN] browser helpers newly wedged during this run: $count - advisory, see home-automation#971" -ForegroundColor Yellow
        }

        # Screenshot baseline, last: compare what the slice just captured, or run
        # the capture itself when the slice did not reach it. Either way the
        # tree is restored. The baseline is this machine's rasteriser, so a
        # CI runner (different fonts) does not compare.
        if ($env:CI -eq "true") {
            Write-Host "[SKIP] shot baseline - the baseline is this machine's pixels, not a CI runner's" -ForegroundColor DarkGray
        } else {
            $sliceCaptured = ($e2eArgs -contains "tests/e2e") -or ($e2eArgs -contains "tests/e2e/test_shot_baseline.py")
            if ($sliceCaptured) {
                $since = $shotSince.ToString([Globalization.CultureInfo]::InvariantCulture)
                Invoke-Stage "shot baseline (compare)" { & $py "scripts/shot_baseline.py" --check-tree --since $since }
            } else {
                Invoke-Stage "shot baseline (capture + compare)" { & $py "scripts/shot_baseline.py" --baseline }
            }
        }
    }

    # Runtime write probe, second half: any file the unit, e2e and shot runs left under a code folder.
    Invoke-Stage "runtime write probe" { & $py $runtimeWrite --probe $runtimeSnapshot }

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
