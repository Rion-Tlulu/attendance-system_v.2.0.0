# 勤怠管理システム v2.0.0 のローカル環境ガイド

[プロジェクト概要に戻る](../README.md)

WindowsのGit Bashで操作します。初めて使う場合は「新規インストール」へ進んでください。デモには架空の社員情報と専用のパスワードを使用します。

## セットアップ済みの環境で起動する

すでにセットアップ済みの場合は、`manage.py` があるフォルダーで次のコマンドを実行します。既存の `.env`、DB、採番台帳はそのまま使用します。

```bash
source .venv/Scripts/activate
python manage.py check
python manage.py runserver 127.0.0.1:8000
```

[http://127.0.0.1:8000/](http://127.0.0.1:8000/) を開きます。停止は Ctrl+C です。開発サーバーはこのPCからの接続に限定し、外部に公開しないでください。

## スマートフォン・タブレットから使う

PCとスマートフォンを同じWi-Fiにつなぎ、PCで次のコマンドを実行します。表示されたアドレス（`https://192.168.x.x:8443/`）をスマートフォンで開きます。データはPCと同じDB・採番台帳・社員証の鍵を使います。

```bash
source .venv/Scripts/activate
python scripts/serve_lan.py
```

- スマートフォンのカメラはHTTPSでしか使えないため、初回の起動時に自己署名の証明書を `.local/lan-https/` に作ります。最初に開くときは警告が出ます。表示されたアドレスと同じことを確認してから、iPhone（Safari）は「詳細を表示」→「このWebサイトを閲覧」、Android（Chrome）は「詳細設定」→ アドレスへ進むリンクを選びます。
- Windowsのファイアウォールの確認が出たら許可します。自宅や社内の信頼できるネットワークは、Windowsの設定で「プライベート ネットワーク」にしてから、プライベートだけを許可してください。公衆Wi-Fiでは使わないでください。以前に「キャンセル」した場合は、「ファイアウォールによるアプリケーションの許可」でPythonを許可します。
- IPアドレスを自動で選べない場合は `--host`、8443番が使用中の場合は `--port` を指定します。IPアドレスが変わると証明書を作り直すため、もう一度警告が出ます。
- 同じLAN内からだけ接続できます。外出先からの利用には対応していません。来客用Wi-Fiなど、端末どうしの通信を止めているネットワークでは接続できません。
- 確認やデモのための簡易サーバーです。使い終わったら Ctrl+C で停止してください。

## 必要環境

- [Python 3.14.11](https://www.python.org/downloads/release/python-31411/)（Windowsでの開発環境）
- pip
- Git

## 新規インストール

v2.0.0のソースコードを展開したフォルダーで作業します。以下はダウンロードフォルダーに展開した場合の例です。仮想環境を作成する前に、`python --version` が `Python 3.14.11` と表示されることを確認してください。

```bash
cd ~/Downloads/attendance_system_v.2.0.0
python --version
python -m venv .venv
source .venv/Scripts/activate
python -m pip install -r requirements.txt
```

## 初回のみ行う環境変数の設定

次のコマンドは `.env.example` を基に秘密鍵を生成して `.env` に書き込みます。鍵は画面に表示しません。既存の `.env` がある場合は上書きせずに停止します。

```bash
python - <<'PY'
from pathlib import Path
import secrets

template = Path(".env.example").read_text(encoding="utf-8")
lines = template.splitlines()
lines[lines.index("DJANGO_SECRET_KEY=")] = "DJANGO_SECRET_KEY=" + secrets.token_urlsafe(64)
with Path(".env").open("x", encoding="utf-8") as file:
    file.write("\n".join(lines) + "\n")
PY
```

ローカルでHTTPを使う場合は、`.env` の `DJANGO_DEBUG=True` を確認してください。秘密鍵は台帳の署名検証にも使うため、Pythonを更新するときも既存の鍵を保持してください。

## 新規構築時のみ行うデータベースと採番台帳の初期化

```bash
python manage.py migrate
python manage.py numbering_ledger initialize
python manage.py check
python manage.py runserver 127.0.0.1:8000
```

起動後、ブラウザで [http://127.0.0.1:8000/](http://127.0.0.1:8000/) を開いてください。

※採番の保全台帳の初期化は新規構築時のみ実行してください。既存DBの更新・復元時に再初期化しないでください。

ログインして機能を利用するには、承認済みの設定用アカウントで部署・業務管理者2名以上を登録し、各管理者のログインを確認した後、設定用アカウントを停止する準備が別途必要です。

## v1.5.9からv2.0.0へ更新する場合

更新前に、v1.5.9のDBと採番台帳を一組でバックアップしてください。ソースコードをv2.0.0に切り替えた後、次を実行します。

```bash
source .venv/Scripts/activate
python -m pip install -r requirements.txt   # segno（QRの生成）が追加されます
python manage.py migrate --plan
python manage.py migrate                    # 社員証の表と打刻経路の列、操作履歴の種別（AI勤怠分析）を追加します
python manage.py check
```

移行直後は全員が「未発行」です。原打刻はそのまま残り、経路は「通常」になります。社員番号・パスワード・確定版は変わりません。

## 社員証とQR打刻

- 業務管理者が「社員管理」→対象の社員→「社員証の発行・失効」で発行します。本人は「デジタル社員証」で画像を保存し、ログイン画面の「QR打刻」で読み取ります。
- カメラは `http://127.0.0.1` / `http://localhost` かHTTPSでだけ使えます。それ以外の接続では「画像を選んで打刻」を使います。
- 専用鍵は、最初の発行時に `.local/idcard.key`（`IDCARD_KEY_PATH` で変更可）へ自動で作ります。DBのバックアップとは別の場所に保管してください。鍵をなくすと、発行済みの社員証は使えません。

### 社員証の運用コマンド

| コマンド | 内容 |
| --- | --- |
| `python manage.py idcards status` | QR打刻の受付状態と、失効していない社員証の件数 |
| `python manage.py idcards close` | QR打刻の受付を停止 |
| `python manage.py idcards restore` | DBを復元したときに実行。受付を停止し、鍵を更新して全社員証を失効 |
| `python manage.py idcards open` | 勤怠と採番台帳の照合後に受付を再開 |
| `python manage.py idcards sweep` | 退社などの失効を記録し、期限切れの暗号文を消去（`notify_incomplete` の日次実行でも行います） |

DBを復元した場合は、`restore` → 照合 → `open` → 再発行の順で進めます。古い画像が使えず、新しい社員証で打刻できることを確認してください。

## AI勤怠分析の準備

任意の機能です。準備が済むまでは、集計表と「設定方法を見る」の案内だけを表示します。分析は、サーバーと同じPCのOllamaだけで行います。

1. [Ollamaの公式サイト](https://ollama.com/download/windows)からWindows版を入れ、PowerShellでモデルを取得します（約1.4GB。インターネット接続が必要なのはこのときだけです）。

   ```powershell
   ollama pull qwen3:1.7b
   ollama ls
   ```

2. クラウド機能を止めます。次を実行してから、通知領域のOllamaを完全に終了し、起動し直します。

   ```powershell
   [Environment]::SetEnvironmentVariable("OLLAMA_NO_CLOUD", "1", "User")
   ```

   `%LOCALAPPDATA%\Ollama\server.log` に `Ollama cloud disabled: true` と出ていれば完了です。

3. `python manage.py ai_analysis status` を実行し、表示された `AI_ANALYSIS_MODEL` と `AI_ANALYSIS_MODEL_DIGEST` の2行を `.env` に書きます。
4. インターネットを切り、`python manage.py ai_analysis trial` を実行します。要件定義書28章の架空データだけを使い、DBの勤怠は読みません。初めて動かすPCでは、GPUの準備のため最初の1回だけ数分かかることがあります。
5. 結果を確認できたら `.env` に `AI_ANALYSIS_ENABLED=True` を書き、サーバーを起動し直します。

| 確認すること | 動作 |
| --- | --- |
| 送信先 | `127.0.0.1:11434` に固定。設定では変えられず、プロキシとリダイレクトも使いません |
| クラウド機能 | 分析のたびに確認し、無効だと確認できなければ実行しません |
| モデル | 名称とダイジェストが登録と一致するときだけ使います。モデルを更新したら、3と4をやり直してください |
| 同時実行・制限時間 | PC全体で1件ずつ、最大60秒。使用中や時間切れのときは、理由と「再試行」を表示します |
| 残す記録 | 操作履歴に実行者・対象範囲・対象の内部ID・対象月・モデル名・結果・所要時間だけを残します |

止めるときは `.env` の `AI_ANALYSIS_ENABLED` を `False` に戻し、サーバーを起動し直します。Ollamaのデバッグ出力（`OLLAMA_DEBUG`）は、入力がログに残るおそれがあるため有効にしないでください。

## 過去の版から更新する場合（v1.5.9の内容）

v1.5.9では、管理権限の確認、パスワード変更・再発行、バックアップと復元時の検証を強化しました。今回の修正に伴う新規マイグレーションはありません。

更新前にDBと採番台帳を一組でバックアップしてください。v1.5.9のソースコードに切り替えた後、既存の仮想環境で依存ライブラリと移行状況を確認します。

```bash
source .venv/Scripts/activate
python -m pip install -r requirements.txt
python manage.py check
python manage.py migrate --plan
python manage.py showmigrations accounts
```

未適用の移行がある場合のみ、内容を確認してから `python manage.py migrate` を実行します。`accounts` の `0005_savedlogin` が適用済みであることを確認してから起動してください。既存の `.env` と採番台帳は作り直さないでください。

## Python 3.14.11の動作確認

仮想環境を有効にし、`python --version` で `Python 3.14.11`、`python -m django --version` で `5.2.20` と表示されることを確認します。続けて依存関係、Djangoの構成、マイグレーション差分、自動テストを確認できます。

```bash
source .venv/Scripts/activate
python --version
python -m django --version
python -m pip check
python manage.py check --settings=config.settings_test
python manage.py makemigrations --check --dry-run --settings=config.settings_test
python manage.py test --settings=config.settings_test
```

`config.settings_test` は一時フォルダー内のSQLiteと採番台帳を使用します。検証時に既存DBの初期化や台帳の再作成は不要です。

## バックアップと復元の確認

バックアップは対象環境の設定を確認してから `python scripts/backup_sqlite.py backup` で取得します。保存先は実行ユーザーのホーム直下の `attendance_private_backups` です。拡張子の前までが同じ名前の `.sqlite3` と `.numbering-ledger.json` を一組で保管します。既存フォルダーの権限とWindowsのアクセス制御は別途確認してください。

1. `python scripts/backup_sqlite.py restore-test` で最新の控えを一時ファイルに復元し、DB構造と台帳の署名を確認します。いずれのコマンドも終了コード3は台帳の欠落・検証失敗・未照合を示します。非ゼロの場合、完全な控えとして扱わず原因を確認します。
2. DBと台帳の内容を照合するときは、別フォルダーにプロジェクトのコピーを用意し、復元したDBをその直下の `db.sqlite3` に、対になる台帳を `.local/numbering-ledger.json` に配置します。元の環境に上書きしないでください。
3. コピー側の環境で、署名検証用の鍵と台帳の参照先を確認し、`python manage.py numbering_ledger verify --settings=config.settings` を実行します。バックアップ後の採番・部署登録、勤怠・確定版・監査・通知を別途照合し、差異がある間は書き込みを再開しません。既存台帳の再初期化は行いません。

## 外部に公開する場合の追加確認

ここからは公開を検討する場合の確認事項です。ローカルでの起動にHSTSやリバースプロキシの設定は不要です。

- 公開時はサービスの環境変数で `DJANGO_SETTINGS_MODULE=config.settings_production` を明示し、開発用の `.env` を配置しません。秘密鍵と許可ホストは環境ごとに設定してください。
- 公開するディレクトリは収集済みの静的ファイルに限定します。DB、採番台帳、バックアップはアクセスを制限した暗号化領域に置きます。
- HTTPS とプロキシの構成を確認し、`python manage.py check --deploy --settings=config.settings_production` を実行します。HSTS の対象拡大やプリロード登録は、ドメイン管理者が対象と運用条件を確認してから判断します。
- 2026年12月22日の隔離テストでは、公開用の既定設定でHSTS関連の警告が2件（W005・W021）残っています。

## ログイン情報の保存と解除

**共用PCや、ほかの人も使うブラウザープロファイルでは「ログイン情報を保存する」をオフにしてください。** 手動ログアウトや打刻後の自動ログアウトでは保存情報が残ります。次に同じブラウザーでログイン画面を開いた人が、入力済みのパスワードを表示できます。

| 操作 | アプリの動作 |
| --- | --- |
| 保存する | 初期状態はオフです。チェックしてログインに成功すると、そのブラウザーの1件を保存・上書きします。初期パスワードは保存しません。 |
| 自動入力を使う | 保存から30日間、社員番号とパスワードを入力欄に表示します。ログインボタンを押すまで認証されません。 |
| 保存を解除する | 保存したブラウザーでチェックを外し、ログインを完了します。そのブラウザー分の保存情報が削除されます。 |
| 全端末の保存を無効にする | パスワードの変更・再発行、利用停止、社員番号変更で、その社員の保存情報が無効になります。 |

通常の認証にはDjangoのパスワードハッシュを使います。任意保存を選んだ場合は、自動入力用に社員番号と**復号可能な暗号化パスワード**をSQLiteに別途保存します。復号にはアプリの秘密鍵とブラウザーの識別用Cookieの両方が必要です。ブラウザー独自のパスワード保存は、ブラウザーの設定から別途管理してください。

初回・通常のパスワード変更には、現在と異なる8〜16文字の値が必要です。再発行の確認画面を開いた後に対象者がパスワードを変更した場合は、再度本人確認を行ってください。

## 検証の記録

### v2.0.0 AI勤怠分析（2026年12月27日）

架空データで確認しました。環境：Windows 11 Pro、Core i7-11800H、メモリ32GB、GeForce RTX 3060 Laptop（6GB）、Python 3.14.7、Ollama 0.40.26、qwen3:1.7b（ダイジェスト `8f68893c685c…`）。

| 検証項目 | 結果 |
| --- | --- |
| 自動テスト | 385件合格（うちAI勤怠分析45件）。失敗・エラーは0件 |
| 実モデルの回答（24通り） | 24件すべてが形式・根拠の検証に合格。未完了がある16件と、実働と日数の増減が逆の3件では、その項目がすべて選ばれた |
| 応答時間 | モデルの読み込み後は約1秒、Ollamaの起動直後は約5秒。このPCで初めて動かしたときは、GPUの準備に1〜2分かかり、60秒の制限を超えた（`trial` で先に済ませる） |
| ローカル限定 | Ollamaを `OLLAMA_NO_CLOUD=1` で起動して確認。分析画面から外部への通信は0件 |
| ブラウザー（Chromium） | 実行・中止・再試行・年月の変更・「戻る」・ログアウト後の「戻る」・キーボード操作を確認。320・375・1000・1440px幅で横方向のはみ出しなし。axeの指摘なし |
| 未実施 | ネットワークを切断した状態での分析、qwen3:4b、GPUのないPC、分析中の20人同時打刻、メモリ使用量の計測、文字サイズ200％、NVDA、スマートフォン実機、Safari・Firefox |

### v2.0.0（2026年12月24日）

| 検証項目 | 結果 |
| --- | --- |
| 自動テスト | 340件合格（うち社員証・QR打刻33件、LAN用サーバー3件）。失敗・エラーは0件。重複する確認を整理し、593件から減らしました（2026年12月25日） |
| Djangoの構成・マイグレーション差分 | 指摘なし。`pip check` の指摘なし |
| ブラウザー（Chromium） | 発行・表示・画像保存・QRでの出勤と退勤確認・休憩中の案内・停止を確認。320・390・768・1280px幅で横方向のはみ出しなし |
| LAN用のHTTPSサーバー | このPC内（127.0.0.1）で起動し、ログイン、Secure属性のCookie、カメラの起動と中止を確認 |
| 画面の高さと余白（Chromium） | 1280×800ではページ全体の縦スクロールなし。1280×620は一部の画面で最大25px程度。320px幅を含め、横方向のはみ出しなし |
| アクセシビリティ自動検査（axe） | 社員証・社員証の管理・操作履歴・QR打刻・ログインで指摘なし |
| 未実施 | 別の端末からLAN経由の接続、実機のカメラ、スマートフォン実機、Safari・Firefox、NVDA、20人同時のQR打刻、受入試験T01〜T29の手動確認 |

### v1.5.9

Windows上の仮想環境で、Python 3.14.11、Django 5.2.20、SQLite 3.50.4を使用しました。自動テストには一時DB・一時台帳と架空データを使用しました。

| 検証項目 | 結果 |
| --- | --- |
| 自動テスト | 既存524件と追加18件の計542件が合格。失敗・エラー・スキップは各0件 |
| 依存ライブラリ | `requirements.txt` の全12件が指定バージョンと一致。`pip check` の指摘なし |
| Djangoの構成・マイグレーション差分 | 通常チェックの指摘なし。新規マイグレーション不要 |
| 認証・権限 | 管理権限取消後の代理申請、パスワード変更と利用停止の競合、再発行、CSV取得の権限を確認 |
| バックアップ・復元 | Python更新前の検証で、別のSQLiteファイルへの復元と採番台帳の照合に成功 |

修正箇所、テストの内訳、公開時の注意点は[セキュリティ確認報告書](security-review-v159.md)にまとめています。

### 過去のブラウザー検証

| 検証項目                                           | 結果                         |
| -------------------------------------------------- | ---------------------------- |
| ログイン情報の保存・自動入力等                     | Chrome / Edge 各12項目を確認 |
| JavaScript無効時の保存・自動入力                   | 動作確認済み                 |
| 画面遷移の検証（前回）                             | Edge / Firefox / WebKit      |
| 画面幅の検証（前回）                               | 320〜1920px（Edge）          |
| 文字の重なり・ページ全体の横方向のはみ出し（前回） | 上記の検証範囲で0件          |

上表は2026年12月1日更新の要件定義書に基づく開発環境での作業報告です。12月22日のセキュリティ修正後に実機ブラウザーでの再検証は行っていません。

最新のブラウザー検証はログイン情報の保存機能に限定しており、ブラウザー独自の認証情報が既に保存されている場合は未検証です。Safari・スマートフォン実機、NVDA・VoiceOver、画面幅・アクセシビリティの再検査、WCAG 2.2 AAへの適合確認は今後の課題です。

性能測定は開発環境で実施しており、連続アクセス・同時打刻では一部の設計目標を超過しています。公開環境での性能は未測定です。
