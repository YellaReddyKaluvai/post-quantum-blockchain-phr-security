// Run against a local production build with Playwright installed.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");

async function test() {
  const browser = await chromium.launch(process.env.CHROMIUM_PATH
    ? { executablePath: process.env.CHROMIUM_PATH } : {});
  try {
    const url = "http://127.0.0.1:" + (process.env.UI_PORT || 3000);
    const page = await browser.newPage();
    page.setDefaultTimeout(8000);
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.context().addCookies(Object.entries({
      quantumcare_session: "1", quantumcare_role: "Administrator", quantumcare_user_id: "ADM-2026-000001"
    }).map(([name, value]) => ({ name, value, url })));
    const policy = { thresholds: { HIGH: 70, MEDIUM: 40 }, HIGH: "verify", MEDIUM: "monitor",
      EMERGENCY_HIGH: "monitor", step_up_minutes: 10, min_peers: 3 };
    const fixtures = {
      policy,
      live: { events: [{staff_id:"DOC-2026-000001", event_type:"ACCESS_DENIED", basis:"unassigned", created_at:"2026-01-01T12:00:00Z"}], patients:2, records:3, reports:0, imported:2, archived:1, interval_seconds:5 },
      status: { nodes: [], rounds_completed: 0, status: "NOT_YET_RUN" },
      classifier: { training_examples: 0, trainable: false, classifier: null },
      participation: { configured: false }, models: { models: [] },
      analyze: { actors: [], new_alerts: 0 },
      demo: { days: [{day: 1, score: 2, threshold: 45, baseline: 0, denied: 1, reasons: []},
        {day: 2, score: 50, threshold: 45, baseline: 0, denied: 2, alert: true, reasons: []}], metrics: {} }
    };
    let review;
    await page.route("**/api/**", route => {
      if (route.request().method() === "POST" && route.request().url().endsWith("/incidents/review")) {
        review = route.request().postDataJSON();
      }
      return route.fulfill({
      json: fixtures[new URL(route.request().url()).pathname.split("/").pop()] || {},
      headers: { "Access-Control-Allow-Origin": url, "Access-Control-Allow-Credentials": "true",
        "Access-Control-Allow-Headers": "x-requested-with,content-type" }
    });
    });
    for (const response of [policy, { risk_policy: policy }, {}]) {
      fixtures.policy = response;
      await page.goto(url + "/dashboard/admin/ai-security");
      await page.getByText(/0 training examples/).waitFor();
      await page.getByText(/2 clinical entries imported/).waitFor();
      await page.getByText(/Denied · unassigned/).waitFor();
      if (response.thresholds || response.risk_policy) await page.getByText("Risk decision policy").waitFor();
      await page.getByText("Open synthetic demo").click();
      await page.getByText("Jump to first alert").click();
      await page.getByText(/Review triggered/).waitFor();
      await page.getByText("Scan live events and save alerts").click();
      await page.getByText(/0 staff accounts scanned/).waitFor();
      assert.deepEqual(errors, []);
    }
    fixtures.incidents = { incidents: [{ id: "review", status: "Open", risk_level: "MEDIUM", event_type: "CUMULATIVE_ACCESS_RISK" }] };
    fixtures.classifier = { labels: { threats: 3, benign: 3 }, trainable: true, local_fit: { accuracy: 1 },
      privacy: { clip: 5 }, validation: { available: true, examples: 2, training_examples: 6, local: { accuracy: 0.5 } } };
    await page.reload();
    await page.getByText(/6 training examples/).waitFor();
    await page.getByText("Close with resolution").click();
    await page.locator("#resolution-review").fill("Reviewed fictional access");
    await page.locator("#verdict-review").selectOption("confirmed_threat");
    await page.getByLabel(/Reserve this incident/).check();
    await page.getByText("Close incident", { exact: true }).click();
    await page.getByText("Close with resolution").waitFor();
    assert.equal(review.validation_only, true);
    assert.deepEqual(errors, []);
    console.log("CARE review passed for direct, wrapped and missing policy fields");
  } finally { await browser.close(); }
}
test().catch(error => { console.error(error); process.exitCode = 1; });
