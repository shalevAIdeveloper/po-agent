// Tests over the evaluated Railway program (M1 PR 11, plan Q-PR11-8 / Q-PR11-10).
// Run: cd .railway; pnpm test   (node --test; Node strips the types, no build step)
// No Railway API call: the program is evaluated locally with the SDK's own context.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, it } from "node:test";

import { createRailwayContext, preserve, project } from "railway/iac";

// railway.ts exports only its default program (what the Railway CLI evaluates).
import program from "./railway.ts";

interface Variable {
  type: string;
  value?: string;
  resource?: string;
  output?: string;
}

interface Service {
  name: string;
  deploy?: {
    startCommand?: string;
    multiRegionConfig?: Record<string, { numReplicas?: number }>;
  };
  variables: Record<string, Variable>;
}

const PRESERVE = preserve();
const SECRETS = ["SUPABASE_SECRET_KEY", "LLM_API_KEY"];

async function evaluate(environment: string): Promise<Map<string, Service>> {
  const definition = await program(createRailwayContext({ environment }), project);
  const services = new Map<string, Service>();
  for (const resource of definition.resources as unknown as Service[]) {
    services.set(resource.name, resource);
  }
  return services;
}

async function dev(name: string): Promise<Service> {
  const service = (await evaluate("dev")).get(name);
  assert.ok(service, `no service ${name}`);
  return service;
}

function baselineModels(): { extraction: string; mapping: string } {
  const path = new URL("../apps/api/evals/baseline.json", import.meta.url);
  const baseline = JSON.parse(readFileSync(path, "utf8")) as {
    models: { extraction: string; mapping: string };
  };
  return baseline.models;
}

function recordedExtraction(): { effort: string; max_output_tokens: number } {
  const path = new URL("../apps/api/evals/recordings/run.json", import.meta.url);
  const run = JSON.parse(readFileSync(path, "utf8")) as {
    extraction: { effort: string; max_output_tokens: number };
  };
  return run.extraction;
}

function literal(service: Service, name: string): string {
  const variable = service.variables[name];
  assert.ok(variable, `${service.name}.${name} is not declared`);
  assert.equal(variable.type, "literal", `${service.name}.${name}`);
  assert.equal(typeof variable.value, "string", `${service.name}.${name}`);
  return variable.value as string;
}

// Variables that must never reach a deployed service: local-only switches (the worker
// refuses a real provider without ALLOW_LIVE_LLM locally, LLM_FAKE_SCRIPT drives the e2e
// fake), raw provider variables, JWT secrets, and settings this PR decided not to declare
// (Q-PR16a-1/2).
function neverDeclared(name: string): boolean {
  return (
    ["ALLOW_LIVE_LLM", "LLM_FAKE_SCRIPT", "STORAGE_BUCKET", "WORKER_LEASE_SECONDS"].includes(name) ||
    name.startsWith("ANTHROPIC_") ||
    name.endsWith("JWT_SECRET")
  );
}

describe("the program", () => {
  it("evaluates for dev with exactly api, worker and web", async () => {
    assert.deepEqual([...(await evaluate("dev")).keys()].sort(), ["api", "web", "worker"]);
  });

  it("refuses an environment it has no configuration for (production comes at P1)", async () => {
    for (const environment of ["production", "prod", "", "toString"]) {
      await assert.rejects(evaluate(environment), /No configuration for Railway environment/);
    }
  });

  it("recognises preserve() as the SDK's marker", () => {
    assert.deepEqual(PRESERVE, { type: "preserve" });
  });
});

describe("worker", () => {
  it("runs exactly one replica", async () => {
    const worker = await dev("worker");
    const regions = worker.deploy?.multiRegionConfig ?? {};
    assert.deepEqual(Object.values(regions), [{ numReplicas: 1 }]);
  });

  it("starts with the plain exec-form command, no shell (ADR 0012, Q-PR11-7)", async () => {
    assert.equal((await dev("worker")).deploy?.startCommand, "python -m app.worker");
  });

  it("holds its secrets only as preserve(): DATABASE_URL, SUPABASE_SECRET_KEY, LLM_API_KEY", async () => {
    const { variables } = await dev("worker");
    for (const name of ["DATABASE_URL", "SUPABASE_SECRET_KEY", "LLM_API_KEY"]) {
      assert.deepEqual(variables[name], PRESERVE, name);
    }
  });

  it("no longer references the api's DATABASE_URL (po_api); the CA stays the api's", async () => {
    const { variables } = await dev("worker");
    assert.deepEqual(variables.DATABASE_CA_CERT, {
      type: "reference",
      resource: "service.api",
      output: "DATABASE_CA_CERT",
    });
    const references = Object.entries(variables).filter(([, v]) => v.type === "reference");
    assert.deepEqual(references.map(([name]) => name), ["DATABASE_CA_CERT"]);
  });

  it("turns extraction on in dev (16b step 9) and uses the anthropic provider", async () => {
    const { variables } = await dev("worker");
    assert.deepEqual(variables.EXTRACTION_ENABLED, { type: "literal", value: "true" });
    assert.deepEqual(variables.LLM_PROVIDER, { type: "literal", value: "anthropic" });
  });

  it("uses exactly the model ids of the committed eval baseline", async () => {
    const models = baselineModels();
    const { variables } = await dev("worker");
    assert.deepEqual(variables.LLM_EXTRACTION_MODEL, { type: "literal", value: models.extraction });
    assert.deepEqual(variables.LLM_MAPPING_MODEL, { type: "literal", value: models.mapping });
  });

  it("declares exactly the expected variables", async () => {
    const { variables } = await dev("worker");
    assert.deepEqual(Object.keys(variables).sort(), [
      "APP_ENV",
      "DATABASE_CA_CERT",
      "DATABASE_URL",
      "EXTRACTION_DAILY_COST_LIMIT_USD",
      "EXTRACTION_ENABLED",
      "LLM_API_KEY",
      "LLM_EFFORT",
      "LLM_EXTRACTION_MODEL",
      "LLM_MAPPING_MODEL",
      "LLM_MAX_OUTPUT_TOKENS",
      "LLM_PROVIDER",
      "LOG_LEVEL",
      "SUPABASE_SECRET_KEY",
      "SUPABASE_URL",
      "WEB_ORIGIN",
    ]);
  });
});

describe("cost guards and the eval condition (M1 PR 16a)", () => {
  it("worker: a daily spend cap of 5 USD, a decimal with 0 < x <= 50 (OD14, M1-DEPLOY-COST-LIMIT)", async () => {
    const value = literal(await dev("worker"), "EXTRACTION_DAILY_COST_LIMIT_USD");
    assert.equal(value, "5");
    assert.match(value, /^[0-9]+(\.[0-9]{1,2})?$/);
    assert.ok(Number(value) > 0 && Number(value) <= 50, value);
  });

  it("api: a daily upload cap of 200, an integer in 1..1000 (OD14, M1-DEPLOY-VARS)", async () => {
    const value = literal(await dev("api"), "EXTRACTION_DAILY_LIMIT_PER_ORG");
    assert.equal(value, "200");
    assert.match(value, /^[1-9][0-9]*$/);
    assert.ok(Number(value) >= 1 && Number(value) <= 1000, value);
  });

  it("each cap lives only on the service that reads it", async () => {
    const services = await evaluate("dev");
    const holders = (name: string) =>
      [...services.values()].filter((s) => name in s.variables).map((s) => s.name);
    assert.deepEqual(holders("EXTRACTION_DAILY_COST_LIMIT_USD"), ["worker"]);
    assert.deepEqual(holders("EXTRACTION_DAILY_LIMIT_PER_ORG"), ["api"]);
    assert.deepEqual(holders("EXTRACTION_ENABLED"), ["worker"]);
  });

  it("worker: effort and max output tokens equal the committed recordings (run.json)", async () => {
    const recorded = recordedExtraction();
    const worker = await dev("worker");
    assert.equal(literal(worker, "LLM_EFFORT"), recorded.effort);
    assert.equal(literal(worker, "LLM_MAX_OUTPUT_TOKENS"), String(recorded.max_output_tokens));
  });

  it("no service declares a local-only, raw provider, JWT secret or undeclared-by-design variable", async () => {
    for (const service of (await evaluate("dev")).values()) {
      const found = Object.keys(service.variables).filter(neverDeclared);
      assert.deepEqual(found, [], service.name);
    }
  });
});

describe("P4: the Supabase secret key is dev only (Q-PR11-10)", () => {
  // Only `dev` is configured; every other environment (production comes at P1) fails
  // closed, so no prod-target worker can declare the key. When production is added, add
  // its case here: evaluate("production") must have no worker SUPABASE_SECRET_KEY.
  it("the dev worker has it, as preserve(), with APP_ENV=dev", async () => {
    const { variables } = await dev("worker");
    assert.deepEqual(variables.SUPABASE_SECRET_KEY, PRESERVE);
    assert.deepEqual(variables.APP_ENV, { type: "literal", value: "dev" });
  });

  it("no service but the worker declares it", async () => {
    for (const service of (await evaluate("dev")).values()) {
      if (service.name === "worker") continue;
      assert.equal("SUPABASE_SECRET_KEY" in service.variables, false, service.name);
    }
  });

  it("no environment with APP_ENV=prod evaluates today", async () => {
    for (const environment of ["production", "prod", "staging"]) {
      await assert.rejects(evaluate(environment), /No configuration for Railway environment/);
    }
  });
});

describe("api and web", () => {
  it("api: SUPABASE_PUBLISHABLE_KEY is preserve(); no secret key and no LLM variable", async () => {
    const { variables } = await dev("api");
    assert.deepEqual(variables.SUPABASE_PUBLISHABLE_KEY, PRESERVE);
    assert.deepEqual(variables.DATABASE_URL, PRESERVE);
    const forbidden = Object.keys(variables).filter(
      (name) => SECRETS.includes(name) || name.startsWith("LLM_"),
    );
    assert.deepEqual(forbidden, []);
  });

  it("api declares exactly the expected variables", async () => {
    const { variables } = await dev("api");
    assert.deepEqual(Object.keys(variables).sort(), [
      "APP_ENV",
      "DATABASE_CA_CERT",
      "DATABASE_URL",
      "EXTRACTION_DAILY_LIMIT_PER_ORG",
      "LOG_LEVEL",
      "SUPABASE_PUBLISHABLE_KEY",
      "SUPABASE_URL",
      "WEB_ORIGIN",
    ]);
  });

  it("web: public values only, no server secret", async () => {
    const { variables } = await dev("web");
    assert.deepEqual(Object.keys(variables).sort(), [
      "NEXT_PUBLIC_API_URL",
      "NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY",
      "NEXT_PUBLIC_SUPABASE_URL",
    ]);
  });

  it("api and web run one replica each (in-memory rate limits, ADR 0009)", async () => {
    for (const name of ["api", "web"]) {
      const regions = (await dev(name)).deploy?.multiRegionConfig ?? {};
      assert.deepEqual(Object.values(regions), [{ numReplicas: 1 }], name);
    }
  });
});

describe("no secret value is written in the program", () => {
  it("every variable named like a secret is preserve()", async () => {
    for (const service of (await evaluate("dev")).values()) {
      for (const [name, value] of Object.entries(service.variables)) {
        if (/(SECRET|_KEY|PASSWORD|TOKEN|DATABASE_URL)$/.test(name)) {
          assert.deepEqual(value, PRESERVE, `${service.name}.${name}`);
        }
      }
    }
  });
});
