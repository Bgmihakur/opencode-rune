const assert = require("assert");
const { loadConfig } = require("../src/config");
assert.strictEqual(loadConfig({}).retryLimit, 3);
assert.strictEqual(loadConfig({ APP_RETRY_LIMIT: "0" }).retryLimit, 0);
assert.strictEqual(loadConfig({ APP_RETRY_LIMIT: "5" }).retryLimit, 5);
console.log("config tests passed");
