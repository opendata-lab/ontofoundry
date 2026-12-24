import { expect, test } from "@playwright/test";
import { modelingSession } from "../../src/test/apiRecords";
import { ELEMENTS, INSTANCE_FACT, INSTANCE_LABEL, INSTANCE_TYPE, mockCanvasApi, REVIEW_SESSION_ID, WORKSPACE_ID } from "./fixtures";

/** Panel sizes come from ratios and sub-pixel layout; a couple of pixels is the same position. */
function expectNear(actual: number, expected: number) {
  expect(Math.abs(actual - expected)).toBeLessThanOrEqual(2);
}


const base = `/workspaces/${WORKSPACE_ID}`;

test.beforeEach(async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.clock.setFixedTime(new Date("2026-10-18T02:00:00Z"));
  await page.addInitScript(() => localStorage.setItem("ontofoundry.semantic.explorer.collapsed", "false"));
});

test("builder empty session aligns conversation guidance and results in two columns", async ({ page }) => {
  await mockCanvasApi(page, { emptySession: true });
  await page.goto(`${base}/builder`);
  await expect(page.getByRole("heading", { name: "开始本体构建", exact: true })).toBeVisible();
  await expect(page.getByRole("heading", { name: "构建配置", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "选择会话模式", exact: true })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "发送", exact: true })).toBeDisabled();
  await expect(page.getByRole("button", { name: "发布预览", exact: true })).toBeDisabled();
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("builder-empty-session.png", { fullPage: true });
});

test("builder unpublished changes retain session history and new session clears without creating", async ({ page }) => {
  await mockCanvasApi(page);
  let sessionCreates = 0;
  page.on("request", (req) => {
    if (req.method() === "POST" && new URL(req.url()).pathname === `/api/v1/workspaces/${WORKSPACE_ID}/sessions`) {
      sessionCreates += 1;
    }
  });
  await page.goto(`${base}/builder?session=${REVIEW_SESSION_ID}&panel=changes`);
  const review = page.getByLabel("未发布修改面板", { exact: true });
  await expect(review.getByRole("article")).toHaveCount(2);
  await expect(review.getByRole("button", { name: "展开 供应商 的属性（1）", exact: true })).toHaveAttribute("aria-expanded", "false");
  await expect(page.getByRole("heading", { name: "供应商范围修订", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "历史会话", exact: true }).click();
  const history = page.getByRole("dialog", { name: "历史会话", exact: true });
  await expect(history.getByRole("cell", { name: "供应商范围修订", exact: true })).toBeVisible();
  await history.getByRole("row").filter({ hasText: "供应商范围修订" }).click();
  await expect(history).not.toBeVisible();
  await expect(page.getByRole("tablist", { name: "已打开的页面" }).locator("[role=tab][aria-selected]")).toHaveCount(1);
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("builder-with-changes.png", { fullPage: true });

  await page.getByRole("button", { name: "新建会话", exact: true }).click();
  await expect(page.getByRole("heading", { name: "开始本体构建", exact: true })).toBeVisible();
  expect(sessionCreates).toBe(0);
});

test("builder draft opens element modal from model results", async ({ page }) => {
  await mockCanvasApi(page);
  await page.goto(`${base}/builder?session=${REVIEW_SESSION_ID}&panel=changes`);
  await expect(page.getByRole("heading", { name: "供应商范围修订", exact: true })).toBeVisible();
  await page.getByRole("tab", { name: /^本体草稿/ }).click();
  await expect(page.getByRole("button", { name: "发布预览", exact: true })).toBeEnabled();
  await expect(page.getByLabel("模型分类", { exact: true }).getByRole("button")).toHaveCount(10);
  await page.getByRole("button", { name: "供应商", exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText("提供商品或服务的组织", { exact: true })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "打开详情", exact: true })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "复制链接", exact: true })).toHaveCount(0);
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("builder-result-modal.png", { fullPage: true });
});

test("builder keeps plan cards in conversation and persists splitter width", async ({ page }) => {
  await mockCanvasApi(page);
  await page.route(
    (url) => url.pathname === `/api/v1/workspaces/${WORKSPACE_ID}/sessions/${REVIEW_SESSION_ID}/agent-conversation`,
    (route) =>
      route.fulfill({
        json: {
          messages: [
            {
              id: "msg-plan",
              role: "assistant",
              content: "",
              status: "success",
              blocks: [
                {
                  type: "permission_request",
                  request_id: "plan-1",
                  tool_name: "ExitPlanMode",
                  risk_level: "plan",
                  summary: [
                    "# 星河采购建模计划",
                    "",
                    "## 目标",
                    "建立供应商与采购订单。",
                    "",
                    "## 步骤",
                    ...Array.from({ length: 40 }, (_, i) => `${i + 1}. 新建对象 **供应商_${i + 1}**`),
                  ].join("\n"),
                  decision: "allow",
                },
              ],
            },
          ],
          run: null,
        },
      }),
  );
  await page.goto(`${base}/builder?session=${REVIEW_SESSION_ID}&panel=changes`);
  const conversation = page.locator("dataagent-conversation");
  const planCard = conversation.locator(".dac-plan-doc");
  const planBody = conversation.locator(".dac-plan-body");
  const viewBtn = conversation.getByRole("button", { name: "查看完整计划", exact: true });
  await expect(planBody).toBeVisible();
  const permissionSelect = conversation.getByRole("combobox", { name: "权限模式", exact: true });
  await expect(permissionSelect).toHaveAttribute("data-value", "plan");
  await permissionSelect.click();
  await expect(conversation.getByRole("listbox", { name: "权限模式" }).getByRole("option")).toHaveCount(2);
  await permissionSelect.press("Escape");

  // Expanding the plan card stays inside the conversation without opening a right-hand PlanPanel.
  await planCard.hover();
  await viewBtn.click();
  await expect(page.getByRole("toolbar", { name: "计划", exact: true })).toHaveCount(0);
  await expect(page.getByLabel("未发布修改面板", { exact: true })).toBeVisible();
  await expect(planBody).toHaveClass(/is-full/);

  // Dragging the splitter divider resizes the results column and persists across reloads.
  const rightPanel = page.locator(".builder-splitter > .ant-splitter-panel").last();
  const leftPanel = page.locator(".builder-splitter > .ant-splitter-panel").first();
  const separator = page.getByRole("separator");
  await expect(separator).toBeVisible();
  const initialRightBox = (await rightPanel.boundingBox())!;
  expectNear(initialRightBox.width, 360);

  const sepBox = (await separator.boundingBox())!;
  const startX = sepBox.x + sepBox.width / 2;
  const startY = sepBox.y + sepBox.height / 2;
  await page.mouse.move(startX, startY);
  await page.mouse.down();
  await page.mouse.move(startX - 140, startY, { steps: 10 });
  await page.mouse.up();

  await expect.poll(async () => (await rightPanel.boundingBox())!.width).toBeGreaterThan(initialRightBox.width + 120);
  const widenedRightBox = (await rightPanel.boundingBox())!;
  expect((await leftPanel.boundingBox())!.width).toBeGreaterThanOrEqual(360);

  await page.reload();
  await expect(page.getByLabel("未发布修改面板", { exact: true })).toBeVisible();
  expectNear((await rightPanel.boundingBox())!.width, widenedRightBox.width);

  // Dragging beyond bounds clamps without collapsing either panel.
  const afterReloadSep = (await separator.boundingBox())!;
  const rx = afterReloadSep.x + afterReloadSep.width / 2;
  const ry = afterReloadSep.y + afterReloadSep.height / 2;
  await page.mouse.move(rx, ry);
  await page.mouse.down();
  await page.mouse.move(rx + 400, ry, { steps: 10 });
  await page.mouse.up();
  await expect.poll(async () => (await rightPanel.boundingBox())!.width).toBeGreaterThanOrEqual(339);
  expect((await rightPanel.boundingBox())!.width).toBeLessThan(widenedRightBox.width);
});

test("semantic canvas releases explorer space and preserves zoom controls", async ({ page }) => {
  await mockCanvasApi(page);
  await page.goto(`${base}/view`);
  const canvas = page.getByLabel("语义关系画布", { exact: true });
  await expect(canvas.locator(".react-flow__node")).toHaveCount(11);
  const expanded = await canvas.boundingBox();
  await page.getByRole("button", { name: "收起资源管理器", exact: true }).click();
  await expect(page.getByRole("tree")).toHaveCount(0);
  await expect(page.getByRole("button", { name: "展开资源管理器", exact: true })).toBeVisible();
  await expect.poll(async () => (await canvas.boundingBox())!.width).toBeGreaterThan(expanded!.width);
  // Resizing and fit view both settle in script, outside CSS animation control.
  const settled = async (read: () => Promise<unknown>) => {
    let previous: unknown = null;
    await expect.poll(async () => {
      const current = JSON.stringify(await read());
      const same = current === previous;
      previous = current;
      return same;
    }, { intervals: [250] }).toBe(true);
  };
  await settled(() => canvas.boundingBox());
  await page.getByRole("button", { name: "适应画布", exact: true }).click();
  const viewport = canvas.locator(".react-flow__viewport");
  await settled(() => viewport.getAttribute("style"));
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("ontology-semantic-collapsed.png", { fullPage: true });

  const before = await viewport.getAttribute("style");
  await page.getByRole("button", { name: "放大", exact: true }).click();
  await expect(viewport).not.toHaveAttribute("style", before!);
  await page.getByRole("button", { name: "展开资源管理器", exact: true }).click();
  await expect(page.getByRole("tree")).toBeVisible();
});

test("semantic overview aligns resource explorer and fixed canvas", async ({ page }) => {
  await mockCanvasApi(page);
  await page.goto(`${base}/view`);
  await expect(page.getByRole("tree")).toBeVisible();
  await expect(page.getByLabel("语义关系画布", { exact: true }).locator(".react-flow__node")).toHaveCount(11);
  await page.getByRole("button", { name: "适应画布", exact: true }).click();
  // Wait for the viewport transform to settle after fitView; fixed graph layout has no random coordinates.
  await expect
    .poll(async () => {
      const viewport = page.locator(".react-flow__viewport");
      const before = await viewport.getAttribute("style");
      await page.waitForTimeout(300);
      return (await viewport.getAttribute("style")) === before;
    })
    .toBe(true);
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("ontology-semantic.png", { fullPage: true });

  await page.getByLabel("本体资源", { exact: true }).locator(`[data-resource="${ELEMENTS.object.id}"]`).dblclick();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText("标题属性", { exact: true })).toBeVisible();
  await expect(dialog.getByRole("button", { name: "复制链接", exact: true })).toHaveCount(0);
  await expect(page).toHaveScreenshot("ontology-element-modal.png", { fullPage: true });
  const graphTransform = await page.locator(".react-flow__viewport").first().getAttribute("style");
  await dialog.getByRole("tab", { name: /^字段/ }).click();
  const search = dialog.getByRole("searchbox", { name: "搜索属性", exact: true });
  const table = dialog.locator(".source-fields-layout .ant-table").last();
  const before = await table.boundingBox();
  await search.fill("编号");
  await dialog.getByRole("tab", { name: /^关系/ }).click();
  await dialog.getByRole("tab", { name: /^字段/ }).click();
  await expect(search).toHaveValue("编号");
  const after = await table.boundingBox();
  expectNear(after!.width, before!.width);
  expectNear(after!.x, before!.x);
  await dialog.getByRole("button", { name: "展开弹窗", exact: true }).click();
  await expect(dialog.getByRole("button", { name: "还原弹窗", exact: true })).toBeVisible();
  await expect(table).toBeVisible();
  await expect(page.locator(".react-flow__viewport").first()).toHaveAttribute("style", graphTransform!);

  await dialog.getByRole("button", { name: "打开详情", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/elements/object_type/${ELEMENTS.object.id}`));
  await expect(dialog).not.toBeVisible();
});

test("instance browser aligns filters, table and detail sections", async ({ page }) => {
  await mockCanvasApi(page);
  await page.goto(`${base}/objects/${INSTANCE_TYPE.id}/instances`);
  await expect(page.getByRole("link", { name: INSTANCE_LABEL, exact: true })).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("instances-browser.png", { fullPage: true });

  await page.getByRole("link", { name: INSTANCE_LABEL, exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/instances/${INSTANCE_FACT.id}$`));
  await expect(page.getByRole("heading", { name: "全部属性", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "实例图谱", exact: true }).click();
  await expect(page.getByRole("combobox", { name: "实例图谱深度", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "返回详情", exact: true }).click();
  await expect(page.getByRole("heading", { name: "全部属性", exact: true })).toBeVisible();
});

test("builder shows pre-publish issues in the unpublished changes panel", async ({ page }) => {
  await mockCanvasApi(page);
  await page.goto(`${base}/builder?session=${REVIEW_SESSION_ID}&panel=changes`);
  const review = page.getByLabel("未发布修改面板", { exact: true });
  await review.getByRole("tab", { name: /发布前问题/ }).click();
  await expect(review.getByText("1 项发布前问题待处理", { exact: true })).toBeVisible();
  await expect(review.getByText("对象 供应商 未指定逻辑键", { exact: true })).toBeVisible();
  await expect(review.getByText("供应商名称尚未绑定数据来源", { exact: true })).toBeVisible();
  await page.evaluate(() => document.fonts.ready);
  await expect(page).toHaveScreenshot("builder-publish-issues.png", { fullPage: true });
});

test("builder keeps blank session across reload and promotes only the originating tab when switching mid-create", async ({ page }) => {
  await mockCanvasApi(page);
  const createdId = "session-created-e2e";
  const createdSession = modelingSession({
    id: createdId,
    workspace_id: WORKSPACE_ID,
    created_by: "user-visual-demo",
    base_version_id: "ver-visual-demo-2",
    title: "虚构新建会话",
    revision: 0,
    updated_at: "2026-10-18T02:00:00Z",
  });
  let createCalls = 0;
  let releaseCreate!: () => void;
  const createStarted = new Promise<void>((resolve) => {
    void page.route(
      (url) => url.pathname === `/api/v1/workspaces/${WORKSPACE_ID}/sessions`,
      async (route) => {
        if (route.request().method() === "POST") {
          createCalls += 1;
          resolve();
          await new Promise<void>((done) => { releaseCreate = done; });
          await route.fulfill({ status: 201, json: createdSession });
          return;
        }
        await route.fallback();
      },
    );
  });
  const sentMessages: { path: string; content: string }[] = [];
  await page.route(
    (url) => url.pathname.startsWith(`/api/v1/workspaces/${WORKSPACE_ID}/sessions/${createdId}`),
    async (route) => {
      const { pathname } = new URL(route.request().url());
      if (pathname.endsWith("/unpublished-changes")) {
        await route.fulfill({ json: { items: [], next_cursor: null, total: 0 } });
      } else if (pathname.endsWith("/publish-issues")) {
        await route.fulfill({ json: { publishable: true, issues: [], warnings: [] } });
      } else if (pathname.endsWith("/agent-conversation/messages")) {
        const body = route.request().postDataJSON() as { content: string };
        sentMessages.push({ path: pathname, content: body.content });
        await route.fulfill({ status: 202, json: { task_id: `task-${sentMessages.length}`, status: "running" } });
      } else if (pathname.endsWith("/agent-conversation/events")) {
        const taskId = `task-${Math.max(1, sentMessages.length)}`;
        await route.fulfill({
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
          body: `event: done\ndata: ${JSON.stringify({ task_id: taskId, status: "finished" })}\n\n`,
        });
      } else if (pathname.endsWith("/agent-conversation")) {
        await route.fulfill({ json: { messages: [], run: null } });
      } else {
        await route.fulfill({
          json: createdSession,
        });
      }
    },
  );

  const tabStrip = page.getByRole("tablist", { name: "已打开的页面" });
  const tabs = tabStrip.locator("[role=tab][aria-selected]");

  await page.goto(`${base}/builder?session=${REVIEW_SESSION_ID}&panel=changes`);
  await expect(page.getByRole("heading", { name: "供应商范围修订", exact: true })).toBeVisible();
  await page.getByRole("button", { name: "新建会话", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/builder\\?session=new$`));
  await expect(tabs).toHaveCount(2);

  // Switch away and reload: both the existing session tab and the explicit blank tab survive.
  await page.getByRole("navigation", { name: "工作空间导航" }).getByRole("link", { name: "数据管理", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/mappings$`));
  await expect(tabs).toHaveCount(3);
  await page.reload();
  await expect(tabs).toHaveCount(3);
  await expect(tabStrip.getByRole("tab", { name: "构建 · 供应商范围修订", exact: true })).toBeVisible();
  await expect(tabStrip.getByRole("tab", { name: "本体构建", exact: true })).toBeVisible();

  // Switch back to the blank tab and send message 1 while create is deferred, then switch to 数据管理 mid-flight.
  await tabStrip.getByRole("tab", { name: "本体构建", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/builder\\?session=new$`));
  const activePanel = page.locator('[role="tabpanel"]:not([aria-hidden="true"])');
  const conversation = activePanel.locator("dataagent-conversation");
  await conversation.locator("textarea").fill("第一条虚构建模消息");
  await conversation.getByRole("button", { name: "发送", exact: true }).click();
  await createStarted;

  await tabStrip.getByRole("tab", { name: "数据管理", exact: true }).click();
  await expect(page).toHaveURL(new RegExp(`/mappings$`));
  releaseCreate();

  // Creation promotes only the originating blank tab without pulling the user away or opening a 4th tab.
  await expect.poll(() => sentMessages.length).toBe(1);
  expect(sentMessages[0]).toEqual({
    path: `/api/v1/workspaces/${WORKSPACE_ID}/sessions/${createdId}/agent-conversation/messages`,
    content: "第一条虚构建模消息",
  });
  await expect(page).toHaveURL(new RegExp(`/mappings$`));
  await expect(tabs).toHaveCount(3);
  await expect(tabStrip.getByRole("tab", { name: /^构建 · 虚构新建会话/ })).toBeVisible();

  // Returning to the promoted tab and sending message 2 targets the exact same session with no extra tab.
  await tabStrip.getByRole("tab", { name: /^构建 · 虚构新建会话/ }).click();
  await expect(page).toHaveURL(new RegExp(`/builder\\?session=${createdId}$`));
  await expect(tabs).toHaveCount(3);
  const promotedConversation = page.locator('[role="tabpanel"]:not([aria-hidden="true"]) dataagent-conversation');
  await expect(promotedConversation.getByText("上一轮结果还在处理，请稍候")).toHaveCount(0);
  await expect(promotedConversation.locator("textarea")).toBeEnabled();
  await promotedConversation.locator("textarea").fill("第二条虚构建模消息");
  await promotedConversation.getByRole("button", { name: "发送", exact: true }).click();

  await expect.poll(() => sentMessages.length).toBe(2);
  expect(sentMessages[1]).toEqual({
    path: `/api/v1/workspaces/${WORKSPACE_ID}/sessions/${createdId}/agent-conversation/messages`,
    content: "第二条虚构建模消息",
  });
  expect(createCalls).toBe(1);
  await expect(tabs).toHaveCount(3);
});

test("builder resets permission mode to plan when opening an unexecuted historical session from a blank tab", async ({ page }) => {
  await mockCanvasApi(page);
  await page.goto(`${base}/builder?session=new`);
  const conversation = page.locator("dataagent-conversation");
  const permissionSelect = conversation.getByRole("combobox", { name: "权限模式", exact: true });
  await expect(permissionSelect).toHaveAttribute("data-value", "plan");
  await permissionSelect.click();
  await conversation.getByRole("option", { name: /自动写入/ }).click();
  await expect(permissionSelect).toHaveAttribute("data-value", "acceptEdits");

  await page.getByRole("button", { name: "历史会话", exact: true }).click();
  const history = page.getByRole("dialog", { name: "历史会话", exact: true });
  await history.getByRole("row").filter({ hasText: "供应商范围修订" }).click();
  await expect(history).not.toBeVisible();
  await expect(page).toHaveURL(new RegExp(`/builder\\?session=${REVIEW_SESSION_ID}$`));
  await expect(permissionSelect).toHaveAttribute("data-value", "plan");
});

test("builder expands and approves a waiting_permission plan card inside the conversation", async ({ page }) => {
  await mockCanvasApi(page);
  const taskId = "task-plan-pending-1";
  const requestId = "plan-req-pending-1";
  const interactions: { path: string; body: Record<string, unknown> }[] = [];
  await page.route(
    (url) => url.pathname === `/api/v1/workspaces/${WORKSPACE_ID}/sessions/${REVIEW_SESSION_ID}/agent-conversation`,
    (route) =>
      route.fulfill({
        json: {
          messages: [
            {
              id: "msg-plan-pending",
              role: "assistant",
              task_id: taskId,
              content: "",
              status: "waiting_permission",
              blocks: [
                {
                  type: "permission_request",
                  request_id: requestId,
                  tool_name: "ExitPlanMode",
                  risk_level: "plan",
                  summary: [
                    "# 星河待确认建模计划",
                    "",
                    "## 步骤",
                    ...Array.from({ length: 30 }, (_, i) => `${i + 1}. 新建对象 **虚构实体_${i + 1}**`),
                  ].join("\n"),
                  decision: "pending",
                },
              ],
            },
          ],
          run: { task_id: taskId, status: "waiting_permission" },
        },
      }),
  );
  await page.route(
    (url) => url.pathname === `/api/v1/workspaces/${WORKSPACE_ID}/sessions/${REVIEW_SESSION_ID}/agent-conversation/events`,
    async (route) => {
      // Keep the SSE response minimal so the SDK stays parked on the loaded waiting_permission state.
      await route.fulfill({
        status: 200,
        headers: { "Content-Type": "text/event-stream" },
        body: ": keepalive\n\n",
      });
    },
  );
  await page.route(
    (url) => url.pathname === `/api/v1/workspaces/${WORKSPACE_ID}/sessions/${REVIEW_SESSION_ID}/agent-conversation/interactions`,
    async (route) => {
      interactions.push({
        path: new URL(route.request().url()).pathname,
        body: route.request().postDataJSON() as Record<string, unknown>,
      });
      await route.fulfill({ status: 200, json: { ok: true } });
    },
  );

  await page.goto(`${base}/builder?session=${REVIEW_SESSION_ID}&panel=changes`);
  const conversation = page.locator("dataagent-conversation");
  const planCard = conversation.locator(".dac-plan-doc");
  const planBody = conversation.locator(".dac-plan-body");
  await expect(planBody).toBeVisible();

  await planCard.hover();
  await conversation.getByRole("button", { name: "查看完整计划", exact: true }).click();
  await expect(planBody).toHaveClass(/is-full/);
  await expect(page.getByRole("toolbar", { name: "计划", exact: true })).toHaveCount(0);
  await expect(page.getByLabel("未发布修改面板", { exact: true })).toBeVisible();

  await conversation.getByRole("button", { name: /是，开始执行/ }).click();
  await expect.poll(() => interactions.length).toBe(1);
  expect(interactions[0]).toEqual({
    path: `/api/v1/workspaces/${WORKSPACE_ID}/sessions/${REVIEW_SESSION_ID}/agent-conversation/interactions`,
    body: {
      task_id: taskId,
      kind: "permission",
      request_id: requestId,
      payload: { decision: "allow" },
    },
  });
});
