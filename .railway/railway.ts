// Railway infrastructure for PO Agent (ADR 0008, runbook docs/runbooks/railway.md).
//
// Preview:  cd .railway; railway config plan    (values redacted)
// Apply:    only after the owner approved that exact plan.
//
// Rules: no Railway UUIDs or generated *.up.railway.app domains here; secrets are
// never written here: they use preserve() and are set by the owner in the dashboard.
// Every variable a service has must be declared here (preserve() for secrets): `apply`
// removes variables that exist only in the dashboard.
// Tests: railway.test.ts (`pnpm test`, CI `images` job) evaluate this program.
import { defineRailway, github, preserve, project, service } from "railway/iac";
import type { VariableValue } from "railway/iac";

const REPO = "shalevAIdeveloper/po-agent";

// Each service tracks the branch named like the Railway environment (`dev`) and
// deploys a push only after the GitHub Actions runs on that commit passed
// (`checkSuites`; incl. CI `ci-ok`, and `migrate` when that commit changes
// migrations), and only when its watch paths changed. Was false until the
// Dockerfiles were on `dev` (0.5c, PR #11). Runbook §6: gate check, emergency stop.
const GITHUB_AUTODEPLOY = true;

// Per Railway environment: the Supabase project, the API's APP_ENV (apps/api AppEnv:
// dev | prod; Railway's `production` is APP_ENV=prod), and whether the worker may hold
// the Supabase secret key (pilot gate P4, ADR 0013: dev only; never with APP_ENV=prod,
// where the worker and the API refuse to start with it). Only `dev` exists until pilot
// gate P1.
interface EnvironmentTarget {
  supabaseUrl: string;
  appEnv: "dev" | "prod";
  workerSupabaseSecretKey: boolean;
}

const ENVIRONMENTS: Record<string, EnvironmentTarget> = {
  dev: {
    supabaseUrl: "https://ynscpsuhflxyklsfhdei.supabase.co",
    appEnv: "dev",
    workerSupabaseSecretKey: true,
  },
};

// The models the committed eval baseline was measured with (apps/api/evals/baseline.json
// `models`; railway.test.ts keeps them equal). A model change is a prompt/model PR with
// its own eval run, never a dashboard edit.
const LLM_MODELS = { extraction: "claude-sonnet-5-5", mapping: "claude-haiku-5-5" };

// The extraction call's settings the committed recordings were made with
// (apps/api/evals/recordings/run.json `extraction`; railway.test.ts keeps them equal).
// Declared although they equal the code defaults, so the eval condition is explicit and a
// dashboard edit can't drift from it (M1 PR 16a, Q-PR16a-2).
const LLM_EXTRACTION_SETTINGS = { effort: "medium", maxOutputTokens: "16000" };

// Cost guards (OD14). The per-org daily spend cap, in USD, read by the worker
// (app/config.py: 0 < x <= COST_LIMIT_MAX_USD = 50; required once extraction is on, else
// exit 7; M1-DEPLOY-COST-LIMIT). The per-org daily upload cap, read by the api
// (DAILY_LIMIT_MIN..MAX = 1..1000; the api refuses to start outside local without it,
// M1-DEPLOY-VARS). Not declared on purpose: STORAGE_BUCKET (a constant in app/storage.py,
// Q-PR13-7) and WORKER_LEASE_SECONDS (the code validates it against the LLM timeouts; a
// pinned value would stop the worker the day a timeout grows, Q-PR16a-2).
const COST_GUARDS = { dailyCostLimitUsd: "5", dailyUploadsPerOrg: "200" };

// The worker's variables (ADR 0013 "Secrets and variables per service"). The file exports
// only the default program (what the Railway CLI evaluates); tests go through it.
function workerEnv(
  target: EnvironmentTarget,
  shared: { databaseCaCert: VariableValue; webOrigin: string },
): Record<string, string | VariableValue> {
  if (target.workerSupabaseSecretKey && target.appEnv !== "dev") {
    throw new Error("P4: the Supabase secret key is allowed on the dev worker only.");
  }
  return {
    APP_ENV: target.appEnv,
    LOG_LEVEL: "INFO",
    // po_worker (ADR 0013) through the Supavisor session pooler (TLS): the worker's own
    // role, never the api's po_api. Set by the owner only (M1 PR 16b).
    DATABASE_URL: preserve(),
    DATABASE_CA_CERT: shared.databaseCaCert,
    SUPABASE_URL: target.supabaseUrl,
    WEB_ORIGIN: shared.webOrigin,
    // Storage access until P4 closes (ADR 0013): dev only.
    ...(target.workerSupabaseSecretKey ? { SUPABASE_SECRET_KEY: preserve() } : {}),
    // A dedicated key with a workspace spend cap (ADR 0011); the worker only.
    LLM_API_KEY: preserve(),
    LLM_PROVIDER: "anthropic",
    LLM_EXTRACTION_MODEL: LLM_MODELS.extraction,
    LLM_MAPPING_MODEL: LLM_MODELS.mapping,
    LLM_EFFORT: LLM_EXTRACTION_SETTINGS.effort,
    LLM_MAX_OUTPUT_TOKENS: LLM_EXTRACTION_SETTINGS.maxOutputTokens,
    EXTRACTION_DAILY_COST_LIMIT_USD: COST_GUARDS.dailyCostLimitUsd,
    // On from 16b step 9 (railway.md 8.2; M1 plan). Setting it back to "false" is the
    // kill switch: the worker then makes no query and no call.
    EXTRACTION_ENABLED: "true",
  };
}

// Same region as Supabase (us-east-1) to keep DB round trips short.
const REGION = "us-east4-eqdc4a";

export default defineRailway((ctx) => {
  const envName = ctx.environment ?? ctx.environmentName ?? "";
  const target = Object.hasOwn(ENVIRONMENTS, envName) ? ENVIRONMENTS[envName] : undefined;
  if (!target) {
    // Fail closed: `production` is brought up deliberately at P1, not by accident.
    throw new Error(`No configuration for Railway environment "${envName}" (only: dev).`);
  }
  const { supabaseUrl, appEnv } = target;

  const source = (rootDirectory: string, watch: string[]) =>
    GITHUB_AUTODEPLOY
      ? {
          source: github(REPO, { branch: envName, rootDirectory, checkSuites: true }),
          build: { builder: "DOCKERFILE" as const, watchPatterns: watch },
        }
      : { rootDirectory, build: { builder: "DOCKERFILE" as const } };

  const apiWatch = ["/apps/api/app/**", "/apps/api/pyproject.toml", "/apps/api/uv.lock",
    "/apps/api/Dockerfile", "/apps/api/.dockerignore"];

  // Railway resolves ${{service.VAR}} references when it starts a deployment.
  const webOrigin = "https://${{web.RAILWAY_PUBLIC_DOMAIN}}";
  const apiUrl = "https://${{api.RAILWAY_PUBLIC_DOMAIN}}";

  const api = service("api", {
    ...source("apps/api", apiWatch),
    healthcheck: "/health",
    healthcheckTimeout: 60,
    replicas: { [REGION]: 1 },
    deploy: { restartPolicyType: "ON_FAILURE", restartPolicyMaxRetries: 5, drainingSeconds: 15 },
    env: {
      APP_ENV: appEnv,
      LOG_LEVEL: "INFO",
      // po_api through the Supavisor session pooler (TLS). Set by the owner only.
      DATABASE_URL: preserve(),
      // Supabase CA (PEM, public): the API verifies the DB certificate + hostname.
      DATABASE_CA_CERT: preserve(),
      SUPABASE_URL: supabaseUrl,
      // sb_publishable_... (public; preserved for clarity, ADR 0013). Set by the owner.
      SUPABASE_PUBLISHABLE_KEY: preserve(),
      WEB_ORIGIN: webOrigin,
      // Set by hand before the m1/engine -> dev merge (railway.md §8.1), same value.
      EXTRACTION_DAILY_LIMIT_PER_ORG: COST_GUARDS.dailyUploadsPerOrg,
    },
  });

  // The worker must be exec'ed (ADR 0012). Railway documents that a Dockerfile service's
  // start command overrides the ENTRYPOINT in exec form (no shell), so Python is PID 1.
  // The worker refuses a shell parent at startup (plan D6, fail closed); 16b reads the
  // deploy logs (`worker.process`). Keep this a plain command, never `sh -c ...`.
  const worker = service("worker", {
    ...source("apps/api", apiWatch),
    start: "python -m app.worker",
    replicas: { [REGION]: 1 },
    deploy: { restartPolicyType: "ON_FAILURE", restartPolicyMaxRetries: 5, drainingSeconds: 15 },
    env: workerEnv(target, { databaseCaCert: api.env.DATABASE_CA_CERT, webOrigin }),
  });

  const web = service("web", {
    ...source("apps/web", ["/apps/web/src/**", "/apps/web/package.json",
      "/apps/web/pnpm-lock.yaml", "/apps/web/pnpm-workspace.yaml", "/apps/web/next.config.ts",
      "/apps/web/tsconfig.json", "/apps/web/Dockerfile", "/apps/web/.dockerignore",
      "/apps/web/public/**", "/apps/web/postcss.config.*", "/apps/web/components.json"]),
    healthcheck: "/healthz",
    healthcheckTimeout: 60,
    // One replica: the auth rate limits are in memory (ADR 0009). Move them to a shared
    // store before raising this.
    replicas: { [REGION]: 1 },
    deploy: { restartPolicyType: "ON_FAILURE", restartPolicyMaxRetries: 5, drainingSeconds: 15 },
    // Public values only (inlined into the browser bundle at build time).
    env: {
      NEXT_PUBLIC_API_URL: apiUrl,
      NEXT_PUBLIC_SUPABASE_URL: supabaseUrl,
      // sb_publishable_... of the same Supabase project; set by the owner.
      NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY: preserve(),
    },
  });

  return project("po-agent", { resources: [api, worker, web] });
});
