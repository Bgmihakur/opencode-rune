const assert = require("assert");
const { filterProducts } = require("../src/catalog.js");
const items = [
  { name: "Desk Lamp", category: "Home", price: 40, inStock: true },
  { name: "Lamp Shade", category: "home", price: 15, inStock: false },
  { name: "Floor Lamp", category: "Home", price: 90, inStock: true },
];
const res = filterProducts(items, { category: "home", minPrice: 15, maxPrice: 40, inStock: true });
assert.deepStrictEqual(res.map((x) => x.name), ["Desk Lamp"]);
console.log("filter tests passed");
