async function processItems(items, worker, options = {}) {
  // BUG: fire-and-forget async callbacks; returns early, loses order, ignores errors and concurrency limit.
  const results = [];
  items.forEach(async (item, idx) => {
    results[idx] = await worker(item, idx);
  });
  return results;
}

module.exports = { processItems };
