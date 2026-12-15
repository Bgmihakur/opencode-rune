async function processItems(items, worker) {
  return Promise.all(items.map(worker));
}
module.exports = { processItems };
