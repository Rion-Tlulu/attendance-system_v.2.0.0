"""静的ファイル（CSS）とテンプレートの取り決めのテスト。

- 画面のスタイルは static/css/app.css の1ファイル（Bootstrap と Tailwind CSS を含む）。
- CSS では !important を使わない。優先させる指定は詳細度と記述順で調整する（app.css 冒頭の説明）。
- 動き（transition・animation）は「動きを減らす」設定の利用者に付けない（要件定義書 10章）。
"""

import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

CSS_DIR = Path(settings.BASE_DIR) / "static" / "css"
TEMPLATES_DIR = Path(settings.BASE_DIR) / "templates"


def _without_comments(css):
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _layout_declarations(css, properties):
    """CSS を上から順に読み、(@media の条件, セレクター, プロパティ, 値) を返す。"""
    at_rules = []
    for match in re.finditer(r"([^{}]*)\{|\}", css):
        if match.group(0) == "}":
            if at_rules:
                at_rules.pop()
            continue
        head = match.group(1).split(";")[-1].strip()
        if head.startswith("@"):
            at_rules.append(head)
            continue
        body = css[match.end():css.index("}", match.end())]
        media = " ".join(rule for rule in at_rules if rule.startswith("@media"))
        # 宣言の終わりの "}" で pop されないよう、開いた通常のルールも積んでおく。
        at_rules.append(head)
        for declaration in body.split(";"):
            if ":" not in declaration:
                continue
            prop, value = (part.strip() for part in declaration.split(":", 1))
            if prop in properties:
                for selector in re.split(r",(?![^()]*\))", head):
                    yield media, " ".join(selector.split()), prop, value


class StaticCssRulesTests(SimpleTestCase):
    def test_no_important_declarations(self):
        for path in CSS_DIR.glob("*.css"):
            with self.subTest(file=path.name):
                css = _without_comments(path.read_text(encoding="utf-8"))
                self.assertNotRegex(css, r"!\s*important", f"{path.name} に !important があります")

    def test_base_template_loads_single_stylesheet_that_exists(self):
        base = (TEMPLATES_DIR / "base.html").read_text(encoding="utf-8")
        referenced = re.findall(r"""\{%\s*static\s+['"](css/[^'"]+)['"]\s*%\}""", base)
        self.assertEqual(referenced, ["css/app.css"])
        self.assertTrue((CSS_DIR / "app.css").is_file())

    def test_app_css_contains_bootstrap_and_tailwind(self):
        css = (CSS_DIR / "app.css").read_text(encoding="utf-8")
        self.assertIn("Bootstrap", css)
        self.assertIn("tailwindcss", css)

    def test_every_template_stylesheet_reference_exists(self):
        for template in TEMPLATES_DIR.rglob("*.html"):
            for path in re.findall(r"""\{%\s*static\s+['"](css/[^'"]+)['"]\s*%\}""",
                                   template.read_text(encoding="utf-8")):
                with self.subTest(template=str(template.relative_to(TEMPLATES_DIR)), css=path):
                    self.assertTrue((Path(settings.BASE_DIR) / "static" / path).is_file())

    def test_template_comments_close_on_the_same_line(self):
        """{# #} は1行用のコメント。複数行にすると、中の文が画面にそのまま表示される。

        複数行のコメントは {% comment %}〜{% endcomment %} を使うか、1行ずつ {# #} で書く。
        """
        for template in TEMPLATES_DIR.rglob("*.html"):
            for number, line in enumerate(template.read_text(encoding="utf-8").splitlines(), start=1):
                if "{#" in line:
                    with self.subTest(template=str(template.relative_to(TEMPLATES_DIR)), line=number):
                        self.assertIn("#}", line[line.index("{#"):])

    def test_responsive_layout_is_not_cancelled_by_a_later_base_rule(self):
        """画面幅向けのレイアウト指定が、後ろに書いた無条件の指定に打ち消されていないこと。

        同じセレクターの指定は後に書いた方が勝つため、画面幅向け（@media の幅条件）より後ろに
        無条件の指定を書くと、スマートフォンでも PC 用の列の指定になって画面が崩れる。
        後ろで画面幅向けの指定を書き直している場合は問題ない。
        """
        css = _without_comments((CSS_DIR / "app.css").read_text(encoding="utf-8"))
        layout = ("grid-template-columns", "grid-template-areas", "flex-direction", "display")
        declarations = list(_layout_declarations(css, layout))
        self.assertGreater(len(declarations), 100)
        for index, (media, selector, prop, value) in enumerate(declarations):
            if "width" not in media:
                continue
            later = declarations[index + 1:]
            for position, (media2, selector2, prop2, value2) in enumerate(later):
                if media2 or (selector2, prop2) != (selector, prop) or value2 == value:
                    continue
                restated = any(
                    item[0] == media and item[1:3] == (selector, prop)
                    for item in later[position + 1:]
                )
                with self.subTest(media=media, selector=selector, property=prop):
                    self.assertTrue(restated, f"{selector} の {prop} が後ろの指定に打ち消されます")

    def test_page_scripts_load_after_app_js(self):
        """appPage を使う画面ごとのスクリプトは extra_js に置く（app.js より後に実行するため）。

        本文（content）内に書くと app.js より先に実行され、初期化が登録できずにエラーになる。
        """
        users = [
            path.name for path in (Path(settings.BASE_DIR) / "static" / "js").glob("*.js")
            if path.name != "app.js" and "appPage.onLoad" in path.read_text(encoding="utf-8")
        ]
        self.assertIn("employee-number.js", users)
        for template in TEMPLATES_DIR.rglob("*.html"):
            if template.name == "base.html":
                continue
            source = template.read_text(encoding="utf-8")
            for name in users:
                if f"js/{name}" not in source:
                    continue
                with self.subTest(template=str(template.relative_to(TEMPLATES_DIR)), script=name):
                    start = source.index("{% block extra_js %}")
                    end = source.index("{% endblock %}", start)
                    self.assertIn(f"js/{name}", source[start:end])

    def test_motion_is_declared_only_for_users_without_reduced_motion_preference(self):
        css = _without_comments((CSS_DIR / "app.css").read_text(encoding="utf-8"))
        for match in re.finditer(r"(?<![\w-])(transition|animation)\s*:\s*([^;}]+)", css):
            value = match.group(2).strip()
            if value == "none":
                continue  # 動きを止める指定（画面遷移の View Transitions など）は対象外
            opened = css.rfind("@media", 0, match.start())
            with self.subTest(declaration=match.group(0)[:60]):
                self.assertIn("prefers-reduced-motion: no-preference",
                              css[opened:css.find("{", opened)])
