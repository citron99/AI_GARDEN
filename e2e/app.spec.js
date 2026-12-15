const { test, expect } = require("@playwright/test");
const AxeBuilder = require("@axe-core/playwright").default;


async function assertNoSeriousAccessibilityViolations(page) {
  const results = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
    .analyze();
  const blocking = results.violations.filter((item) => ["critical", "serious"].includes(item.impact));
  expect(blocking, JSON.stringify(blocking, null, 2)).toEqual([]);
}

async function assertNoHorizontalOverflow(page) {
  const dimensions = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(dimensions.scrollWidth).toBeLessThanOrEqual(dimensions.clientWidth + 1);
}

async function registerUser(page, prefix, navigate = true) {
  if (navigate) await page.goto("/");
  await page.locator("#languageSelect").selectOption("ru");
  await page.locator("#registerTab").click();
  await page.locator("#registerForm input[name='name']").fill(prefix);
  await page.locator("#registerForm input[name='email']").fill(
    `${prefix}-${Date.now()}-${Math.random().toString(16).slice(2)}@example.test`,
  );
  await page.locator("#registerForm input[name='password']").fill("e2e-strong-password");
  await page.locator("#registerForm button[type='submit']").click();
  await expect(page.locator("#appView")).toBeVisible();
}

async function createGarden(page, name) {
  await page.locator("#showGardenForm").click();
  await page.locator("#gardenForm input[name='name']").fill(name);
  const response = page.waitForResponse((item) =>
    item.url().endsWith("/api/v1/gardens") && item.request().method() === "POST");
  await page.locator("#gardenForm button[type='submit']").click();
  expect((await response).status()).toBe(201);
  await expect(page.locator("#gardenList")).toContainText(name);
}

async function createPlant(page, name) {
  await page.locator("#showPlantForm").click();
  await page.locator("#plantForm input[name='name']").fill(name);
  const response = page.waitForResponse((item) =>
    item.url().endsWith("/api/v1/plants") && item.request().method() === "POST");
  await page.locator("#plantForm button[type='submit']").click();
  const created = await response;
  expect(created.status()).toBe(201);
  await expect(page.locator("#plantTitle")).toHaveText(name);
  return created.json();
}

async function selectPhoto(page) {
  const pngBase64 = await page.evaluate(() => {
    const canvas = document.createElement("canvas");
    canvas.width = 32;
    canvas.height = 32;
    canvas.getContext("2d").fillRect(0, 0, 32, 32);
    return canvas.toDataURL("image/png").split(",")[1];
  });
  await page.locator("#photoInput").setInputFiles({
    name: "e2e-leaf.png",
    mimeType: "image/png",
    buffer: Buffer.from(pngBase64, "base64"),
  });
}

async function stubWeather(page) {
  await page.route(/\/api\/v1\/gardens\/\d+\/weather$/, async (route) => {
    await route.fulfill({
      contentType: "application/json",
      json: {
        provider: "E2E weather",
        source_url: "https://open-meteo.com/",
        location: "E2E location",
        country_code: "LV",
        latitude: 56.95,
        longitude: 24.1,
        timezone: "Europe/Riga",
        fetched_at: "2026-07-15T12:00:00Z",
        daily: [],
        warnings: [],
      },
    });
  });
}


test("gardener completes diagnosis, answers, reminder, and product journey", async ({ page }) => {
  const consoleErrors = [];
  page.on("console", (message) => {
    if (message.type() === "error") consoleErrors.push(message.text());
  });
  await page.route(/\/api\/v1\/gardens\/\d+\/weather$/, async (route) => {
    await route.fulfill({
      contentType: "application/json",
      json: {
        provider: "E2E weather",
        source_url: "https://open-meteo.com/",
        location: "E2E location",
        country_code: "LV",
        latitude: 56.95,
        longitude: 24.1,
        timezone: "Europe/Riga",
        fetched_at: "2026-07-15T12:00:00Z",
        daily: [],
        warnings: [],
      },
    });
  });
  await page.route(/\/api\/v1\/recommendations\/\d+\/products$/, async (route) => {
    await route.fulfill({
      contentType: "application/json",
      json: [{
        id: 9001,
        name: "Soil moisture meter",
        sku: "E2E-METER-1",
        category: "diagnostic_tool",
        description: "Low-risk diagnostic product",
        product_url: "https://partner.example/meter",
        image_url: null,
        price_cents: 1299,
        currency: "eur",
        in_stock: true,
        regions: ["LV"],
        partner_name: "E2E Garden Shop",
        commercial_label: "Реклама партнёра",
        moderation_status: "approved",
      }],
    });
  });
  await page.goto("/");
  await page.locator("#languageSelect").selectOption("ru");
  await expect(page).toHaveTitle(/AI Garden/);
  await assertNoSeriousAccessibilityViolations(page);
  await assertNoHorizontalOverflow(page);

  await page.locator("#loginTab").focus();
  await page.keyboard.press("ArrowRight");
  await expect(page.locator("#registerTab")).toHaveAttribute("aria-selected", "true");
  await expect(page.locator("#registerForm")).toBeVisible();
  await page.locator("#registerForm input[name='name']").fill("E2E Gardener");
  await page.locator("#registerForm input[name='email']").fill(`e2e-${Date.now()}@example.test`);
  await page.locator("#registerForm input[name='password']").fill("e2e-strong-password");
  await page.locator("#registerForm input[name='region']").fill("");
  await page.locator("#registerForm button[type='submit']").click();
  await expect(page.locator("#appView")).toBeVisible();
  await expect(page.locator("#logoutButton")).toBeVisible();

  await page.locator("#showPlantForm").click();
  await expect(page.locator("#toast")).toContainText(
    "Сначала создайте сад. После сохранения откроется форма растения.",
  );
  await expect(page.locator("#gardenForm")).toBeVisible();
  await expect(page.locator("#gardenForm input[name='name']")).toBeFocused();
  await page.locator("#gardenForm input[name='name']").fill("E2E Garden");
  await page.locator("#gardenForm button[type='submit']").click();
  await expect(page.locator("#gardenList")).toContainText("E2E Garden");
  await expect(page.locator("#plantForm")).toBeVisible();
  await expect(page.locator("#plantForm input[name='name']")).toBeFocused();
  await page.locator("#plantForm input[name='name']").fill("E2E Tomato");
  await page.locator("#plantForm input[name='species']").fill("Solanum lycopersicum");
  await page.locator("#plantForm input[name='taxon_id']").fill("solanum.lycopersicum");
  await page.locator("#plantForm select[name='growing_place']").selectOption("open_ground");
  await page.locator("#plantForm button[type='submit']").click();
  await expect(page.locator("#plantTitle")).toHaveText("E2E Tomato");
  await assertNoHorizontalOverflow(page);

  await page.locator("#dashboardSettingsButton").click();
  await expect(page.locator("#dashboardSettingsModal")).toBeVisible();
  await page.getByLabel("Погода и предупреждения").uncheck();
  await expect(page.locator("#weatherPanel")).toBeHidden();
  await page.getByRole("button", { name: "Готово" }).click();
  await page.reload();
  await expect(page.locator("#appView")).toBeVisible();
  await page.getByRole("button", { name: /E2E Tomato/ }).click();
  await expect(page.locator("#weatherPanel")).toBeHidden();
  await page.locator("#dashboardSettingsButton").click();
  await page.getByRole("button", { name: "Показать все" }).click();
  await page.getByRole("button", { name: "Готово" }).click();
  await expect(page.locator("#weatherPanel")).toBeVisible();

  const pngBase64 = await page.evaluate(() => {
    const canvas = document.createElement("canvas");
    canvas.width = 128;
    canvas.height = 128;
    const context = canvas.getContext("2d");
    context.fillStyle = "#3f7d4d";
    context.fillRect(0, 0, 128, 128);
    context.fillStyle = "#e8d65c";
    context.beginPath();
    context.ellipse(64, 64, 25, 50, Math.PI / 4, 0, Math.PI * 2);
    context.fill();
    return canvas.toDataURL("image/png").split(",")[1];
  });
  await page.locator("#photoInput").setInputFiles({
    name: "e2e-leaf.png",
    mimeType: "image/png",
    buffer: Buffer.from(pngBase64, "base64"),
  });
  await page.locator("#diagnosisForm textarea[name='symptoms']").fill(
    "Нижние листья начали желтеть неделю назад",
  );
  await page.locator("#diagnoseButton").click();
  await expect(page.locator("#diagnosisMessage")).toHaveText("Анализ завершён", { timeout: 20_000 });
  await expect(page.locator("#resultPanel")).toContainText("Нарушение режима полива");
  await expect(page.locator("#resultPanel")).toContainText("Soil moisture meter");

  const answerFields = page.locator("#resultPanel textarea[data-question-id]");
  await expect(answerFields).toHaveCount(3);
  const answers = ["Старые листья", "Пятен снизу нет", "Полив стал чаще"];
  for (let index = 0; index < answers.length; index += 1) {
    await answerFields.nth(index).fill(answers[index]);
  }
  await page.getByRole("button", { name: "Ответить и пересмотреть" }).click();
  await expect(page.locator("#historyList")).toContainText("Старые листья", { timeout: 20_000 });

  const feedbackForm = page.locator("#resultPanel form").filter({
    has: page.getByRole("heading", { name: "Оценить результат" }),
  });
  await feedbackForm.locator("select").selectOption("5");
  await feedbackForm.locator("textarea").fill("Полезный предварительный результат");
  await feedbackForm.getByRole("button", { name: "Сохранить отзыв" }).click();
  await expect(page.locator("#toast")).toContainText("Спасибо, отзыв сохранён");

  await page.locator("#reminderForm input[name='title']").fill("Проверить листья томата");
  await page.locator("#reminderForm select[name='recurrence']").selectOption("monthly");
  await page.locator("#reminderForm select[name='preferred_channel']").selectOption("both");
  await page.locator("#reminderForm button[type='submit']").click();
  await expect(page.locator("#reminderList")).toContainText("Проверить листья томата");
  await expect(page.locator("#reminderList")).toContainText("ежемесячно");

  await assertNoHorizontalOverflow(page);
  await assertNoSeriousAccessibilityViolations(page);
  expect(consoleErrors).toEqual([]);
});


test("account switch clears private workspace state and object URLs", async ({ page }) => {
  await page.addInitScript(() => {
    window.__revokedObjectUrls = [];
    const revoke = URL.revokeObjectURL.bind(URL);
    URL.revokeObjectURL = (url) => {
      window.__revokedObjectUrls.push(url);
      revoke(url);
    };
  });
  await stubWeather(page);
  await registerUser(page, "first-account");
  await createGarden(page, "Private garden A");
  await createPlant(page, "Private tomato A");
  await selectPhoto(page);
  await page.locator("#diagnosisForm textarea[name='symptoms']").fill("Листья первого аккаунта");
  await page.locator("#diagnoseButton").click();
  await expect(page.locator("#diagnosisMessage")).toHaveText("Анализ завершён", { timeout: 20_000 });
  await expect(page.locator("#resultPanel")).toContainText("Предварительная оценка");
  await expect(page.locator("#historyList")).toContainText("Листья первого аккаунта");

  await page.locator("#logoutButton").click();
  await expect(page.locator("#authView")).toBeVisible();
  await registerUser(page, "second-account", false);

  await expect(page.locator("#plantWorkspace")).toBeHidden();
  await expect(page.locator("#emptyState")).toBeVisible();
  await expect(page.locator("#plantTitle")).toBeEmpty();
  await expect(page.locator("#resultPanel")).toBeEmpty();
  await expect(page.locator("#historyList")).toBeEmpty();
  await expect(page.locator("#photoPreview")).toBeEmpty();
  await expect(page.locator("#gardenList")).not.toContainText("Private garden A");
  await expect(page.locator("#plantList")).not.toContainText("Private tomato A");
  expect(await page.evaluate(() => window.__revokedObjectUrls.length)).toBeGreaterThan(0);
});


test("late plant response cannot overwrite the newly selected plant", async ({ page }) => {
  await stubWeather(page);
  await registerUser(page, "delayed-history");
  await createGarden(page, "Race garden");
  const first = await createPlant(page, "Plant A");
  await createPlant(page, "Plant B");

  let releaseFirstHistory;
  const firstHistoryGate = new Promise((resolve) => { releaseFirstHistory = resolve; });
  await page.route(`**/api/v1/plants/${first.id}/history`, async (route) => {
    await firstHistoryGate;
    await route.fulfill({
      contentType: "application/json",
      json: {
        diagnoses: [{
          id: 90001,
          plant_id: first.id,
          created_at: "2026-07-15T12:00:00Z",
          symptoms: "PRIVATE SYMPTOMS FROM PLANT A",
          result: { input_status: "valid" },
          photo_ids: [],
        }],
        answers: [],
      },
    });
  });

  await page.getByRole("button", { name: /Plant A/ }).click();
  await page.getByRole("button", { name: /Plant B/ }).click();
  await expect(page.locator("#plantTitle")).toHaveText("Plant B");
  await expect(page.locator("#historyList")).toContainText("Диагностик пока нет.");
  releaseFirstHistory();
  await page.waitForTimeout(300);
  await expect(page.locator("#plantTitle")).toHaveText("Plant B");
  await expect(page.locator("#historyList")).not.toContainText("PRIVATE SYMPTOMS FROM PLANT A");
});


test("diagnosis keeps one plant snapshot across a delayed photo upload", async ({ page }) => {
  await stubWeather(page);
  await registerUser(page, "delayed-upload");
  await createGarden(page, "Upload race garden");
  const first = await createPlant(page, "Upload plant A");
  const second = await createPlant(page, "Upload plant B");

  let releaseFirstUpload;
  const firstUploadGate = new Promise((resolve) => { releaseFirstUpload = resolve; });
  let firstUploadStarted;
  const uploadStarted = new Promise((resolve) => { firstUploadStarted = resolve; });
  await page.route(`**/api/v1/plants/${first.id}/photos`, async (route) => {
    firstUploadStarted();
    await firstUploadGate;
    await route.continue();
  });
  let diagnosisPayload = null;
  await page.route("**/api/v1/diagnoses/async", async (route) => {
    diagnosisPayload = route.request().postDataJSON();
    await route.fulfill({
      contentType: "application/json",
      json: { id: 90002, status: "failed", error_message: "Stop after mixed request" },
    });
  });

  await page.getByRole("button", { name: /Upload plant A/ }).click();
  await selectPhoto(page);
  await page.locator("#diagnosisForm textarea[name='symptoms']").fill("Симптомы растения A");
  await page.locator("#diagnoseButton").click();
  await uploadStarted;
  await page.getByRole("button", { name: new RegExp(`Upload plant B`) }).click();
  await expect(page.locator("#plantTitle")).toHaveText("Upload plant B");
  releaseFirstUpload();
  await expect(page.locator("#diagnoseButton")).toBeEnabled({ timeout: 20_000 });
  expect(diagnosisPayload).toBeNull();
  expect(second.id).not.toBe(first.id);
});


test("dynamic EN/LV labels translate without changing gardener data", async ({ page }) => {
  await stubWeather(page);
  await registerUser(page, "localized-labels");
  await createGarden(page, "Полив");
  await createPlant(page, "Дом");
  await page.locator("#careEventForm button[type='submit']").click();
  await expect(page.locator("#careEventList .care-kind")).toHaveText("Полив");
  await page.locator("#reminderForm input[name='title']").fill("Дом");
  await page.locator("#reminderForm select[name='recurrence']").selectOption("monthly");
  await page.locator("#reminderForm select[name='preferred_channel']").selectOption("both");
  await page.locator("#reminderForm button[type='submit']").click();

  await page.locator("#languageSelect").selectOption("en");
  await expect(page.locator("html")).toHaveAttribute("lang", "en");
  await expect(page.locator("#careEventList .care-kind")).toHaveText("Watering");
  await expect(page.locator("#reminderList")).toContainText("monthly · App and Telegram");
  await expect(page.locator("#plantTitle")).toHaveText("Дом");
  await expect(page.locator("#gardenList strong")).toHaveText("Полив");
  await expect(page.locator("#reminderList strong")).toHaveText("Дом");

  await page.evaluate(() => window.I18N.setLanguage("lv"));
  await expect(page.locator("#languageSelect")).toHaveValue("lv");
  await expect(page.locator("#careEventList .care-kind")).toHaveText("Laistīšana");
  await expect(page.locator("#plantTitle")).toHaveText("Дом");
  await expect(page.locator("#gardenList strong")).toHaveText("Полив");
  await expect(page.locator("#reminderList strong")).toHaveText("Дом");
});


test("password recovery moves keyboard focus into and back from forms", async ({ page }) => {
  await page.goto("/");
  await page.locator("#showPasswordReset").click();
  await expect(page.locator("#passwordResetRequestForm input[name='email']")).toBeFocused();
  await page.locator("#passwordResetRequestForm .auth-back").click();
  await expect(page.locator("#loginForm input[name='email']")).toBeFocused();

  await page.goto("/?reset=1#action=reset-password&token=e2e-invalid-token");
  await expect(page.locator("#passwordResetConfirmForm")).toBeVisible();
  await expect(page.locator("#passwordResetConfirmForm input[name='new_password']")).toBeFocused();
});


test("logout restores demo login when the server allows it", async ({ page }) => {
  await page.goto("/");
  await expect(page.locator("#demoLoginButton")).toBeVisible();
  await registerUser(page, "demo-after-logout");
  await page.locator("#logoutButton").click();
  await expect(page.locator("#authView")).toBeVisible();
  await expect(page.locator("#demoLoginButton")).toBeVisible();
  await expect(page.locator("#demoLoginButton")).toBeEnabled();
});


test("a newer toast is not hidden by the previous toast timer", async ({ page }) => {
  await page.clock.install();
  await page.goto("/");
  await page.evaluate(() => showToast("Первый"));
  await page.clock.fastForward(2000);
  await page.evaluate(() => showToast("Второй"));
  await page.clock.fastForward(1600);
  await expect(page.locator("#toast")).toBeVisible();
  await expect(page.locator("#toast")).toHaveText("Второй");
  await page.clock.fastForward(2000);
  await expect(page.locator("#toast")).toBeHidden();
});


test("CSP permits HTTPS product images without allowing insecure images", async ({ page }) => {
  const response = await page.request.get("/");
  const csp = response.headers()["content-security-policy"];
  expect(csp).toMatch(/img-src[^;]*\bhttps:/);
  expect(csp).not.toMatch(/img-src[^;]*\bhttp:/);
});


test("access token stays in memory and refreshes after reload", async ({ page }) => {
  await registerUser(page, "memory-only-session");
  await expect(page.locator("#appView")).toBeVisible();
  expect(await page.evaluate(() => sessionStorage.getItem("aiGardenToken"))).toBeNull();
  expect(await page.evaluate(() => localStorage.getItem("aiGardenToken"))).toBeNull();
  await createGarden(page, "Restored garden");

  await page.reload();
  await expect(page.locator("#appView")).toBeVisible();
  await expect(page.locator("#gardenList")).toContainText("Restored garden");
  expect(await page.evaluate(() => sessionStorage.getItem("aiGardenToken"))).toBeNull();
});


test("pending Pro subscription keeps checkout retry available", async ({ page }) => {
  await page.route("**/api/v1/billing/plans", (route) => route.fulfill({
    contentType: "application/json",
    json: [
      {
        code: "free", name: "Free", monthly_amount: 0, currency: "eur",
        features: [], checkout_available: false,
      },
      {
        code: "pro", name: "Pro", monthly_amount: 500, currency: "eur",
        features: ["Plant diagnosis"], checkout_available: true,
      },
    ],
  }));
  await page.route("**/api/v1/billing/subscription", (route) => route.fulfill({
    contentType: "application/json",
    json: {
      plan: "pro", status: "pending", current_period_end: null,
      cancel_at_period_end: false, can_manage: false, billing_enabled: true,
    },
  }));
  await registerUser(page, "pending-checkout");
  await page.locator("#billingButton").click();
  const proPlan = page.locator(".billing-plan").filter({ has: page.getByRole("heading", { name: "Pro" }) });
  await expect(proPlan.getByRole("button", { name: "Перейти к оплате" })).toBeVisible();
});
