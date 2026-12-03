# 勤怠管理システム | Attendance Management System

![バージョン](https://img.shields.io/badge/バージョン-2.0.0-blue)
![Python](https://img.shields.io/badge/Python-3776AB?logo=python&logoColor=white)
![Django](https://img.shields.io/badge/Django-6.1-092E20?logo=django)
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite)
![自動テスト（2026年12月3日実行）](https://img.shields.io/badge/自動テスト-555件合格-success)

<p align="center">
  <img src="docs/screenshot/main_visual.png" alt="勤怠管理システムの概要とPC・スマートフォンの画面イメージ" width="100%">
</p>

## 01. システム概要

Djangoを使用して個人開発した、Webベースの勤怠管理システムです。

一般社員の出退勤・休憩打刻から、業務管理者による勤怠修正申請の承認、月次確定、CSV出力までを一元管理できます。

| 項目       | 内容                                |
| ---------- | ----------------------------------- |
| バージョン | v2.0.0                              |
| 開発形態   | 個人開発                            |
| 開発開始日 | 2026年10月15日                      |
| 開発目的   | 就職活動用ポートフォリオ            |
| 対象利用者 | 一般社員・業務管理者                |
| 想定規模   | 登録100人・同時利用20人（設計目標） |

> 本システムは日本国内の単一企業を想定したポートフォリオ用デモです。固定時間制（1日1勤務）を基本とし、実業務での本番運用・給与計算・休暇管理などは対象外です。

## 02. 開発背景・目的

C#を用いたデスクトップ版勤怠管理システムの開発経験を生かし、Webブラウザから利用できるシステムへ発展させたいと考え、開発しました。

開発にあたり、以下の勤怠管理サービスを市場調査しました。

- KING OF TIME
- ジョブカン勤怠管理
- freee人事労務

市場調査を通じて必要な機能を整理し、利用者の操作性と管理者の業務効率を両立できる設計を目指しました。

## 03. 画面イメージ

### 一般社員画面

<p align="center">
  <img src="docs/screenshot/employee_screen.png" alt="一般社員向けの勤怠打刻画面" width="100%">
</p>

勤務状態に応じたボタンで、出勤・退勤・休憩を直感的に記録できます。

### 業務管理者画面

<p align="center">
  <img src="docs/screenshot/admin_screen.png" alt="業務管理者向けの勤怠管理画面" width="100%">
</p>

全社員の勤怠状況や未処理の修正申請を一覧で確認できます。

### レスポンシブデザイン

<p align="center">
  <img src="docs/screenshot/responsive_design.png" alt="スマートフォンでの勤怠管理システムの表示例" width="50%">
</p>

PC・タブレット・スマートフォンなど、異なる画面サイズでの利用を考慮しています。

※掲載画像は画面イメージです。バージョンによって実際の画面と異なる場合があります。

## 04. 主な機能

| 一般社員             | 業務管理者             |
| -------------------- | ---------------------- |
| 出退勤・休憩打刻     | 全社員の勤怠管理       |
| 日別・月次勤怠の確認 | 社員・部署管理         |
| 勤怠修正申請         | 修正申請の承認・差戻し |
| 勤怠グラフ           | 月次確定・解除         |
| アプリ内通知         | 日次・月次CSV出力      |
| パスワード変更       | 権限管理・操作履歴     |
| 社員証QRコード打刻   | 社員証・打刻端末の管理 |
| 勤怠状況のAI分析     | 社員別のAI勤怠分析     |

※業務管理者も一般社員として自身の勤怠を記録できます。どちらの権限でもログイン情報の任意保存・自動入力機能を利用できます。

## 05. 使用技術

| 分類           | 使用技術                |
| -------------- | ----------------------- |
| バックエンド   | Python / Django 6.1     |
| フロントエンド | HTML / CSS / JavaScript |
| CSS            | Tailwind CSS / Bootstrap |
| テンプレート   | Django Templates        |
| データベース   | SQLite                  |
| グラフ描画     | Chart.js                |
| アイコン       | Font Awesome            |
| フォント       | Google Fonts            |
| バージョン管理 | Git / GitHub            |

## 06. 開発で工夫した点

### UI・UX・UD（操作性・使いやすさ）

- 権限に応じた画面・メニュー構成
- 勤務状態に応じた打刻ボタンの表示
- ログイン情報の任意保存と、同一ブラウザーでの自動入力（自動ログインは行わない）
- 打刻成功後の自動ログアウト
- 色だけに依存しない情報伝達
- レスポンシブデザインへの対応
- WCAG 2.2 AAを目標としたアクセシビリティ設計

### 業務ロジック・データ管理

- 部署別の社員番号自動採番と発行済み番号の再利用防止
- 複数回の休憩・日をまたぐ勤務への対応
- 原打刻データ（打刻履歴）と修正後の勤怠データの分離
- 修正申請・承認・月次確定の業務フロー
- 確定済み勤怠データとCSV出力の整合性確保

### セキュリティ・保守性

- サーバー側でのアクセス権限の検証
- 自己承認・自己月次確定の防止と、業務管理者2名以上の配置条件
- 認証用パスワードのハッシュ化と、任意保存情報の暗号化・期限管理
- 操作履歴による追跡性の確保
- トランザクションによるデータ整合性の確保
- Django標準の認証・CSRF対策の活用
- 環境変数による機密情報の管理
- アプリケーションごとの機能分割による保守性への配慮

ログイン情報は利用者が選択した場合のみ、暗号化したパスワードと社員番号をSQLiteで30日間保存します。保存機能用の識別子はブラウザーのCookieで管理し、初期パスワードは保存しません。チェックを外してログインすると保存情報を削除し、パスワード変更・再発行、利用停止、社員番号変更、保存期限の経過時にも無効化します。共有端末では保存しないでください。

## 07. テスト・品質管理

| 検証項目                                           | 結果                         |
| -------------------------------------------------- | ---------------------------- |
| 自動テスト（SQLite）                               | 561件すべて合格              |
| Django構成・保存テーブルの移行                     | 確認済み                     |
| ログイン情報の保存・自動入力等                     | Chrome / Edge 各12項目を確認 |
| JavaScript無効時の保存・自動入力                   | 動作確認済み                 |
| 画面遷移の検証（前回）                             | Edge / Firefox / WebKit      |
| 画面幅の検証（前回）                               | 320〜1920px（Edge）          |
| 文字の重なり・ページ全体の横方向のはみ出し（前回） | 上記の検証範囲で0件          |

自動テストは、2026年12月3日に開発環境のDjango 6.1.4で実行した結果です。その他の検証結果は、2026年12月1日更新の要件定義書に基づく作業報告です。

最新のブラウザー検証はログイン情報の保存機能に限定しており、ブラウザー独自の認証情報が既に保存されている場合は未検証です。Safari・スマートフォン実機、NVDA・VoiceOver、画面幅・アクセシビリティの再検査、WCAG 2.2 AAへの適合確認は今後の課題です。

性能測定は開発環境で実施しており、連続アクセス・同時打刻では一部の設計目標を超過しています。公開環境での性能は未測定です。

## 08. セットアップ

以下はWindowsのGit Bashを使用する場合の手順です。

### 必要環境

- Python（開発環境：3.12系）
- pip
- Git

### インストール

```bash
cd ~/Desktop
git clone https://github.com/Rion-Tlulu/attendance-system.git
cd attendance-system

python -m venv .venv
source .venv/Scripts/activate
python -m pip install -r requirements.txt
```

### 環境変数の設定

次のコマンドで秘密鍵を生成します。

```bash
python -c "import secrets; print(secrets.token_urlsafe(64))"
```

プロジェクト直下に `.env` ファイルを作成し、次の内容を設定します。`.env` はGitの管理対象外です。

```dotenv
DJANGO_SECRET_KEY=生成した秘密鍵
DJANGO_DEBUG=True
```

### データベースの初期化・起動

```bash
python manage.py migrate
python manage.py numbering_ledger initialize
python manage.py create_qr_key
python manage.py check
python manage.py runserver
```

起動後、ブラウザで [http://127.0.0.1:8000/](http://127.0.0.1:8000/) を開いてください。

※採番の保全台帳の初期化は新規構築時のみ実行してください。既存DBの更新・復元時に再初期化しないでください。

ログインして機能を利用するには、承認済みの設定用アカウントで部署・業務管理者2名以上を登録し、各管理者のログインを確認した後、設定用アカウントを停止する準備が別途必要です。

### 画面デザイン（CSS）を変更する場合

CSSは `static/css/app.css` の1ファイルだけです。ボタン・カード・表・入力欄などの部品はBootstrap、余白や文字などの指定はTailwind CSSを使い、1つにまとめています。このファイルを直接編集してください。

### 既存環境をv2.0.0へ更新する場合

仮想環境を有効化し、依存ライブラリ（cryptographyを含む）の導入とデータベース移行を実行します。

```bash
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py create_qr_key
python manage.py issue_qr_cards --dry-run
python manage.py issue_qr_cards
```

更新前にDBをバックアップしてください。`issue_qr_cards` は、社員証の発行履歴がない利用中の全社員（業務管理者を含む）に発行します。再実行しても重複しません。更新後に登録した社員には、登録時に自動で発行します。業務管理者の社員証の再発行は、別の業務管理者の承認を受けて `issue_admin_qr_card` で行います。

QRコード打刻ができる社員は、「社員管理」の「QR打刻」で確認できます。業務管理者の社員証を表示・印刷できるのは、本人と運用担当です。画面で失効できるのは、本人以外の運用担当だけです。

### QRコード打刻の端末

PCの登録は不要です。ログイン画面の「QRコード打刻はこちら」を開くと、そのPCを自動で登録します。開けるPCならどこからでも打刻できるため、社外から接続できる環境では `.env` に `QR_REQUIRE_TERMINAL_REGISTRATION=True` を設定し、登録したPCだけに限定してください。

限定する場合や、共用PC・社員専用PCに決める場合は、次の手順で登録します。

1. `.env` の `OPERATIONS_EMPLOYEE_NUMBERS` に、運用担当にする業務管理者の社員番号を設定して再起動します。
2. 運用担当がログインし、「端末管理」で端末を登録して設定コードを控えます。
3. そのPCで打刻する場合は「このPCを打刻端末にする」を押します。別のPCの場合は、そのPCで設定画面を開き、設定コードを入力します。
4. ログイン画面の「QRコード打刻はこちら」から読み取ります。

カメラは、HTTPSまたは `http://127.0.0.1`・`http://localhost` で開いた場合だけ使えます。

`scripts/backup_sqlite.py` で作ったバックアップを復元すると、QRコード打刻と共用PCは停止した状態で始まります。暗号鍵（`qr-card-keys.json`）と失効記録（`qr-revocations.json`）を用意し、次のコマンドで照合すると再開します。

```bash
python manage.py reconcile_qr_restore --operator-number 10001 --reason "復元の理由"
```

### 勤怠状況のAI分析

一般社員は本人の、業務管理者は全社員の集計と定型要約を表示できます。この機能は外部へ送信しません。

Geminiによる要約は、架空データだけの検証環境で使います。`requirements-ai.txt` を導入し、`.env` に次の項目を設定した後、次のコマンドと「AI機能設定」で有効にします。公開用設定（`settings_production`）では常に無効です。

```dotenv
AI_DATA_MODE=synthetic
AI_ANALYSIS_ENABLED=True
GEMINI_API_KEY=取得したAPIキー
AI_REGION=JP
AI_DAILY_LIMIT=10
# Google AI Studio で確認した無料枠の1日の回数
AI_FREE_TIER_DAILY_LIMIT=0
# 実行を許可する18歳以上の業務管理者の社員番号（カンマ区切り）
AI_ALLOWED_EMPLOYEE_NUMBERS=10001
```

```bash
python manage.py register_synthetic_employees --operator-number 10001 --confirm-fictional --reason "架空の社員だけのDB"
```

生成した要約の本文は180日で表示できなくなります。`python manage.py purge_analysis_results` を定期実行すると、DBからも消去します。

## 09. 今後の開発予定

- USB接続のQRコードリーダーへの対応
- 実機のカメラ・スクリーンリーダーによる検証

## 10. お問い合わせ

本システムに関するご質問・ご意見は、以下のフォームからお問い合わせください。

[Googleフォームを開く](https://forms.gle/NbQnyUtJZg2yogeu7)
