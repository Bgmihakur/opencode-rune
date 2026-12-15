const { loadConfig } = require("./config");
const { execute } = require("./worker");

function createServer(overrides = {}, env = process.env) {
  const base = loadConfig(env);
  const config = { ...base, ...overrides };
  return {
    config,
    run(job) {
      return execute(job, config);
    },
  };
}

module.exports = { createServer };
