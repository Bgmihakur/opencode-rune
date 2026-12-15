const DEFAULTS = { host: "127.0.0.1", port: 8080, logLevel: "info" };

function loadConfig(env = process.env) {
  return {
    host: env.APP_HOST || DEFAULTS.host,
    port: Number(env.APP_PORT || DEFAULTS.port),
    logLevel: env.APP_LOG_LEVEL || DEFAULTS.logLevel,
  };
}

module.exports = { DEFAULTS, loadConfig };
