// Tests over the evaluated Railway program (M1 PR 11, plan Q-PR11-8 / Q-PR11-10).
// Run: cd .railway; pnpm test   (node --test; Node strips the types, no build step)
// No Railway API call: the program is evaluated locally with the SDK's own context.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { describe, it } from "node:test";

import { createRailwayContext, preserve, project } from "railway/iac";

import program, { ENVIRONMENTS, LLM_MODELS, workerEnv } from "./railway.ts";
import type { EnvironmentTarget } from "./railway.ts";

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

  it("keeps extraction off and uses the anthropic provider", async () => {
    const { variables } = await dev("worker");
    assert.deepEqual(variables.EXTRACTION_ENABLED, { type: "literal", value: "false" });
    assert.deepEqual(variables.LLM_PROVIDER, { type: "literal", value: "anthropic" });
  });

  it("uses exactly the model ids of the committed eval baseline", async () => {
    const models = baselineModels();
    assert.deepEqual(LLM_MODELS, models);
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
      "EXTRACTION_ENABLED",
      "LLM_API_KEY",
      "LLM_EXTRACTION_MODEL",
      "LLM_MAPPING_MODEL",
      "LLM_PROVIDER",
      "LOG_LEVEL",
      "SUPABASE_SECRET_KEY",
      "SUPABASE_URL",
      "WEB_ORIGIN",
    ]);
  });
});

describe("P4: the Supabase secret key is dev only (Q-PR11-10)", () => {
  const shared = { databaseCaCert: PRESERVE, webOrigin: "https://web.example.test" };
  const prod: EnvironmentTarget = {
    supabaseUrl: "https://prod.supabase.co",
    appEnv: "prod",
    workerSupabaseSecretKey: false,
  };

  it("only dev has the flag, and only with APP_ENV=dev", () => {
    for (const [name, target] of Object.entries(ENVIRONMENTS)) {
      assert.equal(target.workerSupabaseSecretKey, name === "dev", name);
      if (target.workerSupabaseSecretKey) assert.equal(target.appEnv, "dev", name);
    }
  });

  it("a prod target's worker declares no SUPABASE_SECRET_KEY", () => {
    const env = workerEnv(prod, shared);
    assert.equal("SUPABASE_SECRET_KEY" in env, false);
    assert.deepEqual(env.LLM_API_KEY, PRESERVE);
    assert.equal(env.APP_ENV, "prod");
  });

  it("a prod target that asks for the key is refused", () => {
    assert.throws(
      () => workerEnv({ ...prod, workerSupabaseSecretKey: true }, shared),
      /dev worker only/,
    );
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
