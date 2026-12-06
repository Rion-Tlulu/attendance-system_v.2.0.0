"""static/css/app.css の第4部（Tailwind CSS のユーティリティ）を作り直す。

テンプレートや JavaScript で tw: で始まるクラスを追加・変更したら実行する。
スタイルシートは static/css/app.css の1ファイルだけで、このスクリプトは
「/* @generated-start */」から「/* @generated-end */」までだけを書き換える（それ以外は直接編集する）。
色・文字サイズなどの値は、同じファイルの第2部（:root の --tw-… 変数）から読み取る。

Node.js は不要。初回だけ、版を固定した Tailwind CSS の単体版 CLI（約110MB）を公式の配布元から取得し、
SHA-256 を照合して .local/tailwind/（Git 管理外）に保存する。

    python scripts/build_css.py            作り直す
    python scripts/build_css.py --check    作り直しが必要かを確認する（必要なら終了コード 1）
"""

import hashlib
import platform
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

VERSION = "4.3.5"
BASE_DIR = Path(__file__).resolve().parent.parent
STYLESHEET = BASE_DIR / "static" / "css" / "app.css"
START = "/* @generated-start */\n"
END = "/* @generated-end */\n"

# (OS, CPU) → (配布ファイル名, SHA-256)。値は公式リリースの sha256sums.txt による。
BINARIES = {
    ("Windows", "x64"): ("tailwindcss-windows-x64.exe", "2803583268c53f4713e89943e211081fddb186c0a4a7d07b5c342c6ae853ec95"),
    ("Darwin", "arm64"): ("tailwindcss-macos-arm64", "f3f4f5d1727e2b693b8f1c9a1492b5dd87008c86ea286bee1589cb458e6235fc"),
    ("Darwin", "x64"): ("tailwindcss-macos-x64", "a63702686a3ed048b3135d84a73be49ea9d47f880c9b20e54b3ef60934ad8cdf"),
    ("Linux", "arm64"): ("tailwindcss-linux-arm64", "ffcd0d21dbd7c605dc12743ff0c0b47debc963c86b399674084c1c8f2c96ecad"),
    ("Linux", "x64"): ("tailwindcss-linux-x64", "e47695cee3f0d90623a91f3939b08bdee610eb5ad99340adff9d4145b284d6cc"),
}

# 画面幅の区切り（app.css 冒頭の説明と同じ）。広い順に並べ、後の指定が優先されるようにする。
VARIANTS = """
@custom-variant laptop (@media (max-width: 1180px));
@custom-variant tablet (@media (max-width: 860px));
@custom-variant phone (@media (max-width: 768px));
@custom-variant phone-sm (@media (max-width: 400px));
"""


def tailwind_cli():
    cpu = "arm64" if platform.machine().lower() in {"arm64", "aarch64"} else "x64"
    if (platform.system(), cpu) not in BINARIES:
        sys.exit(f"この環境（{platform.system()} {cpu}）には対応していません。")
    name, expected = BINARIES[platform.system(), cpu]
    path = BASE_DIR / ".local" / "tailwind" / VERSION / name
    if not path.exists():
        url = f"https://github.com/tailwindlabs/tailwindcss/releases/download/v{VERSION}/{name}"
        print(f"Tailwind CSS {VERSION} を取得しています（初回のみ）…")
        with urllib.request.urlopen(url) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != expected:
            sys.exit("取得したファイルの SHA-256 が一致しないため、中止しました。")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o755)
    return path


def theme(css):
    """第2部の :root から、Tailwind の @theme を作る（--tw-color-x → --color-x）。"""
    part = css[css.index("第2部：デザインの値"):css.index("第3部：画面の部品")]
    values = re.findall(r"--tw-([\w-]+):\s*([^;]+);", part)
    lines = "".join(f"  --{name}: {value};\n" for name, value in values)
    return "@theme {\n  --*: initial;\n" + lines + "}\n"


def generate(css):
    source = (
        '@import "tailwindcss/theme.css" layer(theme) prefix(tw);\n'
        '@import "tailwindcss/utilities.css" layer(utilities) source(none);\n'
        f'@source "{(BASE_DIR / "templates").as_posix()}";\n'
        f'@source "{(BASE_DIR / "static" / "js").as_posix()}/*.js";\n'
        + theme(css) + VARIANTS
    )
    with tempfile.TemporaryDirectory() as folder:
        source_path = Path(folder) / "input.css"
        output_path = Path(folder) / "output.css"
        source_path.write_text(source, encoding="utf-8")
        subprocess.run(
            [str(tailwind_cli()), "-i", str(source_path), "-o", str(output_path), "--optimize"],
            cwd=BASE_DIR, check=True, capture_output=True,
        )
        output = output_path.read_text(encoding="utf-8")
    # 値は第2部の変数を使うため、Tailwind が出力する変数の定義（@layer theme）は省く。
    output = re.sub(r"^/\*!.*?\*/\n", "", output)
    output = re.sub(r"@layer theme \{.*?\n\}\n", "", output, count=1, flags=re.S)
    output = re.sub(r"@layer utilities \{\n(.*?)\n\}\n", lambda m: re.sub(r"^  ", "", m[1], flags=re.M) + "\n",
                    output, count=1, flags=re.S)
    return output.strip() + "\n"


def main():
    css = STYLESHEET.read_text(encoding="utf-8")
    if css.count(START) != 1 or css.count(END) != 1:
        sys.exit(f"{STYLESHEET} に {START.strip()} と {END.strip()} が1つずつ必要です。")
    head, rest = css.split(START)
    _, tail = rest.split(END)
    updated = head + START + generate(css) + END + tail
    if "--check" in sys.argv[1:]:
        if updated != css:
            sys.exit("static/css/app.css の第4部が古くなっています。python scripts/build_css.py を実行してください。")
        print("最新です。")
        return
    STYLESHEET.write_text(updated, encoding="utf-8", newline="\n")
    print("static/css/app.css の第4部を作り直しました。")


if __name__ == "__main__":
    main()
