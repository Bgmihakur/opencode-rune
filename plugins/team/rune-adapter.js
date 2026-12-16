// Rune presentation/platform adapter for the ATH-ELIA-ARCH-03 execution core.
// Bridges Rune host services (Server, Process, Store, System) to the pure core and implements the
// workspace manifest, verification shell and runtime team-session registry through supervised
// child processes (plugin JS has no filesystem access).

const DEFAULT_EXCLUDES = [".git", "node_modules", ".venv", "venv", "__pycache__", "target", ".athelia", ".ief", ".rpi"];

function utf8Bytes(str) {
    const s = String(str == null ? "" : str);
    const out = [];
    for (let i = 0; i < s.length; i++) {
        let c = s.charCodeAt(i);
        if (c >= 0xd800 && c <= 0xdbff && i + 1 < s.length) {
            const n = s.charCodeAt(i + 1);
            if (n >= 0xdc00 && n <= 0xdfff) { c = 0x10000 + ((c - 0xd800) << 10) + (n - 0xdc00); i++; }
        }
        if (c < 0x80) out.push(c);
        else if (c < 0x800) out.push(0xc0 | (c >> 6), 0x80 | (c & 63));
        else if (c < 0x10000) out.push(0xe0 | (c >> 12), 0x80 | ((c >> 6) & 63), 0x80 | (c & 63));
        else out.push(0xf0 | (c >> 18), 0x80 | ((c >> 12) & 63), 0x80 | ((c >> 6) & 63), 0x80 | (c & 63));
    }
    return out;
}

function base64Utf8(str) {
    const bytes = utf8Bytes(str);
    const chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let out = "";
    for (let i = 0; i < bytes.length; i += 3) {
        const b0 = bytes[i], b1 = i + 1 < bytes.length ? bytes[i + 1] : 0, b2 = i + 2 < bytes.length ? bytes[i + 2] : 0;
        out += chars[b0 >> 2] + chars[((b0 & 3) << 4) | (b1 >> 4)] + (i + 1 < bytes.length ? chars[((b1 & 15) << 2) | (b2 >> 6)] : "=") + (i + 2 < bytes.length ? chars[b2 & 63] : "=");
    }
    return out;
}

const PS_MANIFEST = String.raw`
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$root = [IO.Path]::GetFullPath($env:ATHELIA_WS)
$excl = @($env:ATHELIA_EXCLUDES -split ',' | Where-Object { $_ })
$maxBytes = 5242880
$files = [ordered]@{}
$excluded = New-Object System.Collections.ArrayList
function Test-Secret([string]$rel, [string]$name) {
  $b = $name.ToLowerInvariant()
  if ($b -in @('.env.example', '.env.sample', '.env.template')) { return $false }
  if ($b -eq '.env' -or $b.StartsWith('.env.') -or $b -in @('.npmrc', '.pypirc', 'credentials', 'credentials.json', 'secrets.json', 'id_rsa', 'id_ed25519')) { return $true }
  foreach ($e in @('.pem', '.key', '.p12', '.pfx', '.keystore', '.jks')) { if ($b.EndsWith($e)) { return $true } }
  if ($b.StartsWith('id_rsa') -or $b.StartsWith('id_ed25519')) { return $true }
  if ($rel -match '(^|/)(secrets?|credentials?)/' -and $b -match '\.(json|txt|ya?ml|env|ini|toml)$') { return $true }
  return $false
}
function Walk([string]$dir, [string]$relDir) {
  $entries = @(Get-ChildItem -LiteralPath $dir -Force -ErrorAction SilentlyContinue | Sort-Object Name)
  foreach ($e in $entries) {
    $rel = if ($relDir -eq '') { $e.Name } else { "$relDir/$($e.Name)" }
    $isLink = [bool]($e.Attributes -band [IO.FileAttributes]::ReparsePoint)
    if ($isLink) { [void]$excluded.Add(@{ path = $rel; reason = 'symlink_or_junction_not_followed' }); continue }
    if ($e.PSIsContainer) {
      if ($excl -contains $e.Name) { [void]$excluded.Add(@{ path = "$rel/"; reason = 'excluded_directory' }); continue }
      Walk $e.FullName $rel
      continue
    }
    if (Test-Secret $rel $e.Name) { [void]$excluded.Add(@{ path = $rel; reason = 'secret_or_local_environment_file'; size = $e.Length; mtimeMs = [long]([DateTimeOffset]$e.LastWriteTimeUtc).ToUnixTimeMilliseconds() }); continue }
    if ($e.Length -gt $maxBytes) { [void]$excluded.Add(@{ path = $rel; reason = "too_large:$($e.Length)"; size = $e.Length; mtimeMs = [long]([DateTimeOffset]$e.LastWriteTimeUtc).ToUnixTimeMilliseconds() }); continue }
    try {
      $hash = (Get-FileHash -LiteralPath $e.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
      $files[$rel] = $hash
    } catch {
      [void]$excluded.Add(@{ path = $rel; reason = 'read_failed' })
    }
  }
}
Walk $root ''
$sb = New-Object System.Text.StringBuilder
foreach ($kv in $files.GetEnumerator()) { [void]$sb.Append($kv.Key + ':' + $kv.Value + [char]10) }
$sha = [Security.Cryptography.SHA256]::Create()
$digest = -join ($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($sb.ToString())) | ForEach-Object { $_.ToString('x2') })
@{ digest = $digest; files = $files; excluded = $excluded } | ConvertTo-Json -Depth 6 -Compress
`;

const PS_WRITE_REGISTRY = String.raw`
$ErrorActionPreference = 'Stop'
$rt = $env:ATHELIA_RUNTIME_DIR
if (-not $rt -or $rt.Trim() -eq '') { $rt = Join-Path $env:USERPROFILE '.athelia/runtime' }
New-Item -ItemType Directory -Force -Path $rt | Out-Null
$payload = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:ATHELIA_TEAM_REGISTRY_B64)) | ConvertFrom-Json
$target = Join-Path $rt 'team-sessions.json'
$merged = [ordered]@{}
if (Test-Path -LiteralPath $target) {
  try {
    $existing = Get-Content -LiteralPath $target -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($existing -and $existing.sessions) {
      foreach ($p in $existing.sessions.PSObject.Properties) {
        $entry = $p.Value
        # Keep entries owned by other concurrent runs; only this run's entries are replaced/removed.
        if ($entry -and $entry.runId -and $entry.runId -ne $payload.runId) { $merged[$p.Name] = $entry }
      }
    }
  } catch { }
}
if ($payload.entries) {
  foreach ($p in $payload.entries.PSObject.Properties) { $merged[$p.Name] = $p.Value }
}
$doc = @{ sessions = $merged } | ConvertTo-Json -Depth 8 -Compress
$tmp = $target + '.' + $PID + '.' + [Guid]::NewGuid().ToString('N') + '.tmp'
[IO.File]::WriteAllText($tmp, $doc, (New-Object Text.UTF8Encoding($false)))
Move-Item -LiteralPath $tmp -Destination $target -Force
Write-Output 'ok'
`;

function truncateOut(s, max) {
    const t = String(s == null ? "" : s);
    return t.length > max ? t.slice(t.length - max) : t;
}

class RuneProcessPlatform {
    constructor(Process, App, logger) {
        this.Process = Process;
        this.App = App;
        this.logger = logger || (() => {});
        this.isWin = !App || App.Platform === "windows" || App.Platform == null;
    }

    async runProcess(program, args, spec) {
        if (!this.Process || typeof this.Process.RunAsync !== "function") throw new Error("Rune Process service is unavailable");
        const res = await this.Process.RunAsync({ program, args, cwd: spec.cwd, env: spec.env || {}, timeout: spec.timeoutSec || 120, stderrFile: true });
        return {
            ok: Boolean(res && res.ok),
            exitCode: res && typeof res.code === "number" ? res.code : res && res.timedOut ? 124 : 1,
            stdout: res && res.stdout ? String(res.stdout) : "",
            stderr: res && res.stderr ? String(res.stderr) : "",
            timedOut: Boolean(res && res.timedOut),
            error: res && res.error ? String(res.error) : null
        };
    }

    async runPowerShell(script, spec) {
        return this.runProcess("powershell.exe", ["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script], spec);
    }

    async runShell(spec) {
        const command = String(spec.command || "");
        const cwd = spec.cwd || "";
        const timeoutSec = Math.max(1, Math.ceil((Number(spec.timeoutMs) || 120000) / 1000));
        if (this.isWin) {
            // Secrets are removed from the shell environment. Python bytecode caches are isolated
            // from the workspace (PYTHONDONTWRITEBYTECODE + a fresh PYTHONPYCACHEPREFIX): CPython
            // timestamp pycs are keyed by (mtime seconds, size), so a same-second same-size fix
            // would otherwise re-run stale bytecode from the previous verification.
            const script = "$ErrorActionPreference='Continue'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-ChildItem Env: | Where-Object { $_.Name -match '(?i)(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH|COOKIE)' } | ForEach-Object { Remove-Item -Path ('Env:' + $_.Name) -ErrorAction SilentlyContinue }; $env:ATHELIA_TEAM_VERIFICATION='1'; $env:PYTHONDONTWRITEBYTECODE='1'; $env:PYTHONPYCACHEPREFIX=(Join-Path $env:TEMP ('athelia-verify-pycache-' + [Guid]::NewGuid().ToString('N'))); & $env:ComSpec /d /s /c $env:ATHELIA_VERIFY_CMD; exit $LASTEXITCODE";
            const res = await this.runPowerShell(script, { cwd, env: { ATHELIA_VERIFY_CMD: command }, timeoutSec });
            return { exitCode: res.exitCode, stdout: truncateOut(res.stdout, 200000), stderr: truncateOut(res.stderr, 200000), timedOut: res.timedOut, error: res.error || undefined, durationMs: 0 };
        }
        const wrapped = "unset OPENCODE_API_KEY PROXY_API_KEY OPENAI_API_KEY ANTHROPIC_API_KEY GOOGLE_GENERATIVE_AI_API_KEY VELONA_API_KEY SUBQ_API_KEY 2>/dev/null; ATHELIA_TEAM_VERIFICATION=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPYCACHEPREFIX=\"${TMPDIR:-/tmp}/athelia-verify-pycache-$$-$RANDOM\" " + command;
        const res = await this.runProcess("/bin/sh", ["-c", wrapped], { cwd, env: {}, timeoutSec });
        return { exitCode: res.exitCode, stdout: truncateOut(res.stdout, 200000), stderr: truncateOut(res.stderr, 200000), timedOut: res.timedOut, error: res.error || undefined, durationMs: 0 };
    }
}

class RuneWorkspaceAdapter {
    constructor(platform, logger) {
        this.platform = platform;
        this.logger = logger || (() => {});
    }

    async manifest(workspace) {
        if (!this.platform.isWin) {
            // Best-effort POSIX manifest (path + mtime-free sha256 via shasum); secret/dep exclusions.
            const cmd = "cd \"$ATHELIA_WS\" && find . -type f -not -path './.git/*' -not -path './node_modules/*' -not -path './.venv/*' -not -path './venv/*' -not -path './__pycache__/*' -not -path './target/*' -not -name '.env' -not -name '.env.*' -print0 | sort -z | xargs -0 shasum -a 256";
            const res = await this.platform.runProcess("/bin/sh", ["-c", cmd], { env: { ATHELIA_WS: workspace }, timeoutSec: 60 });
            if (!res.ok) throw new Error("workspace scan failed: " + (res.stderr || res.error || "exit " + res.exitCode));
            const files = {};
            for (const line of res.stdout.split(/\r?\n/)) {
                const m = /^([0-9a-f]{64})\s+\*?\.\/(.+)$/.exec(line.trim());
                if (m) files[m[2]] = m[1];
            }
            const sorted = {};
            for (const k of Object.keys(files).sort()) sorted[k] = files[k];
            const digest = coreDigest(sorted);
            return { digest, files: sorted, excluded: [] };
        }
        const excludes = DEFAULT_EXCLUDES.join(",");
        const res = await this.platform.runPowerShell(PS_MANIFEST, { env: { ATHELIA_WS: workspace, ATHELIA_EXCLUDES: excludes }, timeoutSec: 90 });
        if (!res.ok) throw new Error("workspace scan failed: " + truncateOut((res.stderr || res.stdout || res.error || ("exit " + res.exitCode)).trim(), 500));
        const text = String(res.stdout || "").trim();
        let parsed = null;
        try { parsed = JSON.parse(text); } catch { parsed = null; }
        if (!parsed || typeof parsed !== "object" || typeof parsed.files !== "object") throw new Error("workspace scan returned unreadable output");
        const files = {};
        for (const k of Object.keys(parsed.files || {}).sort()) files[k.replace(/\\/g, "/")] = String(parsed.files[k]).toLowerCase();
        const excluded = Array.isArray(parsed.excluded) ? parsed.excluded : [];
        const tracked = excluded
            .filter((e) => e && e.mtimeMs != null && (String(e.reason || "").startsWith("too_large:") || e.reason === "secret_or_local_environment_file"))
            .map((e) => e.path + "|" + String(e.reason).split(":")[0] + "|" + e.size + "|" + e.mtimeMs)
            .sort();
        const excludedDigest = require("./core/util").sha256Hex(JSON.stringify(tracked));
        return { digest: String(parsed.digest || ""), files, excluded, excludedDigest };
    }

    async capture(workspace) {
        const m = await this.manifest(workspace);
        // Direct-edit modes (M2) do not copy the workspace; change evidence uses the manifest and engine session diffs.
        return { ...m, dir: null };
    }

    async diff() {
        return "";
    }
}

function coreDigest(files) {
    // Fallback digest for POSIX manifest (not used on Windows); deterministic string digest.
    const lines = Object.keys(files).sort().map((k) => k + ":" + files[k] + "\n").join("");
    // Lightweight non-cryptographic digest would be wrong for revision binding; use core util sha256.
    return require("./core/util").sha256Hex(lines);
}

function createRuneServices(ctx) {
    const Server = ctx.GetService("Server");
    const Process = ctx.GetService("Process");
    const Store = ctx.GetService("Store");
    const App = ctx.GetService("App");
    const System = ctx.GetService("System");
    const request = async (method, path, body) => {
        const res = await Server.RequestAsync(method, path, body);
        return res || { ok: false, status: 0, json: null, text: "", error: "empty server response" };
    };
    const logger = (...args) => {
        try { console.log("[team]", ...args); } catch { /* ignore */ }
    };
    const platform = new RuneProcessPlatform(Process, App, logger);
    const workspace = new RuneWorkspaceAdapter(platform, logger);
    let queuedRegistrySig = "";
    let registryChain = Promise.resolve();
    const syncTeamSessions = (run) => {
        if (!run) return;
        const entries = {};
        const terminal = ["completed", "cancelled", "failed", "needs_intervention", "needs_attention", "discarded"].includes(run.status);
        if (!terminal) {
            // Quantize the expiry to a 15-minute window so repeated state persists with identical
            // entries do not spawn a PowerShell write each time (only real changes hit the disk).
            const windowMs = 15 * 60 * 1000;
            const expiresAt = Math.floor((Date.now() + 6 * 3600 * 1000) / windowMs) * windowMs + windowMs;
            for (const key of Object.keys(run.sessions || {})) {
                const s = run.sessions[key];
                if (!s || !s.sessionId) continue;
                if (s.readOnly || s.role === "reviewer" || s.role === "orchestrator") {
                    entries[s.sessionId] = { runId: run.runId, role: s.role || "reviewer", readOnly: true, allowNetworkTools: false, allowedTools: ["read", "glob", "grep", "list"], expiresAt };
                }
            }
        }
        // Merge semantics: other concurrent runs' entries are preserved; only entries owned by this
        // run are replaced (while active) or removed (on terminal states). Each payload is the
        // complete state for this run, so superseded queued writes are skipped and only the latest
        // state is written (keeps terminal cleanup prompt even after many state changes).
        const json = JSON.stringify({ runId: run.runId, entries });
        if (json === queuedRegistrySig) return;
        queuedRegistrySig = json;
        registryChain = registryChain.then(async () => {
            if (json !== queuedRegistrySig) return;
            try {
                if (platform.isWin) {
                    const b64 = base64Utf8(json);
                    const res = await platform.runPowerShell(PS_WRITE_REGISTRY, { env: { ATHELIA_TEAM_REGISTRY_B64: b64 }, timeoutSec: 20 });
                    if (!res.ok) { queuedRegistrySig = ""; logger("failed to write team-sessions registry", truncateOut(res.stderr || res.error || "", 300)); }
                }
            } catch (err) {
                queuedRegistrySig = "";
                logger("failed to write team-sessions registry", String(err));
            }
        });
        return registryChain;
    };
    const clock = {
        now: () => Date.now(),
        sleep: (ms) => new Promise((resolve) => {
            try { task.delay(Math.max(0.005, (Number(ms) || 50) / 1000), () => resolve()); } catch { setTimeout(resolve, Math.max(1, Number(ms) || 50)); }
        })
    };
    return { Server, Process, Store, App, System, request, platform, workspace, clock, syncTeamSessions, logger };
}

module.exports = { createRuneServices, RuneProcessPlatform, RuneWorkspaceAdapter, base64Utf8, DEFAULT_EXCLUDES };
