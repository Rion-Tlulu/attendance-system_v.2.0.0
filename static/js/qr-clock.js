/*
 * C04 QR 打刻（要件定義書 23・24章）
 *
 * 画像とカメラの解析はこのブラウザー内だけで行い、サーバーには QR の値だけを POST で送る。
 * 値は保存領域・URL・ログに書かない。保存されたログイン情報は読まない。
 * 打刻の可否・種別・時刻はすべてサーバーが決める。
 */
window.appPage.onLoad((signal) => {
  "use strict";

  const root = document.querySelector("[data-qr-clock]");
  if (!root) return;

  const TOKEN = /^ATTID1\.[A-Za-z0-9_-]{43}$/;
  const MAX_BYTES = 5 * 1024 * 1024;
  const one = (selector) => root.querySelector(selector);
  const views = [...root.querySelectorAll("[data-view]")];
  const fileInput = one("[data-file-input]");
  const pickButton = one("[data-pick-image]");
  const cameraButton = one("[data-start-camera]");
  const video = one("[data-video]");
  const scanGuide = one("[data-scan-guide]");
  const announce = one("[data-announce]");
  const errorBox = one("[data-error]");
  const extendButton = one("[data-extend]");
  const confirmButton = one("[data-confirm]");
  const cancelButton = one("[data-cancel]");
  const remaining = one("[data-remaining]");
  const resultBox = one("[data-result-box]");
  const resultActions = one("[data-result-actions]");
  const nextButton = one("[data-next]");
  const loginLink = one("[data-login]");

  // 画面を切り替えるたびに増やし、古い通信やカメラの結果を捨てる。
  let generation = 0;
  let origin = pickButton;
  let operationId = null;
  let candidate = false;
  let stream = null;
  let scanTimer = null;
  let countdown = null;
  let deadline = 0;
  let warned = false;
  let library = null;

  function uuid() {
    if (crypto.randomUUID) return crypto.randomUUID();
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = [...bytes].map((value) => value.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }

  const csrfToken = () => (
    /(?:^|;\s*)csrftoken=([A-Za-z0-9]+)/.exec(document.cookie)?.[1]
    || one('input[name="csrfmiddlewaretoken"]').value
  );

  async function post(url, data = {}, options = {}) {
    const response = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-CSRFToken": csrfToken(), Accept: "application/json" },
      body: new URLSearchParams(data),
      ...options,
    });
    return response.json();
  }

  const send = (action, data = {}, options = {}) => post(
    `${root.dataset.actionBase}${action}/`,
    { operation_id: operationId, request_id: uuid(), ...data },
    options,
  );

  function show(name) {
    views.forEach((view) => { view.hidden = view.dataset.view !== name; });
    scanGuide.hidden = name !== "scan";
    root.dataset.state = name;
    errorBox.hidden = true;
  }

  function showError(message) {
    errorBox.querySelector("p").textContent = message;
    errorBox.hidden = false;
    errorBox.focus();
  }

  function stopCamera() {
    window.clearTimeout(scanTimer);
    stream?.getTracks().forEach((track) => track.stop());
    stream = null;
    video.srcObject = null;
  }

  function stopCountdown() {
    window.clearInterval(countdown);
    countdown = null;
  }

  // 開始画面へ戻る。中止した場合は、起点のボタンへフォーカスを戻す。
  function reset(message = "") {
    generation += 1;
    stopCamera();
    stopCountdown();
    candidate = false;
    operationId = null;
    fileInput.value = "";
    show("start");
    announce.textContent = message;
    origin.focus();
  }

  const icon = (name) => {
    const node = document.createElement("i");
    node.className = `fa-solid ${name}`;
    node.setAttribute("aria-hidden", "true");
    return node;
  };

  function showResult(body) {
    generation += 1;
    stopCamera();
    stopCountdown();
    candidate = false;
    operationId = null;
    fileInput.value = "";
    const kind = ["recorded", "break", "unknown"].includes(body.result) ? body.result : "rejected";
    resultBox.dataset.kind = kind;
    const title = one("[data-result-title]");
    const marks = { recorded: "fa-circle-check", break: "fa-mug-hot", unknown: "fa-circle-question", rejected: "fa-circle-exclamation" };
    // 見出しもメッセージも、文の区切りで折り返せるように分ける。
    const toSpans = (text) => (text.match(/[^。]+。?/g) || []).map((sentence) => {
      const part = document.createElement("span");
      part.textContent = sentence;
      return part;
    });
    const heading = document.createElement("span");
    heading.append(...toSpans(body.title || "打刻は記録されていません"));
    title.replaceChildren(icon(marks[kind]), heading);
    const time = one("[data-result-time]");
    time.hidden = !body.time;
    time.querySelector("strong").textContent = body.time || "";
    const message = one("[data-result-message]");
    // 文ごとに改行して読みやすくする。
    const sentences = toSpans(body.message || "");
    message.replaceChildren(...sentences);
    message.hidden = !sentences.length;
    // 休憩中は通常ログインを先に示す。記録できたか不明なときは再読取させない。
    nextButton.hidden = kind === "unknown";
    nextButton.classList.toggle("btn--outline", kind === "break");
    loginLink.classList.toggle("btn--outline", kind !== "break" && kind !== "unknown");
    if (kind === "break") resultActions.prepend(loginLink);
    else resultActions.prepend(nextButton);
    show("result");
    resultBox.setAttribute("aria-label", [body.title, body.time && `${body.time} 日本時間`, body.message]
      .filter(Boolean).map((text) => text.replace(/。$/, "")).join("。"));
    resultBox.focus();
  }

  const unknownResult = () => showResult({
    result: "unknown",
    title: "記録できたか確認できません",
    message: "もう一度読み取らず、通常ログインして打刻ホームの記録を確認してください。",
  });

  function updateRemaining() {
    const seconds = Math.max(0, Math.ceil((deadline - performance.now()) / 1000));
    remaining.textContent = seconds >= 60 ? `${Math.floor(seconds / 60)}分${seconds % 60}秒` : `${seconds}秒`;
    if (seconds <= 30 && seconds > 0 && !warned) {
      warned = true;
      announce.textContent = "確認の残り時間は30秒です。続ける場合は「延長する」を押してください。";
    }
    if (seconds === 0) {
      send("cancel").catch(() => {});
      showResult({
        result: "rejected", title: "確認の期限が切れました",
        message: "退勤は記録されていません。読み取りからやり直してください。",
      });
    }
  }

  function showConfirm(body) {
    stopCountdown();
    candidate = true;
    warned = false;
    deadline = performance.now() + body.seconds * 1000;
    one("[data-confirm-message]").textContent = body.message || "";
    [extendButton, confirmButton, cancelButton].forEach((button) => { button.disabled = false; });
    show("confirm");
    announce.textContent = "";
    one("#qr-confirm-title").focus();
    updateRemaining();
    countdown = window.setInterval(updateRemaining, 500);
  }

  function handle(body) {
    if (body.result === "confirm") showConfirm(body);
    else if (body.result === "cancelled") reset("中止しました。打刻は記録されていません。");
    else showResult(body);
  }

  // 読み取った値を送る。送信後に応答がなければ「不明」とし、読み直させない。
  async function submit(token) {
    const current = generation;
    show("busy");
    try {
      const body = await send("read", { token });
      if (current === generation) handle(body);
    } catch (error) {
      if (current === generation) unknownResult();
    }
  }

  async function begin() {
    const current = generation;
    const body = await post(root.dataset.startUrl);
    if (!body.operation_id) {
      if (current === generation) showResult(body);
      return false;
    }
    if (current !== generation) return false;
    operationId = body.operation_id;
    return true;
  }

  function loadLibrary() {
    if (window.jsQR) return Promise.resolve();
    library ||= new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = root.dataset.libraryUrl;
      script.addEventListener("load", resolve, { once: true });
      script.addEventListener("error", () => { library = null; script.remove(); reject(new Error("library")); }, { once: true });
      document.head.append(script);
    });
    return library;
  }

  // ---------- 画像から読み取る ----------

  function findCodes(context, width, height) {
    const image = context.getImageData(0, 0, width, height);
    const first = window.jsQR(image.data, width, height, { inversionAttempts: "attemptBoth" });
    if (!first) return [];
    // 1つ目を塗りつぶして、ほかの QR がないかを確認する。
    const points = [
      first.location.topLeftCorner, first.location.topRightCorner,
      first.location.bottomLeftCorner, first.location.bottomRightCorner,
    ];
    const xs = points.map((point) => point.x);
    const ys = points.map((point) => point.y);
    const margin = (Math.max(...xs) - Math.min(...xs)) * 0.05;
    context.fillStyle = "#ffffff";
    context.fillRect(
      Math.min(...xs) - margin, Math.min(...ys) - margin,
      Math.max(...xs) - Math.min(...xs) + margin * 2, Math.max(...ys) - Math.min(...ys) + margin * 2,
    );
    const rest = context.getImageData(0, 0, width, height);
    const second = window.jsQR(rest.data, width, height, { inversionAttempts: "attemptBoth" });
    return second ? [first, second] : [first];
  }

  async function readFile(file) {
    if (file.type !== "image/png" || file.size > MAX_BYTES) {
      showError("5 MB以下のPNG画像を選んでください。");
      return;
    }
    const current = generation;
    let codes;
    try {
      await loadLibrary();
      const bitmap = await createImageBitmap(file);
      const scale = Math.min(1, 2000 / Math.max(bitmap.width, bitmap.height));
      const canvas = document.createElement("canvas");
      canvas.width = Math.max(1, Math.round(bitmap.width * scale));
      canvas.height = Math.max(1, Math.round(bitmap.height * scale));
      const context = canvas.getContext("2d", { willReadFrequently: true });
      context.fillStyle = "#ffffff";
      context.fillRect(0, 0, canvas.width, canvas.height);
      context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
      bitmap.close();
      codes = findCodes(context, canvas.width, canvas.height);
    } catch (error) {
      if (current === generation) {
        showError(error.message === "library"
          ? "読み取りの準備ができませんでした。接続を確認してやり直してください。"
          : "画像を開けませんでした。壊れていないPNG画像を選んでください。");
      }
      return;
    }
    if (current !== generation) return;
    if (!codes.length) showError("QRが見つかりません。社員証の画像を選び直してください。");
    else if (codes.length > 1) showError("画像にQRが複数あります。社員証の画像を1枚だけ選んでください。");
    else if (!TOKEN.test(codes[0].data)) showError("社員証のQRではありません。社員証の画像を選び直してください。");
    else {
      show("busy");
      try {
        if (await begin()) await submit(codes[0].data);
      } catch (error) {
        show("start");
        showError("通信できませんでした。打刻は記録されていません。接続を確認してやり直してください。");
      }
    }
  }

  pickButton.addEventListener("click", () => {
    origin = pickButton;
    errorBox.hidden = true;
    fileInput.value = "";
    fileInput.click();
  }, { signal });

  fileInput.addEventListener("change", () => {
    const file = fileInput.files?.[0];
    if (file) readFile(file);
    fileInput.value = "";
  }, { signal });

  // ---------- カメラで読み取る ----------

  const scanner = document.createElement("canvas");

  function scanFrame(current) {
    if (current !== generation || !stream) return;
    if (video.readyState >= video.HAVE_CURRENT_DATA && video.videoWidth) {
      const scale = Math.min(1, 800 / video.videoWidth);
      scanner.width = Math.round(video.videoWidth * scale);
      scanner.height = Math.round(video.videoHeight * scale);
      const context = scanner.getContext("2d", { willReadFrequently: true });
      context.drawImage(video, 0, 0, scanner.width, scanner.height);
      const image = context.getImageData(0, 0, scanner.width, scanner.height);
      const code = window.jsQR(image.data, image.width, image.height, { inversionAttempts: "dontInvert" });
      if (code && TOKEN.test(code.data)) {
        stopCamera();
        submit(code.data);
        return;
      }
      if (code && code.data) announce.textContent = "社員証のQRではありません。社員証をかざしてください。";
    }
    scanTimer = window.setTimeout(() => scanFrame(current), 150);
  }

  cameraButton.addEventListener("click", async () => {
    origin = cameraButton;
    errorBox.hidden = true;
    if (!navigator.mediaDevices?.getUserMedia) {
      showError("このブラウザーではカメラを使えません。画像を選んで打刻するか、通常ログインを利用してください。");
      return;
    }
    generation += 1;
    const current = generation;
    cameraButton.disabled = true;
    try {
      await loadLibrary();
      const media = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: "environment" } }, audio: false,
      });
      if (current !== generation) {
        media.getTracks().forEach((track) => track.stop());
        return;
      }
      stream = media;
      show("scan");
      one("[data-stop-camera]").focus();
      video.srcObject = media;
      await video.play().catch(() => {});
      let started = false;
      try {
        started = await begin();
      } catch (error) {
        if (current !== generation) return;
        stopCamera();
        show("start");
        showError("通信できませんでした。打刻は記録されていません。接続を確認してやり直してください。");
        return;
      }
      if (started) scanFrame(generation);
    } catch (error) {
      if (current !== generation) return;
      stopCamera();
      show("start");
      showError(error.name === "NotAllowedError"
        ? "カメラの使用が許可されていません。画像を選んで打刻するか、通常ログインを利用してください。"
        : "カメラを開始できませんでした。画像を選んで打刻するか、通常ログインを利用してください。");
    } finally {
      cameraButton.disabled = false;
    }
  }, { signal });

  function stopScan() {
    if (operationId) send("cancel").catch(() => {});
    reset("読み取りを中止しました。打刻は記録されていません。");
  }

  one("[data-stop-camera]").addEventListener("click", stopScan, { signal });

  // ---------- 退勤の確認 ----------

  confirmButton.addEventListener("click", async () => {
    [extendButton, confirmButton, cancelButton].forEach((button) => { button.disabled = true; });
    stopCountdown();
    candidate = false;
    const current = generation;
    show("busy");
    try {
      const body = await send("confirm");
      if (current === generation) handle(body);
    } catch (error) {
      if (current === generation) unknownResult();
    }
  }, { signal });

  extendButton.addEventListener("click", async () => {
    extendButton.disabled = true;
    const current = generation;
    try {
      const body = await send("extend");
      if (current !== generation) return;
      handle(body);
      if (body.result === "confirm") announce.textContent = "確認の時間を延長しました。";
    } catch (error) {
      if (current !== generation) return;
      extendButton.disabled = false;
      announce.textContent = "延長できませんでした。もう一度お試しください。";
    }
  }, { signal });

  function cancelConfirm() {
    send("cancel").catch(() => {});
    reset("中止しました。打刻は記録されていません。");
  }

  cancelButton.addEventListener("click", cancelConfirm, { signal });
  nextButton.addEventListener("click", () => reset(), { signal });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (root.dataset.state === "confirm" && candidate) cancelConfirm();
    else if (root.dataset.state === "scan") stopScan();
  }, { signal });

  // 画面を離れたら、カメラを解放して確認候補を破棄する。
  window.addEventListener("pagehide", () => {
    if (operationId && (candidate || stream)) send("cancel", {}, { keepalive: true }).catch(() => {});
    stopCamera();
    stopCountdown();
  }, { signal });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) reset();
  }, { signal });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && stream) stopScan();
  }, { signal });

  signal.addEventListener("abort", () => { stopCamera(); stopCountdown(); }, { once: true });

  root.dataset.state = "start";
  pickButton.disabled = false;
  cameraButton.disabled = false;
});
