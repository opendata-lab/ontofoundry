import { expect, test } from "@playwright/test";
import { mockMappingsApi, WORKSPACE_ID } from "./fixtures";

test.beforeEach(async ({ page }) => {
  await mockMappingsApi(page);
});

test("object catalog keeps inherited counts, filters and detail links", async ({ page }) => {
  await page.goto(`/workspaces/${WORKSPACE_ID}/objects`);
  await expect(page.getByRole("heading", { name: "本体对象", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "个人", exact: true })).toBeVisible();
  await expect(page.getByRole("row").filter({ has: page.getByRole("link", { name: "个人", exact: true }) }).getByRole("cell", { name: "当事人", exact: true })).toBeVisible();
  await expect(page.getByRole("columnheader", { name: "英文标识", exact: true })).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("catalog-objects.png", { fullPage: true });

  await page.getByRole("row").filter({ has: page.getByRole("link", { name: "供应商", exact: true }) }).getByRole("cell", { name: "supplier", exact: true }).click();
  const drawer = page.getByRole("dialog");
  await expect(drawer.getByText("实体类型详情快览")).toBeVisible();
  await expect(drawer.getByText("数据映射")).toBeVisible();
  await expect(drawer.getByText("核心属性")).toBeVisible();
  await expect(drawer.getByRole("button", { name: "打开完整详情" })).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("catalog-quick-view.png", { fullPage: true });
  await drawer.getByRole("button", { name: "关闭快览" }).click();
  await expect(drawer).toBeHidden();

  await page.getByRole("searchbox", { name: "搜索目录" }).fill("person");
  await expect(page.getByRole("table").getByRole("row")).toHaveCount(2);
  await expect(page.getByRole("link", { name: "个人", exact: true })).toHaveAttribute("href", /elements\/object_type\//);
});

test("relation catalog aligns endpoints and multiplicity", async ({ page }) => {
  await page.goto(`/workspaces/${WORKSPACE_ID}/relations`);
  await expect(page.getByRole("heading", { level: 1, name: "本体对象", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: "signer", exact: true })).toBeVisible();
  await expect(page.getByRole("columnheader", { name: "关系含义" })).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("catalog-relations.png", { fullPage: true });
});

test("connections show compact rows and preserve the add action", async ({ page }) => {
  await page.goto(`/workspaces/${WORKSPACE_ID}/connections`);
  await expect(page.getByRole("heading", { name: "数据连接", exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "星河零售只读库", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "测试", exact: true })).toHaveCount(2);
  await expect(page.getByRole("columnheader", { name: "数据库", exact: true })).toHaveCount(0);
  await expect(page.getByText("整个服务", { exact: true })).toHaveCount(0);
  await expect(page.getByRole("cell", { name: "retail-db.example.invalid:5432/xinghe_demo", exact: true })).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("connections.png", { fullPage: true });

  await page.getByRole("button", { name: "添加连接", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "添加数据连接" })).toBeVisible();
  await expect(page.getByRole("spinbutton", { name: "端口" })).toHaveValue("5432");
});

test("settings fill the body with info and member panels", async ({ page }) => {
  await page.goto(`/workspaces/${WORKSPACE_ID}/settings`);
  await expect(page.getByRole("heading", { name: "空间设置", exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "linxiao （当前用户）", exact: true })).toBeVisible();
  await expect(page.getByRole("cell", { name: "chenning", exact: true })).toBeVisible();
  await expect(page.getByRole("columnheader")).toHaveText(["用户名", "角色", "操作"]);
  await expect(page.getByRole("button", { name: "保存空间信息" })).toBeDisabled();
  await expect(page.getByText("DataAgent 连通性", { exact: true })).toHaveCount(0);
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("settings.png", { fullPage: true });
});

test("directory shows published, unpublished and reader workspaces", async ({ page }) => {
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "工作空间", exact: true })).toBeVisible();
  await expect(page.getByRole("link", { name: /^星河零售示例空间/ })).toHaveAttribute(
    "href",
    `/workspaces/${WORKSPACE_ID}/view`,
  );
  await expect(page.getByText("尚未发布", { exact: true })).toBeVisible();
  await expect(page.getByText("公开", { exact: true })).toBeVisible();
  await expect(page.getByText("只读访问", { exact: true })).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("workspace-directory.png", { fullPage: true });
});

test("delivery history keeps version messages and counts in the panel", async ({ page }) => {
  await page.goto(`/workspaces/${WORKSPACE_ID}/delivery?tab=history`);
  await expect(page.getByRole("cell", { name: "补充设备与车辆继承关系", exact: true })).toBeVisible();
  await expect(page.getByText("比较历史版本", { exact: true })).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("delivery-history.png", { fullPage: true });
});

test("delivery service access uses divided sections in one panel", async ({ page }) => {
  await page.goto(`/workspaces/${WORKSPACE_ID}/delivery?tab=service`);
  await expect(page.getByRole("heading", { name: "REST API", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "MCP", exact: true })).toBeVisible();
  await expect(page.getByText("get_object", { exact: true })).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("delivery-service.png", { fullPage: true });
});
