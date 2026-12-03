/*
 * C04 QRコード打刻・C05 結果（要件定義書 v2.0.0 の22章）
 *
 * - カメラ画像はこの端末の中だけで読み取る。保存も送信もしない。
 * - 読み取ったら送信をロックし、同じ画面から2回送らない。
 * - 出勤・退勤の判定、時刻、保存はすべてサーバーが行う。
 * - 読み取り・取消・離脱・期限切れでカメラを止める。
 */
(() => {
  "use strict";

  const root = document.querySelector("[data-qr-scan]");
  if (!root) return;

  const find = (name) => root.querySelector(`[data-qr-${name}]`);
  const video = find("video");
  const status = find("status");
  const RESULT_MS = 10000;
  const OPERATION_MS = 5 * 60 * 1000 - 5000;
  const SCAN_INTERVAL_MS = 150;
  const SEND_TIMEOUT_MS = 25000;
  const MAX_WIDTH = 640;
  const CODE = /^KQ1\.[A-Za-z0-9_-]{43}$/;

  const canvas = document.createElement("canvas");
  const context = canvas.getContext("2d", { willReadFrequently: true });
  let stream = null;
  let scanTimer = 0;
  let expiryTimer = 0;
  let returnTimer = 0;
  let finished = false;
  let wrongCodeShown = false;

  const setStatus = (text) => {
    if (status.textContent !== text) status.textContent = text;
  };

  function stopCamera() {
    window.clearTimeout(scanTimer);
    window.clearTimeout(expiryTimer);
    if (stream) stream.getTracks().forEach((track) => track.stop());
    stream = null;
    video.srcObject = null;
  }

  function showNotice(title, text, { retry = false, keepView = false } = {}) {
    finished = true;
    stopCamera();
    find("view").hidden = !keepView;
    setStatus("");
    find("notice-title").textContent = title;
    find("notice-text").textContent = text;
    find("retry").hidden = !retry;
    const notice = find("notice");
    notice.hidden = false;
    notice.focus();
  }

  function showResult(data) {
    root.querySelector('[data-qr-panel="scan"]').remove();
    const panel = root.querySelector('[data-qr-panel="result"]');
    panel.hidden = false;
    const title = find("result-title");
    root.setAttribute("aria-label", "QRコード打刻結果");
    root.removeAttribute("aria-labelledby");
    document.title = "QRコード打刻結果 | 勤怠管理";
    title.focus();
    find("result-message").textContent = `${data.kind}を記録しました`;
    const time = find("result-time");
    time.dateTime = data.datetime;
    time.textContent = data.time;
    find("result-number").textContent = data.employee_number;
    find("result-name").textContent = data.employee_name;
    find("result-greeting").textContent = data.greeting;
    returnTimer = window.setTimeout(() => {
      window.location.replace(root.dataset.loginUrl);
    }, RESULT_MS);
  }

  async function send(code) {
    finished = true;
    stopCamera();
    setStatus("送信しています");
    const body = new FormData();
    body.append("csrfmiddlewaretoken", root.querySelector('input[name="csrfmiddlewaretoken"]').value);
    body.append("operation_id", root.dataset.operationId);
    body.append("code", code);
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), SEND_TIMEOUT_MS);
    try {
      const response = await fetch(root.dataset.punchUrl, {
        method: "POST",
        body,
        credentials: "same-origin",
        headers: { Accept: "application/json" },
        signal: controller.signal,
      });
      const isJson = (response.headers.get("Content-Type") || "").includes("application/json");
      if (response.status === 403 && !isJson) {
        showNotice("この画面は古くなっています", "打刻は記録していません。もう一度、QRコード打刻を開いてください。", { retry: true });
        return;
      }
      if (!isJson) throw new Error("response");
      const data = await response.json();
      if (data.ok) showResult(data);
      else if (response.status >= 500) showNotice("結果を確認できません", data.message);
      else showNotice("打刻していません", data.message, { retry: true });
    } catch (error) {
      // 保存されたかどうか分からないため、成功とも失敗とも表示せず、再読み取りもさせない。
      showNotice(
        "結果を確認できません",
        "通信が切れたため、打刻の結果を確認できませんでした。もう一度読み取らず、通常ログインで「最後の記録」を確認してください。",
      );
    } finally {
      window.clearTimeout(timeout);
    }
  }

  function scan() {
    if (finished) return;
    if (video.readyState >= video.HAVE_CURRENT_DATA && video.videoWidth) {
      const scale = Math.min(1, MAX_WIDTH / video.videoWidth);
      canvas.width = Math.round(video.videoWidth * scale);
      canvas.height = Math.round(video.videoHeight * scale);
      context.drawImage(video, 0, 0, canvas.width, canvas.height);
      const image = context.getImageData(0, 0, canvas.width, canvas.height);
      const found = window.jsQR(image.data, image.width, image.height, { inversionAttempts: "dontInvert" });
      if (found && CODE.test(found.data)) {
        send(found.data);
        return;
      }
      if (found && found.data && !wrongCodeShown) {
        wrongCodeShown = true;
        setStatus("社員証のQRコードではありません。社員証をかざしてください");
      }
    }
    scanTimer = window.setTimeout(scan, SCAN_INTERVAL_MS);
  }

  function showCameraError(error) {
    const name = error && error.name;
    if (name === "NotAllowedError" || name === "SecurityError") {
      showNotice(
        "カメラの利用が許可されていません",
        "ブラウザーの設定でカメラの利用を許可してから、もう一度開いてください。許可できない場合は、通常ログインで打刻してください。",
        { retry: true, keepView: true },
      );
    } else if (name === "NotFoundError" || name === "OverconstrainedError") {
      showNotice("カメラが見つかりません", "この端末で使えるカメラがありません。通常ログインで打刻してください。", { retry: true });
    } else {
      showNotice("カメラを開始できません", "ほかのアプリがカメラを使っていないか確認してください。使えない場合は、通常ログインで打刻してください。", { retry: true });
    }
  }

  async function start() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || !window.jsQR) {
      showNotice("カメラを利用できません", "このブラウザーではQRコードを読み取れません。通常ログインで打刻してください。");
      return;
    }
    try {
      const opened = await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { width: { ideal: 1280 }, height: { ideal: 720 } },
      });
      if (finished) {
        opened.getTracks().forEach((track) => track.stop());
        return;
      }
      stream = opened;
      video.srcObject = stream;
      await video.play();
    } catch (error) {
      if (!finished) showCameraError(error);
      return;
    }
    setStatus("読み取り待ち");
    root.classList.add("qr-scan--ready");
    scan();
  }

  expiryTimer = window.setTimeout(() => {
    if (!finished) showNotice("読み取りの有効期限が切れました", "打刻する場合は、もう一度開いてください。", { retry: true });
  }, OPERATION_MS);

  // 離れるときはカメラを止め、前の人の結果と操作IDを画面に残さない。
  window.addEventListener("pagehide", () => {
    finished = true;
    stopCamera();
    window.clearTimeout(returnTimer);
    root.remove();
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) window.location.reload();
  });

  start();
})();
