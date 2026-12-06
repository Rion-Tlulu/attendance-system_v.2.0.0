/*
 * C01 ログイン（要件定義書 11・15章）
 *
 * 「ログイン情報を保存する」の保存と入力はサーバー側で行う（accounts/saved_login.py）。
 * このファイルは認証情報を保存しない（localStorage・sessionStorage・Cookie のどれにも書かない）。
 *
 * 1. ログインボタンが押されたら、フォームの内容を fetch で送る。
 * 2. 認証に成功した場合は、サーバーが返した移動先へ移動する。
 * 3. 認証に失敗した場合は、画面を移動せずに理由を表示する。
 *    一時制限（ロック）中はサーバーが返す案内をそのまま表示する（U07）。
 *
 * - 自動ログインはしない。ログインボタンを押すまで認証しない。
 * - JavaScript が使えない場合はフォームの通常送信でログインできる。
 * - 社員番号は半角数字だけにする。全角数字は半角に直し、それ以外の文字は入力時に取り除く
 *   （日本語入力の変換中は触らず、確定してから直す）。サーバー側でも同じ条件で確認する。
 */
(() => {
  "use strict";

  const toHalfWidthDigits = (value) => value
    .replace(/[０-９]/g, (digit) => String.fromCharCode(digit.charCodeAt(0) - 0xFEE0))
    .replace(/[^0-9]/g, "");
  document.querySelectorAll("input[data-digits-only]").forEach((input) => {
    const normalize = () => {
      const cleaned = toHalfWidthDigits(input.value);
      if (cleaned !== input.value) input.value = cleaned;
    };
    input.addEventListener("input", (event) => { if (!event.isComposing) normalize(); });
    input.addEventListener("compositionend", normalize);
    normalize();
  });

  // 04章：打刻後の結果（種別と時刻）を読み上げでも伝える。
  // 表示済みのライブ領域の文字を入れ直し、支援技術に変更として通知させる。
  const clockResult = document.querySelector("[data-clock-result] span");
  if (clockResult) {
    const text = clockResult.textContent;
    clockResult.textContent = "";
    const announce = window.setTimeout(() => { clockResult.textContent = text; }, 300);
    window.addEventListener("pagehide", () => {
      window.clearTimeout(announce);
      clockResult.closest("[data-clock-result]").remove();
    }, { once: true });
  }

  const form = document.querySelector("[data-login-form]");
  if (!form || typeof window.fetch !== "function") return;

  const errorBox = document.getElementById("login-form-errors");
  const errorList = errorBox ? errorBox.querySelector("[data-login-error-list]") : null;
  const submitButton = form.querySelector('button[type="submit"]');
  const COMMON_ERROR = "社員番号またはパスワードを確認してください。";
  const NETWORK_ERROR = "通信できませんでした。接続を確認してから、もう一度ログインしてください。";
  const UNEXPECTED_ERROR = "ログインを処理できませんでした。画面を再読み込みしてから、もう一度ログインしてください。";
  // アイコンを含む元の表示（テンプレートに書いた固定の HTML）を保存し、送信後に戻す。
  const originalLabel = submitButton ? submitButton.innerHTML : "";

  let submitting = false;

  const setBusy = (busy) => {
    submitting = busy;
    if (!submitButton) return;
    submitButton.disabled = busy;
    if (busy) {
      submitButton.textContent = "ログイン中…";
    } else {
      submitButton.innerHTML = originalLabel;
    }
  };

  const showErrors = (messages) => {
    if (!errorBox || !errorList) return;
    errorList.replaceChildren(...messages.map((text) => {
      const paragraph = document.createElement("p");
      paragraph.textContent = text;
      return paragraph;
    }));
    errorBox.hidden = false;
    errorBox.focus();
  };

  const sameOrigin = (url) => {
    try {
      return new URL(url, window.location.href).origin === window.location.origin;
    } catch (error) {
      return false;
    }
  };

  // フォームの内容を送り、応答と JSON（JSON でない場合は null）を返す。通信できない場合は null。
  const sendLogin = async () => {
    try {
      const response = await fetch(form.getAttribute("action") || window.location.href, {
        method: "POST",
        body: new FormData(form),
        credentials: "same-origin",
        headers: {
          "Accept": "application/json",
          "X-Login-Mode": "fetch",
        },
      });
      const contentType = response.headers.get("Content-Type") || "";
      const data = contentType.includes("application/json") ? await response.json() : null;
      return { response, data };
    } catch (error) {
      return null;
    }
  };

  // 失敗したときに表示する文。サーバーの案内（認証失敗・ロック中）を優先する。
  const failureMessages = (result) => {
    if (!result) return [NETWORK_ERROR];
    const { response, data } = result;
    if (data && Array.isArray(data.errors) && data.errors.length) return data.errors;
    // 入力の誤り（400）以外で JSON でない応答は、画面の有効期限切れ（CSRF）やサーバーの不具合。
    return response.status === 400 ? [COMMON_ERROR] : [UNEXPECTED_ERROR];
  };

  // 戻る操作でページが復元された場合に、送信中の状態を残さない。
  window.addEventListener("pageshow", () => { setBusy(false); });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (submitting) return;
    setBusy(true);

    const result = await sendLogin();
    const data = result ? result.data : null;

    if (data && data.ok && typeof data.redirect === "string" && sameOrigin(data.redirect)) {
      window.location.assign(data.redirect);
      return;
    }

    // 認証情報は再表示しない。チェックの状態はそのまま残す。
    if (form.elements.password) form.elements.password.value = "";
    setBusy(false);
    showErrors(failureMessages(result));
  });
})();
