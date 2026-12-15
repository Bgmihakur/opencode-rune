// Sliding window helpers for the reporting UI.
function isWithinWindow(value, min, max) {
  // BUG: boundaries are exclusive and reversed bounds are not handled.
  return value > min && value < max;
}

function chunkWindow(items, size) {
  // BUG: omits the final partial chunk and does not validate size.
  const out = [];
  for (let i = 0; i + size < items.length; i += size) {
    out.push(items.slice(i, i + size));
  }
  return out;
}

module.exports = { isWithinWindow, chunkWindow };
