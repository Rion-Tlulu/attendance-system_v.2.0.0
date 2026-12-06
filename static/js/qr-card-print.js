/* A08 社員証の印刷画面：「印刷する」でブラウザーの印刷を開く（CSP のためインラインに書かない）。 */
(function () {
  "use strict";
  var button = document.querySelector("[data-print-now]");
  if (button) {
    button.addEventListener("click", function () {
      window.print();
    });
  }
})();
