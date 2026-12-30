import { readFileSync } from "node:fs";
import { join } from "node:path";

import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

import { OPERATOR_TOKEN } from "../playwright.config";

type CampaignFixtures = {
  signed_id: string;
  unsigned_id: string;
  bad_sig_id: string;
  corrupt_id: string;
  private_id: string;
  signer_key_id: string;
};

function loadFixtures(): CampaignFixtures {
  const path = join(__dirname, "..", ".e2e", "campaigns-fixtures.json");
  return JSON.parse(readFileSync(path, "utf-8")) as CampaignFixtures;
}

test.describe("Campaign Viewer qualification (Sprint 30 §13)", () => {
  test("overview renders public demos, hides private campaigns, supports keyboard & passes axe", async ({
    page,
  }) => {
    const fx = loadFixtures();
    await page.goto("/campaigns");
    await expect(page.getByRole("heading", { name: "Testing Campaigns" })).toBeVisible();
    await expect(page.getByTestId("campaigns-access-role")).toContainText("access_role=public_demo");

    // Public demos visible; private campaign MUST NOT appear without authorization.
    await expect(page.locator(`[data-campaign-id="${fx.signed_id}"]`)).toBeVisible();
    await expect(page.locator(`[data-campaign-id="${fx.unsigned_id}"]`)).toBeVisible();
    await expect(page.locator(`[data-campaign-id="${fx.bad_sig_id}"]`)).toBeVisible();
    await expect(page.locator(`[data-campaign-id="${fx.corrupt_id}"]`)).toBeVisible();
    await expect(page.locator(`[data-campaign-id="${fx.private_id}"]`)).toHaveCount(0);

    // Corrupted campaign MUST show damaged_evidence badge, NEVER a valid badge.
    await expect(page.locator(`[data-campaign-id="${fx.corrupt_id}"]`)).toContainText(
      "damaged_evidence",
    );

    // Accessibility audit on Campaign Overview.
    const axe = await new AxeBuilder({ page }).analyze();
    expect(axe.violations, JSON.stringify(axe.violations, null, 2)).toEqual([]);

    // Keyboard navigation from overview to signed campaign detail.
    const signedLink = page.locator(`[data-campaign-id="${fx.signed_id}"] a`).first();
    await signedLink.focus();
    await expect(signedLink).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(new RegExp(`/campaigns/${fx.signed_id}$`));
  });

  test("signed detail displays findings, minimization, attribution, responsive layout & passes axe", async ({
    page,
  }) => {
    const fx = loadFixtures();
    await page.goto(`/campaigns/${fx.signed_id}`);
    await expect(page.getByRole("heading", { name: "e2e-demo-signed" })).toBeVisible();
    await expect(page.getByTestId("campaign-verification-status")).toHaveText("valid_and_signed");
    await expect(page.getByTestId("campaign-verification-alert")).toHaveCount(0);
    await expect(page.locator("body")).toContainText(fx.signer_key_id);
    await expect(page.locator("body")).toContainText("e2e-release-qa");
    await expect(page.getByRole("heading", { name: /Verified failure signatures/ })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Minimized scenarios" })).toBeVisible();
    await expect(page.locator("body")).toContainText("reproduced");

    const axe = await new AxeBuilder({ page }).analyze();
    expect(axe.violations, JSON.stringify(axe.violations, null, 2)).toEqual([]);

    // Responsive check at mobile width (390px): no horizontal overflow.
    await page.setViewportSize({ width: 390, height: 844 });
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(2);
  });

  test("unsigned, invalid-signature, and tampered/corrupted campaigns surface explicit states", async ({
    page,
  }) => {
    const fx = loadFixtures();

    // 1. Valid unsigned campaign.
    await page.goto(`/campaigns/${fx.unsigned_id}`);
    await expect(page.getByTestId("campaign-verification-status")).toHaveText("valid_unsigned");
    await expect(page.locator("body")).toContainText("Unsigned evidence");
    await expect(page.getByTestId("campaign-verification-alert")).toHaveCount(0);

    // 2. Invalid signature campaign displays prominent role=alert warning, NEVER valid badge.
    await page.goto(`/campaigns/${fx.bad_sig_id}`);
    await expect(page.getByTestId("campaign-verification-status")).toHaveText("invalid_signature");
    const alert = page.getByTestId("campaign-verification-alert");
    await expect(alert).toBeVisible();
    await expect(alert).toContainText("Evidence verification failed (invalid_signature)");

    // 3. Corrupted / replaced export fails closed with integrity FailurePanel.
    await page.goto(`/campaigns/${fx.corrupt_id}`);
    const failure = page.getByTestId("evidence-failure");
    await expect(failure).toBeVisible();
    await expect(failure).toHaveAttribute("data-kind", "integrity");
    await expect(page.locator("body")).not.toContainText("TAMPERED-EXPORT-PAYLOAD");
  });

  test("private campaigns fail closed unauthenticated and open with server-side operator session", async ({
    page,
    request,
  }) => {
    const fx = loadFixtures();

    // Unauthenticated direct visit fails closed with unauthorized panel; token never in DOM.
    await page.goto(`/campaigns/${fx.private_id}`);
    const unauth = page.getByTestId("evidence-failure");
    await expect(unauth).toBeVisible();
    await expect(unauth).toHaveAttribute("data-kind", "unauthorized");
    expect(await page.content()).not.toContain(OPERATOR_TOKEN);

    // Authenticate via the real server-side /operator sign-in flow (HttpOnly SameSite=Strict cookie).
    await page.goto("/operator");
    await page.getByLabel("Operator token").fill(OPERATOR_TOKEN);
    await page.getByRole("button", { name: "Sign in" }).click();
    await expect(page.getByTestId("operator-console")).toBeVisible();

    // Overview now shows operator role + private campaign.
    await page.goto("/campaigns");
    await expect(page.getByTestId("campaigns-access-role")).toContainText("access_role=operator");
    await expect(page.locator(`[data-campaign-id="${fx.private_id}"]`)).toBeVisible();

    // Private campaign detail loads cleanly and still never leaks OPERATOR_TOKEN to the browser.
    await page.goto(`/campaigns/${fx.private_id}`);
    await expect(page.getByRole("heading", { name: "e2e-private-ops" })).toBeVisible();
    await expect(page.getByTestId("campaign-verification-status")).toHaveText("valid_and_signed");
    expect(await page.content()).not.toContain(OPERATOR_TOKEN);

    // Missing campaign while authenticated renders not_found panel.
    await page.goto("/campaigns/cmp_0000000000000000");
    await expect(page.getByTestId("evidence-failure")).toHaveAttribute("data-kind", "not_found");
    void request;
  });
});
