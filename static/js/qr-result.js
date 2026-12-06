/* C05 QR コード打刻結果：残り秒数を表示し、既定 10 秒後にログイン画面（C01）へ戻す。 */
(function () {
  "use strict";
  var root = document.querySelector("[data-qr-result]");
  if (!root) {
    return;
  }
  var url = root.getAttribute("data-return-url");
  var remaining = parseInt(root.getAttribute("data-return-seconds"), 10) || 10;
  var counter = root.querySelector("[data-qr-countdown]");
  var link = root.querySelector("[data-qr-return]");

  function leave() {
    // 履歴に結果画面を残さない（戻る操作で前の利用者の結果を表示しない）。
    window.location.replace(url);
  }

  link.addEventListener("click", function (event) {
    event.preventDefault();
    leave();
  });
  link.focus();

  var timer = window.setInterval(function () {
    remaining -= 1;
    if (remaining <= 0) {
      window.clearInterval(timer);
      leave();
      return;
    }
    counter.textContent = String(remaining);
  }, 1000);
})();
