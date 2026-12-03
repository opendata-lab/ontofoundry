import fs from "node:fs";
import path from "node:path";
import { expect, test, type Locator, type Page } from "@playwright/test";

type RuntimeConfig = {
  run_id: string;
  base_url: string;
  lan_url: string;
  admin_username: string;
  admin_password: string;
  doris_host: string;
  doris_port: number;
  doris_schema: string;
  doris_ro_user: string;
  doris_ro_password: string;
  expected_tables: string[];
  sample_instance_markers: Record<string, string[]>;
  business_spec_path: string;
  screenshots_dir: string;
  result_path: string;
  modeling_timeout_ms: number;
};

type StepReport = {
  step: number;
  name: string;
  status: "passed" | "failed" | "skipped";
  duration_seconds: number;
  model_turns: number | null;
  screenshots: string[];
  notes: string;
  details?: Record<string, unknown>;
};

type UnpublishedChangeItem = {
  target_id: string;
  target_kind: string;
  action: string;
  display_name: string;
  undo_event_id?: string | null;
  dependent_event_ids?: string[];
  before?: Record<string, unknown> | null;
  after?: Record<string, unknown> | null;
  at?: string | null;
};

type PublishIssuesPayload = {
  publishable: boolean;
  issues: Array<{
    code?: string;
    category?: string;
    target_kind?: string;
    target_id?: string;
    element_id?: string;
    message: string;
  }>;
  warnings?: Array<{ code?: string; message: string }>;
};

const WORKSPACE_NAME = "星帆零食铺全流程验收";
const WORKSPACE_SLUG = "starsail-retail-e2e";
const CONNECTION_NAME = "星帆零食铺 Doris 只读连接";
const AUTOWRITE_NEW_DESC = "星帆零食铺核心业务主数据对象（自动写入验证）";

function loadConfig(): RuntimeConfig {
  const cfgPath = process.env.FULLFLOW_CONFIG_FILE;
  if (!cfgPath) {
    throw new Error(
      "FULLFLOW_CONFIG_FILE is not set. Run this test via scripts/e2e/run_fullflow.py.",
    );
  }
  return JSON.parse(fs.readFileSync(cfgPath, "utf-8")) as RuntimeConfig;
}

async function fetchUnpublishedChanges(
  page: Page,
  baseUrl: string,
  workspaceId: string,
  sessionId: string,
): Promise<{ total: number; items: UnpublishedChangeItem[] }> {
  const all: UnpublishedChangeItem[] = [];
  let cursor: string | null = null;
  let reportedTotal: number | null = null;
  for (let i = 0; i < 50; i += 1) {
    const qs = new URLSearchParams({ limit: "200" });
    if (cursor) qs.set("cursor", cursor);
    const resp = await page.request.get(
      `${baseUrl}/api/v1/workspaces/${workspaceId}/sessions/${sessionId}/unpublished-changes?${qs}`,
    );
    expect(resp.ok(), `unpublished-changes HTTP ${resp.status()}`).toBeTruthy();
    const data = (await resp.json()) as {
      total?: number;
      items?: UnpublishedChangeItem[];
      next_cursor?: string | null;
    };
    if (reportedTotal === null && typeof data.total === "number") {
      reportedTotal = data.total;
    }
    if (Array.isArray(data.items)) {
      all.push(...data.items);
    }
    if (!data.next_cursor) break;
    cursor = data.next_cursor;
  }
  return { total: reportedTotal ?? all.length, items: all };
}

async function fetchPublishIssues(
  page: Page,
  baseUrl: string,
  workspaceId: string,
  sessionId: string,
): Promise<PublishIssuesPayload> {
  const resp = await page.request.get(
    `${baseUrl}/api/v1/workspaces/${workspaceId}/sessions/${sessionId}/publish-issues`,
  );
  expect(resp.ok(), `publish-issues HTTP ${resp.status()}`).toBeTruthy();
  return (await resp.json()) as PublishIssuesPayload;
}

async function fetchSessionDetail(
  page: Page,
  baseUrl: string,
  workspaceId: string,
  sessionId: string,
): Promise<Record<string, unknown>> {
  const resp = await page.request.get(
    `${baseUrl}/api/v1/workspaces/${workspaceId}/sessions/${sessionId}`,
  );
  expect(resp.ok(), `session detail HTTP ${resp.status()}`).toBeTruthy();
  return (await resp.json()) as Record<string, unknown>;
}

async function installConversationEventTracker(page: Page): Promise<void> {
  await page.evaluate(() => {
    const w = window as unknown as {
      __ffEvents?: Array<{ type: string; detail: unknown; at: number }>;
      __ffCompleteCount?: number;
      __ffLastStatus?: string;
      __ffLastError?: string;
      __ffListenerBound?: boolean;
    };
    if (w.__ffListenerBound) return;
    w.__ffEvents = [];
    w.__ffCompleteCount = 0;
    w.__ffLastStatus = "";
    w.__ffLastError = "";
    const bind = () => {
      const el = document.querySelector("dataagent-conversation");
      if (!el) return false;
      el.addEventListener("dataagent-run-change", (e: Event) => {
        const detail = (e as CustomEvent<{ status?: string }>).detail;
        w.__ffLastStatus = detail?.status ?? "";
        w.__ffEvents?.push({ type: "run-change", detail, at: Date.now() });
      });
      el.addEventListener("dataagent-complete", (e: Event) => {
        const detail = (e as CustomEvent).detail;
        w.__ffCompleteCount = (w.__ffCompleteCount ?? 0) + 1;
        w.__ffLastStatus = "completed";
        w.__ffEvents?.push({ type: "complete", detail, at: Date.now() });
      });
      el.addEventListener("dataagent-error", (e: Event) => {
        const detail = (e as CustomEvent<{ message?: string }>).detail;
        w.__ffLastError = detail?.message ?? "unknown error";
        w.__ffEvents?.push({ type: "error", detail, at: Date.now() });
      });
      w.__ffListenerBound = true;
      return true;
    };
    if (!bind()) {
      const obs = new MutationObserver(() => {
        if (bind()) obs.disconnect();
      });
      obs.observe(document.body, { childList: true, subtree: true });
    }
  });
}

async function getCompleteCount(page: Page): Promise<number> {
  return page.evaluate(() => {
    const w = window as unknown as { __ffCompleteCount?: number };
    return w.__ffCompleteCount ?? 0;
  });
}

/**
 * Wait for a DataAgent run inside `<dataagent-conversation>` to reach completion.
 * Optionally approves plan cards or answers unexpected question cards if `autoHandleCards` is set.
 */
async function waitForConversationRunComplete(
  page: Page,
  conv: Locator,
  prevCompleteCount: number,
  options: {
    timeoutMs: number;
    autoApprovePlan?: boolean;
    autoAnswerQuestions?: boolean;
    onPlanCard?: () => Promise<void>;
    onQuestionCard?: () => Promise<void>;
  },
): Promise<{ sawPlanCard: boolean; questionCardsHandled: number; lastError: string }> {
  const deadline = Date.now() + options.timeoutMs;
  let sawPlanCard = false;
  let questionCardsHandled = 0;

  while (Date.now() < deadline) {
    const completeNow = await getCompleteCount(page);
    if (completeNow > prevCompleteCount) {
      // Give UI a moment to refresh unpublished changes after dataagent-complete.
      await page.waitForTimeout(1500);
      const lastError = await page.evaluate(
        () => (window as unknown as { __ffLastError?: string }).__ffLastError ?? "",
      );
      return { sawPlanCard, questionCardsHandled, lastError };
    }

    // Check for an interactive plan card waiting for approval.
    const approveBtn = conv.locator("button.dac-plan-choice.primary").last();
    if (await approveBtn.isVisible().catch(() => false)) {
      if (await approveBtn.isEnabled().catch(() => false)) {
        sawPlanCard = true;
        if (options.onPlanCard) {
          await options.onPlanCard();
        }
        if (options.autoApprovePlan) {
          await approveBtn.click();
          await page.waitForTimeout(1500);
          continue;
        }
      }
    }

    // Check for an unanswered question card (AskUserQuestion) if enabled.
    const unansweredQ = conv.locator(".dac-q-card:not(.is-answered)").last();
    if (options.autoAnswerQuestions && (await unansweredQ.isVisible().catch(() => false))) {
      questionCardsHandled += 1;
      if (options.onQuestionCard) {
        await options.onQuestionCard();
      }
      const optionBtns = unansweredQ.locator("button.dac-q-opt");
      const count = await optionBtns.count();
      if (count > 0) {
        let clicked = false;
        // Prefer the first enabled recommended option that is not "先不执行".
        for (let idx = 0; idx < count; idx += 1) {
          const btn = optionBtns.nth(idx);
          const txt = (await btn.innerText().catch(() => "")).trim();
          if (txt.includes("推荐") && !txt.includes("先不执行") && (await btn.isEnabled().catch(() => false))) {
            await btn.click();
            clicked = true;
            break;
          }
        }
        if (!clicked) {
          for (let idx = 0; idx < count; idx += 1) {
            const btn = optionBtns.nth(idx);
            const txt = (await btn.innerText().catch(() => "")).trim();
            if (!txt.includes("先不执行") && (await btn.isEnabled().catch(() => false))) {
              await btn.click();
              clicked = true;
              break;
            }
          }
        }
        if (!clicked) {
          await optionBtns.first().click().catch(() => undefined);
        }
        await page.waitForTimeout(400);
        const nextOrSubmit = unansweredQ.locator("button.dac-q-next");
        if (await nextOrSubmit.isVisible().catch(() => false)) {
          if (await nextOrSubmit.isEnabled().catch(() => false)) {
            await nextOrSubmit.click();
          }
        }
      }
      await page.waitForTimeout(1500);
      continue;
    }

    // Also check if conversation stopped running without emitting complete (e.g. error state).
    const status = await page.evaluate(() => {
      const w = window as unknown as { __ffLastStatus?: string; __ffLastError?: string };
      return { status: w.__ffLastStatus ?? "", error: w.__ffLastError ?? "" };
    });
    if (status.status === "failed" || status.status === "cancelled") {
      throw new Error(`Conversation run ended with status=${status.status}: ${status.error}`);
    }

    await page.waitForTimeout(2000);
  }
  throw new Error(`Timed out after ${options.timeoutMs}ms waiting for conversation run completion`);
}

function pickSafeUndoCandidate(items: UnpublishedChangeItem[]): UnpublishedChangeItem {
  const undoable = items.filter((item) => Boolean(item.undo_event_id));
  if (!undoable.length) {
    throw new Error("No undoable items in unpublished-changes list");
  }
  const leaf = undoable.filter((item) => (item.dependent_event_ids?.length ?? 0) === 0);
  const pool = leaf.length ? leaf : undoable;

  // Prefer non-critical properties (like opened_date/city/category) or rules/actions so Steps 5-7 stay intact.
  const preferredNames = ["opened_date", "city", "category", "unit_price"];
  for (const name of preferredNames) {
    const found = pool.find((item) => {
      const afterName = String((item.after as { name?: string } | null)?.name ?? "");
      return item.target_kind === "property" && afterName === name;
    });
    if (found) return found;
  }
  const nonCriticalKinds = ["action", "rule", "property"];
  for (const k of nonCriticalKinds) {
    const found = pool.find((item) => item.target_kind === k);
    if (found) return found;
  }
  return pool[0];
}

test("OntoFoundry full-flow E2E (Steps 1-6 + Step 8 LAN IP)", async ({ page, browser }) => {
  const cfg = loadConfig();
  fs.mkdirSync(cfg.screenshots_dir, { recursive: true });

  const steps: StepReport[] = [];
  const consoleErrors: string[] = [];
  const pageErrors: string[] = [];
  page.on("pageerror", (err) => pageErrors.push(err.message));
  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text());
  });

  let workspaceId = "";
  let mainSessionId = "";
  let mainTopicId = "";
  let lanSessionId = "";
  let lanTopicId = "";
  let step3FixRan = false;
  let autowriteTarget: UnpublishedChangeItem | null = null;

  const saveProgress = () => {
    const payload = {
      run_id: cfg.run_id,
      workspace_id: workspaceId,
      main_session_id: mainSessionId,
      main_topic_id: mainTopicId,
      lan_session_id: lanSessionId,
      lan_topic_id: lanTopicId,
      step3_fix_ran: step3FixRan,
      console_errors: consoleErrors,
      page_errors: pageErrors,
      steps,
    };
    fs.writeFileSync(cfg.result_path, JSON.stringify(payload, null, 2), "utf-8");
  };

  const snap = async (filename: string): Promise<string> => {
    const full = path.join(cfg.screenshots_dir, filename);
    await page.screenshot({ path: full, fullPage: false });
    return full;
  };

  const runStep = async (
    stepNum: number,
    name: string,
    fn: (shots: string[]) => Promise<{ notes: string; details?: Record<string, unknown> }>,
  ) => {
    const t0 = Date.now();
    const shots: string[] = [];
    try {
      const res = await fn(shots);
      steps.push({
        step: stepNum,
        name,
        status: "passed",
        duration_seconds: Number(((Date.now() - t0) / 1000).toFixed(2)),
        model_turns: null,
        screenshots: shots,
        notes: res.notes,
        details: res.details,
      });
      saveProgress();
    } catch (err) {
      const failShot = path.join(cfg.screenshots_dir, `step${stepNum}-failure.png`);
      await page.screenshot({ path: failShot, fullPage: false }).catch(() => undefined);
      shots.push(failShot);
      const message = err instanceof Error ? err.message : String(err);
      steps.push({
        step: stepNum,
        name,
        status: "failed",
        duration_seconds: Number(((Date.now() - t0) / 1000).toFixed(2)),
        model_turns: null,
        screenshots: shots,
        notes: message,
      });
      saveProgress();
      throw err;
    }
  };

  // =========================================================================
  // Step 1: Admin login, create workspace, add Doris connection & sync tables
  // =========================================================================
  await runStep(1, "登录、创建工作空间、添加 Doris 连接并同步表", async (shots) => {
    await page.goto(`${cfg.base_url}/login`, { waitUntil: "networkidle" });
    await page.getByLabel("用户名").fill(cfg.admin_username);
    await page.getByLabel("密码").fill(cfg.admin_password);
    await page.getByRole("button", { name: "登录" }).click();

    const createWsBtn = page.getByRole("button", { name: "创建工作空间" }).first();
    await expect(createWsBtn).toBeVisible({ timeout: 20_000 });
    shots.push(await snap("step1-01-logged-in.png"));

    await createWsBtn.click();
    const wsModal = page.locator(".ant-modal").filter({ hasText: "创建工作空间" });
    await expect(wsModal).toBeVisible();
    await wsModal.getByLabel("空间名称").fill(WORKSPACE_NAME);
    await wsModal.getByLabel("空间标识").fill(WORKSPACE_SLUG);
    await wsModal.getByLabel("空间说明").fill("虚构星帆零食铺门店订单业务全流程验收空间");
    await wsModal.getByRole("button", { name: "创建工作空间" }).click();

    await page.waitForURL(/\/workspaces\/[0-9a-f-]+\/view/, { timeout: 20_000 });
    const match = page.url().match(/\/workspaces\/([0-9a-f-]+)\//);
    expect(match, `Could not parse workspaceId from ${page.url()}`).toBeTruthy();
    workspaceId = match![1];
    await page.waitForLoadState("networkidle");
    shots.push(await snap("step1-02-workspace-created.png"));

    // Navigate to 数据连接 and add Doris connection
    await page.getByRole("link", { name: "数据连接" }).click();
    await expect(page.getByRole("button", { name: "添加连接" })).toBeVisible();
    await page.getByRole("button", { name: "添加连接" }).click();

    const connModal = page.locator(".ant-modal").filter({ hasText: "添加数据连接" });
    await expect(connModal).toBeVisible();
    await connModal.getByLabel("连接名称").fill(CONNECTION_NAME);
    // Open Ant Design Select for 数据库类型
    await connModal.locator(".ant-select").click();
    await page.locator(".ant-select-item-option").filter({ hasText: "Apache Doris" }).click();
    await connModal.getByLabel("主机").fill(cfg.doris_host);
    // Port auto-fills to 9030 on kind=doris; verify and override if custom
    const portInput = connModal.getByLabel("端口");
    await portInput.fill(String(cfg.doris_port));
    await connModal.getByLabel("查询用户名").fill(cfg.doris_ro_user);
    await connModal.getByLabel("密码").fill(cfg.doris_ro_password);
    await connModal.getByRole("button", { name: "测试并保存" }).click();

    await expect(connModal).toBeHidden({ timeout: 30_000 });
    await expect(page.getByText(CONNECTION_NAME)).toBeVisible();
    shots.push(await snap("step1-03-doris-connection.png"));

    // Navigate to 数据管理 and sync all 4 tables from the fictional Doris schema
    await page.getByRole("link", { name: "数据管理" }).click();
    await expect(page.getByRole("button", { name: "同步数据表" })).toBeVisible();
    await page.getByRole("button", { name: "同步数据表" }).click();

    const syncModal = page.locator(".ant-modal").filter({ hasText: "同步数据表" });
    await expect(syncModal).toBeVisible();
    // Step 0 -> Step 1 (load schemas)
    await syncModal.getByRole("button", { name: "下一步" }).click();
    const schemaCheckbox = syncModal.getByRole("checkbox", { name: cfg.doris_schema });
    await expect(schemaCheckbox).toBeVisible({ timeout: 30_000 });
    await schemaCheckbox.check();
    // Step 1 -> Step 2 (load tables)
    await syncModal.getByRole("button", { name: "下一步" }).click();
    await expect(syncModal.getByRole("button", { name: "全选全部" })).toBeVisible({ timeout: 30_000 });
    await syncModal.getByRole("button", { name: "全选全部" }).click();
    // Step 2 -> Step 3 (start sync)
    await syncModal.getByRole("button", { name: "开始同步" }).click();
    await expect(syncModal.getByText("同步完成")).toBeVisible({ timeout: 120_000 });
    shots.push(await snap("step1-04-tables-synced.png"));
    await syncModal.getByRole("button", { name: "关闭" }).click();

    // Verify all 4 tables are registered via API
    const regResp = await page.request.get(
      `${cfg.base_url}/api/v1/workspaces/${workspaceId}/registered-tables`,
    );
    expect(regResp.ok()).toBeTruthy();
    const regData = (await regResp.json()) as { items?: Array<{ table_name?: string; name?: string }> };
    const syncedNames = new Set(
      (regData.items ?? []).map((t) => t.table_name ?? t.name ?? ""),
    );
    for (const tbl of cfg.expected_tables) {
      expect(syncedNames.has(tbl), `Expected synced table ${tbl}`).toBeTruthy();
    }
    return {
      notes: `workspace=${workspaceId}, synced ${cfg.expected_tables.length} tables from ${cfg.doris_schema}`,
      details: { workspace_id: workspaceId, synced_tables: Array.from(syncedNames) },
    };
  });

  // =========================================================================
  // Step 2: Builder page — new session (plan mode), upload md, prompt, approve plan, wait
  // =========================================================================
  await runStep(2, "建模页新建会话、上传材料、计划模式批准并完成建模", async (shots) => {
    await page.getByRole("link", { name: "本体构建" }).click();
    await page.waitForSelector("dataagent-conversation", { timeout: 20_000 });
    await installConversationEventTracker(page);

    const newSessionBtn = page.getByRole("button", { name: "新建会话" });
    await expect(newSessionBtn).toBeVisible();
    await newSessionBtn.click();

    const conv = page.locator("dataagent-conversation");
    const permSelect = conv.locator('select[data-control="permission-mode"]');
    await expect(permSelect).toBeVisible({ timeout: 15_000 });
    await expect(permSelect).toHaveValue("plan");

    // Upload fictional business specification markdown using the "+" button
    const attachBtn = conv.locator('button[data-action="attach"]');
    await expect(attachBtn).toBeVisible();
    const [fileChooser] = await Promise.all([
      page.waitForEvent("filechooser"),
      attachBtn.click(),
    ]);
    await fileChooser.setFiles(cfg.business_spec_path);

    await expect(conv.locator(".dac-chip")).toContainText("starsail_retail_business.md", {
      timeout: 30_000,
    });
    await expect(conv.getByText("上传中…")).toBeHidden({ timeout: 30_000 });
    shots.push(await snap("step2-01-material-uploaded.png"));

    // Capture session id once upload/ensure creates it (or after send)
    const beforeComplete = await getCompleteCount(page);
    const input = conv.locator("textarea.dac-input");
    await input.fill(
      "为门店订单这几张表建模，结合已上传的业务说明建立门店、商品、订单、订单明细对象、属性、枚举值域、关联关系、数据映射和有效订单总额指标。",
    );
    await conv.locator("button.dac-send").click();
    shots.push(await snap("step2-02-prompt-sent.png"));

    // Wait for URL to reflect the created session id
    await page.waitForURL(/session=[0-9a-f-]+/, { timeout: 30_000 });
    const sessionMatch = page.url().match(/session=([0-9a-f-]+)/);
    expect(sessionMatch, `Could not parse sessionId from ${page.url()}`).toBeTruthy();
    mainSessionId = sessionMatch![1];

    let writesBeforePlanApprove: number | null = null;
    const runResult = await waitForConversationRunComplete(page, conv, beforeComplete, {
      timeoutMs: cfg.modeling_timeout_ms,
      autoApprovePlan: true,
      autoAnswerQuestions: true,
      onPlanCard: async () => {
        // Verify core feature #6: zero writes before plan approval!
        const beforeApprove = await fetchUnpublishedChanges(
          page,
          cfg.base_url,
          workspaceId,
          mainSessionId,
        );
        writesBeforePlanApprove = beforeApprove.total;
        shots.push(await snap("step2-03-plan-card.png"));
      },
      onQuestionCard: async () => {
        shots.push(await snap("step2-question-card.png"));
      },
    });

    expect(runResult.sawPlanCard, "Expected plan card to appear in plan mode").toBeTruthy();
    expect(
      writesBeforePlanApprove,
      "Expected 0 writes before approving the plan card",
    ).toBe(0);

    // Record DataAgent topic_id from session detail
    const sessionDetail = await fetchSessionDetail(page, cfg.base_url, workspaceId, mainSessionId);
    mainTopicId = String(sessionDetail.dataagent_topic_id ?? "");
    shots.push(await snap("step2-04-modeling-complete.png"));

    return {
      notes: `session=${mainSessionId}, sawPlanCard=${runResult.sawPlanCard}, writesBeforeApprove=${writesBeforePlanApprove}, questionCards=${runResult.questionCardsHandled}`,
      details: {
        session_id: mainSessionId,
        topic_id: mainTopicId,
        saw_plan_card: runResult.sawPlanCard,
        writes_before_plan_approve: writesBeforePlanApprove,
        question_cards_handled: runResult.questionCardsHandled,
      },
    };
  });

  // =========================================================================
  // Step 3: Review unpublished changes, open detail, undo one item, check & fix pre-publish issues
  // =========================================================================
  await runStep(3, "审阅未发布修改、打开明细、撤销一条并检查修复发布前问题", async (shots) => {
    const conv = page.locator("dataagent-conversation");
    const changesTab = page.getByRole("tab", { name: /未发布修改/ }).first();
    await changesTab.click();

    // Wait for unpublished changes to be non-empty
    let initialChanges = await fetchUnpublishedChanges(page, cfg.base_url, workspaceId, mainSessionId);
    expect(initialChanges.total, "Expected non-empty unpublished changes after modeling").toBeGreaterThan(0);

    const presentKinds = new Set(initialChanges.items.map((i) => i.target_kind));
    expect(presentKinds.has("object_type"), `Missing object_type in ${[...presentKinds]}`).toBeTruthy();
    expect(presentKinds.has("property"), `Missing property in ${[...presentKinds]}`).toBeTruthy();
    expect(presentKinds.has("mapping"), `Missing mapping in ${[...presentKinds]}`).toBeTruthy();

    await expect(page.locator("article[data-row]").first()).toBeVisible({ timeout: 20_000 });
    shots.push(await snap("step3-01-unpublished-changes.png"));

    // Open detail modal of the first visible change card
    const firstCard = page.locator("article[data-row]").first();
    await firstCard.click();
    const detailModal = page.locator(".ant-modal").filter({ hasText: "修改摘要" });
    await expect(detailModal).toBeVisible({ timeout: 15_000 });
    await expect(detailModal.getByText("字段差异")).toBeVisible();
    // Wait briefly for Ant Design modal open transition before screenshotting.
    await page.waitForTimeout(400);
    shots.push(await snap("step3-02-change-detail.png"));
    await detailModal.getByRole("button", { name: "关闭", exact: true }).click();
    await expect(detailModal).toBeHidden();

    // Pick a safe leaf change to undo and verify it disappears from the list
    const undoCandidate = pickSafeUndoCandidate(initialChanges.items);
    const searchInput = page.getByLabel("搜索未发布修改");
    await searchInput.fill(undoCandidate.display_name);
    await page.waitForTimeout(400);

    const candidateCard = page.locator(`article[data-row="${undoCandidate.target_id}"]`);
    await expect(candidateCard).toBeVisible({ timeout: 15_000 });
    const undoBtn = candidateCard.getByRole("button", { name: /^撤销/ });
    await expect(undoBtn).toBeEnabled();
    await undoBtn.click();

    // Wait for the undone card to vanish from the UI and verify via API
    await expect(candidateCard).toBeHidden({ timeout: 30_000 });
    shots.push(await snap("step3-03-after-undo.png"));

    await searchInput.fill("");
    await page.waitForTimeout(400);

    const afterUndo = await fetchUnpublishedChanges(page, cfg.base_url, workspaceId, mainSessionId);
    expect(
      afterUndo.items.some((i) => i.target_id === undoCandidate.target_id),
      `Undone target ${undoCandidate.target_id} still present in unpublished-changes`,
    ).toBeFalsy();
    expect(afterUndo.total).toBeLessThan(initialChanges.total);

    // Inspect pre-publish issues sub-tab
    await page.getByRole("tab", { name: /发布前问题/ }).click();
    await page.waitForTimeout(1000);
    shots.push(await snap("step3-04-publish-issues.png"));

    const issuesBefore = await fetchPublishIssues(page, cfg.base_url, workspaceId, mainSessionId);
    let issuesAfter = issuesBefore;
    if (!issuesBefore.publishable || issuesBefore.issues.length > 0) {
      step3FixRan = true;
      const beforeComplete = await getCompleteCount(page);
      const summaryLines = issuesBefore.issues
        .slice(0, 10)
        .map((iss, idx) => `${idx + 1}. ${iss.message}`)
        .join("\n");
      await conv.locator("textarea.dac-input").fill(
        `请修复当前草稿中的所有发布前阻断问题（不要撤销已有核心对象，仅补齐缺失项），使草稿满足发布条件：\n${summaryLines}`,
      );
      await conv.locator("button.dac-send").click();
      await waitForConversationRunComplete(page, conv, beforeComplete, {
        timeoutMs: 10 * 60 * 1000,
        autoApprovePlan: true,
        autoAnswerQuestions: true,
      });
      // Click 重新检查
      const recheckBtn = page.getByRole("button", { name: "重新检查" });
      if (await recheckBtn.isVisible().catch(() => false)) {
        await recheckBtn.click();
        await page.waitForTimeout(1500);
      }
      issuesAfter = await fetchPublishIssues(page, cfg.base_url, workspaceId, mainSessionId);
      shots.push(await snap("step3-05-after-issue-fix.png"));
    }

    // Switch back to 修改清单 sub-tab for Step 4
    await page.getByRole("tab", { name: /修改清单/ }).click();
    initialChanges = await fetchUnpublishedChanges(page, cfg.base_url, workspaceId, mainSessionId);

    // Choose a target object for Step 4 (prefer Product or Store)
    const objectChanges = initialChanges.items.filter((i) => i.target_kind === "object_type");
    autowriteTarget =
      objectChanges.find((o) =>
        /product|商品/i.test(`${o.display_name} ${String((o.after as { name?: string } | null)?.name ?? "")}`),
      ) ??
      objectChanges[0] ??
      null;

    return {
      notes: `kinds=[${[...presentKinds].sort().join(",")}], undone=${undoCandidate.target_kind}:${undoCandidate.display_name}, issuesBefore=${issuesBefore.issues.length}, fixRan=${step3FixRan}, issuesAfter=${issuesAfter.issues.length}, publishable=${issuesAfter.publishable}`,
      details: {
        total_before_undo: initialChanges.total,
        kinds: [...presentKinds].sort(),
        undone_target: {
          id: undoCandidate.target_id,
          kind: undoCandidate.target_kind,
          display_name: undoCandidate.display_name,
        },
        issues_before: issuesBefore.issues.length,
        fix_ran: step3FixRan,
        issues_after: issuesAfter.issues.length,
        publishable: issuesAfter.publishable,
      },
    };
  });

  // =========================================================================
  // Step 4: Switch to "自动写入" (acceptEdits), edit only one object's description
  // =========================================================================
  await runStep(4, "切换自动写入模式，仅修改一个对象的说明", async (shots) => {
    const conv = page.locator("dataagent-conversation");
    const permSelect = conv.locator('select[data-control="permission-mode"]');
    await permSelect.selectOption("acceptEdits");
    await expect(permSelect).toHaveValue("acceptEdits");
    shots.push(await snap("step4-01-autowrite-mode.png"));

    const before = await fetchUnpublishedChanges(page, cfg.base_url, workspaceId, mainSessionId);
    const beforeById = new Map(before.items.map((item) => [item.target_id, item]));

    const target =
      autowriteTarget ??
      before.items.find((i) => i.target_kind === "object_type");
    expect(target, "No object_type found in draft for Step 4").toBeTruthy();
    const targetName = String((target!.after as { name?: string } | null)?.name ?? target!.display_name);

    const beforeComplete = await getCompleteCount(page);
    await conv
      .locator("textarea.dac-input")
      .fill(
        `请只修改对象「${target!.display_name}」（英文标识 ${targetName}）的说明（description）为「${AUTOWRITE_NEW_DESC}」。要求仅修改这一个对象的 description 字段，不要新增、删除或修改其他任何元素。`,
      );
    await conv.locator("button.dac-send").click();

    const runResult = await waitForConversationRunComplete(page, conv, beforeComplete, {
      timeoutMs: 5 * 60 * 1000,
      autoApprovePlan: false,
      autoAnswerQuestions: true,
    });
    shots.push(await snap("step4-02-autowrite-done.png"));

    const after = await fetchUnpublishedChanges(page, cfg.base_url, workspaceId, mainSessionId);
    const afterById = new Map(after.items.map((item) => [item.target_id, item]));

    const addedIds = after.items
      .filter((i) => !beforeById.has(i.target_id))
      .map((i) => `${i.target_kind}:${i.display_name}`);
    const removedIds = before.items
      .filter((i) => !afterById.has(i.target_id))
      .map((i) => `${i.target_kind}:${i.display_name}`);
    const modifiedOthers: string[] = [];
    for (const item of after.items) {
      if (item.target_id === target!.target_id) continue;
      const prev = beforeById.get(item.target_id);
      if (!prev) continue;
      if (JSON.stringify(prev.after) !== JSON.stringify(item.after)) {
        modifiedOthers.push(`${item.target_kind}:${item.display_name}`);
      }
    }

    const updatedTarget = afterById.get(target!.target_id);
    const updatedDesc = String(
      (updatedTarget?.after as { description?: string } | null)?.description ?? "",
    );

    expect(runResult.sawPlanCard, "Did not expect plan card in acceptEdits mode").toBeFalsy();
    expect(
      updatedDesc,
      `Expected description of ${target!.display_name} to contain ${AUTOWRITE_NEW_DESC}`,
    ).toContain(AUTOWRITE_NEW_DESC);
    expect(addedIds, `Unexpected added items: ${addedIds.join(", ")}`).toHaveLength(0);
    expect(removedIds, `Unexpected removed items: ${removedIds.join(", ")}`).toHaveLength(0);
    expect(
      modifiedOthers,
      `Unexpectedly modified other items: ${modifiedOthers.join(", ")}`,
    ).toHaveLength(0);

    return {
      notes: `target=${target!.display_name} (${targetName}), description updated cleanly, extraAdded=0, extraRemoved=0, extraModified=0`,
      details: {
        target_id: target!.target_id,
        target_name: targetName,
        updated_description: updatedDesc,
        saw_plan_card: runResult.sawPlanCard,
      },
    };
  });

  // =========================================================================
  // Step 5: Publish page — publish v1, verify published object catalog
  // =========================================================================
  await runStep(5, "发布页发布新版本，并在已发布目录确认对象可见", async (shots) => {
    // Switch right panel to 本体草稿 where the "发布本体" button lives
    await page.getByRole("tab", { name: /本体草稿/ }).click();
    const publishBtn = page.getByRole("button", { name: "发布本体" });
    await expect(publishBtn).toBeEnabled({ timeout: 20_000 });
    await publishBtn.click();

    await page.waitForURL(/\/delivery/, { timeout: 20_000 });
    const releaseBtn = page.getByRole("button", { name: /^发布 v\d+/ });
    await expect(releaseBtn).toBeVisible({ timeout: 30_000 });
    await expect(releaseBtn).toBeEnabled({ timeout: 30_000 });
    shots.push(await snap("step5-01-publish-preview.png"));

    await releaseBtn.click();
    const confirmModal = page.locator(".ant-modal").filter({ hasText: "确认发布" });
    await expect(confirmModal).toBeVisible();
    await confirmModal.getByRole("button", { name: "确认发布" }).click();

    await expect(page.getByText(/已发布 v\d+/)).toBeVisible({ timeout: 30_000 });
    await expect(confirmModal).toBeHidden({ timeout: 15_000 });
    shots.push(await snap("step5-02-published-v1.png"));

    // Navigate to published object catalog (本体对象)
    await page.getByRole("link", { name: "本体对象" }).click();
    await page.waitForURL(/\/objects/, { timeout: 20_000 });
    // Scope to visible rows because WorkspaceTabs keeps previously visited tabs mounted in DOM.
    const rows = page.locator("tbody tr.ant-table-row:visible");
    await expect(rows.first()).toBeVisible({ timeout: 20_000 });
    const rowCount = await rows.count();
    expect(rowCount, "Expected published object types in catalog").toBeGreaterThanOrEqual(3);
    shots.push(await snap("step5-03-published-catalog.png"));

    const names: string[] = [];
    for (let i = 0; i < rowCount; i += 1) {
      names.push((await rows.nth(i).locator("td").first().innerText()).trim());
    }
    return {
      notes: `published v1 successfully; catalog lists ${rowCount} objects: ${names.join("、")}`,
      details: { catalog_object_count: rowCount, catalog_objects: names },
    };
  });

  // =========================================================================
  // Step 6: Query — view Doris-backed database instances on published object page
  // =========================================================================
  await runStep(6, "在已发布对象/实例页面查看来自 Doris 的映射实例数据", async (shots) => {
    // Pick a published object row whose mapping status is mapped (prefer Store / Order / Product)
    const rows = page.locator("tbody tr.ant-table-row:visible");
    const rowCount = await rows.count();
    let chosenLink: Locator | null = null;
    let chosenLabel = "";
    for (let i = 0; i < rowCount; i += 1) {
      const row = rows.nth(i);
      const text = await row.innerText();
      if (/门店|Store|订单|Order|商品|Product/i.test(text) && !text.includes("未绑定数据集")) {
        chosenLink = row.locator("a").first();
        chosenLabel = (await chosenLink.innerText()).trim();
        break;
      }
    }
    if (!chosenLink) {
      chosenLink = rows.first().locator("a").first();
      chosenLabel = (await chosenLink.innerText()).trim();
    }

    const href = await chosenLink.getAttribute("href");
    await chosenLink.click();
    await page.waitForLoadState("networkidle");

    // Extract object typeId from the opened element detail URL
    const typeIdMatch = (page.url() || href || "").match(/\/elements\/object_type\/([0-9a-f-]+)/);
    let instanceMatchedMarker = "";
    const allMarkers = Object.values(cfg.sample_instance_markers).flat();

    if (typeIdMatch) {
      const typeId = typeIdMatch[1];
      // Navigate to the published InstancesPage with source=database so Doris rows render cleanly
      await page.goto(
        `${cfg.base_url}/workspaces/${workspaceId}/objects/${typeId}/instances?source=database`,
        { waitUntil: "networkidle" },
      );
    } else {
      // Fallback: click 实例 tab inside ElementInspector
      const instTab = page.getByRole("tab", { name: /实例/ }).first();
      if (await instTab.isVisible().catch(() => false)) {
        await instTab.click();
      }
    }

    // Wait for visible database rows to appear (skip hidden WorkspaceTabs tables)
    const instRows = page.locator("tbody tr.ant-table-row:visible");
    await expect(instRows.first()).toBeVisible({ timeout: 30_000 });
    const rowTexts: string[] = [];
    const instCount = await instRows.count();
    for (let i = 0; i < instCount; i += 1) {
      rowTexts.push(await instRows.nth(i).innerText());
    }
    const tableText = rowTexts.join("\n");
    for (const marker of allMarkers) {
      if (tableText.includes(marker)) {
        instanceMatchedMarker = marker;
        break;
      }
    }
    shots.push(await snap("step6-01-doris-instances.png"));
    expect(
      instanceMatchedMarker,
      `Expected Doris sample value from ${allMarkers.join("/")} in instances table, got:\n${tableText.slice(0, 400)}`,
    ).toBeTruthy();

    return {
      notes: `object=${chosenLabel}, rendered ${instCount} Doris rows, matched=${instanceMatchedMarker}`,
      details: {
        object_label: chosenLabel,
        row_count: instCount,
        matched_marker: instanceMatchedMarker,
      },
    };
  });

  // =========================================================================
  // Step 8: LAN IP (non-secure HTTP context) — open frontend, new session & send
  // =========================================================================
  await runStep(8, "局域网 IP 非安全上下文打开前端、新建会话并发送消息", async (shots) => {
    const lanContext = await browser.newContext({
      viewport: { width: 1440, height: 900 },
      locale: "zh-CN",
      timezoneId: "Asia/Shanghai",
      reducedMotion: "reduce",
    });
    const lanPage = await lanContext.newPage();
    const lanPageErrors: string[] = [];
    const lanConsoleErrors: string[] = [];
    lanPage.on("pageerror", (err) => lanPageErrors.push(err.message));
    lanPage.on("console", (msg) => {
      if (msg.type() === "error") lanConsoleErrors.push(msg.text());
    });

    try {
      await lanPage.goto(`${cfg.lan_url}/login`, { waitUntil: "networkidle" });
      const isSecureContext = await lanPage.evaluate(() => window.isSecureContext);
      expect(
        isSecureContext,
        `Expected non-secure context on ${cfg.lan_url}, got isSecureContext=${isSecureContext}`,
      ).toBeFalsy();

      await lanPage.getByLabel("用户名").fill(cfg.admin_username);
      await lanPage.getByLabel("密码").fill(cfg.admin_password);
      await lanPage.getByRole("button", { name: "登录" }).click();
      await expect(lanPage.getByText(WORKSPACE_NAME)).toBeVisible({ timeout: 20_000 });

      await lanPage.goto(`${cfg.lan_url}/workspaces/${workspaceId}/builder`, {
        waitUntil: "networkidle",
      });
      await lanPage.waitForSelector("dataagent-conversation", { timeout: 20_000 });
      await installConversationEventTracker(lanPage);

      await lanPage.getByRole("button", { name: "新建会话" }).click();
      const lanConv = lanPage.locator("dataagent-conversation");
      await expect(lanConv.locator("textarea.dac-input")).toBeVisible({ timeout: 15_000 });

      const beforeComplete = await getCompleteCount(lanPage);
      await lanConv
        .locator("textarea.dac-input")
        .fill("请简要列出当前工作空间里已同步的业务表名称（只回答，不要修改草稿）。");
      await lanConv.locator("button.dac-send").click();

      await lanPage.waitForURL(/session=[0-9a-f-]+/, { timeout: 30_000 });
      const sMatch = lanPage.url().match(/session=([0-9a-f-]+)/);
      lanSessionId = sMatch ? sMatch[1] : "";
      expect(lanSessionId && lanSessionId !== mainSessionId, "Expected a distinct new session on LAN IP").toBeTruthy();

      await waitForConversationRunComplete(lanPage, lanConv, beforeComplete, {
        timeoutMs: 5 * 60 * 1000,
        autoApprovePlan: false,
        autoAnswerQuestions: false,
      });

      const lanSessionDetail = await fetchSessionDetail(lanPage, cfg.lan_url, workspaceId, lanSessionId);
      lanTopicId = String(lanSessionDetail.dataagent_topic_id ?? "");

      const shotPath = path.join(cfg.screenshots_dir, "step8-01-lan-ip-session.png");
      await lanPage.screenshot({ path: shotPath, fullPage: false });
      shots.push(shotPath);

      expect(
        lanPageErrors,
        `Unexpected uncaught page errors in non-secure LAN context: ${lanPageErrors.join(" | ")}`,
      ).toHaveLength(0);

      return {
        notes: `lan_url=${cfg.lan_url}, isSecureContext=${isSecureContext}, new_session=${lanSessionId}, pageErrors=0`,
        details: {
          lan_url: cfg.lan_url,
          is_secure_context: isSecureContext,
          session_id: lanSessionId,
          topic_id: lanTopicId,
          page_errors: lanPageErrors,
          console_errors: lanConsoleErrors,
        },
      };
    } finally {
      await lanContext.close();
    }
  });
});
