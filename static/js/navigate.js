"use strict";

/*
 * 画面の移動：文書を読み直さず、本文とメニューだけを差し替える。
 *
 * 通常の移動はブラウザーが画面を作り直すため、環境によっては白い画面が一瞬見える。
 * ここではリンク・検索（GET）フォーム・戻る／進むで次の画面を取得し、準備ができた時点で
 * いまの画面と一度に入れ替える。取得中は前の画面を表示したままにする。
 *
 * - 対象はログイン後の画面どうしの移動だけ。打刻・申請などの送信（POST）、ログイン、
 *   ログアウトは、これまで通り文書を読み直す。
 * - 取得できない・ログイン画面へ移された・利用者が変わった場合などは、通常の移動に切り替える。
 * - 権限の確認は、差し替えの場合もサーバーが毎回行う（応答は no-store で、保存しない）。
 * - 差し替える範囲を base.html で増やした場合は、swap() にも追加する。
 */
(() => {
  const APP_PATHS = [
    "/employee/", "/management/", "/notifications/",
    "/accounts/overview/", "/accounts/guide/", "/accounts/password/change/",
  ];
  const PROGRESS_DELAY_MS = 200;

  const currentPath = () => window.location.pathname + window.location.search;
  const newKey = () => `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
  const scrollPositions = new Map();
  let renderedPath = currentPath();
  let renderedKey = null;
  let request = null;
  let progressTimer = 0;
  let progress = null;
  let announcer = null;

  function isAppUrl(url) {
    return url.origin === window.location.origin
      && APP_PATHS.some((path) => url.pathname.startsWith(path));
  }

  function setBusy(busy) {
    window.clearTimeout(progressTimer);
    document.getElementById("main-content")?.setAttribute("aria-busy", String(busy));
    if (!busy) {
      progress.hidden = true;
      return;
    }
    // すぐ表示できる場合は何も出さず、時間がかかるときだけ上端に進行中の線を出す。
    progressTimer = window.setTimeout(() => { progress.hidden = false; }, PROGRESS_DELAY_MS);
  }

  function cancel() {
    if (!request) return;
    request.abort();
    request = null;
    setBusy(false);
  }

  /*
   * 次の画面だけが使うスクリプト（グラフなど）は、差し替える前に読み込んでおく。
   * 本文内の script 要素は差し替えで消えるため、読み込み済みは別に記録する（二重登録を防ぐ）。
   */
  const scriptLoads = new Map();

  function loadScript(src) {
    if (!scriptLoads.has(src)) {
      scriptLoads.set(src, new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = src;
        script.async = false;
        script.addEventListener("load", resolve, { once: true });
        script.addEventListener("error", () => {
          script.remove();
          scriptLoads.delete(src);
          reject(new Error("script"));
        }, { once: true });
        document.body.append(script);
      }));
    }
    return scriptLoads.get(src);
  }

  function loadScripts(nextDocument) {
    return Promise.all([...nextDocument.querySelectorAll("script[src]")]
      .map((script) => loadScript(new URL(script.getAttribute("src"), window.location.origin).href)));
  }

  function replace(selector, nextDocument) {
    const current = document.querySelector(selector);
    const next = nextDocument.querySelector(selector);
    if (current && next) current.replaceWith(document.adoptNode(next));
  }

  /* ヘッダーと通知パネルは残し、画面ごとに変わる部分だけを入れ替える。 */
  function swap(nextDocument) {
    replace("main#main-content", nextDocument);
    replace(".side-navigation", nextDocument);
    replace(".topbar-identity", nextDocument);
    replace(".topbar-user", nextDocument);
    replace(".topbar-logout", nextDocument);

    // 管理権限の有無で「管理者画面へ／社員画面へ」の有無と移動先が変わる。
    const currentSwitch = document.querySelector(".topbar-switch");
    const nextSwitch = nextDocument.querySelector(".topbar-switch");
    if (currentSwitch && nextSwitch) currentSwitch.replaceWith(document.adoptNode(nextSwitch));
    else if (currentSwitch) currentSwitch.remove();
    else if (nextSwitch) document.querySelector(".topbar-user")?.after(document.adoptNode(nextSwitch));

    // 通知ボタンは開閉の処理が付いているため置き換えず、件数だけを更新する。
    ["[data-notification-unread-label]", ".app-notification-count"].forEach((selector) => {
      const current = document.querySelector(selector);
      const next = nextDocument.querySelector(selector);
      if (!current || !next) return;
      current.textContent = next.textContent;
      current.hidden = next.hidden;
    });
    const csrf = '#notification-read-all-form input[name="csrfmiddlewaretoken"]';
    const currentToken = document.querySelector(csrf);
    const nextToken = nextDocument.querySelector(csrf);
    if (currentToken && nextToken) currentToken.value = nextToken.value;

    document.title = nextDocument.title;
  }

  /* 利用者が変わった場合（別のタブでログインし直した等）は、画面全体を読み直す。 */
  function isSameLayoutAndUser(nextDocument) {
    const userId = (root) => root.querySelector(".topbar-user__id")?.textContent;
    return Boolean(nextDocument.querySelector("main#main-content.app-content"))
      && userId(nextDocument) === userId(document);
  }

  /*
   * 分析画面は、フォントとアイコンもこのPC内の素材だけで表示する（要件定義書 30章）。
   * 外部のフォントを読み込んだ画面から差し替えると、文字の追加で外部への通信が起き得るため、
   * 文書を読み直して読み込み元ごと切り替える。
   */
  function needsLocalAssets(nextDocument) {
    return nextDocument.documentElement.dataset.assets === "local"
      && document.documentElement.dataset.assets !== "local";
  }

  /* 文書を読み直したときと同じく、キーボードと読み上げの位置を画面の先頭へ戻し、画面名を伝える。 */
  function resetFocus() {
    document.body.tabIndex = -1;
    document.body.focus({ preventScroll: true });
    document.body.removeAttribute("tabindex");
    announcer.textContent = "";
    window.setTimeout(() => { announcer.textContent = document.title; }, 100);
  }

  async function navigate(url, { mode, scrollY = 0 }) {
    cancel();
    const controller = new AbortController();
    request = controller;
    // 通常の移動へ切り替える。戻る／進むでは、履歴を増やさない。
    const fullLoad = (target) => {
      if (mode === "pop") window.location.replace(target);
      else window.location.assign(target);
    };
    scrollPositions.set(renderedKey, window.scrollY);
    setBusy(true);

    let target = url;
    try {
      const response = await fetch(url, {
        credentials: "same-origin",
        cache: "no-store",
        headers: { Accept: "text/html" },
        signal: controller.signal,
      });
      if (response.redirected) {
        target = new URL(response.url);
        target.hash = url.hash;
      }
      const type = response.headers.get("Content-Type") || "";
      if (!response.ok || !type.includes("text/html") || response.headers.has("Content-Disposition")
          || !isAppUrl(target)) {
        fullLoad(target.href);
        return;
      }
      const nextDocument = new DOMParser().parseFromString(await response.text(), "text/html");
      if (!isSameLayoutAndUser(nextDocument) || needsLocalAssets(nextDocument)) {
        fullLoad(target.href);
        return;
      }
      // DOMParser では noscript の中身が通常の要素になるため、取り除いてから使う
      // （JavaScript が無効な場合だけのボタンを表示しない）。
      nextDocument.querySelectorAll("noscript").forEach((node) => node.remove());
      await loadScripts(nextDocument);
      if (controller.signal.aborted) return;

      // ここから先は途中で描画されないよう、待たずに続けて実行する。
      window.appPage.stop();
      document.dispatchEvent(new CustomEvent("app:close-menu"));
      document.dispatchEvent(new CustomEvent("app:close-panel"));
      swap(nextDocument);

      if (mode === "push" && target.href !== window.location.href) {
        window.history.pushState({ appKey: newKey() }, "", target.href);
      } else {
        const key = window.history.state?.appKey || newKey();
        window.history.replaceState({ appKey: key }, "", target.href);
      }
      renderedPath = currentPath();
      renderedKey = window.history.state.appKey;

      const anchor = target.hash ? document.getElementById(target.hash.slice(1)) : null;
      if (mode !== "pop") {
        window.scrollTo(0, 0);
        anchor?.scrollIntoView();
      }
      resetFocus();
      window.appPage.start();
      // 戻る／進むでは、グラフなどで高さが決まった後に元の位置へ戻す。
      if (mode === "pop") window.scrollTo(0, scrollY);
      request = null;
      setBusy(false);
    } catch (error) {
      if (controller.signal.aborted) return;
      console.warn("画面を差し替えられなかったため、通常の移動に切り替えます。", error);
      fullLoad(target.href);
    }
  }

  function onClick(event) {
    if (event.defaultPrevented || event.button !== 0
        || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const link = event.target.closest("a[href]");
    if (!link || link.hasAttribute("download") || (link.target && link.target !== "_self")) return;
    if (link.getAttribute("href").startsWith("#")) return;
    const url = new URL(link.href, window.location.href);
    // 同じ画面の中の移動は、ブラウザーに任せる。
    if (url.pathname + url.search === renderedPath && url.hash) return;
    if (!isAppUrl(url)) return;
    event.preventDefault();
    navigate(url, { mode: "push" });
  }

  function onSubmit(event) {
    if (event.defaultPrevented) return;
    const form = event.target;
    const submitter = event.submitter;
    const method = (submitter?.getAttribute("formmethod") || form.getAttribute("method") || "get").toLowerCase();
    if (method !== "get") {
      // 送信（POST）する場合は、取得中の画面で上書きしないようにする。
      cancel();
      return;
    }
    const targetName = submitter?.getAttribute("formtarget") || form.getAttribute("target");
    if (targetName && targetName !== "_self") return;
    const action = submitter?.getAttribute("formaction") || form.getAttribute("action") || window.location.href;
    const url = new URL(action, window.location.href);
    if (!isAppUrl(url)) return;
    event.preventDefault();
    url.search = new URLSearchParams(new FormData(form, submitter)).toString();
    url.hash = "";
    navigate(url, { mode: "push" });
  }

  function onPopState(event) {
    if (currentPath() === renderedPath) {
      // 同じ画面の中（ページ内リンク）の戻る／進む。
      cancel();
      scrollPositions.set(renderedKey, window.scrollY);
      renderedKey = event.state?.appKey ?? renderedKey;
      const anchor = window.location.hash ? document.getElementById(window.location.hash.slice(1)) : null;
      if (anchor) anchor.scrollIntoView();
      else window.scrollTo(0, scrollPositions.get(renderedKey) || 0);
      return;
    }
    navigate(new URL(window.location.href), {
      mode: "pop",
      scrollY: scrollPositions.get(event.state?.appKey) || 0,
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    // 対象はメニューのある画面だけ（ログイン画面・初回パスワード変更は通常の移動）。
    if (!document.querySelector(".app-frame")) return;
    [...document.scripts].filter((script) => script.src)
      .forEach((script) => scriptLoads.set(script.src, Promise.resolve()));

    progress = document.createElement("div");
    progress.className = "route-progress";
    progress.setAttribute("aria-hidden", "true");
    progress.hidden = true;
    announcer = document.createElement("p");
    announcer.className = "visually-hidden";
    announcer.setAttribute("role", "status");
    document.body.append(progress, announcer);

    renderedKey = window.history.state?.appKey || newKey();
    window.history.replaceState({ appKey: renderedKey }, "", window.location.href);
    window.history.scrollRestoration = "manual";
    // 再読み込みや外部の画面から戻る場合は、ブラウザーの位置の復元を使う。
    window.addEventListener("pagehide", () => {
      cancel();
      window.history.scrollRestoration = "auto";
    });
    window.addEventListener("pageshow", () => { window.history.scrollRestoration = "manual"; });

    // 各画面の処理（確認や二重送信防止）を先に実行できるよう、window で最後に受ける。
    window.addEventListener("click", onClick);
    window.addEventListener("submit", onSubmit);
    window.addEventListener("popstate", onPopState);
  });
})();
