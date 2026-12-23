/*
 * E04 デジタル社員証（要件定義書 23章 F14）
 *
 * QR は「QRを表示」「社員証画像を保存」を押すたびにサーバーから取得し、権限と状態を確認する。
 * 画像はこのブラウザーで描き、サーバーには保存しない。QR の値は保存領域にもログにも書かない。
 */
window.appPage.onLoad((signal) => {
  const card = document.querySelector("[data-id-card]");
  const toggle = card?.querySelector("[data-qr-toggle]");
  const save = card?.querySelector("[data-card-save]");
  if (!card || !toggle || !save) return;

  const canvas = card.querySelector("[data-qr-canvas]");
  const placeholder = card.querySelector("[data-qr-hidden]");
  const label = toggle.querySelector("[data-qr-toggle-label]");
  const announce = card.querySelector("[data-card-announce]");
  const errorBox = card.querySelector("[data-card-error]");
  const FONT = '"Noto Sans JP", sans-serif';
  let shown = false;
  let generation = 0;

  const csrfToken = () => (
    /(?:^|;\s*)csrftoken=([A-Za-z0-9]+)/.exec(document.cookie)?.[1]
    || document.querySelector('input[name="csrfmiddlewaretoken"]')?.value
    || ""
  );

  async function fetchRows() {
    const response = await fetch(card.dataset.qrUrl, {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-CSRFToken": csrfToken(), Accept: "application/json" },
      signal,
    });
    const body = await response.json().catch(() => null);
    if (!response.ok || !body?.rows) {
      throw new Error(body?.detail || "QRを表示できませんでした。画面を開き直してください。");
    }
    return body.rows;
  }

  function drawModules(context, rows, left, top, size) {
    context.fillStyle = "#ffffff";
    context.fillRect(left, top, rows.length * size, rows.length * size);
    context.fillStyle = "#000000";
    rows.forEach((row, y) => {
      [...row].forEach((cell, x) => {
        if (cell === "1") context.fillRect(left + x * size, top + y * size, size, size);
      });
    });
  }

  function setShown(value) {
    shown = value;
    canvas.hidden = !value;
    placeholder.hidden = value;
    if (!value) {
      canvas.width = 0;
      canvas.height = 0;
    }
    label.textContent = value ? "QRを隠す" : "QRを表示";
    toggle.setAttribute("aria-pressed", value ? "true" : "false");
    toggle.classList.toggle("btn--outline", value);
    save.classList.toggle("btn--outline", !value);
  }

  function showError(error) {
    if (error.name === "AbortError") return;
    errorBox.textContent = error instanceof TypeError
      ? "通信できませんでした。接続を確認してから、もう一度お試しください。"
      : error.message;
    errorBox.hidden = false;
  }

  toggle.addEventListener("click", async () => {
    errorBox.hidden = true;
    const current = ++generation;
    if (shown) {
      setShown(false);
      announce.textContent = "QRを隠しました。";
      return;
    }
    toggle.disabled = true;
    try {
      const rows = await fetchRows();
      if (current !== generation) return;
      // 整数倍で描き、拡大縮小によるにじみを避ける。
      const size = 8;
      canvas.width = rows.length * size;
      canvas.height = rows.length * size;
      drawModules(canvas.getContext("2d"), rows, 0, 0, size);
      setShown(true);
      announce.textContent = "QRを表示しました。";
    } catch (error) {
      showError(error);
    } finally {
      toggle.disabled = false;
    }
  }, { signal });

  function fitText(context, text, weight, size, maxWidth) {
    let current = size;
    do {
      context.font = `${weight} ${current}px ${FONT}`;
      current -= 2;
    } while (context.measureText(text).width > maxWidth && current > 18);
  }

  async function buildImage(rows) {
    const { name, department, number, status, expires } = card.dataset;
    const meta = `${department || "部署未設定"}　社員番号 ${number}`;
    const sample = `${name}${meta}状態${status}有効期限${expires}勤怠管理システム デジタル社員証共有しないでください`;
    if (document.fonts?.load) {
      await Promise.all([
        document.fonts.load(`700 32px ${FONT}`, sample),
        document.fonts.load(`400 32px ${FONT}`, sample),
      ]).catch(() => {});
    }
    const image = document.createElement("canvas");
    image.width = 720;
    image.height = 1120;
    const context = image.getContext("2d");
    context.fillStyle = "#ffffff";
    context.fillRect(0, 0, 720, 1120);
    context.fillStyle = "#dcf2dc";
    context.fillRect(0, 0, 720, 40);

    context.textAlign = "left";
    context.textBaseline = "middle";
    context.fillStyle = "#111111";
    fitText(context, name, 700, 68, 624);
    context.fillText(name, 48, 210);
    fitText(context, meta, 700, 34, 624);
    context.fillText(meta, 48, 286);

    context.fillStyle = "#cccccc";
    context.fillRect(48, 328, 624, 2);
    context.fillStyle = "#111111";
    context.font = `700 34px ${FONT}`;
    context.fillText(`状態　${status}`, 48, 378);
    fitText(context, `有効期限　${expires}`, 400, 32, 624);
    context.fillText(`有効期限　${expires}`, 48, 432);
    context.fillStyle = "#cccccc";
    context.fillRect(48, 470, 624, 2);

    const size = Math.floor(520 / rows.length);
    const width = size * rows.length;
    drawModules(context, rows, (720 - width) / 2, 500, size);

    context.textAlign = "center";
    context.fillStyle = "#111111";
    context.font = `700 28px ${FONT}`;
    context.fillText("勤怠管理システム　デジタル社員証", 360, 1050);
    context.font = `400 24px ${FONT}`;
    context.fillText("共有しないでください", 360, 1090);
    return new Promise((resolve, reject) => {
      image.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("画像を作成できませんでした。"))), "image/png");
    });
  }

  save.addEventListener("click", async () => {
    errorBox.hidden = true;
    save.disabled = true;
    try {
      const blob = await buildImage(await fetchRows());
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = card.dataset.fileName || "digital-id-card.png";
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      announce.textContent = "社員証画像を保存しました。";
    } catch (error) {
      showError(error);
    } finally {
      save.disabled = false;
    }
  }, { signal });

  // 画面を離れるときは QR を消す（「戻る」で復元されても表示しない）。
  const clear = () => { generation += 1; if (shown) setShown(false); };
  window.addEventListener("pagehide", clear, { signal });
  signal.addEventListener("abort", clear, { once: true });

  toggle.disabled = false;
  save.disabled = false;
});
