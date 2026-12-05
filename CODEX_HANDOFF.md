# 世界マネーフロー・モニター｜Codex / Claude 引き継ぎ指示書

## 1. プロジェクト概要（設計・実装済み）
- **目的**: 株・債券先物・暗号資産・金・原油・銅・ドル指数・FX9通貨の資金フローを、MCS-Macro v2 準拠（ATR正規化・対数リターン・確定足固定）で可視化する静的ダッシュボード＋検証用履歴CSV自動蓄積ツール。
- **インフラ**: GitHub Actions（毎時13分に自動取得・自動コミット）＋ GitHub Pages（`index.html` 公開）。月額0円・PC不要。
- **ファイル構成**:
  - `scripts/fetch_market_flow.py`: Yahoo Finance (`yfinance`) から18銘柄を取得し、`data/latest.json` と `data/history_{1h,4h,1d}.csv` を出力・追記。
  - `index.html`: 単一HTMLダッシュボード（`./data/latest.json` 自動読込・文字サイズ/配色切替・4H軌跡＋1D重ね合わせ）。
  - `.github/workflows/update_market_flow.yml`: 毎時13分定期実行＋手動実行ワークフロー。
  - `requirements.txt`: Python依存パッケージ。

## 2. Codex / Claude に依頼する作業（これだけ実行してほしい）

以下の3ステップだけ、最小限のやり取りで完了させてください。ロジックや画面デザインの大幅な作り替えは不要です。

### Step 1: ローカル環境での実データ取得テスト
1. 依存ライブラリ（`yfinance`, `pandas`, `numpy`）を確認・不足があればインストール。
2. `python scripts/fetch_market_flow.py` を**実データ（`--mock` なし）で実行**する。
3. もし Yahoo Finance 側で特定ティッカーのエラー、MultiIndex列名の変化、または `NaN` / `stale` 異常が出た場合のみ、最小限のパッチで修正する。
4. 生成された `data/latest.json` と `data/history_{1h,4h,1d}.csv` の中身（全9マクロ資産・9通貨・4マップの座標が埋まっているか）を確認する。

### Step 2: ローカルブラウザでの表示確認
1. `python -m http.server 8000` 等で一時サーバーを立て、`index.html` が実データの `data/latest.json` を正常に読み込み、エラーなく描画されることを確認する。

### Step 3: GitHub への初回プッシュ補助
1. ユーザーが作成した空の GitHub リポジトリ URL を受け取ったら、以下を実行してプッシュする（既存 `data/latest.json` が `--mock` 生成のものなら実データで上書きしてからプッシュ）：
   ```bash
   git init
   git add .
   git commit -m "feat: initial market flow monitor"
   git branch -M main
   git remote add origin <ユーザーのGitHubリポジトリURL>
   git push -u origin main
   ```
2. 完了後、ユーザーがブラウザ上で押すべき **2か所の設定**（Actionsの「Run workflow」テスト実行、Settings → Pages → Branch: `main` / `/ (root)` でSave）を案内して終了する。

---

## 3. ユーザー向け：GitHub 側の最短セットアップ（初回1回だけ）
1. [GitHub](https://github.com/) で無料アカウントを作成。
2. 右上の「＋」→「New repository」をクリック。
3. Repository name に `market-flow-monitor` と入力、**Public** を選択し、他は触らず「Create repository」を押す。
4. 表示されたURL（`https://github.com/ユーザー名/market-flow-monitor.git`）を Codex / Claude に渡して Step 3 を実行してもらう。
5. プッシュ完了後、GitHubの画面で：
   - **Settings → Pages → Branch** を `main` / `/ (root)` にして **Save**（数分で公開URLが発行される）。
   - **Actions** タブ → `Update Market Flow Data` → **Run workflow** を1回押して緑チェックを確認。
6. 発行されたURLをスマホで開き、「ホーム画面に追加」すればアプリ感覚で毎日チェック可能。
