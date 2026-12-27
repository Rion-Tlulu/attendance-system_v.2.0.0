"use strict";

/*
 * E05・A08 AI勤怠分析（要件定義書 27・30章）
 *
 * - 分析はボタンを押したときだけ始める。生成中も集計表はそのまま読める。
 * - 画面を離れる、年月か対象を変える、中止する、のどれかで依頼を打ち切り、後から届いた応答は表示しない。
 * - 表示する文はサーバーが検証済みの文だけで、文字として書き込む（HTML として扱わない）。
 * - 結果は保存領域に残さない。画面を離れるときに消し、「戻る」でも再表示しない。
 */
window.appPage.onLoad((signal) => {
  const root = document.querySelector("[data-ai-analysis]");
  if (!root) return;

  const find = (name) => root.querySelector(`[data-ai-${name}]`);
  const runButton = find("run");
  const cancelButton = find("cancel");
  const retryButton = find("retry");
  const reloadLink = find("reload");
  const setupLink = find("setup");
  const panel = find("panel");
  const lines = find("lines");
  const announce = find("announce");
  const canRun = !runButton.disabled;
  const TITLES = {
    cancelled: "分析を中止しました",
    stale: "集計が更新されています",
    busy: "ほかの分析を実行しています",
  };
  let current = null;

  const csrfToken = () => (
    /(?:^|;\s*)csrftoken=([A-Za-z0-9]+)/.exec(document.cookie)?.[1]
    || document.querySelector('input[name="csrfmiddlewaretoken"]')?.value
    || ""
  );

  function newRunId() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    return [...bytes].map((byte) => byte.toString(16).padStart(2, "0")).join("");
  }

  function post(url, values, options) {
    return fetch(url, {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: { "X-CSRFToken": csrfToken(), Accept: "application/json" },
      body: new URLSearchParams(values),
      ...options,
    });
  }

  function show(state) {
    root.querySelectorAll("[data-ai-state]").forEach((node) => {
      node.hidden = node.dataset.aiState !== state;
    });
    panel.classList.toggle("ai-panel--notice", state === "failed");
    if (state !== "result") lines.replaceChildren();
    retryButton.hidden = true;
    reloadLink.hidden = true;
    setupLink.hidden = true;

    // 押したボタンが消えるときは、入れ替わるボタンへフォーカスを移す。
    const running = state === "running";
    const focused = [runButton, cancelButton, retryButton].includes(document.activeElement);
    runButton.hidden = running;
    cancelButton.hidden = !running;
    if (focused) (running ? cancelButton : runButton).focus({ preventScroll: true });
  }

  function say(text) {
    announce.textContent = "";
    window.setTimeout(() => { announce.textContent = text; }, 50);
  }

  /* 実行中の依頼を打ち切り、サーバー側の生成も止める。画面を離れる途中でも送れるようにする。 */
  function stop() {
    if (!current) return false;
    const { controller, runId } = current;
    current = null;
    controller.abort();
    post(root.dataset.cancelUrl, { run_id: runId }, { keepalive: true }).catch(() => {});
    return true;
  }

  function fail({ code, message, action }) {
    show("failed");
    find("title").textContent = TITLES[code] || "AI分析を利用できません";
    find("message").textContent = message;
    runButton.disabled = action === "setup" || action === "none";
    retryButton.hidden = action !== "retry";
    reloadLink.hidden = action !== "reload";
    setupLink.hidden = action !== "setup";
    say(`${find("title").textContent}。${message}集計表は引き続き確認できます。`);
  }

  async function run() {
    const mine = { controller: new AbortController(), runId: newRunId() };
    current = mine;
    show("running");
    say("分析を開始しました。分析中も集計表を確認できます。");
    let response = null;
    let body = null;
    try {
      const { month, scope, employee, token } = root.dataset;
      response = await post(root.dataset.runUrl, {
        month, token, run_id: mine.runId,
        ...(scope ? { scope } : {}),
        ...(employee ? { employee } : {}),
      }, { signal: mine.controller.signal });
      body = await response.json().catch(() => null);
    } catch {
      body = null;
    }
    // 中止・画面の移動・対象の変更の後に届いた応答は捨てる。
    if (current !== mine) return;
    current = null;

    if (response?.ok && Array.isArray(body?.lines)) {
      show("result");
      lines.replaceChildren(...body.lines.map((text) => {
        const paragraph = document.createElement("p");
        paragraph.textContent = text;
        return paragraph;
      }));
      say(`分析が終わりました。AIによる参考情報。${body.lines.join("")}`);
    } else if (body?.message) {
      fail(body);
    } else if (response) {
      fail({ message: "画面が古くなっています。開き直してください。", action: "reload" });
    } else {
      fail({ message: "通信できませんでした。接続を確認してください。", action: "retry" });
    }
  }

  function start(event) {
    if (current || event.detail > 1) return;
    run();
  }

  runButton.addEventListener("click", start, { signal });
  retryButton.addEventListener("click", start, { signal });
  cancelButton.addEventListener("click", (event) => {
    // 「AIで分析する」のダブルクリックで、すぐに中止しないようにする。
    if (event.detail > 1 || !stop()) return;
    fail({ code: "cancelled", message: "回答は表示しません。", action: "retry" });
  }, { signal });

  /* 年月か対象社員を変えたら前の結果を消し、「表示」で集計を切り替えるまで分析させない。 */
  const form = document.getElementById("ai-target-form");
  const initial = new URLSearchParams(new FormData(form)).toString();
  const onTargetChange = () => {
    stop();
    if (!canRun) return;
    const changed = new URLSearchParams(new FormData(form)).toString() !== initial;
    show("ready");
    runButton.disabled = changed;
    if (changed) say("対象が変わりました。「表示」を押すと集計を切り替えます。");
  };
  [...form.elements].forEach((field) => {
    field.addEventListener("input", onTargetChange, { signal });
  });

  /* 画面を離れるときは結果を消す（ブラウザーの「戻る」で残った画面が出ても見えないように）。 */
  const leave = () => {
    stop();
    if (canRun) show("ready");
  };
  window.addEventListener("pagehide", leave, { signal });
  signal.addEventListener("abort", leave, { once: true });
});
