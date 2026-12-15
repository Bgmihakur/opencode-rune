function searchProducts(products, query) {
  const q = String(query || "").toLowerCase();
  return products.filter((p) => String(p.name || "").toLowerCase().includes(q));
}

function filterProducts(products, filters = {}) {
  // BUG: ignores all filters and just returns a copy.
  return products.slice();
}

module.exports = { searchProducts, filterProducts };
