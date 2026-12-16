import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

import { expect, type Page, test } from "./support/test";

import {
  createOrganizationWithId,
  createUser,
  deleteOrgObjects,
  deleteUser,
  e2eEnv,
  orgObjects,
  organizationGone,
  type TestUser,
} from "./support/supabase-admin";

// M1 PR 15: upload → worker (scripted fake LLM) → JSON, against the real local stack.
// Needs E2E_AUTH=1 and E2E_WORKER=1 (CI e2e-auth sets both). No other worker may run
// against the same database (apps/web/README.md); a local worker with a real provider
// refuses to start without ALLOW_LIVE_LLM=1 anyway (OD-PR15-2).
const env = e2eEnv();
const withWorker = process.env.E2E_WORKER === "1";

const SOURCE = fileURLToPath(new URL("../../api/evals/fixtures/pdf_grid_basic/source.pdf", import.meta.url));
const SCRIPT = JSON.parse(
  readFileSync(fileURLToPath(new URL("./fixtures/fake-llm.json", import.meta.url)), "utf8"),
) as { extract_po: unknown };

/** GIF magic bytes, then zeros: deterministic, and never PDF, ZIP, email or CSV. */
function gif(size: number): Buffer {
  return Buffer.concat([Buffer.from("GIF89a"), Buffer.alloc(size - 6)]);
}

test.describe("documents: upload, status, JSON (real Supabase + API + worker)", () => {
  test.skip(env === null || !withWorker, "needs E2E_AUTH=1 and E2E_WORKER=1 (see apps/web/README.md)");

  const users: TestUser[] = [];
  const orgs: string[] = [];
  test.afterAll(async () => {
    if (!env) return;
    for (const orgId of orgs) await deleteOrgObjects(env, orgId);
    for (const user of users) await deleteUser(env, user);
    for (const orgId of orgs) expect(await organizationGone(env, orgId)).toBe(true);
  });

  async function signedInWithOrg(page: Page, label: string): Promise<string> {
    const user = await createUser(env!, label);
    users.push(user);
    const { id } = await createOrganizationWithId(env!, user, `E2E ${label}`);
    orgs.push(id);
    await page.goto("/login");
    await page.getByLabel("Email").fill(user.email);
    await page.getByLabel("Password").fill(user.password);
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page).toHaveURL(/\/app$/);
    await page.goto(`/app/documents?org=${id}`);
    await expect(page.getByRole("heading", { level: 1, name: "Documents" })).toBeVisible();
    return id;
  }

  async function upload(page: Page, file: string | { name: string; mimeType: string; buffer: Buffer }) {
    await page.getByLabel("Purchase order file").setInputFiles(file);
    await page.getByRole("button", { name: "Upload" }).click();
  }

  test("a PO PDF is read and its JSON equals the scripted answer; a re-upload is the same document", async ({
    page,
  }) => {
    test.setTimeout(120_000);
    const orgId = await signedInWithOrg(page, "docs");

    await upload(page, SOURCE);
    await expect(page).toHaveURL(new RegExp(`/app/documents/[0-9a-f-]{36}\\?org=${orgId}$`));
    const documentUrl = page.url();
    // The visible status (the poller also announces "Read" in a screen-reader-only region).
    await expect(page.locator('[data-status="extracted"]')).toHaveText("Read", { timeout: 60_000 });

    const json = await page.locator("pre").textContent();
    expect(JSON.parse(json ?? "null")).toEqual(SCRIPT.extract_po);
    await expect(page.getByText("Checked against the document text")).toBeVisible();

    // The same file again: nothing new is made; the existing document opens.
    await page.goto(`/app/documents?org=${orgId}`);
    await upload(page, SOURCE);
    await expect(page).toHaveURL(`${documentUrl}&duplicate=1`);
    await expect(page.getByText("This file was already uploaded.", { exact: false })).toBeVisible();

    await page.goto(`/app/documents?org=${orgId}`);
    await expect(page.getByRole("listitem")).toHaveCount(1);
    // The original and the parse record exist for that document only.
    const objects = await orgObjects(env!, orgId);
    expect(objects.documents).toHaveLength(1);
    expect(objects.parses).toHaveLength(1);
  });

  test("a file that is not a PO type is refused with its sentence and no document", async ({ page }) => {
    const orgId = await signedInWithOrg(page, "refused");

    // A GIF by its bytes: a type the API never reads (detect.py, Q2).
    await upload(page, { name: "scan.gif", mimeType: "image/gif", buffer: gif(64) });

    const alert = page.locator("form").getByRole("alert");
    await expect(alert).toHaveText(/This file type isn't supported\./);
    await expect(alert).toBeFocused();
    await page.goto(`/app/documents?org=${orgId}`);
    await expect(page.getByText("No documents yet")).toBeVisible();
  });

  test("a 12 MB file reaches the API whole (the route is outside the proxy's 10 MB buffer)", async ({
    page,
  }) => {
    test.setTimeout(120_000);
    const orgId = await signedInWithOrg(page, "large");

    // A GIF by its bytes, refused as such only after the whole body arrived. A body cut
    // at 10 MB would be a truncated multipart and answer "didn't arrive complete".
    await upload(page, { name: "large.gif", mimeType: "image/gif", buffer: gif(12 * 1024 * 1024) });

    await expect(page.locator("form").getByRole("alert")).toHaveText(/This file type isn't supported\./, {
      timeout: 60_000,
    });
    await page.goto(`/app/documents?org=${orgId}`);
    await expect(page.getByText("No documents yet")).toBeVisible();
  });
});
