/*
 * C04 QR コード打刻（要件定義書 22章 F14-01・F14-02）
 *
 * - カメラ映像を jsQR（static/vendor/jsqr）で読み取る。映像・画像は保存も送信もしない。
 * - 状態（準備中・読み取り待ち・送信中・許可拒否・機器なし・読み取り失敗）を文字と読み上げで示す。
 * - 読み取った直後に送信をロックし、同じ画面から再送しない。失敗時はサーバーが発行した
 *   新しい操作 ID でだけ読み取り直せる。通信が切れて結果が分からない場合は再読取を止める。
 * - 成功・取消・画面の離脱でカメラを止める。
 */
(function () {
  "use strict";

  var root = document.querySelector("[data-qr-scan]");
  if (!root) {
    return;
  }

  var form = root.querySelector("[data-qr-form]");
  var operationInput = root.querySelector("[data-qr-operation]");
  var manualInput = root.querySelector("[data-qr-input]");
  var cameraBox = root.querySelector("[data-qr-camera]");
  var video = root.querySelector("[data-qr-video]");
  var statusBox = root.querySelector("[data-qr-status]");
  var statusText = root.querySelector("[data-qr-status-text]");
  var alertBox = root.querySelector("[data-qr-alert]");
  var alertTitle = root.querySelector("[data-qr-alert-title]");
  var alertText = root.querySelector("[data-qr-alert-text]");
  var retryButton = root.querySelector("[data-qr-retry]");
  var backButton = root.querySelector("[data-qr-back]");
  var lead = root.querySelector("[data-qr-lead]");
  var guide = root.querySelector("[data-qr-guide]");

  var VALUE_PATTERN = /^KQR1-[A-Za-z0-9_-]{32,64}$/;
  var SCAN_INTERVAL = 150;
  var canvas = document.createElement("canvas");
  var context = canvas.getContext("2d", { willReadFrequently: true });
  var stream = null;
  var timer = null;
  var locked = false;
  var finished = false;

  function setStatus(state, text) {
    statusBox.hidden = false;
    statusBox.className = "qr-scan__status qr-scan__status--" + state;
    statusText.textContent = text;
  }

  function showAlert(title, text) {
    alertTitle.textContent = title;
    alertText.textContent = text;
    alertBox.hidden = false;
  }

  function hideAlert() {
    alertBox.hidden = true;
    alertTitle.textContent = "";
    alertText.textContent = "";
  }

  function emphasizeBack() {
    // カメラが使えない場合は「通常ログインへ戻る」を主な操作として示す。
    backButton.classList.remove("btn-outline-primary");
    backButton.classList.add("btn-primary");
  }

  function clearCanvas() {
    context.clearRect(0, 0, canvas.width, canvas.height);
    canvas.width = 0;
    canvas.height = 0;
  }

  function stopCamera() {
    if (timer) {
      window.clearTimeout(timer);
      timer = null;
    }
    if (stream) {
      stream.getTracks().forEach(function (track) {
        track.stop();
      });
      stream = null;
    }
    video.pause();
    video.srcObject = null;
    clearCanvas();
  }

  function cameraUnavailable(state, statusLabel, title, text) {
    stopCamera();
    cameraBox.hidden = true;
    setStatus(state, statusLabel);
    showAlert(title, text);
    if (lead) {
      lead.hidden = true;
    }
    emphasizeBack();
  }

  function scanFrame() {
    timer = null;
    if (locked || !stream) {
      return;
    }
    if (video.readyState >= 2 && video.videoWidth > 0) {
      // 読み取りに必要な大きさまで縮小して処理を軽くする。
      var scale = Math.min(1, 640 / video.videoWidth);
      var width = Math.round(video.videoWidth * scale);
      var height = Math.round(video.videoHeight * scale);
      if (canvas.width !== width || canvas.height !== height) {
        canvas.width = width;
        canvas.height = height;
      }
      context.drawImage(video, 0, 0, width, height);
      var image = context.getImageData(0, 0, width, height);
      var code = window.jsQR(image.data, width, height, { inversionAttempts: "dontInvert" });
      if (code && code.data) {
        send(code.data);
        return;
      }
    }
    timer = window.setTimeout(scanFrame, SCAN_INTERVAL);
  }

  function startCamera() {
    if (locked || finished || stream) {
      return;
    }
    hideAlert();
    retryButton.hidden = true;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      cameraUnavailable("nodevice", "カメラを使えません", "このブラウザーではカメラを使えません",
        "カメラが使えない場合は、通常ログインで打刻できます。USB リーダーがあれば下の「USB リーダーで読み取る」も使えます。");
      return;
    }
    if (typeof window.jsQR !== "function") {
      cameraUnavailable("failed", "読み取り失敗", "読み取りの準備ができませんでした",
        "画面を開き直すか、通常ログインで打刻してください。");
      return;
    }
    cameraBox.hidden = false;
    setStatus("preparing", "準備中");
    navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" }, audio: false })
      .then(function (mediaStream) {
        if (locked || finished || document.hidden) {
          mediaStream.getTracks().forEach(function (track) {
            track.stop();
          });
          return;
        }
        stream = mediaStream;
        video.srcObject = mediaStream;
        return video.play().then(function () {
          setStatus("waiting", "読み取り待ち");
          scanFrame();
        });
      })
      .catch(function (error) {
        var name = error && error.name;
        if (name === "NotAllowedError" || name === "SecurityError") {
          cameraUnavailable("denied", "カメラの利用が許可されていません", "カメラの利用が許可されていません",
            "ブラウザーでカメラの利用を許可してから、ログイン画面で QR コード打刻を開き直してください。カメラが使えない場合は、通常ログインで打刻できます。");
        } else if (name === "NotFoundError" || name === "OverconstrainedError" || name === "NotReadableError") {
          cameraUnavailable("nodevice", "カメラが見つかりません", "カメラが見つからないか、使用中です",
            "カメラの接続を確認してください。カメラが使えない場合は、通常ログインで打刻できます。");
        } else {
          cameraUnavailable("failed", "読み取り失敗", "カメラを起動できませんでした",
            "画面を開き直すか、通常ログインで打刻してください。");
        }
      });
  }

  function finish(state, label, title, text) {
    finished = true;
    operationInput.value = "";
    cameraBox.hidden = true;
    setStatus(state, label);
    showAlert(title, text);
    retryButton.hidden = true;
    emphasizeBack();
  }

  function send(value) {
    if (locked || finished) {
      return;
    }
    // 読み取った直後にロックし、カメラを止める（同じ画面から再送しない）。
    locked = true;
    stopCamera();
    manualInput.value = "";
    hideAlert();
    setStatus("sending", "送信中");

    var body = new FormData(form);
    body.set("qr_value", value);
    value = "";

    fetch(form.action, {
      method: "POST",
      body: body,
      credentials: "same-origin",
      cache: "no-store",
      headers: { "X-QR-Mode": "fetch", "Accept": "application/json" }
    }).then(function (response) {
      return response.json().catch(function () {
        return null;
      }).then(function (data) {
        return { response: response, data: data };
      });
    }).then(function (result) {
      var data = result.data;
      body = null;
      if (data && data.ok && data.redirect) {
        finished = true;
        window.location.replace(data.redirect);
        return;
      }
      if (!data || data.unknown || !data.operation_id) {
        finish("failed", "結果を確認できません", "記録されたか確認できません",
          (data && data.message) || "通常ログインし、打刻ホームの「最後の記録」で確認してください。");
        return;
      }
      operationInput.value = data.operation_id;
      locked = false;
      cameraBox.hidden = true;
      setStatus("failed", "読み取り失敗");
      showAlert("打刻できませんでした", data.message || "通常ログインで打刻してください。");
      retryButton.hidden = false;
      retryButton.focus();
    }).catch(function () {
      // 通信が切れた場合、保存されたかどうかは分からない。誤って成功と表示せず、再読取も止める。
      body = null;
      finish("failed", "結果を確認できません", "通信が切れたため、記録されたか確認できません",
        "再読み取りはせず、通常ログインして打刻ホームの「最後の記録」で確認してください。");
    });
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var value = manualInput.value.trim();
    if (!VALUE_PATTERN.test(value)) {
      manualInput.value = "";
      showAlert("読み取れませんでした", "QR 社員証をもう一度読み取ってください。");
      manualInput.focus();
      return;
    }
    send(value);
  });

  retryButton.addEventListener("click", function () {
    if (!operationInput.value) {
      return;
    }
    if (lead) {
      lead.hidden = false;
    }
    startCamera();
  });

  backButton.addEventListener("click", stopCamera);
  window.addEventListener("pagehide", stopCamera);
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      stopCamera();
    } else if (!locked && !finished && alertBox.hidden) {
      startCamera();
    }
  });

  if (guide) {
    guide.hidden = false;
  }
  if (!operationInput.value) {
    finish("failed", "読み取り失敗", "読み取りの準備ができませんでした", "ログイン画面から開き直してください。");
    return;
  }
  // サーバー側でエラーを表示した場合（JavaScript なしの送信後）は、利用者の操作を待つ。
  if (!alertBox.hidden) {
    retryButton.hidden = false;
    return;
  }
  startCamera();
})();
