const assert = require("assert");
const { processItems } = require("../src/queue.js");
(async () => {
  const items = [1, 2, 3];
  const res = await processItems(items, async (x) => { await new Promise((r) => setTimeout(r, 5)); return x * 2; });
  assert.deepStrictEqual(res, [2, 4, 6]);
  console.log("queue tests passed");
})().catch((e) => { console.error(e); process.exit(1); });
