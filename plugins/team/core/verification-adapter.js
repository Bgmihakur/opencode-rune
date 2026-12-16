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
            return {
                ...base,
                exitCode,
                ok,
                timedOut,
                durationMs,
                outputTail,
                error: res && res.error ? String(res.error) : timedOut ? "verification command timed out after " + timeoutMs + " ms" : null
            };
        } catch (err) {
            return { ...base, durationMs: Date.now() - t0, error: redactSecrets(String(err && err.message ? err.message : err)), outputTail: "" };
        }
    }

    // Stable fingerprint used to bind a reviewer approval to a revision (revision = manifestDigest
    // + "|" + verificationFingerprint). It covers only the trusted verdict facts of the configured
    // command: the command text, exit code, pass/timeout/error state. It deliberately excludes the
    // log tail and duration, because real test runners print volatile timings ("Ran 5 tests in
    // 0.003s") or timestamps on every run; hashing those would give an unchanged workspace a new
    // revision on every recheck and invalidate valid approvals.
    fingerprint(result) {
        if (!result) return "none";
        if (result.skipped) return "skipped";
        return sha256Hex(JSON.stringify({
            v: 2,
            command: String(result.command || "").trim(),
            exitCode: typeof result.exitCode === "number" ? result.exitCode : null,
            ok: result.ok === true,
            timedOut: result.timedOut === true,
            errored: Boolean(result.error)
        }));
    }
}

module.exports = { VerificationAdapter, DEFAULT_TIMEOUT_MS, MAX_TIMEOUT_MS, OUTPUT_TAIL_CHARS };
