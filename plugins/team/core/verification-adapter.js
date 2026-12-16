// Trusted verification adapter. Commands come only from user configuration; models can never
// choose or alter them. The platform adapter is responsible for spawning with a sanitized
// environment (no API keys/tokens/secrets) and a hard timeout.

const { clip, redactSecrets, sha256Hex, makeId, isoTime } = require("./util");

const DEFAULT_TIMEOUT_MS = 120000;
const MAX_TIMEOUT_MS = 300000;
const OUTPUT_TAIL_CHARS = 8000;

function tail(text, max) {
    const s = String(text == null ? "" : text);
    return s.length > max ? "…[truncated " + (s.length - max) + " chars]\n" + s.slice(s.length - max) : s;
}

// Extracts stable verification facts from trusted command output when a known test runner format
// is recognized (unittest verbose, pytest, TAP). Returns null when the format is not recognized;
// timings, timestamps, paths and incidental formatting are deliberately ignored.
function parseTestSummary(output) {
    const text = String(output || "");
    const lines = text.split(/\r?\n/);
    const ids = [];
    let passed = 0, failed = 0, skipped = 0, total = null;
    let unit = false, pyt = false, tap = false;
    for (const raw of lines) {
        const line = raw.trim();
        if (!line) continue;
        let m = /^(.+?) \(([^)]+)\) \.\.\. (ok|FAIL|ERROR|skipped.*)$/.exec(line);
        if (m) {
            unit = true;
            const id = String(m[2] || m[1]).trim();
            ids.push(id);
            if (m[3] === "ok") passed += 1;
            else if (m[3].startsWith("skipped")) skipped += 1;
            else failed += 1;
            continue;
        }
        if ((m = /^Ran (\d+) tests? in /.exec(line))) { total = Number(m[1]); unit = true; continue; }
        if ((m = /^(tests\/\S+::\S+|\S+\.py::\S+)\s+(PASSED|FAILED|SKIPPED|ERROR|XFAIL|XPASS)\b/.exec(line))) {
            pyt = true;
            ids.push(m[1]);
            if (m[2] === "PASSED" || m[2] === "XPASS") passed += 1;
            else if (m[2] === "SKIPPED" || m[2] === "XFAIL") skipped += 1;
            else failed += 1;
            continue;
        }
        if (/^\d+ (passed|failed|skipped|error)/.test(line) && /\b(passed|failed|skipped|error)/.test(line) && pyt) {
            const pm = /(\d+) passed/.exec(line); const fm = /(\d+) failed/.exec(line); const sm = /(\d+) skipped/.exec(line); const em = /(\d+) error/.exec(line);
            if (pm) passed = Math.max(passed, Number(pm[1]));
            if (fm) failed = Math.max(failed, Number(fm[1]));
            if (sm) skipped = Math.max(skipped, Number(sm[1]));
            if (em) failed = Math.max(failed, Number(em[1]));
            continue;
        }
        if ((m = /^(not ok|ok) (\d+) - (.+)$/.exec(line))) {
            tap = true;
            ids.push(m[3].trim());
            if (m[3].startsWith("not ok")) failed += 1; else passed += 1;
        }
    }
    if (!unit && !pyt && !tap) return null;
    const uniq = Array.from(new Set(ids)).sort();
    const recognizedTotal = total != null ? total : (passed + failed + skipped);
    return {
        total: recognizedTotal,
        passed,
        failed,
        skipped,
        identitiesCount: uniq.length,
        identitiesDigest: uniq.length ? sha256Hex(uniq.join("\n")) : null
    };
}

class VerificationAdapter {
    constructor(platform) {
        this.platform = platform;
    }

    async run(opts) {
        const command = String((opts && opts.command) || "").trim();
        const cwd = String((opts && opts.cwd) || "");
        const timeoutMs = Math.max(1000, Math.min(MAX_TIMEOUT_MS, Number(opts && opts.timeoutMs) || DEFAULT_TIMEOUT_MS));
        const nowMs = opts && typeof opts.nowMs === "number" ? opts.nowMs : Date.now();
        const base = {
            id: makeId("ver"),
            ts: isoTime(nowMs),
            command,
            cwd,
            scope: (opts && opts.scope) || "workspace",
            skipped: false,
            exitCode: null,
            ok: false,
            timedOut: false,
            durationMs: 0,
            outputTail: "",
            error: null
        };
        if (!command) {
            return { ...base, skipped: true, ok: true, skipReason: "no verification command configured" };
        }
        if (!this.platform || typeof this.platform.runShell !== "function") {
            return { ...base, error: "verification platform adapter is unavailable" };
        }
        const t0 = Date.now();
        try {
            const res = await this.platform.runShell({ command, cwd, timeoutMs, stripSecrets: true });
            const durationMs = res && typeof res.durationMs === "number" ? res.durationMs : Date.now() - t0;
            const exitCode = res && typeof res.exitCode === "number" ? res.exitCode : res && res.timedOut ? 124 : 1;
            const combined = [res && res.stdout ? String(res.stdout) : "", res && res.stderr ? String(res.stderr) : ""].filter(Boolean).join("\n");
            const outputTail = clip(redactSecrets(tail(combined, OUTPUT_TAIL_CHARS)), OUTPUT_TAIL_CHARS + 200);
            const timedOut = Boolean(res && res.timedOut);
            const ok = !timedOut && exitCode === 0 && !(res && res.error);
            const testSummary = parseTestSummary(combined);
            return {
                ...base,
                exitCode,
                ok,
                timedOut,
                durationMs,
                outputTail,
                facts: { testSummary },
                error: res && res.error ? String(res.error) : timedOut ? "verification command timed out after " + timeoutMs + " ms" : null
            };
        } catch (err) {
            return { ...base, durationMs: Date.now() - t0, error: redactSecrets(String(err && err.message ? err.message : err)), outputTail: "" };
        }
    }

    // Stable fingerprint used to bind a reviewer approval to a revision (revision = manifestDigest
    // + "|" + verificationFingerprint). It covers stable trusted verification facts only:
    // command text, exit code, pass/timeout/error state, parsed test identities/counts
    // (total/passed/failed/skipped + digest of executed test identities) and the acceptance
    // configuration digest (objective/acceptance criteria revision + configured command).
    // It deliberately excludes log tails, durations and timestamps: real test runners print
    // volatile timings ("Ran 5 tests in 0.003s") on every run, which must not invalidate an
    // unchanged revision — while a materially different verification outcome (different tests run,
    // counts, failures, skips or changed requirements) changes the fingerprint and forces re-review.
    fingerprint(result, opts) {
        if (!result) return "none";
        if (result.skipped) return "skipped";
        const ts = result.facts && result.facts.testSummary ? result.facts.testSummary : null;
        const acd = (opts && opts.acceptanceConfigDigest) || (result.facts && result.facts.acceptanceConfigDigest) || null;
        return sha256Hex(JSON.stringify({
            v: 3,
            command: String(result.command || "").trim(),
            exitCode: typeof result.exitCode === "number" ? result.exitCode : null,
            ok: result.ok === true,
            timedOut: result.timedOut === true,
            errored: Boolean(result.error),
            tests: ts ? { total: ts.total, passed: ts.passed, failed: ts.failed, skipped: ts.skipped, identitiesCount: ts.identitiesCount, identitiesDigest: ts.identitiesDigest } : null,
            acceptanceConfigDigest: acd
        }));
    }
}

module.exports = { VerificationAdapter, parseTestSummary, DEFAULT_TIMEOUT_MS, MAX_TIMEOUT_MS, OUTPUT_TAIL_CHARS };
