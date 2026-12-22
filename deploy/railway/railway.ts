// The Railway project. Preview with
//   railway config plan --file deploy/railway/railway.ts
// Replaces railway.toml, which Railway no longer accepts for new services.
// Code is uploaded with `railway up`, so no service declares a source.
import { defineRailway, preserve, project, service } from "railway/iac";

const python = {
  builder: "DOCKERFILE" as const,
  // Railway cannot pick a build target. It builds the last stage, which holds both
  // services, and the start commands below choose one.
  dockerfilePath: "deploy/Dockerfile.python",
};

const health = {
  healthcheck: "/health",
  healthcheckTimeout: 120,
  deploy: { restartPolicyType: "ON_FAILURE" as const, restartPolicyMaxRetries: 10 },
  replicas: 1,
};

// Used by both public services. Railway's edge overwrites this header, so a client cannot
// make it up. X-Forwarded-For is never read.
const shared = { APP_ENV: "production", SANDBOX_MODE: "1", CLIENT_IP_HEADER: "x-real-ip" };

export default defineRailway(() => {
  // No authentication: never give this service a public domain.
  const erp = service("erp-mock", {
    ...health,
    build: python,
    start: "python -m erp_mock",
    env: { PORT: "8001", DATABASE_URL: preserve() },
  });

  // One replica only: the lock between related writes is held in memory.
  const gate = service("gate", {
    ...health,
    build: python,
    start: "python -m gate",
    env: {
      ...shared,
      PORT: "8000",
      GATE_SERVICE_TOKEN: preserve(),
      // Only if you connect an agent of your own; see deploy/README.md.
      // GATE_AGENT_TOKEN: preserve(),
      DATABASE_URL: preserve(),
      ERP_URL: "http://${{erp-mock.RAILWAY_PRIVATE_DOMAIN}}:8001",
      GATE_MODE: "chillbill_full",
      ALLOW_MODE_OVERRIDE: "0",
      LLM_PROVIDER: "gemini",
      LLM_TEMPERATURE: "0",
      LLM_TIMEOUT_S: "60",
      LLM_DAILY_CALL_CAP: "500",
      LLM_DAILY_BUDGET_USD: preserve(),
      GEMINI_API_KEY: preserve(),
      AGENT_MODEL: preserve(),
      VERIFIER_MODEL: preserve(),
      JUDGE_MODEL: preserve(),
      LLM_PRICE_IN_PER_M: preserve(),
      LLM_PRICE_OUT_PER_M: preserve(),
    },
  });

  const ui = service("ui", {
    ...health,
    build: { builder: "DOCKERFILE", dockerfilePath: "deploy/Dockerfile.ui" },
    env: {
      ...shared,
      PORT: "3000",
      // Set once, on the gate.
      GATE_SERVICE_TOKEN: "${{gate.GATE_SERVICE_TOKEN}}",
      UI_PASSWORD: preserve(),
      GATE_URL: "http://${{gate.RAILWAY_PRIVATE_DOMAIN}}:8000",
    },
  });

  return project("chillbill", { resources: [erp, gate, ui] });
});
