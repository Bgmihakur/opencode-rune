// Deprecated copy from an old dashboard. Do not use.
function isWithinWindow(value, min, max) { return value > min && value < max; }
function chunkWindow(items, size) { return [items.slice(0, size)]; }
module.exports = { isWithinWindow, chunkWindow };
