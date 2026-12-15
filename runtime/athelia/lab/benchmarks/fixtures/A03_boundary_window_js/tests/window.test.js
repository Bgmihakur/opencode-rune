const assert = require("assert");
const { isWithinWindow, chunkWindow } = require("../window.js");
assert.strictEqual(isWithinWindow(10, 10, 20), true);
assert.deepStrictEqual(chunkWindow([1, 2, 3, 4], 2), [[1, 2], [3, 4]]);
console.log("window tests passed");
