const tax = require("./tax.js");

function price(order) {
  return order.amount + tax.calculate(order.amount);
}
module.exports = { price };
