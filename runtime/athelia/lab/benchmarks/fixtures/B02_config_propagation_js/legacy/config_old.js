const OLD_DEFAULTS = { host: "0.0.0.0", port: 3000 };
module.exports = { loadConfig: () => ({ ...OLD_DEFAULTS, retryLimit: 1 }) };
