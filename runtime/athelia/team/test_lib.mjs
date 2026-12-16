// Minimal test runner (no external dependencies).

import fs from "node:fs";
import path from "node:path";

export function createSuite(name, outFile) {
    const results = [];
    let failed = 0;
    const suite = {
        name,
        async test(title, fn) {
            const t0 = Date.now();
            try {
                await fn();
                results.push({ name: title, ok: true, ms: Date.now() - t0 });
                console.log("PASS  " + title + "  (" + (Date.now() - t0) + " ms)");
            } catch (err) {
                failed += 1;
                const message = String(err && err.stack ? err.stack : err);
                results.push({ name: title, ok: false, ms: Date.now() - t0, error: message });
                console.log("FAIL  " + title + "\n      " + message.split("\n").slice(0, 6).join("\n      "));
            }
        },
        finish() {
            const ok = failed === 0;
            console.log((ok ? "SUITE PASS " : "SUITE FAIL ") + name + " (" + (results.length - failed) + "/" + results.length + ")");
            if (outFile) {
                fs.mkdirSync(path.dirname(outFile), { recursive: true });
                fs.writeFileSync(outFile, JSON.stringify({ suite: name, ok, passed: results.length - failed, total: results.length, results }, null, 2), "utf8");
            }
            if (!ok) process.exitCode = 1;
            return ok;
        }
    };
    return suite;
}

export function assert(cond, message) {
    if (!cond) throw new Error("Assertion failed: " + (message || "condition is false"));
}

export function assertEqual(actual, expected, message) {
    if (actual !== expected) throw new Error((message || "assertEqual") + ": expected " + JSON.stringify(expected) + ", got " + JSON.stringify(actual));
}

export function assertIncludes(haystack, needle, message) {
    if (!String(haystack).includes(needle)) throw new Error((message || "assertIncludes") + ": expected to include " + JSON.stringify(needle) + " in " + JSON.stringify(String(haystack).slice(0, 600)));
}

export function assertNotIncludes(haystack, needle, message) {
    if (String(haystack).includes(needle)) throw new Error((message || "assertNotIncludes") + ": did not expect " + JSON.stringify(needle));
}

export async function waitUntil(fn, timeoutMs = 20000, intervalMs = 80) {
    const t0 = Date.now();
    while (Date.now() - t0 < timeoutMs) {
        const v = await fn();
        if (v) return v;
        await new Promise((r) => setTimeout(r, intervalMs));
    }
    throw new Error("waitUntil timed out after " + timeoutMs + " ms");
}
