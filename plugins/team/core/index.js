// Public surface of the Athelia Team execution core (UI-independent, CommonJS).

module.exports = {
    util: require("./util"),
    teamConfig: require("./team-config"),
    protocol: require("./protocol"),
    ledger: require("./ledger"),
    budget: require("./budget-controller"),
    verification: require("./verification-adapter"),
    session: require("./session-adapter"),
    journal: require("./recovery-journal"),
    review: require("./review-controller"),
    prompts: require("./prompts"),
    orchestrator: require("./orchestrator"),
    coordinator: require("./coordinator")
};
