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
  material_only_metric_name: string;
  material_only_metric_title: string;
  material_only_line_start: number;
  material_only_line_end: number;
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

type QuestionReply = { topic: RegExp; label: string; reason: string };
type FreeTextFallback = { text: string; reason: string };
type QuestionPolicy = {
  options: readonly QuestionReply[];
  freeText?: FreeTextFallback;
};
type QuestionDecision = {
  question: string;
  chosen: string | null;
  other?: string;
  source: "option_match" | "free_text_fallback" | "blocked" | "auto_timeout";
  reply_text: string | null;
  reason: string;
};
type QuestionCardReport = {
  status: "answered" | "blocked";
  source?: "option_match" | "free_text_fallback" | "mixed" | "blocked" | "auto_timeout";
  questions: QuestionDecision[];
};

const descriptionPolicy: QuestionPolicy = {
  options: [
    {
      topic: /说明|description/i,
      label: "仅修改指定对象的说明",
      reason: "用户已指定对象、字段和说明原文。",
    },
  ],
  freeText: {
    text: "只修改指定对象类型的说明字段为要求原文，不要修改任何其他字段或元素。",
    reason: "选项未精确匹配，按用例预设文字答复：仅更新指定对象说明。",
  },
};

const questionReplies = {
  modelFromMaterial: {
    options: [
      {
        topic: /建模|材料|口径/,
        label: "仅按材料建模",
        reason: "用户已要求建立有材料依据的本体定义及业务指标。",
      },
      {
        topic: /观测窗口|规则口径|材料外/,
        label: "暂缓未确认口径",
        reason: "涉及材料未定义的业务取舍，留待用户确认。",
      },
    ],
    freeText: {
      text: "按已上传的业务说明材料和已同步数据表建立核心对象、属性、值域、关系、映射和核心业务指标，并附材料证据与行号；材料未定义的新增口径先不做。",
      reason: "选项未精确匹配，按用例预设文字答复：仅落实材料有依据的本体定义与指标。",
    },
  },
  fixPublishIssues: {
    options: [
      {
        topic: /发布前|阻断|缺失/,
        label: "仅补齐已核实的缺失项",
        reason: "用户只授权补齐发布阻断项，并要求保留已有核心对象。",
      },
    ],
    freeText: {
      text: "只补齐导致无法发布的缺失项，保留已有的核心对象、属性、关系和指标定义，不做无关改动。",
      reason: "选项未精确匹配，按用例预设文字答复：仅修复发布前阻断项。",
    },
  },
  editDescription: descriptionPolicy,
  editSessionA: descriptionPolicy,
  editSessionB: descriptionPolicy,
} satisfies Record<string, QuestionPolicy>;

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
const SESSION_A_DESC = "星帆零售门店主数据（会话 A 独立发布验证）";
const SESSION_B_DESC = "星帆零售商品主数据（会话 B 独立发布验证）";

type EvidenceItem = {
  kind?: string;
  material_id?: string;
  material_sha256?: string;
  locator?: { heading?: string | null; line_start?: number; line_end?: number };
};

type DraftElement = Record<string, unknown> & {
  id?: string;
  name?: string;
  display_name?: string;
  description?: string;
  evidence?: EvidenceItem[];
};

type VersionItem = {
  version_id: string;
  version: number;
  status?: string;
};

type PublishedModel = { object_types: DraftElement[] } & Record<string, unknown>;

async function fetchMaterials(
  page: Page,
  baseUrl: string,
  workspaceId: string,
): Promise<Array<{ id: string; name: string; sha256: string }>> {
  const resp = await page.request.get(`${baseUrl}/api/v1/workspaces/${workspaceId}/materials`);
  expect(resp.ok(), `materials HTTP ${resp.status()}`).toBeTruthy();
  const data = (await resp.json()) as {
    items: Array<{ id: string; name: string; sha256: string }>;
  };
  return data.items;
}

async function fetchVersions(
  page: Page,
  baseUrl: string,
  workspaceId: string,
): Promise<VersionItem[]> {
  const resp = await page.request.get(`${baseUrl}/api/v1/workspaces/${workspaceId}/versions`);
  expect(resp.ok(), `versions HTTP ${resp.status()}`).toBeTruthy();
  const data = (await resp.json()) as { items?: VersionItem[] };
  return data.items ?? [];
}

async function fetchVersionPresentation(
  page: Page,
  baseUrl: string,
  workspaceId: string,
  versionId: string,
): Promise<{ version: VersionItem; model: PublishedModel }> {
  const resp = await page.request.get(
    `${baseUrl}/api/v1/workspaces/${workspaceId}/versions/${versionId}/presentation`,
  );
  expect(resp.ok(), `version presentation HTTP ${resp.status()}`).toBeTruthy();
  return (await resp.json()) as { version: VersionItem; model: PublishedModel };
}

function expectPublishedDescriptionChange(
  before: PublishedModel,
  after: PublishedModel,
  objectId: string,
  description: string,
) {
  const expected = {
    ...before,
    object_types: before.object_types.map((obj) =>
      obj.id === objectId ? { ...obj, description } : obj,
    ),
  };
  expect(Object.keys(after).sort()).toEqual(Object.keys(expected).sort());
  for (const [field, value] of Object.entries(expected)) {
    if (Array.isArray(value) && Array.isArray(after[field])) {
      expect(after[field], field).toHaveLength(value.length);
      expect(after[field], field).toEqual(expect.arrayContaining(value));
    } else {
      expect(after[field], field).toEqual(value);
    }
  }
}

function withoutDescription(obj: Record<string, unknown>): Record<string, unknown> {
  const copy: Record<string, unknown> = { ...obj };
  delete copy.description;
  return copy;
}

function collectMaterialEvidenceMatches(
  draft: Record<string, unknown>,
  materialId: string,
): Array<{
  collection: string;
  element_id: string;
  element_name: string;
  display_name: string;
  line_start: number;
  line_end: number;
}> {
  const collections = [
    "object_types",
    "properties",
    "link_types",
    "rules",
    "metrics",
    "value_types",
    "actions",
  ];
  const hits: Array<{
    collection: string;
    element_id: string;
    element_name: string;
    display_name: string;
    line_start: number;
    line_end: number;
  }> = [];
  for (const col of collections) {
    const items = draft[col];
    if (!Array.isArray(items)) continue;
    for (const raw of items) {
      const el = raw as DraftElement;
      const evList = Array.isArray(el.evidence) ? el.evidence : [];
      for (const ev of evList) {
        if (
          ev.kind === "material" &&
          ev.material_id === materialId &&
          typeof ev.locator?.line_start === "number" &&
          ev.locator.line_start >= 1 &&
          typeof ev.locator?.line_end === "number" &&
          ev.locator.line_end >= ev.locator.line_start
        ) {
          hits.push({
            collection: col,
            element_id: String(el.id ?? ""),
            element_name: String(el.name ?? ""),
            display_name: String(el.display_name ?? el.name ?? ""),
            line_start: ev.locator.line_start,
            line_end: ev.locator.line_end,
          });
        }
      }
    }
  }
  return hits;
}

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
      const el = Array.from(document.querySelectorAll("dataagent-conversation")).find(
        (candidate) => candidate.getClientRects().length > 0,
      );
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
type PlannedQuestionAction =
  | { kind: "option"; buttonIndex: number }
  | { kind: "other"; text: string };

async function answerQuestionCard(
  card: Locator,
  policy: QuestionPolicy,
  report: QuestionCardReport,
): Promise<void> {
  const pager = card.locator(".dac-q-page");
  const previous = card.locator('button.dac-q-icon[aria-label="上一题"]');
  const next = card.locator('button.dac-q-icon[aria-label="下一题"]');
  const buttons = card.locator("button.dac-q-opt");
  const otherInput = card.locator(".dac-q-other input");
  const total = (await pager.isVisible()) ? Number((await pager.innerText()).split("/")[1]) : 1;
  const actions: PlannedQuestionAction[] = [];

  for (let index = 0; index < total; index += 1) {
    if (total > 1) await expect(pager).toHaveText(`${index + 1} / ${total}`);
    const question = (await card.locator(".dac-q-question").innerText()).trim();
    const labels = await buttons.locator(".dac-q-opt-label").evaluateAll((elements) =>
      elements.map((element) =>
        Array.from(element.childNodes)
          .filter((node) => node.nodeType === Node.TEXT_NODE)
          .map((node) => node.textContent)
          .join("")
          .trim(),
      ),
    );
    const matches = labels.flatMap((label, buttonIndex) =>
      policy.options
        .filter((reply) => reply.topic.test(question) && reply.label === label)
        .map((reply) => ({ reply, buttonIndex })),
    );
    if (matches.length === 1 && (await buttons.nth(matches[0].buttonIndex).isEnabled())) {
      const { reply, buttonIndex } = matches[0];
      report.questions.push({
        question,
        chosen: reply.label,
        other: "",
        source: "option_match",
        reply_text: reply.label,
        reason: reply.reason,
      });
      actions.push({ kind: "option", buttonIndex });
    } else if (
      matches.length === 0 &&
      policy.freeText &&
      (await otherInput.isVisible().catch(() => false)) &&
      (await otherInput.isEnabled().catch(() => false))
    ) {
      report.questions.push({
        question,
        chosen: null,
        other: policy.freeText.text,
        source: "free_text_fallback",
        reply_text: policy.freeText.text,
        reason: policy.freeText.reason,
      });
      actions.push({ kind: "other", text: policy.freeText.text });
    } else {
      const reason =
        matches.length > 1
          ? "预设答复匹配到多个选项。"
          : "未找到符合预设答复的可用选项，且卡片不支持自由作答。";
      report.questions.push({
        question,
        chosen: null,
        other: "",
        source: "blocked",
        reply_text: null,
        reason,
      });
    }
    if (index + 1 < total) await next.click();
  }

  if (actions.length !== total) {
    report.source = "blocked";
    throw new Error("提问卡阻塞，缺少唯一可用的预设答复且不支持自由作答。");
  }

  // Single-select buttons advance immediately. Inspect every question before clicking any option.
  for (let index = total - 1; index > 0; index -= 1) {
    await expect(pager).toHaveText(`${index + 1} / ${total}`);
    await previous.click();
  }
  for (const [index, action] of actions.entries()) {
    if (total > 1) await expect(pager).toHaveText(`${index + 1} / ${total}`);
    const submit = card.locator("button.dac-q-next");
    if (action.kind === "option") {
      const isMultiSelect = await submit.isVisible();
      await buttons.nth(action.buttonIndex).click();
      if (isMultiSelect) await submit.click();
    } else {
      await otherInput.fill(action.text);
      await expect(submit).toBeVisible();
      await expect(submit).toBeEnabled();
      await submit.click();
    }
  }
  await expect(card.locator(".dac-q-summary")).toHaveText(/^已补充 /);
  const sources = new Set(report.questions.map((q) => q.source));
  report.status = "answered";
  report.source =
    sources.size === 1
      ? (Array.from(sources)[0] as QuestionCardReport["source"])
      : "mixed";
}

async function waitForConversationRunComplete(
  page: Page,
  conv: Locator,
  prevCompleteCount: number,
  options: {
    timeoutMs: number;
    autoApprovePlan?: boolean;
    questionReplies: QuestionPolicy;
    questionCards: QuestionCardReport[];
    onPlanCard?: () => Promise<void>;
    onQuestionCard?: () => Promise<void>;
  },
): Promise<{ sawPlanCard: boolean; questionCardsHandled: number; lastError: string }> {
  const deadline = Date.now() + options.timeoutMs;
  let sawPlanCard = false;
  let questionCardsHandled = 0;

  while (Date.now() < deadline) {
    const timedOutCard = conv.locator(".dac-q-summary").filter({ hasText: /^等待超时/ }).last();
    if (await timedOutCard.isVisible()) {
      const result = conv.locator(".dac-q-result").filter({
        has: page.locator(".dac-q-summary").filter({ hasText: /^等待超时/ }),
      }).last();
      const expander = result.locator("button.dac-q-result-head");
      if ((await expander.getAttribute("aria-expanded")) === "false") await expander.click();
      const summary = await timedOutCard.innerText();
      const questions = await result.locator(".dac-q-result-q").allTextContents();
      options.questionCards.push({
        status: "blocked",
        source: "auto_timeout",
        questions: (questions.length ? questions : ["已超时的提问卡"]).map((question) => ({
          question,
          chosen: null,
          other: "",
          source: "auto_timeout",
          reply_text: null,
          reason: summary,
        })),
      });
      const stop = conv.locator("button.dac-stop");
      if (await stop.isVisible()) await stop.click();
      throw new Error("提问卡阻塞，上游超时处理了提问。");
    }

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

    const cardLocators = conv.locator(".dac-q-card");
    const pendingIndex = await cardLocators.evaluateAll((cards) =>
      cards.findIndex((card) => !card.classList.contains("is-answered")),
    );
    if (pendingIndex !== -1) {
      const card = cardLocators.nth(pendingIndex);
      const report: QuestionCardReport = { status: "blocked", questions: [] };
      options.questionCards.push(report);
      try {
        await options.onQuestionCard?.();
        await answerQuestionCard(card, options.questionReplies, report);
        questionCardsHandled += 1;
      } catch (err) {
        for (const question of report.questions) {
          if (question.chosen === null && !question.other) continue;
          question.chosen = null;
          question.other = "";
          question.reply_text = null;
          question.source = "blocked";
          question.reason = "整张卡未确认提交。";
        }
        const stop = conv.locator("button.dac-stop");
        if (await stop.isVisible()) await stop.click().catch(() => undefined);
        throw err;
      }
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

/**
 * SDK 0.6+ renders the permission mode as a listbox button (no native select):
 * the trigger carries the current value in data-value, options appear on click.
 */
async function pickPermissionMode(trigger: Locator, value: string): Promise<void> {
  await trigger.click();
  await trigger.locator("xpath=..").locator(`[role="option"][data-value="${value}"]`).click();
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
  let materialId = "";
  let mainSessionId = "";
  let mainTopicId = "";
  let sessionAId = "";
  let sessionATopicId = "";
  let lanSessionId = "";
  let lanTopicId = "";
  let latestPublishedVersionId = "";
  let latestPublishedVersionNumber: number | null = null;
  let step3FixRan = false;
  let autowriteTarget: UnpublishedChangeItem | null = null;

  const saveProgress = () => {
    const payload = {
      run_id: cfg.run_id,
      workspace_id: workspaceId,
      material_id: materialId,
      main_session_id: mainSessionId,
      main_topic_id: mainTopicId,
      session_a_id: sessionAId,
      session_a_topic_id: sessionATopicId,
      lan_session_id: lanSessionId,
      lan_topic_id: lanTopicId,
      latest_published_version_id: latestPublishedVersionId,
      latest_published_version_number: latestPublishedVersionNumber,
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
    fn: (
      shots: string[],
      questionCards: QuestionCardReport[],
    ) => Promise<{ notes: string; details?: Record<string, unknown> }>,
  ) => {
    const t0 = Date.now();
    const shots: string[] = [];
    const questionCards: QuestionCardReport[] = [];
    try {
      const res = await fn(shots, questionCards);
      steps.push({
        step: stepNum,
        name,
        status: "passed",
        duration_seconds: Number(((Date.now() - t0) / 1000).toFixed(2)),
        model_turns: null,
        screenshots: shots,
        notes: res.notes,
        details: questionCards.length ? { ...res.details, question_cards: questionCards } : res.details,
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
        details: questionCards.length ? { question_cards: questionCards } : undefined,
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
    await syncModal.locator(".ant-modal-footer").getByRole("button", { name: "关闭" }).click();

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
  await runStep(2, "建模页新建会话、上传材料、计划模式批准并完成建模", async (shots, questionCards) => {
    await page.getByRole("link", { name: "本体构建" }).click();
    await page.waitForSelector("dataagent-conversation", { timeout: 20_000 });
    await installConversationEventTracker(page);

    const newSessionBtn = page.getByRole("button", { name: "新建会话" });
    await expect(newSessionBtn).toBeVisible();
    await newSessionBtn.click();

    const conv = page.locator("dataagent-conversation");
    const permSelect = conv.locator('[data-control="permission-mode"]');
    await expect(permSelect).toBeVisible({ timeout: 15_000 });
    await expect(permSelect).toHaveAttribute("data-value", "plan");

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
      "为门店订单这几张表建模，请先读取已上传的业务说明材料，结合材料内容建立门店、商品、订单、订单明细对象、属性、枚举值域、关联关系、数据映射，以及业务说明中定义的全部核心业务指标，并为依据材料建立的定义和指标附上对应材料证据与行号。",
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
      questionReplies: questionReplies.modelFromMaterial,
      questionCards,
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

    // Record DataAgent topic_id from session detail and verify uploaded material evidence (Review #5)
    const materials = await fetchMaterials(page, cfg.base_url, workspaceId);
    const uploadedMaterial = materials.find((m) => m.name === path.basename(cfg.business_spec_path));
    expect(uploadedMaterial, "Expected uploaded business spec material in workspace").toBeTruthy();
    materialId = uploadedMaterial!.id;

    const sessionDetail = await fetchSessionDetail(page, cfg.base_url, workspaceId, mainSessionId);
    mainTopicId = String(sessionDetail.dataagent_topic_id ?? "");
    const draft = (sessionDetail.draft ?? {}) as Record<string, unknown>;
    const materialEvidenceHits = collectMaterialEvidenceMatches(draft, materialId);
    expect(
      materialEvidenceHits.length,
      `Expected modeling draft elements to cite uploaded material ${materialId} with valid line numbers`,
    ).toBeGreaterThan(0);

    // Verify the attachment-only business metric (high_value_order_count / 高价值订单数) was modeled
    // and cites the uploaded material with line numbers overlapping its section in the spec.
    const metricsAndRules = [
      ...((Array.isArray(draft.metrics) ? draft.metrics : []) as DraftElement[]),
      ...((Array.isArray(draft.rules) ? draft.rules : []) as DraftElement[]),
    ];
    const attachmentOnlyElement = metricsAndRules.find(
      (el) => el.name === cfg.material_only_metric_name || el.display_name === cfg.material_only_metric_title,
    );
    expect(
      attachmentOnlyElement,
      `Expected attachment-only metric (${cfg.material_only_metric_title} / ${cfg.material_only_metric_name}) to be modeled from uploaded spec`,
    ).toBeTruthy();

    const attachmentOnlyEvidence = (
      Array.isArray(attachmentOnlyElement!.evidence) ? attachmentOnlyElement!.evidence : []
    ).filter(
      (ev) =>
        ev.kind === "material" &&
        ev.material_id === materialId &&
        ev.material_sha256 === uploadedMaterial!.sha256 &&
        typeof ev.locator?.line_start === "number" &&
        ev.locator.line_start >= 1 &&
        typeof ev.locator?.line_end === "number" &&
        ev.locator.line_end >= ev.locator.line_start,
    );
    expect(
      attachmentOnlyEvidence.length,
      `Expected ${attachmentOnlyElement!.display_name ?? attachmentOnlyElement!.name} to carry material evidence referencing ${materialId} with line numbers`,
    ).toBeGreaterThan(0);

    const definitionLine = cfg.material_only_line_start + 1;
    const definitionCitation = attachmentOnlyEvidence.find(
      (ev) =>
        ev.locator!.line_start! <= definitionLine && ev.locator!.line_end! >= definitionLine,
    );
    expect(
      definitionCitation,
      `Expected material evidence line range ${JSON.stringify(attachmentOnlyEvidence.map((e) => e.locator))} to include definition line ${definitionLine}`,
    ).toBeTruthy();

    shots.push(await snap("step2-04-modeling-complete.png"));

    return {
      notes: `session=${mainSessionId}, sawPlanCard=${runResult.sawPlanCard}, writesBeforeApprove=${writesBeforePlanApprove}, questionCards=${runResult.questionCardsHandled}, materialEvidence=${materialEvidenceHits.length}, attachmentOnlyMetric=${String(attachmentOnlyElement!.name ?? attachmentOnlyElement!.display_name)} (L${definitionCitation!.locator?.line_start}-L${definitionCitation!.locator?.line_end})`,
      details: {
        session_id: mainSessionId,
        topic_id: mainTopicId,
        material_id: materialId,
        saw_plan_card: runResult.sawPlanCard,
        writes_before_plan_approve: writesBeforePlanApprove,
        question_cards_handled: runResult.questionCardsHandled,
        material_evidence_count: materialEvidenceHits.length,
        attachment_only_element: {
          id: attachmentOnlyElement!.id,
          name: attachmentOnlyElement!.name,
          display_name: attachmentOnlyElement!.display_name,
          evidence_locators: attachmentOnlyEvidence.map((e) => e.locator),
          expected_spec_lines: [cfg.material_only_line_start, cfg.material_only_line_end],
        },
      },
    };
  });

  // =========================================================================
  // Step 3: Review unpublished changes, open detail, undo one item, check & fix pre-publish issues
  // =========================================================================
  await runStep(3, "审阅未发布修改、打开明细、撤销一条并检查修复发布前问题", async (shots, questionCards) => {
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

    // Open detail modal of the first visible change card (click its kind tag so we never hit the evidence popover button)
    const firstCard = page.locator("article[data-row]").first();
    // The card header no longer uses an antd Tag; click the change name, which opens the detail.
    await firstCard.locator("header span[title]").first().click({ timeout: 15_000 });
    const detailModal = page.locator(".ant-modal").filter({ hasText: "修改摘要" });
    await expect(detailModal).toBeVisible({ timeout: 15_000 });
    await expect(detailModal.getByText("字段差异")).toBeVisible();
    // Wait briefly for Ant Design modal open transition before screenshotting.
    await page.waitForTimeout(400);
    shots.push(await snap("step3-02-change-detail.png"));
    await detailModal.locator(".ant-modal-footer").getByRole("button", { name: "关闭", exact: true }).click();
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
        questionReplies: questionReplies.fixPublishIssues,
        questionCards,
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
  await runStep(4, "切换自动写入模式，仅修改一个对象的说明", async (shots, questionCards) => {
    const conv = page.locator("dataagent-conversation");
    const permSelect = conv.locator('[data-control="permission-mode"]');
    await pickPermissionMode(permSelect, "acceptEdits");
    await expect(permSelect).toHaveAttribute("data-value", "acceptEdits");
    shots.push(await snap("step4-01-autowrite-mode.png"));

    const before = await fetchUnpublishedChanges(page, cfg.base_url, workspaceId, mainSessionId);
    const beforeById = new Map(before.items.map((item) => [item.target_id, item]));
    const beforeSession = await fetchSessionDetail(page, cfg.base_url, workspaceId, mainSessionId);
    const beforeDraftObjects = ((beforeSession.draft as Record<string, unknown> | undefined)
      ?.object_types ?? []) as DraftElement[];

    const target =
      autowriteTarget ??
      before.items.find((i) => i.target_kind === "object_type");
    expect(target, "No object_type found in draft for Step 4").toBeTruthy();
    const targetName = String((target!.after as { name?: string } | null)?.name ?? target!.display_name);
    const beforeTargetDraftObj = beforeDraftObjects.find((o) => o.id === target!.target_id);
    expect(beforeTargetDraftObj, `Target object ${target!.target_id} missing from draft before Step 4`).toBeTruthy();

    const beforeComplete = await getCompleteCount(page);
    await conv
      .locator("textarea.dac-input")
      .fill(
        `请只修改对象「${target!.display_name}」（英文标识 ${targetName}）的说明（description）为精确文本「${AUTOWRITE_NEW_DESC}」（不要增删任何字符或标点）。要求仅修改这一个对象的 description 字段，不要修改该对象的其他任何字段（包括名称、展示名、同义词、标签、属性、证据等），也不要新增、删除或修改其他任何元素。`,
      );
    await conv.locator("button.dac-send").click();

    const runResult = await waitForConversationRunComplete(page, conv, beforeComplete, {
      timeoutMs: 5 * 60 * 1000,
      autoApprovePlan: false,
      questionReplies: questionReplies.editDescription,
      questionCards,
    });
    shots.push(await snap("step4-02-autowrite-done.png"));

    const after = await fetchUnpublishedChanges(page, cfg.base_url, workspaceId, mainSessionId);
    const afterById = new Map(after.items.map((item) => [item.target_id, item]));
    const afterSession = await fetchSessionDetail(page, cfg.base_url, workspaceId, mainSessionId);
    const afterDraftObjects = ((afterSession.draft as Record<string, unknown> | undefined)
      ?.object_types ?? []) as DraftElement[];
    const afterTargetDraftObj = afterDraftObjects.find((o) => o.id === target!.target_id);
    expect(afterTargetDraftObj, `Target object ${target!.target_id} missing from draft after Step 4`).toBeTruthy();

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
    const updatedDesc = String(afterTargetDraftObj!.description ?? "");
    const changedTargetOtherFields = Array.from(
      new Set([...Object.keys(beforeTargetDraftObj!), ...Object.keys(afterTargetDraftObj!)]),
    ).filter(
      (k) =>
        k !== "description" &&
        JSON.stringify(beforeTargetDraftObj![k]) !== JSON.stringify(afterTargetDraftObj![k]),
    );

    expect(runResult.sawPlanCard, "Did not expect plan card in acceptEdits mode").toBeFalsy();
    // Review #7: exact description match AND field-level equality on all other fields of target object
    expect(
      updatedDesc,
      `Expected description of ${target!.display_name} to equal ${AUTOWRITE_NEW_DESC} exactly`,
    ).toBe(AUTOWRITE_NEW_DESC);
    expect(
      changedTargetOtherFields,
      `Target object ${target!.display_name} had unexpected changes on other fields: ${changedTargetOtherFields.join(", ")}`,
    ).toHaveLength(0);
    expect(withoutDescription(afterTargetDraftObj!)).toEqual(
      withoutDescription(beforeTargetDraftObj!),
    );
    if (updatedTarget?.after && target!.after) {
      expect((updatedTarget.after as { description?: string }).description).toBe(AUTOWRITE_NEW_DESC);
      expect(withoutDescription(updatedTarget.after)).toEqual(withoutDescription(target!.after));
    }
    expect(addedIds, `Unexpected added items: ${addedIds.join(", ")}`).toHaveLength(0);
    expect(removedIds, `Unexpected removed items: ${removedIds.join(", ")}`).toHaveLength(0);
    expect(
      modifiedOthers,
      `Unexpectedly modified other items: ${modifiedOthers.join(", ")}`,
    ).toHaveLength(0);

    return {
      notes: `target=${target!.display_name} (${targetName}), description exact match, otherTargetFieldsChanged=0, extraAdded=0, extraRemoved=0, extraModified=0`,
      details: {
        target_id: target!.target_id,
        target_name: targetName,
        updated_description: updatedDesc,
        other_target_fields_changed: changedTargetOtherFields,
        saw_plan_card: runResult.sawPlanCard,
      },
    };
  });

  // =========================================================================
  // Step 5: Publish page — publish v1, verify published object catalog
  // =========================================================================
  await runStep(5, "发布页发布新版本，并在已发布目录确认对象可见", async (shots) => {
    // Publish preview button lives in the builder page header
    const publishBtn = page.getByRole("button", { name: "发布预览" });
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

    const versionsAfterV1 = await fetchVersions(page, cfg.base_url, workspaceId);
    expect(versionsAfterV1[0]?.version, "Expected v1 to be the newly published version").toBe(1);
    latestPublishedVersionId = versionsAfterV1[0].version_id;
    latestPublishedVersionNumber = versionsAfterV1[0].version;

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
  // Step 8: Concurrent two-session edits & sequential publish + LAN IP non-secure HTTP context
  // (Review #4: Session A & Session B each modify a distinct object before either publishes;
  //  publish A -> v2 contains ONLY A's edit; publish B -> v3 contains BOTH A's and B's edits.)
  // =========================================================================
  await runStep(8, "多会话并发修改与顺序发布（含局域网 IP 非安全上下文）", async (shots, questionCards) => {
    const v1Versions = await fetchVersions(page, cfg.base_url, workspaceId);
    const v1 = v1Versions.find((v) => v.version === 1);
    expect(v1, "Expected published v1 before Step 8").toBeTruthy();
    const v1Pres = await fetchVersionPresentation(page, cfg.base_url, workspaceId, v1!.version_id);
    const v1Objects = v1Pres.model.object_types ?? [];
    expect(v1Objects.length, "Expected at least 2 published object types for two-session edit test").toBeGreaterThanOrEqual(2);

    const objA =
      v1Objects.find((o) => /store|门店/i.test(`${o.name ?? ""} ${o.display_name ?? ""}`)) ??
      v1Objects[0];
    const objB =
      v1Objects.find(
        (o) =>
          o.id !== objA.id && /product|商品/i.test(`${o.name ?? ""} ${o.display_name ?? ""}`),
      ) ?? v1Objects.find((o) => o.id !== objA.id)!;

    const objAId = String(objA.id);
    const objBId = String(objB.id);
    const objAName = String(objA.name ?? objA.display_name);
    const objADisplay = String(objA.display_name ?? objA.name);
    const objBName = String(objB.name ?? objB.display_name);
    const objBDisplay = String(objB.display_name ?? objB.name);

    // --- Session A on base_url (acceptEdits) modifies ONLY objA's description ---
    // Opening the explicit blank route avoids reopening the old builder tab.
    await page.goto(`${cfg.base_url}/workspaces/${workspaceId}/builder?session=new`, {
      waitUntil: "networkidle",
    });
    await page.waitForURL(/session=new(?:&|$)/, { timeout: 15_000 });
    await installConversationEventTracker(page);

    const convA = page.locator("dataagent-conversation:visible");
    const permSelectA = convA.locator('[data-control="permission-mode"]');
    await expect(permSelectA).toBeVisible({ timeout: 15_000 });
    await pickPermissionMode(permSelectA, "acceptEdits");
    await expect(permSelectA).toHaveAttribute("data-value", "acceptEdits");

    const beforeCompleteA = await getCompleteCount(page);
    await convA
      .locator("textarea.dac-input")
      .fill(
        `请只修改对象「${objADisplay}」（英文标识 ${objAName}）的说明（description）为精确文本「${SESSION_A_DESC}」（不要增删任何字符或标点）。不要修改其他任何对象或字段。`,
      );
    await convA.locator("button.dac-send").click({ timeout: 15_000 });

    await page.waitForURL(/session=[0-9a-f-]+/, { timeout: 30_000 });
    const matchA = page.url().match(/session=([0-9a-f-]+)/);
    sessionAId = matchA ? matchA[1] : "";
    expect(sessionAId && sessionAId !== mainSessionId, "Expected distinct Session A id").toBeTruthy();

    await waitForConversationRunComplete(page, convA, beforeCompleteA, {
      timeoutMs: 5 * 60 * 1000,
      autoApprovePlan: false,
      questionReplies: questionReplies.editSessionA,
      questionCards,
    });
    const detailA = await fetchSessionDetail(page, cfg.base_url, workspaceId, sessionAId);
    sessionATopicId = String(detailA.dataagent_topic_id ?? "");
    const draftAObjs = ((detailA.draft as Record<string, unknown> | undefined)?.object_types ??
      []) as DraftElement[];
    expect(draftAObjs.find((o) => o.id === objAId)?.description).toBe(SESSION_A_DESC);
    expect(draftAObjs.find((o) => o.id === objBId)).toEqual(objB);

    // --- Session B on LAN IP non-secure HTTP context modifies ONLY objB's description BEFORE A publishes ---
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

      await lanPage.goto(`${cfg.lan_url}/workspaces/${workspaceId}/builder?session=new`, {
        waitUntil: "networkidle",
      });
      await lanPage.waitForURL(/session=new(?:&|$)/, { timeout: 15_000 });
      await installConversationEventTracker(lanPage);
      const lanConv = lanPage.locator("dataagent-conversation:visible");
      const permSelectB = lanConv.locator('[data-control="permission-mode"]');
      await expect(permSelectB).toBeVisible({ timeout: 15_000 });
      await pickPermissionMode(permSelectB, "acceptEdits");
      await expect(permSelectB).toHaveAttribute("data-value", "acceptEdits");

      const beforeCompleteB = await getCompleteCount(lanPage);
      await lanConv
        .locator("textarea.dac-input")
        .fill(
          `请只修改对象「${objBDisplay}」（英文标识 ${objBName}）的说明（description）为精确文本「${SESSION_B_DESC}」（不要增删任何字符或标点）。不要修改其他任何对象或字段。`,
        );
      await lanConv.locator("button.dac-send").click({ timeout: 15_000 });

      await lanPage.waitForURL(/session=[0-9a-f-]+/, { timeout: 30_000 });
      const sMatch = lanPage.url().match(/session=([0-9a-f-]+)/);
      lanSessionId = sMatch ? sMatch[1] : "";
      expect(
        lanSessionId && lanSessionId !== mainSessionId && lanSessionId !== sessionAId,
        "Expected a distinct Session B id on LAN IP",
      ).toBeTruthy();

      await waitForConversationRunComplete(lanPage, lanConv, beforeCompleteB, {
        timeoutMs: 5 * 60 * 1000,
        autoApprovePlan: false,
        questionReplies: questionReplies.editSessionB,
        questionCards,
      });

      const detailB = await fetchSessionDetail(lanPage, cfg.lan_url, workspaceId, lanSessionId);
      lanTopicId = String(detailB.dataagent_topic_id ?? "");
      const draftBObjs = ((detailB.draft as Record<string, unknown> | undefined)?.object_types ??
        []) as DraftElement[];
      expect(draftBObjs.find((o) => o.id === objBId)?.description).toBe(SESSION_B_DESC);
      expect(draftBObjs.find((o) => o.id === objAId)).toEqual(objA);

      const shotPath = path.join(cfg.screenshots_dir, "step8-01-lan-ip-session.png");
      await lanPage.screenshot({ path: shotPath, fullPage: false });
      shots.push(shotPath);

      // --- Publish Session A first -> v2 must contain ONLY A's modification ---
      await page.goto(`${cfg.base_url}/workspaces/${workspaceId}/delivery?session=${sessionAId}`, {
        waitUntil: "networkidle",
      });
      const releaseV2Btn = page.getByRole("button", { name: /^发布 v2$/ });
      await expect(releaseV2Btn).toBeVisible({ timeout: 30_000 });
      await expect(releaseV2Btn).toBeEnabled({ timeout: 30_000 });
      await releaseV2Btn.click();
      const confirmV2 = page.locator(".ant-modal").filter({ hasText: "确认发布" });
      await expect(confirmV2).toBeVisible();
      await confirmV2.getByRole("button", { name: "确认发布" }).click();
      await expect(page.getByText("已发布 v2")).toBeVisible({ timeout: 30_000 });
      await expect(confirmV2).toBeHidden({ timeout: 15_000 });
      shots.push(await snap("step8-02-session-a-published-v2.png"));

      const versionsAfterA = await fetchVersions(page, cfg.base_url, workspaceId);
      const v2 = versionsAfterA.find((v) => v.version === 2);
      expect(v2, "Expected published v2 after Session A publish").toBeTruthy();
      latestPublishedVersionId = v2!.version_id;
      latestPublishedVersionNumber = v2!.version;
      const v2Pres = await fetchVersionPresentation(page, cfg.base_url, workspaceId, v2!.version_id);
      expectPublishedDescriptionChange(v1Pres.model, v2Pres.model, objAId, SESSION_A_DESC);

      // --- Publish Session B next -> v3 must contain BOTH A's and B's modifications ---
      await lanPage.goto(
        `${cfg.lan_url}/workspaces/${workspaceId}/delivery?session=${lanSessionId}`,
        { waitUntil: "networkidle" },
      );
      const releaseV3Btn = lanPage.getByRole("button", { name: /^发布 v3$/ });
      await expect(releaseV3Btn).toBeVisible({ timeout: 30_000 });
      await expect(releaseV3Btn).toBeEnabled({ timeout: 30_000 });
      await releaseV3Btn.click();
      const confirmV3 = lanPage.locator(".ant-modal").filter({ hasText: "确认发布" });
      await expect(confirmV3).toBeVisible();
      await confirmV3.getByRole("button", { name: "确认发布" }).click();
      await expect(lanPage.getByText("已发布 v3")).toBeVisible({ timeout: 30_000 });
      await expect(confirmV3).toBeHidden({ timeout: 15_000 });
      const shotV3 = path.join(cfg.screenshots_dir, "step8-03-session-b-published-v3.png");
      await lanPage.screenshot({ path: shotV3, fullPage: false });
      shots.push(shotV3);

      const versionsAfterB = await fetchVersions(lanPage, cfg.lan_url, workspaceId);
      const v3 = versionsAfterB.find((v) => v.version === 3);
      expect(v3, "Expected published v3 after Session B publish").toBeTruthy();
      latestPublishedVersionId = v3!.version_id;
      latestPublishedVersionNumber = v3!.version;
      const v3Pres = await fetchVersionPresentation(lanPage, cfg.lan_url, workspaceId, v3!.version_id);
      expectPublishedDescriptionChange(v2Pres.model, v3Pres.model, objBId, SESSION_B_DESC);

      expect(
        lanPageErrors,
        `Unexpected uncaught page errors in non-secure LAN context: ${lanPageErrors.join(" | ")}`,
      ).toHaveLength(0);

      return {
        notes: `lan_url=${cfg.lan_url}, isSecureContext=${isSecureContext}, sessionA=${sessionAId} (v2: only ${objAName}), sessionB=${lanSessionId} (v3: both ${objAName}+${objBName}), pageErrors=0`,
        details: {
          lan_url: cfg.lan_url,
          is_secure_context: isSecureContext,
          session_a_id: sessionAId,
          session_a_topic_id: sessionATopicId,
          session_b_id: lanSessionId,
          session_b_topic_id: lanTopicId,
          obj_a: { id: objAId, name: objAName, expected_desc: SESSION_A_DESC },
          obj_b: { id: objBId, name: objBName, expected_desc: SESSION_B_DESC },
          v2_id: v2!.version_id,
          v3_id: v3!.version_id,
          page_errors: lanPageErrors,
          console_errors: lanConsoleErrors,
        },
      };
    } catch (err) {
      const failurePath = path.join(cfg.screenshots_dir, "step8-lan-failure.png");
      if (await lanPage.screenshot({ path: failurePath }).then(() => true, () => false)) {
        shots.push(failurePath);
      }
      throw err;
    } finally {
      await lanContext.close();
    }
  });
});
