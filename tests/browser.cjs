const { chromium } = require("playwright");
const { createInterface } = require("node:readline");
const { join } = require("node:path");
const assert = require("node:assert/strict");

const input = createInterface({ input: process.stdin });
const lines = input[Symbol.asyncIterator]();
const errors = [];
const button = (page, name) => page.getByRole("button", { name, exact: true });
const link = (page, name) => page.getByRole("link", { name, exact: true });
const nav = (page, name) =>
  link(page.getByRole("navigation", { name: "项目导航" }), name);
const workspaceNav = (page) =>
  page.getByRole("navigation", { name: "工作区导航" });
const isAgentsApi = (url) => new URL(url).pathname === "/api/agents";
const glm = "pi/zai-coding-cn/glm-5.4";
const mock = "pi/mock/mock-1";
const other = "pi/other/other-1";
const mockFavorite = "mock · mock-1";
// 导航高亮和手机抽屉有 150–200ms 过渡，放完再截图。
// 手机导航抽屉收起有 200ms 过渡，等它完全滑出视口再继续。
const drawerClosed = (page) =>
  page.waitForFunction(
    () => document.querySelector(".sidebar").getBoundingClientRect().right <= 0,
  );
const settle = (page) =>
  page.evaluate(async () => {
    await new Promise((resolve) =>
      requestAnimationFrame(() => requestAnimationFrame(resolve)),
    );
    await Promise.all(
      document
        .getAnimations()
        .filter(
          (animation) =>
            animation.effect?.getComputedTiming().iterations !== Infinity,
        )
        .map((animation) => animation.finished),
    );
  });

async function confirmClose(page, note = "") {
  const area = page.locator('[data-od-id="issue-actions"]');
  await button(area, "关闭").click();
  const dialog = page.getByRole("dialog", { name: "关闭问题" });
  await dialog.waitFor();
  if (note)
    await dialog.getByLabel(/补充说明/).fill(note);
  const transition = page.waitForResponse((r) => r.url().endsWith("/transition"));
  await button(dialog, "确认并关闭").click();
  const response = await transition;
  assert.equal(response.status(), 200);
  await dialog.waitFor({ state: "hidden" });
  return (await response.json()).status;
}

async function confirmRetry(page, triggerLabel, note = "") {
  const area = page.locator('[data-od-id="issue-actions"]');
  await button(area, triggerLabel).click();
  assert.equal(await area.locator("form").count(), 0);
  const dialog = page.getByRole("dialog", { name: "重新排队" });
  await dialog.waitFor();
  assert.equal(
    await dialog.evaluate((element) => element.tagName),
    "DIALOG",
  );
  if (note)
    await dialog.getByLabel(/补充说明/).fill(note);
  const transition = page.waitForResponse((r) => r.url().endsWith("/transition"));
  await button(dialog, "确认重新排队").click();
  const response = await transition;
  assert.equal(response.status(), 200);
  await dialog.waitFor({ state: "hidden" });
  return (await response.json()).status;
}

async function main() {
  const { url, admin, folder, live } = JSON.parse((await lines.next()).value);
  const browser = await chromium.launch();
  const snapshot = async (page, name, fullPage = true) => {
    await page.evaluate(() => document.fonts.ready);
    await page.screenshot({
      path: join(folder, `${name}.png`),
      fullPage,
    });
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - innerWidth,
    );
    assert.ok(overflow <= 1, `${name}: 横向溢出 ${overflow}px`);
    console.log("checked:", name);
  };
  const open = async (mobile) => {
    const context = await browser.newContext({
      viewport: mobile
        ? { width: 390, height: 844 }
        : { width: 1440, height: 950 },
      isMobile: mobile,
      hasTouch: mobile,
      locale: "zh-CN",
      reducedMotion: "reduce",
    });
    const page = await context.newPage();
    page.setDefaultTimeout(7000);
    page.on("pageerror", (err) => errors.push(String(err)));
    page.on("response", (res) => {
      if (res.status() >= 400 && !res.url().endsWith("/api/me"))
        errors.push(`${res.status()} ${res.url()}`);
    });
    return page;
  };
  async function signIn(page, route, code) {
    await page.goto(url + route);
    await page.locator("#invite-code").waitFor();
    if (!route.endsWith("P0001")) await snapshot(page, "login");
    await page.locator("#invite-code").fill(code);
    await button(page, "进入工作台").click();
    await page
      .getByRole("heading", { level: 1 })
      .filter({ hasNotText: "登录工作台" })
      .first()
      .waitFor();
  }
  async function openAgents(page) {
    const navigation = workspaceNav(page);
    await navigation.locator('a[href="/runs"] + a[href="/settings"]').waitFor();
    await link(navigation, "设置").click();
    await page.waitForURL(url + "/settings/account");
    await page.getByRole("heading", { name: "设置", level: 1 }).waitFor();
    await link(page.getByRole("navigation", { name: "设置分类" }), "Agents").click();
    await page.waitForURL(url + "/settings/agents");
    await page.getByRole("heading", { name: "Agent 设置", level: 2 }).waitFor();
  }
  async function desktopSettings(page) {
    const categories = page.getByRole("navigation", { name: "设置分类" });
    assert.equal(await page.getByRole("heading", { name: "设置", level: 1 }).count(), 1);
    for (const [name, path, heading] of [
      ["个人账号", "account", "个人账号"],
      ["企业微信通知", "notify", "企业微信通知"],
      ["全局通知", "global", "企业微信通知全局设置"],
    ]) {
      await link(categories, name).click();
      await page.waitForURL(url + "/settings/" + path);
      await page.getByRole("heading", { name: heading, level: 2 }).waitFor();
      await page.getByText(/^正在/).waitFor({ state: "hidden" });
      await settle(page);
      await snapshot(page, "settings-" + path);
    }
    assert.equal(await link(categories, "Agents").count(), 1);
  }
  async function expectPersistedAgents(page) {
    await button(page, mockFavorite).waitFor();
    assert.match(
      await page.locator(".active-agent").innerText(),
      /mock · mock-1/,
    );
    assert.equal(await page.getByLabel("服务商与模型").inputValue(), mock);
    assert.equal(await page.getByLabel("扫描间隔（分钟）").inputValue(), "15");
    assert.equal(
      await button(page.getByLabel("快速设置扫描间隔"), "15 分钟").getAttribute("aria-pressed"),
      "true",
    );
    assert.equal(await button(page, "保存设置").isEnabled(), false);
  }
  async function desktopAgents(page) {
    await openAgents(page);
    await page.getByText("Pi 已就绪", { exact: true }).waitFor();
    assert.match(
      await page.locator(".active-agent").innerText(),
      /zai-coding-cn · glm-5.4/,
    );
    await page.getByText(/队列为空时不会调用模型/).waitFor();
    await page.getByText(/发送给所选服务商/).waitFor();
    const combination = page.getByLabel("服务商与模型");
    assert.deepEqual(
      await combination
        .locator("optgroup")
        .evaluateAll((groups) => groups.map((g) => g.label)),
      ["zai-coding-cn", "mock", "other"],
    );
    const save = button(page, "保存设置");
    const writes = [];
    const recordPatch = (request) => {
      if (isAgentsApi(request.url()) && request.method() === "PATCH")
        writes.push(request.postDataJSON());
    };
    page.on("request", recordPatch);
    assert.equal(await save.isEnabled(), false);
    await combination.selectOption(mock);
    assert.equal(await save.isEnabled(), true);
    await page.getByText("支持图片", { exact: true }).waitFor();
    await page.getByText(/未实际调用模型/).waitFor();
    await button(page, "收藏此模型").click();
    await button(page.getByLabel("快速设置扫描间隔"), "15 分钟").click();
    assert.deepEqual(writes, []);
    const [response] = await Promise.all([
      page.waitForResponse(
        (res) => isAgentsApi(res.url()) && res.request().method() === "PATCH",
      ),
      save.click(),
    ]);
    assert.equal(response.status(), 200);
    assert.deepEqual(writes, [
      { active: mock, favorites: [mock], interval_minutes: 15 },
    ]);
    const { next_scan_at: nextScan } = await response.json();
    await page.getByText("已保存 Agent 设置。", { exact: true }).waitFor();
    assert.ok(Number.isFinite(Date.parse(nextScan)));
    assert.equal(await page.locator("time").getAttribute("datetime"), nextScan);
    await snapshot(page, "agents-saved");

    await page.reload();
    await page.waitForURL(url + "/settings/agents");
    await expectPersistedAgents(page);
    // A provider Pi reports as not ready stays browsable but never becomes active.
    await combination.selectOption(other);
    await page.getByText("服务商未就绪", { exact: true }).waitFor();
    await page.getByText(/pi auth login --provider other/).waitFor();
    await page.getByText("不支持图片", { exact: true }).waitFor();
    assert.equal(await save.isEnabled(), false);
    await button(page, mockFavorite).click();
    await expectPersistedAgents(page);
    await button(page, "取消收藏").click();
    assert.equal(await button(page, mockFavorite).count(), 0);
    await button(page, "收藏此模型").click();
    await expectPersistedAgents(page);
    assert.equal(writes.length, 1);
    const [refreshed] = await Promise.all([
      page.waitForResponse(
        (res) =>
          isAgentsApi(res.url()) &&
          new URL(res.url()).searchParams.get("refresh") === "1",
      ),
      button(page, "刷新模型列表").click(),
    ]);
    assert.equal(refreshed.status(), 200);
    await page.getByText("Pi 已就绪", { exact: true }).waitFor();
    page.off("request", recordPatch);
    await snapshot(page, "agents");
  }
  async function issueStatusJump(page, memberPage) {
    const flowLink = (label) =>
      page
        .locator('[data-od-id="issue-flow"]')
        .getByRole("link")
        .filter({ hasText: label });
    const issueLink = (pid, number) =>
      page.locator(
        `a[href="/p/${pid}/bugs/${number}"], a[href^="/p/${pid}/bugs/${number}?"]`,
      );
    const statusSelect = page.getByLabel("状态", { exact: true });
    const expectStatus = async (value) => {
      await statusSelect.waitFor();
      await page.waitForFunction(
        (expected) =>
          document.querySelector('select[aria-label="状态"]')?.value ===
          expected,
        value,
      );
      assert.equal(await statusSelect.inputValue(), value);
    };
    const expectClosedIssues = async () => {
      for (const [pid, project] of [
        ["P0001", "分页组件 · 验收"],
        ["P0002", "消息服务 · 验收"],
      ]) {
        const row = issueLink(pid, 2);
        await row.waitFor();
        assert.equal(await row.count(), 1);
        await row.getByText(project, { exact: true }).waitFor();
        await row.getByText("已关闭", { exact: true }).first().waitFor();
      }
    };

    console.log("SEED_STATUS_JUMP");
    assert.equal((await lines.next()).value, "SEEDED");
    await page.goto(url + "/");
    await page.getByRole("heading", { name: "工作台", level: 1 }).waitFor();
    const closed = flowLink("已关闭");
    await closed.waitFor();
    assert.equal(await closed.count(), 1);
    const closedText = (await closed.innerText()).replace(/\s+/g, "");
    assert.ok(
      closedText.includes("2") && closedText.includes("已关闭"),
      `已关闭链接应显示 2：${closedText}`,
    );
    await closed.click();
    await page.waitForURL(
      (target) =>
        target.pathname === "/issues" &&
        target.searchParams.get("status") === "closed",
    );
    await page.getByRole("heading", { name: "问题列表" }).waitFor();
    await expectStatus("closed");
    await button(page, "清空筛选").first().waitFor();
    await expectClosedIssues();
    assert.equal(await issueLink("P0001", 1).count(), 0);
    assert.equal(await issueLink("P0002", 1).count(), 0);
    await snapshot(page, "issues-closed");

    await page.reload();
    await page.getByRole("heading", { name: "问题列表" }).waitFor();
    await expectStatus("closed");
    await expectClosedIssues();
    await page.route(
      url + "/api/projects/P0002/bugs/2",
      async (route) => {
        const response = await route.fetch();
        const detail = await response.json();
        detail.runs.push({
          id: 99,
          project_id: "P0002",
          number: 2,
          stage: "merge",
          result: "waiting",
          branch: "bugpilot/bug-P0002-2",
          error: "未提交改动暂时挡住合入。",
          analysis: "",
          summary: "",
          commits: [],
          tests: [],
          started_at: detail.bug.updated_at,
          finished_at: "",
        });
        await route.fulfill({ response, json: detail });
      },
      { times: 1 },
    );
    await issueLink("P0002", 2).click();
    await page.getByText("消息服务已关闭回归样例", { exact: true }).waitFor();
    const waiting = page.getByRole("status").filter({ hasText: "等待合入" });
    await waiting.getByText(/处理本地改动后会自动重试/).waitFor();
    await snapshot(page, "merge-waiting");
    await button(page, "取消等待合入").click();
    const cancelMerge = page.getByRole("dialog", { name: "取消等待合入？" });
    await cancelMerge.getByText(/不再自动重试/).waitFor();
    await snapshot(page, "cancel-merge");
    await cancelMerge.press("Escape");
    await cancelMerge.waitFor({ state: "hidden" });
    await page.getByRole("link", { name: "返回筛选结果" }).click();
    await expectStatus("closed");
    await expectClosedIssues();

    await button(page, "清空筛选").first().click();
    await page.waitForURL(
      (target) =>
        target.pathname === "/issues" && !target.searchParams.get("status"),
    );
    await expectStatus("");
    await issueLink("P0001", 1).waitFor();
    await issueLink("P0002", 1).waitFor();
    await expectClosedIssues();
    await snapshot(page, "issues-cleared");

    await page.getByRole("navigation", { name: "当前位置" }).getByRole("link", { name: "工作台" }).click();
    await page.waitForURL(url + "/");
    await page.getByRole("heading", { name: "工作台", level: 1 }).waitFor();
    const flow = page.locator('[data-od-id="issue-flow"]');
    const retest = flow.getByRole("button", { name: "待复测，0 条问题" });
    const toast = page.locator(".toast-region .toast");
    const snapshotToast = async (name) => {
      await page.waitForFunction(() => {
        const toast = document.querySelector(".toast-region .toast");
        return toast && getComputedStyle(toast).opacity === "1";
      });
      await snapshot(page, name, false);
    };
    await retest.focus();
    await page.keyboard.press("Enter");
    await toast.getByText("没有待复测的问题。", { exact: true }).waitFor();
    assert.equal(page.url(), url + "/");
    assert.equal(await flowLink("待复测").count(), 0);
    await snapshotToast("status-zero-toast");

    const viewport = page.viewportSize();
    await page.setViewportSize({ width: 390, height: 844 });
    try {
      await flow.getByRole("button", { name: "待补充，0 条问题" }).click();
      await toast.getByText("没有待补充的问题。", { exact: true }).waitFor();
      assert.equal(page.url(), url + "/");
      await snapshotToast("mobile-status-zero-toast");
      await closed.click();
      await expectStatus("closed");
      await expectClosedIssues();
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth === innerWidth));
      await snapshot(page, "mobile-issues-closed");
    } finally {
      await page.setViewportSize(viewport);
    }

    await memberPage.goto(url + "/");
    await memberPage.getByRole("link", { name: "已关闭，1 条问题" }).click();
    const memberRows = memberPage.getByRole("list", { name: "问题列表" }).getByRole("link");
    await memberRows.getByText("分页组件 · 验收", { exact: true }).waitFor();
    assert.equal(await memberRows.count(), 1);
    assert.equal(await memberPage.getByText("消息服务 · 验收", { exact: true }).count(), 0);
  }
  async function closeDialogRegression(page, mobilePage) {
    console.log("SEED_RETEST");
    assert.equal((await lines.next()).value, "SEEDED");
    const bugPath = "/api/projects/P0001/bugs/3";
    const mergeCommit = "4f2a9c1b7d3e5f60";
    await page.route(
      url + bugPath,
      async (route) => {
        const response = await route.fetch();
        const detail = await response.json();
        detail.preview = {
          ...detail.preview,
          branch: "bugpilot/bug-P0001-2",
          commit: mergeCommit,
          target_branch: "main",
          auto_merge: true,
          merge_on_close: true,
        };
        await route.fulfill({ response, json: detail });
      },
      { times: 1 },
    );
    const transitionRequests = [];
    const recordTransition = (request) => {
      if (
        request.method() === "POST" &&
        new URL(request.url()).pathname === `${bugPath}/transition`
      )
        transitionRequests.push(request.postDataJSON());
    };
    page.on("request", recordTransition);
    mobilePage.on("request", recordTransition);
    try {
      await page.goto(url + "/p/P0001/bugs/3");
      await page.getByText("分页组件关闭弹窗回归样例", { exact: true }).waitFor();
      const area = page.locator('[data-od-id="issue-actions"]');
      const dialog = page.getByRole("dialog", { name: "关闭问题" });
      const openDialog = async (targetArea, targetDialog) => {
        await button(targetArea, "关闭").click();
        await targetDialog.waitFor();
        assert.equal(
          await targetDialog.evaluate((element) => element.tagName),
          "DIALOG",
        );
        const text = await targetDialog.innerText();
        assert.ok(text.includes("分页组件关闭弹窗回归样例"), "弹窗应展示问题主题");
        assert.match(text, /补充说明/);
        assert.match(text, /选填/);
        await button(targetDialog, "取消").waitFor();
        await button(targetDialog, "确认并关闭").waitFor();
        const note = targetDialog.getByLabel(/补充说明/);
        assert.equal(await note.evaluate((element) => element.tagName), "TEXTAREA");
        return note;
      };

      let note = await openDialog(area, dialog);
      assert.equal(await area.getByText(/处理说明/).count(), 0);
      const mergeHint = await dialog.innerText();
      assert.match(mergeHint, /合入/);
      assert.ok(
        mergeHint.includes(mergeCommit.slice(0, 8)),
        "弹窗应显示待合入的修复提交",
      );
      assert.ok(mergeHint.includes("main"), "弹窗应显示合入目标分支");
      assert.match(mergeHint, /不推送/);
      assert.match(mergeHint, /不部署/);
      await snapshot(page, "close-dialog", false);
      await note.fill("取消不应提交");
      await button(dialog, "取消").click();
      await dialog.waitFor({ state: "hidden" });
      assert.deepEqual(transitionRequests, []);

      await mobilePage.goto(url + "/p/P0001/bugs/3");
      await mobilePage
        .getByText("分页组件关闭弹窗回归样例", { exact: true })
        .waitFor();
      const mobileArea = mobilePage.locator('[data-od-id="issue-actions"]');
      const mobileDialog = mobilePage.getByRole("dialog", { name: "关闭问题" });
      const mobileNote = await openDialog(mobileArea, mobileDialog);
      assert.match(
        await mobileDialog.innerText(),
        /不会自动合并|不自动合并|只更新状态/,
      );
      await snapshot(mobilePage, "mobile-close-dialog", false);
      await mobileNote.fill("Esc 不应提交");
      await mobilePage.keyboard.press("Escape");
      await mobileDialog.waitFor({ state: "hidden" });
      assert.deepEqual(transitionRequests, []);

      note = await openDialog(area, dialog);
      const closeNote = "已在测试版本验证，确认关闭。";
      await note.fill(closeNote);
      const transition = page.waitForResponse(
        (res) =>
          res.request().method() === "POST" &&
          new URL(res.url()).pathname === `${bugPath}/transition`,
      );
      await button(dialog, "确认并关闭").click();
      const response = await transition;
      assert.equal(response.status(), 200);
      assert.equal((await response.json()).status, "closed");
      await dialog.waitFor({ state: "hidden" });
      assert.equal(transitionRequests.length, 1);
      assert.equal(transitionRequests[0].action, "close");
      assert.equal(transitionRequests[0].text, closeNote);
      const timeline = page.locator('[data-od-id="issue-timeline"]');
      await timeline.getByText(closeNote).waitFor();
      assert.match(await timeline.innerText(), /关闭/);
      await page.getByText("已关闭", { exact: true }).first().waitFor();
    } finally {
      page.off("request", recordTransition);
      mobilePage.off("request", recordTransition);
      await page.unroute(url + bugPath);
    }
  }
  let desktop, mobile, mobileAdmin;
  try {
    desktop = await open(false);
    await signIn(desktop, "/", admin);
    await desktop.getByText("分页组件 · 验收").last().waitFor();
    await desktop.getByText("消息服务 · 验收").last().waitFor();
    await snapshot(desktop, "dashboard");
    if (!live) {
      await desktopAgents(desktop);
      await desktopSettings(desktop);
      mobileAdmin = await open(true);
      await signIn(mobileAdmin, "/p/P0001", admin);
      await button(mobileAdmin, "打开导航").click();
      await openAgents(mobileAdmin);
      await expectPersistedAgents(mobileAdmin);
      await drawerClosed(mobileAdmin);
      await snapshot(mobileAdmin, "mobile-agents");
    }
    await desktop.locator('a[href="/p/P0001"]').last().click();
    if (!live) {
      await link(desktop, "预览项目").click();
      await desktop.waitForURL(url + "/p/P0001/preview");
      await desktop.getByLabel("当前主分支提交").waitFor();
      assert.equal(await link(desktop, "查看配置").count(), 3);
      await snapshot(desktop, "project-preview");
    }
    await nav(desktop, "项目设置").click();
    if (!live) {
      const extra = desktop.locator(".repo-item input:not(:disabled)").first();
      await extra.check();
      const consent = desktop.locator(".repo-consent input");
      await consent.first().check();
      assert.equal(await button(desktop, "保存设置").isEnabled(), false);
      await consent.last().check();
      assert.equal(await button(desktop, "保存设置").isEnabled(), true);
      assert.equal(await desktop.getByLabel(/确认后自动合入本地基线/).isEnabled(), false);
      await snapshot(desktop, "repository-consent", false);
      await extra.uncheck();
      assert.equal(await button(desktop, "保存设置").isEnabled(), false);
    }
    await desktop.getByLabel("成员姓名").fill("测试员");
    await button(desktop, "生成邀请码").click();
    const code = await desktop
      .getByLabel("邀请码", { exact: true })
      .inputValue();
    assert.ok(code.length > 15);
    await button(desktop, "完成").click();
    await desktop.getByRole("button", { name: "重置 测试员 的邀请码" }).click();
    await desktop.getByText("旧邀请码立即失效").waitFor();
    await snapshot(desktop, "member-reset");
    await button(desktop, "确认重置").click();
    await desktop.getByText("已为 测试员 重置邀请码").waitFor();
    const renewed = await desktop
      .getByLabel("邀请码", { exact: true })
      .inputValue();
    assert.ok(renewed.length > 15 && renewed !== code);
    await button(desktop, "完成").click();
    await desktop.getByLabel("启用自动修复").uncheck();
    await button(desktop, "保存设置").click();
    await desktop
      .getByText("自动修复已暂停", { exact: true })
      .first()
      .waitFor();
    await snapshot(desktop, "settings");
    await desktop.getByLabel("启用自动修复").check();
    await button(desktop, "保存设置").click();
    // Agent-verified projects show the Agent badge instead of a plain "enabled" label.
    await desktop.getByText("自动修复由 Agent 执行", { exact: true }).waitFor();
    mobile = await open(true);
    const memberAgentRequests = [];
    if (!live) {
      mobile.on("request", (request) => {
        if (isAgentsApi(request.url()))
          memberAgentRequests.push(request.method());
      });
    }
    await signIn(mobile, "/p/P0001", renewed);
    assert.equal(await nav(mobile, "项目设置").count(), 0);
    assert.equal(await mobile.getByText("消息服务 · 验收").count(), 0);
    if (!live) {
      // 旧地址与成员直达管理员分类都退回工作台。
      await mobile.goto(url + "/agents");
      await mobile.waitForURL(url + "/");
      await mobile.goto(url + "/settings/agents");
      await mobile.waitForURL(url + "/");
      await mobile.getByRole("heading", { name: "工作台", level: 1 }).waitFor();
      await button(mobile, "打开导航").click();
      await link(workspaceNav(mobile), "运行记录").waitFor();
      assert.equal(await mobile.locator('a[href="/settings/agents"]').count(), 0);
      assert.deepEqual(memberAgentRequests, []);
      await snapshot(mobile, "mobile-agents-member");
      await link(workspaceNav(mobile), "设置").click();
      await mobile.waitForURL(url + "/settings/account");
      await mobile.getByRole("heading", { name: "设置", level: 1 }).waitFor();
      assert.deepEqual(
        await mobile
          .getByRole("navigation", { name: "设置分类" })
          .getByRole("link")
          .allTextContents()
          .then((texts) => texts.map((text) => text.trim())),
        ["个人账号", "企业微信通知", "局域网证书"],
      );
      await drawerClosed(mobile);
      await snapshot(mobile, "mobile-settings-member");
      await button(mobile, "打开导航").click();
      await link(workspaceNav(mobile), "分页组件 · 验收").click();
      await mobile.waitForURL(url + "/p/P0001");
      await nav(mobile, "项目预览").click();
      await mobile.getByRole("heading", { name: "暂无已就绪的项目预览" }).waitFor();
      assert.equal(await link(mobile, "预览设置").count(), 0);
      await snapshot(mobile, "mobile-project-preview-member");
      await nav(mobile, "问题列表").click();
    }
    await link(mobile, "提交问题").first().click();
    await button(mobile, "提交问题").click();
    await mobile.getByText(/请填写问题描述/).waitFor();
    const description =
      "列表有 11 条记录，每页 5 条，pagination.py 的 pages(11, 5) 只显示 2 页，应为 3 页。";
    await mobile.locator('textarea[name="description"]').fill(description);
    await mobile.getByPlaceholder("如：项目设置").fill("列表");
    await mobile.getByLabel("优先级").selectOption("1");
    await mobile.locator("summary").filter({ hasText: "补充复现信息" }).click();
    await mobile.getByLabel("设备 / 环境").fill("移动浏览器");
    const screenshot = await mobile.screenshot();
    await mobile.locator("input[type=file]").setInputFiles({
      name: "mobile.png",
      mimeType: "image/png",
      buffer: screenshot,
    });
    await mobile.locator(".image-list img").waitFor();
    await snapshot(mobile, "mobile-report");
    const submitRequests = [];
    const countSubmit = (req) => {
      if (req.method() === "POST") submitRequests.push(new URL(req.url()).pathname);
    };
    if (!live) {
      // 分别中断第一次上传与重新排队，两次重试都必须复用原问题。
      mobile.on("request", countSubmit);
      for (const step of ["attachments", "transition"]) {
        await mobile.route(
          `**/api/projects/P0001/bugs/1/${step}`,
          (route) => route.abort(),
          { times: 1 },
        );
      }
    }
    await button(mobile, "提交问题").click();
    if (!live) {
      await mobile.getByText(/还有 1 张截图未上传/).waitFor();
      await button(mobile, "继续上传").scrollIntoViewIfNeeded();
      await snapshot(mobile, "mobile-report-upload-retry", false);
      await button(mobile, "继续上传").click();
      await mobile.getByText(/截图已上传，重新排队未成功/).waitFor();
      await button(mobile, "重试排队").scrollIntoViewIfNeeded();
      await snapshot(mobile, "mobile-report-queue-retry", false);
      await button(mobile, "重试排队").click();
    }
    await mobile.waitForURL("**/bugs/1");
    if (!live) {
      mobile.off("request", countSubmit);
      const path = "/api/projects/P0001/bugs";
      assert.deepEqual(submitRequests, [
        path,
        path + "/1/attachments",
        path + "/1/attachments",
        path + "/1/transition",
        path + "/1/transition",
      ]);
    }
    await mobile
      .getByLabel("评论", { exact: true })
      .fill("清空搜索条件后仍可复现。");
    await button(mobile, "发送评论").click();
    await mobile
      .getByText("清空搜索条件后仍可复现。", { exact: true })
      .waitFor();
    await snapshot(mobile, "mobile-issue");
    await nav(desktop, "问题列表").click();
    const search = desktop.getByLabel("搜索问题");
    await search.fill("不存在的描述");
    await desktop.getByText("没有匹配的问题").waitFor();
    await search.fill("pagination");
    await desktop.getByLabel("成员", { exact: true }).selectOption({ label: "测试员" });
    await desktop.getByLabel("优先级", { exact: true }).selectOption("1");
    await desktop.getByLabel("状态", { exact: true }).selectOption("open");
    await desktop.locator('a[href$="/bugs/1"]').first().waitFor();
    await desktop.getByLabel("状态", { exact: true }).selectOption("pending");
    await desktop.locator('a[href$="/bugs/1"]').first().waitFor();
    await snapshot(desktop, "issues");
    await desktop.locator('a[href$="/bugs/1"]').first().click();
    await desktop.getByLabel("评论", { exact: true }).focus();
    await desktop
      .context()
      .grantPermissions(["clipboard-read", "clipboard-write"], { origin: url });
    await desktop.evaluate(async () => {
      const canvas = document.createElement("canvas");
      canvas.width = 420;
      canvas.height = 150;
      const ctx = canvas.getContext("2d");
      ctx.fillStyle = "#fbfbff";
      ctx.fillRect(0, 0, 420, 150);
      ctx.fillStyle = "#202956";
      ctx.font = "18px sans-serif";
      ctx.fillText("pages(11, 5): expected 3, actual 2", 20, 70);
      const blob = await new Promise((resolve) => canvas.toBlob(resolve));
      await navigator.clipboard.write([
        new ClipboardItem({ "image/png": blob }),
      ]);
    });
    await desktop.bringToFront();
    await desktop.keyboard.press("ControlOrMeta+v");
    await button(desktop, "上传截图").click();
    await desktop.locator('img[src*="/api/attachments/"]').nth(1).waitFor();
    await snapshot(desktop, "issue");
    const detailTop = () =>
      desktop
        .locator(".detail-grid")
        .evaluate((grid) => grid.getBoundingClientRect().top + window.scrollY);
    const topBeforeCopy = await detailTop();
    await button(desktop, "复制详情").click();
    const copyToast = desktop
      .getByRole("status")
      .locator(".toast")
      .filter({ hasText: /^已复制详情和截图。$/ });
    await copyToast.and(desktop.locator(":not(.toast-enter-active)")).waitFor();
    assert.equal(await detailTop(), topBeforeCopy, "复制提示不移动详情区");
    await snapshot(desktop, "issue-copied", false);
    const copied = await desktop.evaluate(async () => {
      const items = await navigator.clipboard.read();
      const html = items[0].types.includes("text/html")
        ? await (await items[0].getType("text/html")).text()
        : "";
      return {
        text: await (await items[0].getType("text/plain")).text(),
        images: (html.match(/<img src="data:image\//g) || []).length,
      };
    });
    assert.equal(copied.text, `描述：${description}\n优先级：P1 · 高`);
    assert.equal(copied.images, 2, "两张截图以内嵌 data URL 复制");
    await copyToast.waitFor({ state: "hidden" });
    assert.equal(await detailTop(), topBeforeCopy, "提示消失不移动详情区");
    const action = async (page, label, version) => {
      const area = page.locator('[data-od-id="issue-actions"]');
      await button(area, label).click();
      const dialog = page.getByRole("dialog", { name: label });
      await dialog.waitFor();
      if (version)
        await dialog.getByPlaceholder("如：1.4.2-beta.1").fill(version);
      const transition = page.waitForResponse((r) =>
        r.url().endsWith("/transition"),
      );
      await dialog.locator("form button[type=submit]").click();
      const res = await transition;
      assert.equal(res.status(), 200);
      await dialog.waitFor({ state: "hidden" });
      return (await res.json()).status;
    };
    assert.equal(await action(desktop, "请求补充"), "more");
    {
      const area = desktop.locator('[data-od-id="issue-actions"]');
      await button(area, "补充完成，重新排队").click();
      assert.equal(await area.getByText(/处理说明/).count(), 0);
      const retryDialog = desktop.getByRole("dialog", { name: "重新排队" });
      await retryDialog.waitFor();
      assert.match(await retryDialog.innerText(), /补充信息会保留/);
      await snapshot(desktop, "retry-dialog", false);
      await retryDialog.getByLabel(/补充说明/).fill("Esc 不应排队");
      await desktop.keyboard.press("Escape");
      await retryDialog.waitFor({ state: "hidden" });
    }
    await mobile.reload();
    {
      const area = mobile.locator('[data-od-id="issue-actions"]');
      await button(area, "补充完成，重新排队").click();
      assert.equal(await area.getByText(/处理说明/).count(), 0);
      const retryDialog = mobile.getByRole("dialog", { name: "重新排队" });
      await retryDialog.waitFor();
      assert.match(await retryDialog.innerText(), /补充信息会保留/);
      await snapshot(mobile, "mobile-retry-dialog", false);
      await retryDialog.getByLabel(/补充说明/).fill("取消不应排队");
      await button(retryDialog, "取消").click();
      await retryDialog.waitFor({ state: "hidden" });
      assert.equal(
        await confirmRetry(mobile, "补充完成，重新排队", "已补充复现说明。"),
        "pending",
      );
    }
    if (live) {
      console.log("RUN_WORKER");
      assert.equal((await lines.next()).value, "modified");
      await desktop.reload();
      assert.equal(await action(desktop, "发布复测", "1.0.0-rc1"), "retest");
      await mobile.reload();
      assert.equal(await confirmClose(mobile), "closed");
      await mobile.getByText("已关闭", { exact: true }).first().waitFor();
      await snapshot(mobile, "mobile-closed");
    }
    if (!live) await issueStatusJump(desktop, mobile);
    if (!live) await closeDialogRegression(desktop, mobile);
    await desktop.goto(url + "/runs");
    await desktop.getByText("全部运行", { exact: true }).waitFor();
    const sensitiveRun = desktop
      .locator(".run-record")
      .filter({ hasText: "消息服务 · 验收" });
    await sensitiveRun.locator("summary").click();
    await sensitiveRun.getByText(/未调用模型/).waitFor();
    if (live) {
      const completed = desktop
        .locator(".run-record")
        .filter({ hasText: "分页组件 · 验收" });
      await completed.locator("summary").click();
      await completed.getByText("本地提交").waitFor();
    }
    await snapshot(desktop, "runs");
    if (!live) {
      const risk = "确认风险，允许 AI 修复";
      await desktop.goto(url + "/p/P0002/bugs/1");
      await button(desktop, risk).click();
      const dialog = desktop.getByRole("dialog", { name: risk });
      await dialog.getByText("问题描述命中「支付」").waitFor();
      await dialog.getByText("支付确认页必须由产品审核", { exact: true }).waitFor();
      await snapshot(desktop, "repair-risk", false);
      await button(dialog, "取消").click();
      await desktop.setViewportSize({ width: 390, height: 844 });
      await button(desktop, risk).click();
      await snapshot(desktop, "mobile-repair-risk", false);
      const approval = desktop.waitForResponse(
        (res) => res.url().endsWith("/P0002/bugs/1/transition"),
      );
      await button(dialog, "允许本次修复").click();
      const response = await approval;
      assert.equal(response.status(), 200);
      assert.equal((await response.json()).status, "pending");
      await dialog.waitFor({ state: "hidden" });
      await desktop.getByText(/已确认风险，仅允许 AI/).waitFor();
      assert.equal(await button(desktop, risk).count(), 0);
    }
    await desktop.goto(url + "/");
    await desktop.setViewportSize({ width: 1024, height: 768 });
    await desktop.getByText("分页组件 · 验收").last().waitFor();
    await snapshot(desktop, "tablet");
    await desktop.goto(url + "/p/P0001/settings");
    await desktop.setViewportSize({ width: 390, height: 844 });
    await desktop.getByRole("button", { name: "重置 测试员 的邀请码" }).click();
    await desktop.getByText("旧邀请码立即失效").waitFor();
    await snapshot(desktop, "member-reset-mobile");
    await button(desktop, "取消").click();
    await desktop.goto(url + "/");
    await desktop.setViewportSize({ width: 1024, height: 768 });
    await desktop.getByText("消息服务 · 验收").last().waitFor();
    await desktop
      .getByRole("button", { name: "删除项目 消息服务 · 验收" })
      .click();
    await desktop.getByText(/成员邀请随即失效/).waitFor();
    await snapshot(desktop, "project-delete");
    await desktop.setViewportSize({ width: 390, height: 844 });
    await snapshot(desktop, "project-delete-mobile");
    const removed = desktop.waitForResponse(
      (r) => r.request().method() === "DELETE",
    );
    await button(desktop, "确认删除").click();
    assert.equal((await removed).status(), 200);
    await desktop
      .locator('a[href="/p/P0002"]')
      .first()
      .waitFor({ state: "detached" });
    assert.equal(await desktop.getByText("消息服务 · 验收").count(), 0);
    if (!live) await desktop.getByText("暂无运行记录").waitFor();
    await snapshot(desktop, "project-deleted-mobile");
    await desktop.setViewportSize({ width: 1024, height: 768 });
    await snapshot(desktop, "project-deleted");
    if (!live) {
      await desktop.setViewportSize({ width: 1440, height: 950 });
      await mobileAdmin.goto(url + "/p/P0001");
      const runNow = button(mobileAdmin, "立即请求修复");
      await runNow.waitFor();
      await snapshot(mobileAdmin, "manual-run-mobile");
      await mobileAdmin.setViewportSize({ width: 1440, height: 950 });
      await snapshot(mobileAdmin, "manual-run-desktop");
      const header = mobileAdmin.locator(".project-header");
      const headerBefore = await header.boundingBox();
      const queued = mobileAdmin.waitForResponse(
        (r) =>
          r.url().endsWith("/api/projects/P0001/run") &&
          r.request().method() === "POST",
      );
      await runNow.click();
      assert.equal((await queued).status(), 202);
      await mobileAdmin.getByText("修复请求已排队，请等待执行。").waitFor();
      await mobileAdmin.waitForFunction(() => {
        const toast = document.querySelector(".toast-region .toast");
        return toast !== null && getComputedStyle(toast).opacity === "1";
      });
      // 反馈是 body 下的浮层 toast，页头结构及几何位置不应因提示出现而改变。
      assert.deepEqual(await header.boundingBox(), headerBefore);
      await snapshot(mobileAdmin, "manual-run-desktop-queued");
      await mobileAdmin.setViewportSize({ width: 390, height: 844 });
      await drawerClosed(mobileAdmin);
      await mobileAdmin.getByText("修复请求已排队，请等待执行。").waitFor();
      await snapshot(mobileAdmin, "manual-run-mobile-queued");
      await desktop.goto(url + "/p/P0001/runs");
      const manualRun = desktop
        .locator(".run-record")
        .filter({ hasText: "手动运行验收" });
      await manualRun.waitFor();
      await manualRun.locator("summary").click();
      await manualRun.getByText("手动运行验收", { exact: true }).waitFor();
      await snapshot(desktop, "manual-run");
      console.log("SEED_PAGINATION");
      assert.equal((await lines.next()).value, "SEEDED");
      await desktop.goto(url + "/issues");
      await button(desktop, "下一页").waitFor();
      const rows = desktop.locator(".issue-row");
      await rows.nth(9).waitFor();
      assert.equal(await rows.count(), 10);
      await snapshot(desktop, "issues-default-ten");
      await desktop.getByRole("button", { name: "第 6 页" }).click();
      await desktop.getByText("分页边界样例 100", { exact: true }).waitFor();
      assert.ok(await button(desktop, "下一页").isDisabled());
      await desktop.getByLabel("每页显示条数").selectOption("50");
      await rows.nth(49).waitFor();
      assert.equal(await rows.count(), 50);
      const first = await rows.evaluateAll((items) => items.map((a) => a.href));
      await button(desktop, "下一页").click();
      await desktop.getByText("分页边界样例 100", { exact: true }).waitFor();
      const second = await rows.evaluateAll((items) => items.map((a) => a.href));
      assert.ok(second.every((href) => !first.includes(href)));
      assert.ok(await button(desktop, "下一页").isDisabled());
      await snapshot(desktop, "issues-page-two");
      await button(desktop, "上一页").click();
      await desktop.getByText("分页边界样例 151", { exact: true }).waitFor();
      assert.deepEqual(
        await rows.evaluateAll((items) => items.map((a) => a.href)),
        first,
      );
      await desktop.getByLabel("每页显示条数").selectOption("100");
      await desktop.getByText("分页边界样例 100", { exact: true }).waitFor();
      assert.ok(await button(desktop, "上一页").isDisabled());
      assert.ok(await button(desktop, "下一页").isDisabled());
      await desktop.getByLabel("每页显示条数").selectOption("10");
      await desktop.locator(".pager-range", { hasText: "第 1–10 条" }).waitFor();
      assert.equal(await rows.count(), 10);
      await desktop.getByLabel("搜索问题").fill("分页边界样例 100");
      await desktop.getByText("分页边界样例 100", { exact: true }).waitFor();
      assert.equal(await rows.count(), 1);
      assert.equal(await desktop.locator(".issue-pager").count(), 1);
      await desktop.getByLabel("搜索问题").fill("不存在的分页检索词");
      await desktop.getByText("没有匹配的问题", { exact: true }).waitFor();
      assert.equal(await desktop.locator(".issue-pager").count(), 0);
      await mobileAdmin.goto(url + "/p/P0001");
      await mobileAdmin.locator(".issue-row").nth(9).waitFor();
      assert.equal(await mobileAdmin.locator(".issue-row").count(), 10);
      await snapshot(mobileAdmin, "issues-pagination-mobile");
      await mobileAdmin.goto(url + "/p/P0001/runs");
      await button(mobileAdmin, "下一页").click();
      const lastRun = mobileAdmin
        .locator(".run-record")
        .filter({ hasText: "手动运行验收" });
      await lastRun.locator("summary").click();
      await lastRun.getByText("手动运行验收", { exact: true }).waitFor();
      await mobileAdmin.getByText("第 2 页", { exact: true }).waitFor();
      assert.ok(await button(mobileAdmin, "下一页").isDisabled());
      assert.deepEqual(
        await mobileAdmin.locator(".run-title small").allTextContents(),
        ["已结束", "已结束", "已结束"],
      );
      await snapshot(mobileAdmin, "runs-page-two-mobile");

      console.log("SEED_CONFLICT");
      assert.equal((await lines.next()).value, "SEEDED");
      const issue = url + "/p/P0001/bugs/29";
      await desktop.goto(issue);
      assert.equal(await action(desktop, "发布复测", "1.0-rc1"), "retest");
      await mobile.goto(issue);
      assert.equal(await confirmClose(mobile), "closed");
      await mobile.getByText(/修复未自动合入/).first().waitFor();
      assert.equal(await button(mobile, "AI 隔离解决冲突").count(), 0);
      await desktop.reload();
      const record = desktop.locator(".run-record").first();
      await record.locator("summary").click();
      await button(record, "AI 隔离解决冲突").waitFor();
      await snapshot(desktop, "merge-conflict");
      await button(record, "AI 隔离解决冲突").click();
      const resolve = desktop.getByRole("dialog", { name: "让 AI 隔离解决冲突？" });
      await resolve.getByText("LetterPaperFlip.vue").waitFor();
      await snapshot(desktop, "merge-conflict-confirm", false);
      await desktop.setViewportSize({ width: 390, height: 844 });
      await drawerClosed(desktop);
      await snapshot(desktop, "mobile-merge-conflict-confirm", false);
      await button(resolve, "开始隔离修复").click();
      await resolve.waitFor({ state: "hidden" });
      await desktop.getByText(/新版本须由原提报人/).waitFor();
      console.log("RUN_CONFLICT");
      assert.equal((await lines.next()).value, "MODIFIED");
      await desktop.reload();
      assert.equal(await action(desktop, "发布复测", "1.0-rc2"), "retest");
      assert.equal(await button(desktop, "关闭问题").count(), 0);
      await mobile.reload();
      await mobile.getByLabel("问题详情", { exact: true }).getByText("1.0-rc2", { exact: true }).waitFor();
      await snapshot(mobile, "mobile-conflict-retest", false);
      assert.equal(await confirmClose(mobile), "closed");
      await mobile.getByText(/修复已合入本地基线/).first().waitFor();
      console.log("CHECK_CONFLICT");
      assert.equal((await lines.next()).value, "MERGED");
      await desktop.setViewportSize({ width: 1440, height: 950 });
    }
    await button(desktop, "退出登录").click();
    await desktop.locator("#invite-code").waitFor();
    assert.deepEqual(memberAgentRequests, []);
    assert.deepEqual(errors, []);
    console.log("Chromium", browser.version(), "browser acceptance passed");
  } catch (error) {
    console.error("errors:", errors);
    for (const [label, page] of [
      ["desktop", desktop],
      ["mobile", mobile],
      ["mobile-admin", mobileAdmin],
    ]) {
      if (page)
        await page.screenshot({
          path: join(folder, `failed-${label}.png`),
          mask: [
            page.locator("input[readonly]"),
            page.locator("input[type=password]"),
          ],
        });
    }
    throw error;
  } finally {
    await browser.close();
  }
}

main()
  .catch((err) => {
    console.error(err);
    process.exitCode = 1;
  })
  .finally(() => {
    input.close();
    process.stdin.unref();
  });
