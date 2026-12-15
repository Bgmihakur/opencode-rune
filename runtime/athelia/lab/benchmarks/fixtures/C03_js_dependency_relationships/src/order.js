const pricing = require("./pricing.js");
const format = require("../util/format.js");

function total(order) {
  return format.money(pricing.price(order));
}
module.exports = { total };
