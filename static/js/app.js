"use strict";

/* ==============================================
   画面の中身に対する初期化の登録
   画面の移動は navigate.js が本文を差し替えて行う（文書は読み直さない）。
   本文の要素を扱う処理は appPage.onLoad に登録すると、最初の表示と差し替えのたびに実行される。
   受け取る signal は画面を離れるときに中止されるので、タイマーなどの後片付けに使う。
   ヘッダーや document に一度だけ付ける処理は、これまで通り DOMContentLoaded に書く。
============================================== */
window.appPage = (() => {
  const initializers = [];
  let controller = null;
  function start() {
    controller = new AbortController();
    const { signal } = controller;
    initializers.forEach((init) => {
      // 1つの初期化が失敗しても、残りの画面操作は使えるようにする。
      try { init(signal); } catch (error) { console.error(error); }
    });
  }
  function stop() {
    controller?.abort();
    controller = null;
  }
  document.addEventListener("DOMContentLoaded", start, { once: true });
  return { onLoad(init) { initializers.push(init); }, start, stop };
})();

/* ==============================================
   CSRF トークンが古くなった画面の扱い
   ログインすると Django は CSRF の値を作り直す。Cookie は同じブラウザーの全タブで共有されるため、
   別のタブやウィンドウでログインし直すと、開いていた画面のトークンが合わなくなる（送信すると 403）。
   - ログアウト・ログイン（data-session-form）：利用者の意図が明らかなので、送信の直前に
     現在の値へ合わせる。Cookie は別のサイトから読めないため、CSRF の保護は変わらない。
   - 打刻・申請・承認など：送信を止めて、最新の画面を開くよう案内する。値だけを合わせると、
     別の利用者に切り替わった後で、その利用者の操作として記録されるおそれがあるため。
   - 画面内のどれか1つでも現在の値と合う場合は、画面は最新で、「戻る」でブラウザーが
     一部の入力欄に以前の値を復元しただけなので、合わない欄を現在の値にする。
============================================== */
(() => {
  // Django の CSRF トークンで使う文字（django.middleware.csrf.CSRF_ALLOWED_CHARS と同じ並び）。
  const CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
  const FIELD = 'input[name="csrfmiddlewaretoken"]';

  function cookieSecret() {
    const match = /(?:^|;\s*)csrftoken=([A-Za-z0-9]{32})(?:;|$)/.exec(document.cookie);
    return match ? match[1] : "";
  }

  // フォームの値（64文字は「マスク＋暗号化した値」、32文字はそのままの値）から元の値を得る。
  function secretOf(token) {
    if (token.length === 32) return token;
    if (token.length !== 64) return "";
    return [...token.slice(32)].map((char, index) => (
      CHARS[(CHARS.indexOf(char) - CHARS.indexOf(token[index]) + CHARS.length) % CHARS.length]
    )).join("");
  }

  const fields = () => [...document.querySelectorAll(FIELD)];
  const matches = (field, secret) => secretOf(field.value) === secret;
  const isOutdated = (secret) => {
    const list = fields();
    return list.length > 0 && !list.some((field) => matches(field, secret));
  };

  function showNotice() {
    let notice = document.querySelector("[data-stale-session]");
    if (!notice) {
      notice = document.createElement("div");
      notice.className = "alert notice-box notice-box--warning stale-session-notice";
      notice.setAttribute("data-stale-session", "");
      notice.setAttribute("role", "alert");
      notice.tabIndex = -1;
      const body = document.createElement("div");
      const text = document.createElement("p");
      text.textContent = "別のタブや画面でログインし直されたため、この画面は古くなっています。"
        + "この画面からは送信できません。入力中の内容がある場合は控えてから、最新の画面を開いてください。";
      const link = document.createElement("a");
      link.className = "btn btn--sm";
      link.href = "/";
      link.textContent = "最新の画面を開く";
      body.append(text, link);
      notice.append(body);
      document.getElementById("main-content")?.prepend(notice);
    }
    return notice;
  }

  // 画面に戻ったとき・差し替えたときに、古くなっていないかを確認する。
  function refresh() {
    if (!document.body.hasAttribute("data-authenticated-page")) return;
    const secret = cookieSecret();
    if (!secret) return;
    if (isOutdated(secret)) {
      showNotice();
      return;
    }
    fields().forEach((field) => { if (!matches(field, secret)) field.value = secret; });
    document.querySelector("[data-stale-session]")?.remove();
  }

  // 各フォームの処理（二重送信の防止・画面の差し替え）より先に確認する。
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if ((form.getAttribute("method") || "get").toLowerCase() !== "post") return;
    const field = form.querySelector(FIELD);
    const secret = cookieSecret();
    if (!field || !secret || matches(field, secret)) return;
    if (form.hasAttribute("data-session-form") || !isOutdated(secret)) {
      field.value = secret;
      return;
    }
    event.preventDefault();
    event.stopImmediatePropagation();
    showNotice().focus();
  }, true);

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") refresh();
  });
  window.addEventListener("focus", refresh);
  window.addEventListener("pageshow", refresh);
  window.appPage.onLoad(refresh);
})();

/* ==============================================
   スマートフォン：ヘッダーの「メニュー」で同じ階層を開く
============================================== */
document.addEventListener("DOMContentLoaded", () => {
  const toggle = document.querySelector(".app-menu-toggle");
  const side = document.getElementById("app-side");
  const backdrop = document.querySelector(".app-side-backdrop");
  if (!toggle || !side) return;
  const mobile = window.matchMedia("(max-width: 860px)");

  function setInert(value) {
    // 本文は画面の移動で差し替わるため、その都度探す。
    document.querySelectorAll(".app-content, .app-topbar").forEach((node) => { node.inert = value; });
  }

  function close(returnFocus = true) {
    if (!side.classList.contains("is-open")) return;
    side.classList.remove("is-open");
    if (backdrop) backdrop.hidden = true;
    toggle.setAttribute("aria-expanded", "false");
    document.body.classList.remove("menu-is-open");
    setInert(false);
    if (returnFocus) toggle.focus();
  }

  function open() {
    side.classList.add("is-open");
    if (backdrop) backdrop.hidden = false;
    toggle.setAttribute("aria-expanded", "true");
    document.body.classList.add("menu-is-open");
    setInert(true);
    // パネルは visibility のトランジションで表示されるため、開始直後はまだフォーカスできない。
    // 2フレーム待ってから現在地（なければ先頭）へフォーカスを移す（21章）。
    const target = side.querySelector("[aria-current='page']") || side.querySelector("summary, a");
    window.requestAnimationFrame(() => window.requestAnimationFrame(() => {
      if (side.classList.contains("is-open")) target?.focus();
    }));
  }

  toggle.addEventListener("click", () => {
    if (side.classList.contains("is-open")) close();
    else open();
  });
  document.querySelectorAll("[data-side-close]").forEach((node) => node.addEventListener("click", () => close()));
  // Esc はフォーカスの位置にかかわらず受け付け、閉じたら起点（メニューボタン）へ戻す。
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && side.classList.contains("is-open")) close();
  });
  side.addEventListener("keydown", (event) => {
    if (event.key !== "Tab" || !side.classList.contains("is-open")) return;
    const nodes = [...side.querySelectorAll("button, summary, a[href]")].filter((node) => node.offsetParent !== null);
    if (!nodes.length) return;
    const first = nodes[0];
    const last = nodes[nodes.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
  });
  mobile.addEventListener("change", () => close(false));
  // 通知パネルを開く前にメニューを閉じ、同時に二つのパネルを操作対象にしない。
  document.addEventListener("app:close-menu", () => close(false));
});

/* ==============================================
   PC・横向きタブレット：左メニューの折りたたみ
   状態は Cookie に記録し、サーバーが最初の表示から反映する（開いた状態が一瞬見えないようにする）。
   画面の移動（navigate.js）ではメニューの枠を残すので、状態はそのまま保たれる。
============================================== */
document.addEventListener("DOMContentLoaded", () => {
  const button = document.querySelector(".app-side__collapse");
  const frame = document.querySelector(".app-frame");
  if (!button || !frame) return;
  const icon = button.querySelector("i");
  const prefix = button.querySelector(".app-side__collapse-prefix");
  const action = button.querySelector(".app-side__collapse-action");

  button.addEventListener("click", () => {
    const collapsed = frame.classList.toggle("app-frame--side-collapsed");
    button.setAttribute("aria-expanded", String(!collapsed));
    icon.className = collapsed ? "fa-solid fa-angles-right" : "fa-solid fa-angles-left";
    // 閉じた状態は細い帯になるため「開く」だけを表示する（読み上げ名は「メニューを開く」）。
    prefix.classList.toggle("visually-hidden", collapsed);
    action.textContent = collapsed ? "開く" : "閉じる";
    const secure = window.location.protocol === "https:" ? "; Secure" : "";
    document.cookie = `side_menu=${collapsed ? "collapsed" : "open"}; Path=/; Max-Age=31536000; SameSite=Lax${secure}`;
  });
});

/* ==============================================
   入力エラーの要約（エラー項目へのリンク）
============================================== */
window.appPage.onLoad(() => {
  document.querySelectorAll("form").forEach((form) => {
    const errors = [...form.querySelectorAll("ul.errorlist")];
    if (!errors.length) return;
    const summary = document.createElement("div");
    summary.className = "form-error-summary";
    summary.setAttribute("role", "alert");
    const heading = document.createElement("strong");
    heading.textContent = "入力内容を確認してください。";
    const list = document.createElement("ul");
    summary.append(heading, list);

    errors.forEach((error, index) => {
      const message = error.textContent.trim();
      if (!message) return;
      error.id ||= `form-error-${index}-${Math.random().toString(36).slice(2, 8)}`;
      const wrapper = error.closest(".field, .form-row, .break-form, fieldset") || error.parentElement;
      const field = wrapper.querySelector("input:not([type=hidden]), select, textarea");
      const item = document.createElement("li");
      if (field && field.form === form) {
        field.id ||= `form-field-${index}-${Math.random().toString(36).slice(2, 8)}`;
        field.setAttribute("aria-invalid", "true");
        const describedBy = new Set((field.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean));
        describedBy.add(error.id);
        field.setAttribute("aria-describedby", [...describedBy].join(" "));
        const label = form.querySelector(`label[for="${CSS.escape(field.id)}"]`);
        const link = document.createElement("a");
        link.href = `#${field.id}`;
        link.textContent = `${label?.textContent.trim() || field.name}: ${message}`;
        item.append(link);
      } else {
        item.textContent = message;
      }
      list.append(item);
    });
    form.prepend(summary);
  });
});

/* ==============================================
   パスワードの「表示する／隠す」
============================================== */
window.appPage.onLoad(() => {
  document.querySelectorAll("[data-toggle-password]").forEach((button) => {
    const input = document.getElementById(button.dataset.togglePassword);
    if (!input) return;
    button.addEventListener("click", () => {
      const isVisible = input.type === "text";
      input.type = isVisible ? "password" : "text";
      const icon = button.querySelector("i");
      button.textContent = "";
      if (icon) {
        icon.className = isVisible ? "fa-regular fa-eye" : "fa-regular fa-eye-slash";
        button.append(icon, " ");
      }
      button.append(isVisible ? "表示する" : "隠す");
      button.setAttribute("aria-pressed", String(!isVisible));
    });
  });

  // 初回変更画面のチェックボックス型「表示する」
  document.querySelectorAll("[data-show-password]").forEach((checkbox) => {
    const input = document.getElementById(checkbox.dataset.showPassword);
    if (!input) return;
    checkbox.addEventListener("change", () => {
      input.type = checkbox.checked ? "text" : "password";
    });
  });
});

/* ==============================================
   E06 業務管理者の権限管理：変更内容の確認
============================================== */
window.appPage.onLoad(() => {
  const form = document.getElementById("reference-role-form");
  if (!form) return;
  const preview = document.querySelector("[data-role-preview]");
  const submit = document.querySelector("[data-role-submit]");
  const result = document.querySelector("[data-role-result]");
  const status = document.querySelector("[data-role-preview-status]");
  preview?.addEventListener("click", () => {
    if (!form.reportValidity()) return;
    const granting = new FormData(form).get("desired_role") === "admin";
    if (result) result.textContent = granting ? `${result.dataset.current} → 業務管理者` : `${result.dataset.current} → 一般社員`;
    submit.textContent = granting ? "管理権限を付与する" : "管理権限を取り消す";
    submit.hidden = false;
    preview.hidden = true;
    if (status) status.textContent = "対象社員と変更理由を確認してから確定してください。";
    submit.focus();
  });
  form.addEventListener("input", () => {
    if (!submit) return;
    submit.hidden = true;
    if (preview) preview.hidden = false;
    if (status) status.textContent = "入力が変わりました。変更内容を再確認してください。";
  });
});

/* ==============================================
   E01 打刻：時計表示と二重送信防止
============================================== */
window.appPage.onLoad((signal) => {
  const element = document.getElementById("e01-current-time");
  if (element) {
    const initialTime = Date.parse(element.dataset.serverTime);
    if (Number.isFinite(initialTime)) {
      const startedAt = performance.now();
      const formatter = new Intl.DateTimeFormat("ja-JP", {
        timeZone: "Asia/Tokyo", hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
      });
      const update = () => { element.textContent = formatter.format(new Date(initialTime + performance.now() - startedAt)); };
      update();
      const interval = setInterval(update, 1000);
      window.addEventListener("pagehide", () => clearInterval(interval), { once: true, signal });
      signal.addEventListener("abort", () => clearInterval(interval), { once: true });
    }
  }

  let submitting = false;
  const forms = [...document.querySelectorAll(".clock-form")];
  forms.forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (submitting) {
        event.preventDefault();
        return;
      }
      submitting = true;
      forms.forEach((otherForm) => {
        const button = otherForm.querySelector('button[type="submit"]');
        if (!button) return;
        button.disabled = true;
        if (otherForm === form) button.textContent = "記録中…";
      });
    });
  });

});

document.addEventListener("DOMContentLoaded", () => {
  // 履歴キャッシュから表示される前に、セッションをサーバーで再確認する。
  // 画面全体を消すと移動時に白い画面が見えるおそれがあるため、
  // 本人の情報を含む範囲だけを隠し、ヘッダーとメニューの枠は残す（app.css の .is-stale）。
  if (document.body.hasAttribute("data-authenticated-page")) {
    window.addEventListener("pagehide", (event) => {
      if (event.persisted) document.body.classList.add("is-stale");
    });
    window.addEventListener("pageshow", (event) => {
      if (event.persisted) window.location.reload();
    });
  }
});

window.appPage.onLoad(() => {
  document.querySelectorAll("[data-credential-issue-form]").forEach((form) => {
    const submit = form.querySelector("[data-credential-issue-submit]");
    const status = form.querySelector("[data-credential-issue-status]");
    form.addEventListener("submit", (event) => {
      if (form.getAttribute("aria-busy") === "true") {
        event.preventDefault();
        return;
      }
      if (event.submitter !== submit) return;
      form.setAttribute("aria-busy", "true");
      submit.disabled = true;
      status.textContent = "処理中です。";
    });
  });
});

/* ==============================================
   画面 07・24：対象ごとの操作（変更しない／変更／追加／取消）
   「変更」「追加」のときだけ変更後の日時を編集できるようにする。
============================================== */
function initOpCard(card) {
  const radios = [...card.querySelectorAll('input[type="radio"]')];
  const inputs = [...card.querySelectorAll('.op-card__after input:not([type="hidden"])')];
  card.dataset.opReady = "1";
  inputs.forEach((input) => { input.dataset.original = input.value; });
  const apply = (focus) => {
    const checked = radios.find((radio) => radio.checked);
    const operation = checked ? checked.value : "add";
    const editable = operation === "change" || operation === "add";
    card.classList.toggle("is-active", editable);
    card.classList.toggle("is-cancel", operation === "cancel");
    inputs.forEach((input) => {
      input.readOnly = !editable;
      input.setAttribute("aria-readonly", String(!editable));
      if (operation === "keep") input.value = input.dataset.original;
    });
    if (focus && editable) inputs[0]?.focus();
  };
  radios.forEach((radio) => radio.addEventListener("change", () => apply(true)));
  apply(false);
}

window.appPage.onLoad(() => {
  document.querySelectorAll("[data-op-card]").forEach(initOpCard);
});

/* ==============================================
   E03・代理申請：休憩の追加
============================================== */
window.appPage.onLoad(() => {
  const addButton = document.querySelector("[data-e03-add-break]");
  const list = document.getElementById("e03-break-form-list");
  const template = document.getElementById("e03-empty-break-template");
  const totalForms = document.querySelector('input[name="breaks-TOTAL_FORMS"]');
  const maxForms = document.querySelector('input[name="breaks-MAX_NUM_FORMS"]');
  if (!addButton || !list || !template || !totalForms) return;

  const configuredMax = Number.parseInt(maxForms?.value || "20", 10);
  const maximum = Math.min(Number.isFinite(configuredMax) ? configuredMax : 20, 20);
  const updateButton = () => {
    addButton.disabled = Number.parseInt(totalForms.value, 10) >= maximum;
  };

  addButton.addEventListener("click", () => {
    const current = Number.parseInt(totalForms.value, 10);
    if (!Number.isFinite(current) || current >= maximum) return;
    // 表の中に追加する場合は tbody で解釈しないと tr が失われる。
    const wrapper = document.createElement(list.tagName === "TBODY" ? "tbody" : "div");
    wrapper.innerHTML = template.innerHTML.replaceAll("__prefix__", String(current)).trim();
    const newRow = wrapper.firstElementChild;
    if (!newRow) return;
    const heading = newRow.querySelector(".op-row__title, h3");
    if (heading) heading.textContent = `休憩（追加 ${current + 1}）`;
    initOpCard(newRow);
    list.appendChild(newRow);
    totalForms.value = String(current + 1);
    updateButton();
    newRow.querySelector("input:not([type='hidden']):not([type='checkbox']):not([type='radio'])")?.focus();
  });

  updateButton();
});

/* ==============================================
   F11 勤怠グラフ（E02 / A01 / A04 共通）
============================================== */
(() => {
  function initF11Chart(root, signal) {
    const showButton = root.querySelector("[data-f11-show]");
    const hideButton = root.querySelector("[data-f11-hide]");
    const table = root.querySelector("[data-f11-table]");
    const panel = root.querySelector("[data-f11-panel]");
    const canvas = root.querySelector("[data-f11-canvas]");
    const message = root.querySelector("[data-f11-message]");
    const heading = panel?.querySelector("h2");
    const jsonElement = root.querySelector('script[type="application/json"]');
    const linkedTable = document.getElementById(root.dataset.f11LinkedTable || "");
    if (!showButton || !panel || !canvas || !message || !jsonElement) return;

    let instance = null;
    let graphData = null;

    function notify(text) {
      message.textContent = text;
      message.hidden = false;
    }

    function clearNotice() {
      message.textContent = "";
      message.hidden = true;
    }

    function displayTable(moveFocus = false) {
      if (table && !linkedTable) table.hidden = false;
      if (linkedTable) linkedTable.hidden = false;
      panel.hidden = true;
      showButton.hidden = false;
      showButton.setAttribute("aria-expanded", "false");
      if (moveFocus) showButton.focus();
    }

    function parseData() {
      try {
        const parsed = JSON.parse(jsonElement.textContent);
        if (!parsed || !Array.isArray(parsed.rows)) return null;
        const valid = parsed.rows.every((row) => row.value === null
          || (typeof row.value === "number" && Number.isFinite(row.value) && row.value >= 0));
        return valid ? parsed : null;
      } catch (_error) {
        return null;
      }
    }

    function reducedMotion() {
      return typeof window.matchMedia === "function"
        && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    }

    function createChart(data) {
      return new window.Chart(canvas, {
        type: "bar",
        data: {
          labels: data.rows.map((row) => row.label),
          datasets: [{
            label: data.title,
            data: data.rows.map((row) => row.value),
            backgroundColor: "#1f5a3f",
            borderColor: "#123f2b",
            borderWidth: 1,
            maxBarThickness: 22,
          }],
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: reducedMotion() ? false : { duration: 250 },
          plugins: {
            legend: { display: false },
            tooltip: {
              callbacks: {
                label(context) {
                  const row = data.rows[context.dataIndex];
                  return row ? row.display : "";
                },
              },
            },
          },
          scales: {
            x: { grid: { display: false }, ticks: { autoSkip: true, maxTicksLimit: 8 } },
            y: {
              beginAtZero: true,
              grid: { color: "#e2e2dc" },
              ticks: data.kind === "incomplete_count" ? { precision: 0 } : {},
            },
          },
        },
      });
    }

    function displayGraph(moveFocus = false) {
      clearNotice();
      if (typeof window.Chart !== "function") {
        displayTable();
        notify("グラフを読み込めませんでした。数値表は引き続き利用できます。");
        return;
      }
      if (graphData === null) graphData = parseData();
      if (graphData === null) {
        displayTable();
        notify("グラフ用データの読み込みに失敗しました。数値表をご確認ください。");
        return;
      }
      if (!graphData.rows.some((row) => row.value !== null)) {
        displayTable();
        notify("対象期間にグラフで表示できる完了記録がありません。勤務状態は数値表で確認できます。");
        return;
      }
      panel.hidden = false;
      try {
        if (instance === null) instance = createChart(graphData);
        else instance.resize();
        if (table) table.hidden = true;
        if (linkedTable) linkedTable.hidden = true;
        showButton.hidden = true;
        showButton.setAttribute("aria-expanded", "true");
        if (moveFocus) heading?.focus();
      } catch (_error) {
        if (instance !== null) {
          instance.destroy();
          instance = null;
        }
        displayTable();
        notify("グラフの描画に失敗しました。数値表は引き続き確認できます。");
      }
    }

    signal.addEventListener("abort", () => {
      instance?.destroy();
      instance = null;
    }, { once: true });

    showButton.addEventListener("click", () => displayGraph(true));
    hideButton?.addEventListener("click", () => {
      clearNotice();
      displayTable(true);
    });

    // 18章：初期表示は表。
    displayTable();
  }

  window.appPage.onLoad((signal) => {
    document.querySelectorAll("[data-f11-chart]").forEach((root) => initF11Chart(root, signal));
  });
})();

/* ==============================================
   ページ内リンクの移動先が閉じた details なら開く
============================================== */
(() => {
  function openTarget(hash) {
    if (!hash || hash.length < 2) return;
    let id;
    try {
      id = decodeURIComponent(hash.slice(1));
    } catch (_error) {
      // 「#%E0」など不正な表記の URL は、移動先なしとして何もしない（例外を出さない）。
      return;
    }
    const target = document.getElementById(id);
    const details = target?.closest("details");
    if (details && !details.open) details.open = true;
  }
  document.addEventListener("click", (event) => {
    const link = event.target.closest('a[href^="#"]');
    if (link) openTarget(link.getAttribute("href"));
  });
  window.addEventListener("hashchange", () => openTarget(window.location.hash));
  window.appPage.onLoad(() => openTarget(window.location.hash));
})();

/* ==============================================
   A07 部署登録：最初の社員番号の例
============================================== */
window.appPage.onLoad(() => {
  document.querySelectorAll("[data-code-example-for]").forEach((box) => {
    const select = document.getElementById(box.dataset.codeExampleFor);
    const output = box.querySelector("output");
    if (!select || !output) return;
    const update = () => { output.textContent = select.value ? `${select.value}0001` : "—"; };
    select.addEventListener("change", update);
    update();
  });
});

/* ==============================================
   E02・A04：日別詳細から戻ったとき、同じ日付の行へ移動する（04章）
   PC は表の行、スマートフォンはカードのうち、表示中のものへ移動する。
============================================== */
window.appPage.onLoad(() => {
  const match = /^#day-(\d{4}-\d{2}-\d{2})$/.exec(window.location.hash);
  if (!match) return;
  const candidates = [...document.querySelectorAll(`[data-day-anchor="${match[1]}"]`)];
  // 折りたたまれた一覧（A04 の日別実績）の中にあれば開く。
  candidates.forEach((node) => {
    const details = node.closest("details");
    if (details) details.open = true;
  });
  const target = candidates
    .find((node) => node.offsetParent !== null);
  if (!target) return;
  const link = target.querySelector("a");
  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  target.scrollIntoView({ block: "center", behavior: reduceMotion ? "auto" : "smooth" });
  if (link) link.focus({ preventScroll: true });
});

/* ==============================================
   「グラフを表示」などのリンク：指定した折りたたみ（details）を開いて移動する
   <a href="#id" data-open-details>（JavaScript が使えない場合はページ内リンクとして動く）
============================================== */
document.addEventListener("click", (event) => {
  const link = event.target.closest("a[data-open-details]");
  if (!link) return;
  const target = document.getElementById(link.getAttribute("href").slice(1));
  if (!target) return;
  const details = target.matches("details") ? target : target.closest("details");
  if (details) details.open = true;
});

/* ==============================================
   画面遷移（app.css の @view-transition）を、ブラウザーが中止した場合の扱い
   フォームの送信など、文書を読み直す移動で使う。画面サイズの変更などで遷移が中止されると、ブラウザーが作る ViewTransition の
   Promise が失敗し、未処理のエラーとして記録される。表示・操作には影響しないため、
   中止を正常な結果として扱い、障害調査のじゃまになるエラー記録を残さない。
============================================== */
function ignoreSkippedViewTransition(event) {
  const transition = event.viewTransition;
  if (!transition) return;
  [transition.ready, transition.finished, transition.updateCallbackDone].forEach((promise) => {
    if (promise) promise.catch(() => {});
  });
}
window.addEventListener("pageswap", ignoreSkippedViewTransition);
window.addEventListener("pagereveal", ignoreSkippedViewTransition);

/* ==============================================
   共用端末：画面に戻ったとき、利用者が変わっていないかを確認する
   確認が取れるまで画面を隠し、変わっていればログイン画面へ戻す（前の利用者の情報を残さない）。
============================================== */
document.addEventListener("DOMContentLoaded", () => {
  const { sharedTerminal: url, employeeNumber } = document.body.dataset;
  if (!url) return;
  const hide = () => document.body.classList.add("session-verifying");

  async function verify() {
    hide();
    try {
      const response = await fetch(url, { credentials: "same-origin", cache: "no-store" });
      const data = await response.json();
      if (response.ok && data.employee_number === employeeNumber) {
        document.body.classList.remove("session-verifying");
        return;
      }
    } catch (error) {
      // 確認できないときも、前の利用者の情報は表示しない。
    }
    document.getElementById("main-content")?.replaceChildren();
    window.location.replace("/accounts/login/");
  }

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "hidden") hide();
    else verify();
  });
  window.addEventListener("pageshow", (event) => { if (event.persisted) verify(); });
});

/* 社員証の印刷 */
document.addEventListener("click", (event) => {
  if (event.target.closest("[data-print-page]")) window.print();
});

/* 一覧の行の下にある明細を開閉する */
document.addEventListener("click", (event) => {
  const button = event.target.closest("[data-toggle-row]");
  if (!button) return;
  const open = button.getAttribute("aria-expanded") !== "true";
  button.setAttribute("aria-expanded", String(open));
  document.getElementById(button.getAttribute("aria-controls")).hidden = !open;
});
