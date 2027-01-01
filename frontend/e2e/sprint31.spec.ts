import { mkdirSync } from "node:fs";
import { join } from "node:path";

import AxeBuilder from "@axe-core/playwright";
import { expect, type Page, test } from "@playwright/test";

import { OPERATOR_TOKEN } from "../playwright.config";

const AFTER_SHOTS = join(__dirname, "..", "..", "docs", "sprints", "sprint-31-screenshots", "after");

async function capture(page: Page, name: string) {
  await expect(page.getByText(/^(Loading|Reading|Checking)\b/)).toHaveCount(0);
  if (!process.env.MOODY_S31_SHOTS) return;
  mkdirSync(AFTER_SHOTS, { recursive: true });
  await page.screenshot({ path: join(AFTER_SHOTS, `${name}.png`), fullPage: false });
}

test.describe("Sprint 31 product experience qualification", () => {
  test("first-time visitor journey & interactive public demo walkthrough (desktop + mobile + axe)", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/");

    await expect(
      page.getByRole("heading", {
        level: 1,
        name: "Test how your AI agents behave when things go wrong.",
      }),
    ).toBeVisible();

    // All 6 primary navigation destinations are present and accessible.
    const nav = page.getByRole("navigation", { name: "Main" });
    for (const label of ["Overview", "Connections", "Campaigns", "Findings", "Evidence", "Settings"]) {
      await expect(nav.getByRole("link", { name: label })).toBeVisible();
    }

    // Guided public demo is prerecorded and interactive across all 6 steps.
    await expect(page.getByTestId("signature")).toContainText("Prerecorded execution");
    await expect(page.getByTestId("strip-verdict")).toHaveText("VIOLATION");
    for (const step of ["task", "fault", "reaction", "reality", "verdict", "reproduce"]) {
      await page.getByTestId(`demo-step-${step}`).click();
      await expect(page.getByTestId(`demo-step-${step}`)).toHaveAttribute("aria-selected", "true");
      await expect(page.getByTestId("demo-active-panel")).toBeVisible();
    }
    await page.getByTestId("demo-step-fault").click();
    await capture(page, "01b-overview-demo-desktop");
    await page.evaluate(() => window.scrollTo(0, 0));
    await capture(page, "01-overview-desktop");

    // Accessibility check on Overview.
    const axe = await new AxeBuilder({ page }).analyze();
    expect(axe.violations, JSON.stringify(axe.violations, null, 2)).toEqual([]);

    // Mobile responsiveness check (390px) + screenshot.
    await page.setViewportSize({ width: 390, height: 844 });
    await page.evaluate(() => window.scrollTo(0, 0));
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(2);
    await capture(page, "02-overview-mobile");
  });

  test("developer onboarding wizard covers all 5 qualified integration methods & passes axe", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/connections");
    await expect(
      page.getByRole("heading", { level: 1, name: "Connect your agent to Moody Blues" }),
    ).toBeVisible();

    // Switch through all 5 qualified integration methods.
    const methods = [
      ["mcp_proxy", "proxy-init"],
      ["python_sdk", "external-preflight"],
      ["synthetic_worlds", "campaign-init"],
      ["external_agents", "local-preflight"],
      ["offline_replay", "recorded-verify"],
    ] as const;

    for (const [id, expectedCmd] of methods) {
      await page.getByTestId(`method-${id}`).click();
      await expect(page.getByTestId(`method-${id}`)).toHaveAttribute("aria-checked", "true");
      await expect(page.getByTestId("onboarding-wizard")).toContainText(expectedCmd);
    }

    await page.getByTestId("method-mcp_proxy").click();
    await capture(page, "03-connections-desktop");

    const axe = await new AxeBuilder({ page }).analyze();
    expect(axe.violations, JSON.stringify(axe.violations, null, 2)).toEqual([]);
  });

  test("campaign dashboard, filtering & guided CLI configurator work and pass axe", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/campaigns");
    await expect(page.getByRole("heading", { level: 1, name: "Testing Campaigns" })).toBeVisible();
    await capture(page, "04-campaigns-desktop");

    // Switch to Configure Campaign tab and verify dynamic CLI generation.
    await page.getByTestId("campaigns-tab-configure").click();
    await expect(page.getByTestId("campaign-configurator")).toBeVisible();
    await expect(page.getByTestId("generated-campaign-cli")).toContainText("campaign-init");
    await expect(page.getByTestId("generated-campaign-cli")).toContainText("--strategy trace_aware");
    await capture(page, "05-campaign-configurator-desktop");

    const axe = await new AxeBuilder({ page }).analyze();
    expect(axe.violations, JSON.stringify(axe.violations, null, 2)).toEqual([]);
  });

  test("findings index and 8-stage visual failure investigation render with reproduction commands", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/findings");
    await expect(page.getByRole("heading", { level: 1, name: "Findings" })).toBeVisible();
    await expect(page.getByTestId("findings-violations-list")).toBeVisible();
    await expect(page.getByTestId("findings-campaigns-list")).toBeVisible();
    await capture(page, "06-findings-desktop");

    const axeFindings = await new AxeBuilder({ page }).analyze();
    expect(axeFindings.violations, JSON.stringify(axeFindings.violations, null, 2)).toEqual([]);

    // Open the primary recorded violation investigation and verify 8-stage failure sequence.
    await page.goto("/investigations/inv_d0bc87de6010");
    await expect(page.getByTestId("failure-sequence")).toBeVisible();
    await expect(page.getByTestId("sequence-stage-01")).toBeVisible();
    await expect(page.getByTestId("sequence-stage-04")).toBeVisible();
    await expect(page.getByTestId("sequence-stage-08")).toBeVisible();
    await expect(page.getByTestId("investigation-repro-command")).toContainText("recorded-verify");
    await capture(page, "07-investigation-desktop");

    await page.goto("/investigations/inv_d0bc87de6010?view=reality");
    await expect(page.getByTestId("reality-view")).toBeVisible();
    await capture(page, "08-investigation-reality-desktop");
  });

  test("evidence integrity hub & settings operator session work, remain responsive & pass axe", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/evidence");
    await expect(
      page.getByRole("heading", { level: 1, name: "Evidence & Cryptographic Integrity" }),
    ).toBeVisible();
    await expect(page.locator("body")).toContainText("Signatures prove integrity, not truth");
    await expect(page.locator("body")).toContainText("Inconclusive is never a pass");
    await capture(page, "09-evidence-desktop");

    const axeEvidence = await new AxeBuilder({ page }).analyze();
    expect(axeEvidence.violations, JSON.stringify(axeEvidence.violations, null, 2)).toEqual([]);

    // Settings page: unauthenticated public_demo -> sign in -> operator -> sign out.
    await page.goto("/settings");
    await expect(page.getByTestId("settings-access-role")).toHaveText("public_demo");
    await expect(page.getByTestId("backend-status")).toHaveAttribute("data-state", "connected");
    await capture(page, "10-settings-desktop");

    const axeSettings = await new AxeBuilder({ page }).analyze();
    expect(axeSettings.violations, JSON.stringify(axeSettings.violations, null, 2)).toEqual([]);

    await page.getByLabel("Operator token").fill(OPERATOR_TOKEN);
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page.getByTestId("settings-access-role")).toHaveText("operator");
    expect(await page.content()).not.toContain(OPERATOR_TOKEN);

    await page.getByRole("button", { name: "Sign out" }).click();
    await expect(page.getByTestId("settings-access-role")).toHaveText("public_demo");

    // Tablet (768px) & Mobile (390px) overflow check across primary routes.
    for (const [width, height] of [
      [768, 1024],
      [390, 844],
    ] as const) {
      await page.setViewportSize({ width, height });
      for (const route of ["/connections", "/campaigns", "/findings", "/evidence", "/settings"]) {
        await page.goto(route);
        await expect(page.getByRole("main")).toBeVisible();
        const overflow = await page.evaluate(
          () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
        );
        expect(overflow, `${route} at ${width}px`).toBeLessThanOrEqual(2);
      }
    }
  });
});
