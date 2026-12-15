function execute(job, config) {
  // BUG: ignores config.retryLimit and hardcodes the old retry budget.
  return { job, retryLimit: 2, maxAttempts: 3 };
}

module.exports = { execute };
