# 勤怠管理システム | Attendance Management System

![バージョン](https://img.shields.io/badge/Version-2.0.0-blue)
![Python](https://img.shields.io/badge/Python-3776AB?logo=python&logoColor=white)
![Django](https://img.shields.io/badge/Django-5.2_LTS-092E20?logo=django&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-003B57?logo=sqlite&logoColor=white)
![Bootstrap](https://img.shields.io/badge/Bootstrap-5.3-7952B3?logo=bootstrap&logoColor=white)
![Tailwind CSS](https://img.shields.io/badge/Tailwind_CSS-4.3-06B6D4?logo=tailwindcss&logoColor=white)
![自動テスト](https://img.shields.io/badge/自動テスト-586件合格-success)

<p align="center">
  <img src="docs/screenshot/main_visual.png" alt="勤怠管理システムのメインビジュアル" width="100%">
</p>

## 01. システム概要

日々の勤怠管理を、もっとシンプルに、使いやすくすることを目指して個人開発したWebアプリです。

一般社員の出退勤・休憩の記録から、業務管理者による勤怠確認・修正申請の承認・月次確定・CSV出力までを一元管理できます。

v2.0.0では、新たにQR社員証による自動出退勤打刻と、社員別の勤怠分析機能を追加しました。

| 項目 | 内容 |
| --- | --- |
| バージョン | v2.0.0 |
| 開発形態 | 個人開発 |
| 開発開始日 | 2026年10月15日 |
| 開発目的 | 就職活動用ポートフォリオ |
| 対象利用者 | 一般社員・業務管理者 |
| 想定規模 | 登録100人・同時利用20人（設計目標） |
| 担当工程 | 市場調査・要件定義・設計・実装・テスト・改善 |

> 本システムは日本国内の単一企業を想定して設計したポートフォリオ用Webアプリです。公開版はデモ用途であり、実業務への導入には追加の検証が必要です。

## 02. 開発背景・目的

以前、C#を使用してデスクトップ版の勤怠管理システムを開発した経験を生かし、Webブラウザーから利用できるシステムへ発展させたいと考え、開発しました。

開発にあたっては、以下の勤怠管理サービスを市場調査しました。

- KING OF TIME
- ジョブカン勤怠管理
- freee人事労務

市場調査を通じて必要な機能を整理し、一般社員の使いやすさと業務管理者の作業効率を両立できるシステムを目指しました。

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

社員の勤怠状況や修正申請を一覧で確認し、管理業務を効率的に行えます。

### レスポンシブデザイン

<p align="center">
  <img src="docs/screenshot/responsive_design.png" alt="スマートフォンでの表示イメージ" width="50%">
</p>

PC・タブレット・スマートフォンなど、さまざまな画面サイズに対応しています。

※掲載画像は画面イメージです。実際の画面とは異なる場合があります。

## 04. 主な機能

| 一般社員 | 業務管理者 |
| --- | --- |
| 出退勤・休憩打刻 | 社員の勤怠管理 |
| 日別・月次勤怠の確認 | 社員・部署管理 |
| 勤怠修正申請 | 修正申請の承認・差戻し |
| 勤怠グラフ | 月次確定・解除 |
| アプリ内通知 | 日次・月次CSV出力 |
| パスワード変更 | 権限管理・操作履歴 |
| QR社員証打刻 | QR社員証・打刻端末管理 |
| 自分の勤怠分析 | 社員別勤怠分析 |

※業務管理者も一般社員として自身の勤怠を管理できます。

### v2.0.0の新機能

#### QR社員証による自動出退勤打刻

- QR社員証をカメラで読み取るだけで出退勤を記録
- 勤務状態に応じて出勤・退勤を自動判定
- 利用条件を満たした全社員が標準で利用可能
- 事前の打刻端末登録申請は原則不要
- QR社員証の自動発行・再発行・失効管理
- 二重打刻の防止

#### 社員別勤怠分析

- 一般社員による自身の勤怠分析
- 業務管理者による社員別の勤怠分析
- 実働時間・休憩時間・出勤記録日数などの集計
- 数値表・グラフによる可視化
- Djangoによる勤怠状況の定型要約
- Gemini APIを活用したAI要約

※Gemini APIによるAI要約は架空データ専用の検証環境でのみ利用可能です。公開用設定では無効化し、実在する社員の個人情報や勤怠データは外部送信しません。

## 05. 使用技術

| 分類 | 使用技術 |
| --- | --- |
| プログラミング言語 | Python / JavaScript |
| バックエンド | Django 5.2 LTS |
| フロントエンド | HTML / CSS |
| CSSフレームワーク | Bootstrap 5.3 / Tailwind CSS 4.3 |
| テンプレート | Django Templates |
| データベース | SQLite |
| グラフ描画 | Chart.js |
| QRコード生成 | qrcode |
| 暗号化処理 | cryptography |
| AI連携 | Google Gemini API（検証環境のみ） |
| アイコン | Font Awesome |
| フォント | Google Fonts |
| バージョン管理 | Git / GitHub |

## 06. 開発で工夫した点

### UI・UX・UD

利用者が迷わず操作できるよう、分かりやすい画面構成を意識しました。

- 権限や勤務状態に応じた画面・ボタンの表示
- 色だけに依存しない情報伝達
- アイコンと文字を組み合わせた操作案内
- レスポンシブデザインへの対応
- WCAG 2.2 AAを目標としたアクセシビリティ設計

### 業務効率・操作性

実際の勤怠管理業務を想定し、日々の操作や管理業務の負担軽減を目指しました。

- QR社員証による出退勤打刻
- 部署別の社員番号自動採番
- ログイン情報の任意保存・自動入力
- 打刻成功後の自動ログアウト
- 勤怠データの集計・グラフ表示
- 月次確定・CSV出力

### セキュリティ

利用者の情報や勤怠データを安全に取り扱うため、以下の対策を取り入れました。

- 権限に応じたアクセス制御
- パスワードのハッシュ化
- ログイン保存情報の暗号化・失効管理
- QR社員証の再発行・失効管理
- 二重打刻・自己承認の防止
- 操作履歴による追跡性の確保
- 環境変数による機密情報の管理

### 可読性・保守性

開発者以外の担当者でも、将来的に運用・保守を引き継げるよう配慮しました。

- 機能ごとに分割したアプリケーション構成
- 分かりやすい変数名・関数名
- コードの可読性と簡潔さを重視
- 要件定義書に基づいた開発
- 自動テストによる品質維持
- バックアップ・復元手順の整備

## 07. テスト・品質管理

開発後は、機能の動作確認だけでなく、セキュリティ・操作性・アクセシビリティなど、複数の観点から品質検証を行いました。

以下は開発時の検証報告に基づく結果です。

| 検証項目 | 結果 |
| --- | --- |
| 自動テスト | 586件すべて合格 |
| ブラウザー検証 | Chrome / Edge / Firefox / WebKit |
| レスポンシブ検証 | 代表的な画面幅で確認 |
| モバイル画面再現 | iPhone 13 / iPhone SE / Pixel 7 / iPad Mini |
| バックアップ・復元 | 成功 |
| Python依存ライブラリの既知の脆弱性 | 検査時点で0件 |
| アクセシビリティ自動検査 | 検査対象で違反0件 |
| QRコード打刻 | 擬似カメラで動作確認 |
| 同時利用テスト | 20人・40件の打刻で二重記録なし |

### 現在の課題

- 同時アクセス時の応答性能の改善（4条件中3条件で設計目標を超過）
- スマートフォン・タブレットの実機検証
- 読み上げソフトを使用したアクセシビリティ検証
- Gemini実APIの個別受入結果の確認

※WCAG 2.2 AAへの適合は宣言していません。実業務への導入前には追加検証が必要です。

## 08. 開発を通じて学んだこと

本システムの開発を通じて、プログラミングだけでなく、市場調査・要件定義・画面設計・データベース設計・セキュリティ・テストなど、システム開発全体の工程について学びました。

また、利用者の視点で考えることや、将来の運用・保守を見据えてコードを書くことの重要性を学びました。

## 09. セットアップ

<details>
<summary>開発環境の構築手順（Windows・Git Bash）</summary>

### 必要環境

- Python 3.12系
- pip
- Git

### インストール

```bash
git clone https://github.com/Rion-Tlulu/attendance-system.git
cd attendance-system

python -m venv .venv
source .venv/Scripts/activate
python -m pip install -r requirements.txt
```

### 環境変数の設定

```bash
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(64))"
```

生成された秘密鍵を `.env` 内の `DJANGO_SECRET_KEY` に設定してください。ローカル開発時は `DJANGO_DEBUG=True` にします。

QR社員証機能を利用する場合は、`.env.example` を参照して `QR_CARD_ENCRYPTION_KEY` を設定してください。

### データベースの初期化・起動

```bash
python manage.py migrate
python manage.py numbering_ledger initialize
python manage.py check
python manage.py runserver
```

起動後、[http://127.0.0.1:8000/](http://127.0.0.1:8000/) にアクセスしてください。

※採番保全台帳の初期化は新規構築時のみ実行してください。

※ログインして利用するには、設定用アカウント・部署・業務管理者・一般社員の初期登録が別途必要です。

※`runserver` は開発環境専用です。

### 自動テスト

```bash
python manage.py test
```

### CSSの再生成

```bash
python scripts/build_css.py
```

生成済みCSSを使用する場合は、再生成する必要はありません。

</details>

## 10. お問い合わせ

本システムに関するご質問・ご意見は、以下のフォームからお問い合わせください。

[Googleフォームを開く](https://forms.gle/NbQnyUtJZg2yogeu7)