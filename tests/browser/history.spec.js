const { test, expect } = require("@playwright/test");

async function start(page) {
  await page.goto("/#token=browser-fixture-token&page=history");
  await expect(page.locator("#history-query")).toBeVisible();
}
async function selectPerson(page) {
  await page.locator("#history-query").fill("小林");
  await page.locator("#history-query").press("Enter");
  await page
    .locator("#history-results button")
    .filter({ hasText: "classmate" })
    .click();
  await expect(page.locator("#history-target")).toContainText("classmate");
  page.once("dialog", (dialog) => dialog.accept("/example/exports"));
  await page.locator("#history-pick").click();
  await expect(page.locator("#history-start")).toBeEnabled();
}
test("the setup shortcut leads straight to an export with no monitor or agent setup", async ({
  page,
}) => {
  await page.goto("/#token=browser-fixture-token&page=setup");
  await page.locator('[data-step="2"]').click();
  await page.locator("#setup-export").click();
  await expect(page.locator("#history-query")).toBeVisible();
  await expect(page.locator("#history-target")).toContainText("请先");
  await expect(page.locator("#history-start")).toBeDisabled();
});
test("native Finder opens only on demand and receives the exported folder", async ({
  page,
}) => {
  await page.addInitScript(() => {
    window.requests = [];
    window.webkit = {
      messageHandlers: {
        native: { postMessage: (msg) => window.requests.push(msg) },
      },
    };
  });
  const directory = "/example/NoteBridge-20261229-143012-abcdef123456";
  await page.route("**/api/history-job", (r) =>
    r.fulfill({
      json: {
        status: "completed",
        result: {
          directory,
          messages: 7000,
          parts: 27,
          first: 1610000000,
          last: 1710000000,
        },
      },
    }),
  );
  await start(page);
  await expect(page.locator("#history-status")).toContainText("INDEX.txt");
  expect(await page.evaluate(() => window.requests)).toEqual([]);
  await page.locator("#history-reveal").click();
  expect(await page.evaluate(() => window.requests)).toEqual([
    { directory, kind: "reveal-export", id: expect.any(String) },
  ]);
});
test("private selection, drafts and privacy defaults survive navigation, never mutate monitor scope", async ({
  page,
}) => {
  const requests = [];
  page.on("request", (req) => {
    if (req.method() === "POST") requests.push(req.url());
  });
  await start(page);
  await expect(page.locator("#history-mask")).toBeChecked();
  await expect(page.locator("#history-start")).toBeDisabled();
  await selectPerson(page);
  await page.locator("#history-size").selectOption("0");
  await page.locator("#history-format").selectOption("jsonl");
  await page.locator("#history-from").fill("2024-03-02");
  await page.locator("#history-to").fill("2024-03-01");
  await page.locator("#history-start").click();
  await expect(page.locator("#notice")).toContainText("结束日期");
  await page.locator("#history-to").fill("2025-03-01");
  await page.locator('[data-page="overview"]').click();
  await page.locator("#more-menu summary").click();
  await page.locator('[data-page="history"]').click();
  await expect(page.locator("#history-target")).toContainText("classmate");
  await expect(page.locator("#history-size")).toHaveValue("0");
  await expect(page.locator("#history-format")).toHaveValue("jsonl");
  await expect(page.locator("#history-to")).toHaveValue("2025-03-01");
  await page.locator("#history-start").click();
  await expect(page.locator("#confirm-message")).toContainText("小林");
  await page.locator("#confirm-no").click();
  await page.locator("#history-query").fill("新关键词");
  await expect(page.locator("#history-start")).toBeDisabled();
  expect(
    requests.some((url) =>
      /action\/(settings|start|history-export|test-agent|test-feishu)/.test(
        url,
      ),
    ),
  ).toBeFalsy();
});
test("job progress and cancellation remain available after switching pages", async ({
  page,
}) => {
  let job = {};
  await page.route("**/api/history-job", (r) => r.fulfill({ json: job }));
  await page.route("**/api/action/history-export", (r) => {
    const data = r.request().postDataJSON();
    expect(data.chat_id).toBe("user_one");
    expect(data.mask_names).toBe(true);
    expect(data.profile_id).toBe("fixture");
    expect(data.part_kib).toBe(96);
    job = {
      id: "export-1",
      status: "running",
      progress: { phase: "reading", shard: 2, shards: 4, scanned: 12345 },
    };
    return r.fulfill({ status: 202, json: { job_id: job.id } });
  });
  await page.route("**/api/job?id=export-1", (r) => r.fulfill({ json: job }));
  await page.route("**/api/action/history-cancel", (r) => {
    expect(r.request().postDataJSON()).toEqual({ job_id: "export-1" });
    job = { ...job, status: "cancelled" };
    return r.fulfill({ status: 202, json: { job_id: "cancel-1" } });
  });
  await page.route("**/api/job?id=cancel-1", (r) =>
    r.fulfill({
      json: { status: "completed", result: { cancel_requested: true } },
    }),
  );
  await start(page);
  await selectPerson(page);
  await page.locator("#history-start").click();
  await page.locator("#confirm-yes").click();
  await expect(page.locator("#history-count")).toContainText("12,345");
  await page.locator('[data-page="overview"]').click();
  job.progress = { phase: "writing", written: 100, total: 200, parts: 1 };
  await page.locator("#more-menu summary").click();
  await page.locator('[data-page="history"]').click();
  await expect(page.locator("#history-count")).toContainText("100 / 200");
  await expect(page.locator("#history-query")).toBeDisabled();
  await page.locator("#history-cancel").click();
  await expect(page.locator("#history-status")).toContainText("已取消");
  await expect(page.locator("#history-start")).toBeEnabled();
});
test("account mismatch requires setup and discards the old selection", async ({
  page,
}) => {
  await start(page);
  await selectPerson(page);
  await page.route("**/api/action/account-status", (r) =>
    r.fulfill({ status: 202, json: { job_id: "new-profile" } }),
  );
  await page.route("**/api/job?id=new-profile", (r) =>
    r.fulfill({
      json: {
        status: "completed",
        result: { can_configure: false, accounts: [], selected: null },
      },
    }),
  );
  await expect(page.locator("#history-account")).toBeVisible({ timeout: 9000 });
  await expect(page.locator("#history-form")).toHaveCount(0);
  await page.locator("#history-account").click();
  await expect(page.locator('[data-step="1"]')).toHaveAttribute(
    "aria-current",
    "step",
  );
});
test("paginated names and error text stay inert and selectable", async ({
  page,
}) => {
  const bad = "<img src=x onerror=alert(1)>";
  let offset;
  await page.route("**/api/action/history-search", (r) => {
    offset = r.request().postDataJSON().offset;
    return r.fulfill({ status: 202, json: { job_id: "lookup" } });
  });
  await page.route("**/api/job?id=lookup", (r) =>
    r.fulfill({
      json: {
        status: "completed",
        result: {
          items: [{ name: bad, username: "user_" + offset, alias: bad }],
          next_offset: offset === 0 ? 40 : null,
        },
      },
    }),
  );
  await page.route("**/api/history-job", (r) =>
    r.fulfill({ json: { status: "failed", error: bad } }),
  );
  await start(page);
  await page.locator("#history-search").click();
  await page.locator("#history-next").click();
  await expect(page.locator("#history-results button")).toHaveCount(2);
  expect(offset).toBe(40);
  await page.locator("#history-results button").last().click();
  await expect(page.locator("#history-target")).toContainText(bad);
  await expect(page.locator("#history-status")).toContainText(bad);
  await expect(page.locator("#content img")).toHaveCount(0);
});
