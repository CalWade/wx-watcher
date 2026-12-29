const { test, expect } = require("@playwright/test");
const fs = require("node:fs/promises");
const path = require("node:path");
const os = require("node:os");
const { createHash } = require("node:crypto");

test("select a local chat and export verified files without setup, monitoring or network peers", async ({
  page,
}) => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), "notebridge-fixture-"));
  try {
    await page.goto("/#token=sandbox-fixture-token&page=history");
    await expect(page.locator("#history-query")).toBeVisible();
    async function get(url) {
      const response = await page.request.get(url);
      expect(response.ok()).toBeTruthy();
      return response.json();
    }
    const before = await get("/_sandbox/status");
    const settings = await get("/api/settings");
    expect(before.services.running).toBeFalsy();
    await page.locator("#history-query").fill("客户服务测试群");
    await page.locator("#history-query").press("Enter");
    await page
      .locator("#history-results button")
      .filter({ hasText: "客户服务测试群" })
      .click();
    await expect(page.locator("#history-mask")).toBeChecked();
    await page.locator("#history-format").selectOption("jsonl");
    page.once("dialog", (d) => d.accept(dir));
    await page.locator("#history-pick").click();
    await page.locator("#history-start").click();
    await expect(page.locator("#confirm-message")).toContainText("明文");
    await page.locator("#confirm-yes").click();
    await expect(page.locator("#history-status")).toContainText("已回读校验", {
      timeout: 20000,
    });
    const job = await get("/api/history-job");
    expect(job.status).toBe("completed");
    expect(JSON.stringify(job)).not.toContain("已有消息");
    const folder = job.result.directory;
    expect(path.dirname(folder)).toBe(await fs.realpath(dir));
    const manifest = JSON.parse(
      await fs.readFile(path.join(folder, "manifest.json"), "utf8"),
    );
    expect(manifest.title).toBe("群聊");
    expect(manifest.files.length).toBe(1);
    expect(await fs.readFile(path.join(folder, "INDEX.txt"), "utf8")).toContain(
      manifest.files[0].file,
    );
    expect(
      (await get("/api/status")).jobs.every(
        (item) => !item.operation.startsWith("history-"),
      ),
    ).toBeTruthy();
    const data = await fs.readFile(path.join(folder, manifest.files[0].file));
    expect(createHash("sha256").update(data).digest("hex")).toEqual(
      manifest.files[0].sha256,
    );
    const records = data
      .toString()
      .trim()
      .split("\n")
      .map((line) => JSON.parse(line));
    expect(records[0]._type).toBe("header");
    expect(records[1].content).toBe("已有消息");
    expect(records[1].accountName).toBe("成员01");
    expect(records.length - 1).toEqual(manifest.messages);
    expect(await get("/api/settings")).toEqual(settings);
    const after = await get("/_sandbox/status");
    expect(after.submissions).toBe(before.submissions);
    expect(after.messages).toEqual(before.messages);
    expect(after.tasks).toEqual(before.tasks);
    expect(after.services.running).toBeFalsy();
    await page.reload();
    await expect(page.locator("#history-status")).toContainText("已回读校验");
    await expect(page.locator("#history-target")).toContainText("请先");
  } finally {
    await fs.rm(dir, { recursive: true, force: true });
  }
});
