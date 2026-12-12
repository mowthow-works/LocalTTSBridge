# LocalTTSBridge

![version](https://img.shields.io/badge/version-v0.4.0-blue)
![platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6)
![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)

**パソコンに文字を読み上げさせるための道具です。**

VOICEVOX などの音声合成は、それぞれ使い方がバラバラです。LocalTTSBridge は、それらを 1 つの窓口にまとめて、他のアプリから「テキストを渡せば声が返ってくる」形で使えるようにする、Windows 用の小さな常駐アプリです。Desktop Mascot for Muse の読み上げや、M5Stack ガジェットの音声再生に使えます。

技術的には、複数のローカル／リモート TTS エンジン（**Irodori-TTS** / **VOICEVOX** / **OpenAI 互換 API**）を 1 つの統一 HTTP API（`POST /tts`）の背後にまとめ、**日本語テキスト正規化（数字・時刻・英語読み変換）**と **軽量 MP3（16 kHz / mono / 64 kbps）変換**を行って返却する汎用 TTS ブリッジサーバーです。

## ダウンロード

- **インストーラ（推奨）**: [LocalTTSBridge-Setup.exe](https://github.com/mowthow-works/LocalTTSBridge/releases/latest/download/LocalTTSBridge-Setup.exe)（約 15.5 MB）
- **ポータブル版（ZIP）**: [LocalTTSBridge-win-x64-portable.zip](https://github.com/mowthow-works/LocalTTSBridge/releases/latest/download/LocalTTSBridge-win-x64-portable.zip)（約 21.2 MB）
- 製品ページ: https://mowthow-works.com/local-tts-bridge/
- 全リリース: https://github.com/mowthow-works/LocalTTSBridge/releases

## 主な特徴

- **インストーラで簡単導入**: `LocalTTSBridge-Setup.exe` を実行するだけ。Python も WSL2 も不要で、Windows だけで完結します（管理者権限も不要）。
- **タスクトレイ常駐＋簡易設定**: 緑色のスピーカーアイコンがトレイに常駐。右クリックから稼働確認・バックエンド別の設定（VOICEVOX 話者／自動起動／`run.exe`、Irodori 参照音声選択＆新規作成／声質 `caption`）・音量・ポート・LAN 公開の設定・保存前のテスト発話（試聴）・読み辞書の編集ができます。選択中バックエンドの固有項目のみ表示され、画面がすっきり保たれます。
- **VOICEVOX エンジンの自動起動**: VOICEVOX 本体・ポータブル版・エンジン単体版に対応。エンジンが未起動なら裏で自動起動し、途中でエンジンが落ちても次の読み上げリクエストで自動的に起こし直します（終了時に落とすのはブリッジ自身が起動したエンジンのみ）。
- **マルチバックエンド切替**: `irodori`（Irodori-TTS-Server）/ `voicevox`（VOICEVOX Engine）/ `openai_compat` を簡易設定・`config.json`・環境変数・起動引数で差し替え可能。
- **音量は全バックエンド共通**: 合成後の音声に音量を適用するため、どのエンジンでも簡易設定の音量スライダーが同じように効きます。
- **日本語読み上げ正規化 (`text_normalizer.py` + `pronunciation.json`)**:
  - 時刻（`14:30`）・日付（`2026/11/29`）・助数詞・単位（`%`, `℃`, `GB` 等）・数値の音便を自然な日本語読みへ自動変換
  - 英単語・略語をカタカナ変換（`pronunciation.json` は編集・保存するだけでブリッジ再起動なしに自動反映）
- **ストリーム連結対応 MP3 出力**: 同梱 `bin/lame.exe`（`-t --cbr` で Xing/ID3 ヘッダなしの純粋な MP3 フレームを生成）を優先利用し、未配置時はシステム `lame` → システム `ffmpeg` → WSL2 `ffmpeg` へ自動フォールバック。複数文節を連結再生しても境界ノイズが発生しません。
- **起動時ウォームアップ**: Irodori-TTS の初回モデルロード遅延によるクライアント側タイムアウトを防止。
- **依存パッケージなし（本体）**: ブリッジ本体（`server.py`）は Python 3 標準ライブラリのみで動作（トレイ常駐 UI / Windows EXE ビルド時のみ `requirements-gui.txt` を使用）。

---

## クイックスタート（Desktop Mascot for Muse 利用者・非開発者向け）

### インストーラ（`LocalTTSBridge-Setup.exe`）で導入する（推奨）

Python も WSL2 も不要です。

1. **VOICEVOX を準備する（以下のどちらか 1 つ）**
   - **通常版（おすすめ）**: [VOICEVOX 公式サイト](https://voicevox.hiroshiba.jp/) からインストールします（エディタを起動しなくても、LocalTTSBridge が裏でエンジン `run.exe` を自動起動できます）。
   - **ポータブル版を使っている場合**: インストール不要です。後述の簡易設定で `run.exe` の場所を 1 回指定するだけです。
   - **エンジン単体版（GUI 不要な場合）**: PowerShell で以下を実行すると、公式 GitHub Releases から VOICEVOX Engine（Windows CPU 単体版・約 1.8 GB・SHA256 検証付き）を `%LOCALAPPDATA%\LocalTTSBridge\voicevox_engine` に展開します。

     ```
     powershell -ExecutionPolicy Bypass -File scripts/fetch_voicevox_engine.ps1
     ```

   > **利用規約に関する注意**: 生成された音声の利用条件・クレジット表記義務等は、各 VOICEVOX キャラクターの利用規約（[公式サイト](https://voicevox.hiroshiba.jp/)）に従ってください。

2. **`LocalTTSBridge-Setup.exe` を実行する**
   - 上の「ダウンロード」から取得し、実行します。
   - 未署名のインストーラのため、Windows SmartScreen の青い警告画面（「Windows によって PC が保護されました」）が表示された場合は、**「詳細情報」→「実行」** をクリックしてください。
   - ウィザードに従ってインストールします（管理者権限不要で `%LOCALAPPDATA%\Programs\LocalTTSBridge` へ導入されます）。「Windows 起動時に自動起動する」は既定で有効です。「ファイアウォール許可（LAN 公開・M5Stack ガジェット等から使う場合）」は必要な場合のみ選択してください。

3. **トレイアイコンから設定する**
   - 起動するとタスクトレイに緑色のスピーカーアイコンが表示されます。右クリック → **「簡易設定を開く...」** から、バックエンド（`voicevox`）・話者を選択して「保存して再起動」を押します。
   - 既定では「VOICEVOX エンジンを自動起動する」が ON になっており、エンジンが未起動であれば裏で自動起動します。ポータブル版の場合は「VOICEVOX エンジン (run.exe)」欄の「参照...」から `run.exe` の場所を指定してください。

4. **アンインストールと残存データについて**
   - Windows の「アプリと機能」またはスタートメニューからアンインストールできます。
   - 設定ファイル（`%APPDATA%\LocalTTSBridge`）および単体導入した VOICEVOX エンジン（`%LOCALAPPDATA%\LocalTTSBridge`）は再インストール時の引き継ぎのため残ります。完全に削除したい場合はこれら 2 フォルダを手動で削除してください。

---

## 活用例 / 動作デモ

### 1. M5Stack CoreS3 SE からの音声再生（Muse Gadget SDK カスタム）

M5Stack CoreS3 SE から LAN 経由で `LocalTTSBridge` を呼び出し、Muse の返答を日本語音声で再生するデモです。

https://github.com/user-attachments/assets/283de389-3560-4ee8-a0cd-4f1508be8408

### 2. デスクトップマスコットからの音声読み上げ（desktop-mascot-for-muse）

デスクトップマスコットの吹き出しテキストを `LocalTTSBridge` へ非同期送信し、音声読み上げするデモです。

https://github.com/user-attachments/assets/e3bb846f-908a-405a-acf1-4aeb6ae9a698

---

## 動作環境と必要なもの

### 動作環境

- Windows 10 / 11
- インストーラ版・ポータブル版の利用には Python は不要です。ソースコードから動かす場合のみ Python 3 が必要です（ブリッジ本体は標準ライブラリのみで動作し、追加パッケージは不要）。
- MP3 エンコーダ: インストーラ版には `lame.exe` が同梱されています。ソースコードから Windows 単体で完結動作させる場合は、以下のコマンドで `bin/lame.exe`（LAME 3.100.1 / SHA256 検証付き）を取得してください（未配置時はシステム `lame` → システム `ffmpeg` → WSL2 `ffmpeg` の順に自動フォールバックします）。

  ```
  powershell -ExecutionPolicy Bypass -File scripts/fetch_lame.ps1
  ```

### TTS エンジン（バックエンド）

ブリッジ本体とは別に、音声合成を行う TTS エンジンをどれか 1 つ用意してください。

| バックエンド | 必要なもの | 難易度 |
| --- | --- | --- |
| **VOICEVOX**（まず試すならこれ） | VOICEVOX 本体（公式サイトからインストール）／ポータブル版／エンジン単体版。GPU 不要 | ★☆☆ |
| **Irodori-TTS** | WSL2 上の `Irodori-TTS-Server`。NVIDIA GPU 推奨 | ★★★ |
| **OpenAI 互換 API** | OpenAI TTS 互換の `/v1/audio/speech` を持つサーバー | ★★☆ |

- VOICEVOX: [voicevox.hiroshiba.jp](https://voicevox.hiroshiba.jp/) からインストールすれば、エンジン（`http://127.0.0.1:50021`）をブリッジが自動起動できます（エディタを起動しておく必要はありません）。
- Irodori-TTS: WSL2 への導入が前提です（上級者向け・手動セットアップは「Irodori-TTS の手動セットアップ（WSL2・上級者向け）」の節を参照してください）。GPU 自動判定つきの導入ウィザードは v0.2.0 で対応予定です。Google Colab で試す方法は「実験：Google Colab（L4 / T4 GPU）への一時切替」の節と `colab/` のノートブックを参照してください。

---

## 起動方法

### インストーラ版／ポータブル版（推奨）

インストールするとタスクトレイに常駐します（「Windows 起動時に自動起動する」を有効にした場合、PC 起動時に自動で立ち上がります）。トレイアイコンを右クリックして、稼働ステータス確認・簡易設定（バックエンド切替、VOICEVOX 話者／Irodori 声質 `caption`・参照音声、音量、ポート変更、LAN 公開設定、保存前のテスト再生）・読み辞書（`pronunciation.json`）編集・終了が行えます。

CLI / 自動テスト向けには `--headless` モードもあります。

```
.\LocalTTSBridge.exe --headless
```

---

## LAN 上のデバイス（M5Stack / ESP32 等）から接続する場合

同じ Wi-Fi / LAN にいるデバイスから `http://<PCのIPアドレス>:8080/tts` で接続できます。

1. 簡易設定で「LAN 公開（M5Stack ガジェット等から使う場合）」を ON にします（インストーラで「ファイアウォール許可」を選択済みの場合は、追加のファイアウォール設定は不要です）。
2. PC の IP アドレスは、PowerShell で `ipconfig` を実行し、「IPv4 アドレス」で確認します。
3. ファイアウォールを手動で設定する場合は、「Windows Defender ファイアウォール」→「受信の規則」→「新しい規則」→「ポート」→ TCP / 特定のローカルポート `8080` →「接続を許可する」→ プロファイルは **プライベートのみ** にチェック → 名前は任意（例: LocalTTSBridge）。
4. **注意**: このブリッジに認証機能はありません。家庭内 LAN での利用を前提とし、ポートをインターネットへ公開しないでください。

---

## トラブルシューティング

| 症状 | 確認すること |
| --- | --- |
| `/health` でエラーになる／バックエンドが down と出る | TTS エンジン（VOICEVOX 等）が起動しているか確認してください。ブリッジだけ起動しても音声合成はできません |
| VOICEVOX の画面（エディタ）を閉じたら読み上げなくなった | エンジンも一緒に終了しています。簡易設定で「VOICEVOX エンジンを自動起動する」が ON か確認してください。ON なら次の読み上げリクエストで自動的に起こし直します |
| ポータブル版 VOICEVOX でエンジンが自動起動しない | 簡易設定の「VOICEVOX エンジン (run.exe)」欄で `run.exe` の場所を指定してください（自動検出の対象は標準の配置先のみです） |
| 「ポート 8080 が使用中」で起動できない | 他のアプリと競合しています。`config.json` の `port` を `8081` などに変え、クライアント側の接続先も合わせてください |
| `/tts` でエラーになる／MP3 が生成されない | `/health` の `mp3_encoder` を確認してください。`null` の場合は `powershell -ExecutionPolicy Bypass -File scripts/fetch_lame.ps1` で `bin/lame.exe` を取得するか、`lame` / `ffmpeg` を導入してください |
| LAN のデバイスから繋がらない | 簡易設定の「LAN 公開」が ON か、ファイアウォール設定と、PC 側のネットワークが「プライベートネットワーク」になっているかを確認してください |
| Irodori-TTS の初回応答が遅い／タイムアウトする | 初回はモデル読み込みに時間がかかります。`config.json` の `warmup_on_start: true`（起動時ウォームアップ）を有効にしてください |
| 数字や英語の読みがおかしい | `pronunciation.json` に `"単語": "ヨミ"` を追加すると、再起動なしで次のリクエストから反映されます |

---

## 開発者向け情報

### ソースコードから VOICEVOX で最短に音を出す

初めての方は、VOICEVOX ルートが一番簡単です（WSL2 も GPU も不要）。

1. **VOICEVOX を起動する** インストールした VOICEVOX を立ち上げておきます（エンジンが自動で起動します）。
2. **ブリッジを起動する** このフォルダの `start_tts_voicevox.cmd` をダブルクリックします。黒い画面（コンソール）が開いてブリッジが起動します。終了はその画面で `Ctrl + C` です。
3. **生きているか確認する** 別の PowerShell で次を実行し、`"status": "ok"` のような応答が返れば成功です。

   ```
   curl.exe -s http://127.0.0.1:8080/health
   ```

4. **音声を作ってみる** メモ帳で `test.txt` を新規作成し、「こんにちは、テストです。」と書いて **UTF-8** でこのフォルダに保存します。

   ```
   curl.exe -s -X POST -H "Content-Type: text/plain; charset=utf-8" --data-binary "@test.txt" http://127.0.0.1:8080/tts -o out.mp3
   ```

   `out.mp3` ができていれば成功です。再生して声が出るか確認してください。

声を変えたい場合は `config.json` の `voicevox.speaker`（話者 ID）を変更します。話者 ID は VOICEVOX 側のキャラクター／スタイルに対応します。

---

## 起動方法（開発者向け）

### Windows EXE を自分でビルドする（開発者向け）

```
powershell -ExecutionPolicy Bypass -File scripts/build_exe.ps1
```

ビルドが完了すると `dist/LocalTTSBridge/LocalTTSBridge.exe` が生成されます。インストーラまで作る場合は `scripts/build_installer.ps1`（Inno Setup 6 が必要。通常は GitHub Actions で生成されます）。

### ワンショット起動（開発者向け・Windows + WSL2）

対象エンジン（未起動時のみ WSL2 側を自動起動）とブリッジサーバーをまとめて起動し、`Ctrl + C` でまとめて終了します。

- **エクスプローラーから**:
  - `start_tts.cmd`（`config.json` のデフォルトバックエンド＝`irodori` で起動）
  - `start_tts_irodori.cmd`（Irodori-TTS 指定で起動）
  - `start_tts_voicevox.cmd`（VOICEVOX 指定で起動）
- **PowerShell から**:

  ```
  # デフォルト（config.json の backend に従う）
  .\start_tts.ps1

  # Irodori-TTS を声質（caption）指定で起動
  .\start_tts.ps1 -Backend irodori -Caption "明るい30代女性の声。秘書のように落ち着いた、丁寧で聞き取りやすい話し方。"

  # VOICEVOX を話者 ID 指定で起動
  .\start_tts.ps1 -Backend voicevox -Speaker 8
  ```

### 手動起動（開発者向け）

事前にバックエンド（Irodori-TTS: `http://127.0.0.1:8088` または VOICEVOX: `http://127.0.0.1:50021`）を起動したうえで実行します。

```
python server.py

# オプション例:
python server.py --backend irodori --voice secretary
python server.py --backend voicevox --speaker 3
```

---

## 設定と声質カスタマイズ (config.json)

設定ファイルは以下の優先順位で探索され、起動ログに実際に読み込んだパスが出力されます。

1. `--config` 引数 または環境変数 `TTS_CONFIG` で明示指定されたパス
2. ユーザーデータ領域（`%APPDATA%\LocalTTSBridge\config.json`、環境変数 `LOCAL_TTS_BRIDGE_DATA_DIR` で変更可）
3. スクリプト隣の `config.json`（ユーザーデータ領域に無い場合は、そちらが優先されます。どちらにも無い場合のみテンプレートから自動作成します）

> **開発者向け**: リポジトリ直下の `config.json` を編集して動作確認する場合は、`%APPDATA%` 側の既存設定より優先させるため `python server.py --config config.json` のように `--config` を明示指定してください。

VOICEVOX を使う場合の最小構成は次の通りです（他のセクションは省略可）。

```
{
  "host": "127.0.0.1",
  "port": 8080,
  "backend": "voicevox",
  "voicevox": {
    "url": "http://127.0.0.1:50021",
    "speaker": 0
  }
}
```

> デフォルトは同一 PC 内利用（`127.0.0.1`・ファイアウォール設定不要）です。M5Stack 等の LAN 上デバイスから接続する場合は、簡易設定の「LAN 公開（M5Stack ガジェット等から使う場合）」を ON にするか、`config.json` の `host` を `"0.0.0.0"` に変更してください（既存の `%APPDATA%\LocalTTSBridge\config.json` は上書きされません）。

### 音量（全バックエンド共通）

トップレベルの `"volume"`（`0.0`〜`2.0`、既定 `1.0`）で、合成後の音声に音量を適用します。VOICEVOX / Irodori-TTS / OpenAI 互換のどのバックエンドでも同じように効きます。簡易設定の「音量」スライダーからも変更できます。

> 旧バージョンの `voicevox.volume_scale` が設定されている場合は、共通の `volume` が未設定のときに自動で引き継がれます。

### VOICEVOX のエンジン自動起動

`voicevox` セクションで調整できます。

- **`auto_start`**: `true`（既定）の場合、エンジンが未起動ならブリッジが裏で自動起動します。簡易設定の「VOICEVOX エンジンを自動起動する」からも変更できます。
- **`engine_path`**: `run.exe` の場所を任意指定できます（ポータブル版など、自動検出の対象外の場所に置いている場合）。空欄なら自動検出（ブリッジ管理下のエンジン配置先 → VOICEVOX 本体の標準インストール先 → Program Files）。簡易設定の「参照...」からも選べます。

### Irodori-TTS の声質カスタマイズ

`irodori` セクションを編集することで、クライアント側を変更せずに声質や挙動を調整できます。

- **`voice`**: 参照音声名（デフォルト: `"secretary"`＝WSL2 `~/irodori-tts-server/voices/secretary.wav`）。参照音声＋`caption` のハイブリッド指定で、短文でのハルシネーション抑制と文節間の声質統一を両立できます（参照音声なしは `"none"`）。
- **`caption`**: VoiceDesign / スタイル制御用の説明文
- **`seed`**: 声のばらつきを抑える乱数シード（`null` でランダム）
- **`speed`**: 話速倍率（`1.0` が標準）
- **`chunking_enabled`**: クライアント側で文分割済みの場合は `false` 推奨
- **`trim_tail`**: 末尾の余分な無音・発話をトリム（推奨: `true`）
- **`warmup_on_start`**: 起動時に `warmup_text` を 1 回合成してモデルロードと参照音声エンコードを完了（推奨: `true`）

### 用語メモ

- **バックエンド**: 実際に音声合成を行う TTS エンジン（VOICEVOX / Irodori-TTS など）のこと。ブリッジはその橋渡し役です。
- **caption**: Irodori-TTS への「声の説明文」。例：「明るい30代女性の声。秘書のように落ち着いた話し方。」
- **参照音声**: Irodori-TTS で声質の元にする音声ファイル（WAV）。指定すると声が安定します。
- **ホットリロード**: サーバーを再起動しなくても、ファイルの変更が次回リクエストから自動で反映されること。

---

## 数字・英語の読み上げ正規化 (`pronunciation.json`)

`config.json` で `"normalize_text": true` が有効な場合、TTS エンジン送信前に `text_normalizer.py` が数字・時刻・日付・助数詞・単位・英単語を自然な日本語読みへ変換します。

- `pronunciation.json` は `config.json` と同じ優先順位（ユーザーデータ領域優先・未配置時は同梱辞書へフォールバック）で解決され、解決済みの実パスを監視して再起動なしで即反映されます。
- 単体テスト実行:

  ```
  python -m unittest discover -v
  ```

---

## HTTP API

### `GET /health`

ブリッジおよび接続先バックエンドの稼働状態と診断情報（`version`・`mp3_encoder`・`config_path`・`pronunciation_path`・`capabilities` 等）を JSON で返します。エンコーダが未検出の場合は `mp3_encoder` が `null` になります。

> **注意**: `/health` はローカル環境（`127.0.0.1` 等）での利用・トラブルシュートを前提とした診断エンドポイントです（応答にローカルの設定ファイルパスが含まれます）。

```
curl.exe -s http://127.0.0.1:8080/health
```

### `POST /tts`

UTF-8 テキスト（`text/plain; charset=utf-8` または `application/json`）を受け取り、`audio/mpeg`（16 kHz / mono / 64 kbps MP3）を返します。

```
curl.exe -s -X POST -H "Content-Type: text/plain; charset=utf-8" --data-binary "@test.txt" http://127.0.0.1:8080/tts -o out.mp3
```

JSON 形式では以下の任意パラメータを指定できます（未指定時は `config.json` の既定値を使用し、従来クライアントと完全後方互換です）：

```json
{
  "text": "こんにちは。",
  "voice": "secretary",
  "caption": "落ち着いた女性の声。",
  "speaker": 3,
  "priority": "reply",
  "max_wait_sec": 30,
  "client_id": "muse"
}
```

- `voice` / `caption`（Irodori-TTS 向け、`voice` は OpenAI 互換にも対応）：未指定または空文字 `""` は `config.json` 既定値を使用。`"none"` を指定すると明示的に無効化（参照音声なし／caption なし）します。
- `speaker`（VOICEVOX 向け）：リクエスト単位で話者 ID を上書きします（クエリ `?speaker=3` も可）。
- `priority` / `max_wait_sec`：複数クライアント共有時の合成キュー優先度（`reply` ＞ `notice` ＞ `monologue`、未指定時は `reply`）。`monologue` は待機上限（既定 30 秒）超過で合成せず `HTTP 204 No Content`、`reply` / `notice` は待機上限（既定 120 秒）またはキュー上限超過で `HTTP 503` を返します。
- 感情・演出タグ（`[happy]`, `<whisper>` 等の小文字英字＋アンダースコアタグ）は正規化時に自動除去されます。

### `POST /tts/playback/acquire` / `renew` / `release`

複数マスコット同時起動時にクライアント側の音声再生が重ならないようにするための再生ターン調停 API です。

- `POST /tts/playback/acquire`：`{"client_id": "muse", "priority": "reply", "lease_sec": 15, "max_wait_sec": 30}` で再生リースを取得します（`monologue` 再生中に `reply` が来た場合のみバージイン可、`monologue` 待機超過時は `HTTP 204`、`reply` / `notice` 待機超過時は `HTTP 503` + `{"fallback_play": true}`）。
- `POST /tts/playback/renew`：`{"lease_id": "...", "extend_sec": 10}` で再生中リースを延長し、`preempted` 状態を受け取ります（期限切れ・無効 ID は `HTTP 410`）。
- `POST /tts/playback/release`：`{"lease_id": "..."}` で再生終了時にリースを即時解放します（冪等）。

---

## ファイル構成

| ファイル | 役割 |
| --- | --- |
| `server.py` | 統一 HTTP TTS ブリッジサーバー本体（`POST /tts`, `GET /health`） |
| `tray_app.py` | タスクトレイ常駐 UI・`tkinter` 簡易設定・`--headless` エントリーポイント |
| `LocalTTSBridge.spec` | PyInstaller (`--onedir`) ビルド定義ファイル |
| `requirements-gui.txt` | トレイ UI / EXE ビルド用の追加パッケージ一覧（`pystray`, `Pillow`, `pyinstaller`） |
| `scripts/build_exe.ps1` | `bin/lame.exe` 取得＋PyInstaller ビルドを一括実行するスクリプト |
| `scripts/build_installer.ps1` | EXE ビルド＋Inno Setup 6 で `LocalTTSBridge-Setup.exe` を生成するスクリプト |
| `scripts/fetch_voicevox_engine.ps1` | 公式 VOICEVOX Engine（Windows CPU 単体版）を SHA256 検証付きで取得・展開するスクリプト |
| `installer/LocalTTSBridge.iss` | Inno Setup 6 用インストーラ定義（日本語 UI・スタートアップ・任意ファイアウォール許可） |
| `.github/workflows/build-windows.yml` | GitHub Actions 上でテスト・EXE ビルド・スモーク確認・インストーラ生成を行う CI |
| `assets/icon.png` / `assets/icon.ico` | アプリ／トレイアイコン（緑丸＋白スピーカー） |
| `text_normalizer.py` | 数字・時刻・日付・助数詞・英語・マークダウンの日本語読み正規化 |
| `pronunciation.json` | ユーザー読み辞書（ホットリロード対応） |
| `test_text_normalizer.py` | `text_normalizer.py` の単体テスト |
| `test_server.py` | MP3 バイトレベル検証・ユーザー領域設定・`/health`・音量ゲインの単体テスト |
| `irodori_setup.py` | Irodori-TTS Windows ネイティブ版の GPU/ドライバ/ディスク自動判定・スタンドアロン導入・自動起動ヘルパー |
| `test_irodori_setup.py` | `irodori_setup.py`（GPU 判定・pyproject パッチ・ポート競合ガード）の単体テスト |
| `test_tray_status.py` | トレイメニュー接続状態の即時反映・15秒監視（`TrayStatusMonitor`）の単体テスト |
| `scripts/fetch_lame.ps1` | Windows 用 `bin/lame.exe`（LAME 3.100.1）の SHA256 検証付き取得スクリプト |
| `THIRD_PARTY_LICENSES.txt` | 同梱・取得するサードパーティ製品（LAME、pystray、Pillow 等）のライセンス表記 |
| `config.json` | ホスト・ポート・バックエンド・音量・声質・MP3 出力設定 |
| `start_tts.ps1` | バックエンド（WSL2）＋ブリッジのワンショット起動・終了スクリプト |
| `start_tts.cmd` / `start_tts_irodori.cmd` / `start_tts_voicevox.cmd` | エクスプローラーからダブルクリック起動できるランチャー |
| `colab/irodori_tts_server_colab.ipynb` | Google Colab（L4 / T4）で `Irodori-TTS-Server` を起動する比較実験用ノートブック |

---

## Irodori-TTS 導入ウィザード（Windows ネイティブ・WSL2 不要）

NVIDIA GPU 搭載の Windows PC では、トレイメニューの **「Irodori-TTS 導入ウィザード...」** から WSL2・システム Python・Git なしで Irodori-TTS-Server（`cu128`）を自動導入できます。

### 自動判定条件（満たさない場合は VOICEVOX / Google Colab を案内）

| 項目 | 必要条件 | 備考 |
| --- | --- | --- |
| **GPU** | NVIDIA GPU（`nvidia-smi` で検出） | VRAM 4096 MiB 以上（4〜6GB は Small-MF + CPU Codec を自動適用、7GB 以上は標準 CUDA 設定） |
| **NVIDIA ドライバ** | **570.x 以降** | PyTorch `cu128` 実行前提。570 未満だと `uv sync` は通っても推論時に CUDA 初期化エラーで失敗するため事前ブロック |
| **ディスク空き容量** | **10 GB 以上**（`%LOCALAPPDATA%` 側ドライブ） | 仮想環境約 5.1 GB ＋ 初回発話時の Hugging Face モデル約 2〜3 GB ＋ 作業余裕 |

### 自動起動とポート競合ガード

- 導入後は `config.json` の `irodori.auto_start: true` により、バックエンドが `irodori` のときにバックグラウンドで自動起動します。
- 起動前に `http://127.0.0.1:8088/health` を確認し、既に起動中（WSL2 版 Irodori サーバー等）であれば二重起動せず既存サーバーを利用します。
- インストール途中で失敗・キャンセルした場合は、`%LOCALAPPDATA%\LocalTTSBridge\irodori_server` のクリーンアップを選択できます。
- なお、`LocalTTSBridge` 本体をアンインストールしても `%LOCALAPPDATA%\LocalTTSBridge\irodori_server`（約 5.1 GB）はユーザーデータ領域として残ります。不要な場合は手動で削除してください。

### Windows ネイティブ実測値（GTX 1650 4096 MiB / Driver 572.16）

- 固定版数: `uv 0.13.13` / `Irodori-TTS-Server@b3c34e13f1` / `Irodori-TTS@f01c08cd40` / `dacvae@414c20785f` / `silentcipher@d46d7d0893`
- `uv sync --python 3.10 --extra cu128 --no-dev`: **約 599 秒（約 10 分）** / ディスク使用量 **5.08 GB**
- `/health` 起動: 初回 **26.1 秒** / 2回目以降 **5.1 秒**
- 初回 `POST /v1/audio/speech`（HF モデル DL＋ロード込み）: **約 142.8 秒**
- 2回目（ウォーム）合成: **5.4 秒** / 合成後 VRAM: **2919 MiB / 4096 MiB**

---

## Irodori-TTS の手動セットアップ（WSL2・上級者向け）

<details>
<summary>Irodori-TTS を WSL2 に手動セットアップする（上級者向け）</summary>

前提: WSL2（Ubuntu）・NVIDIA GPU ドライバ・パッケージマネージャ `uv`（`~/.local/bin/uv`）が導入済みであること。

1. **リポジトリの取得と環境構築（WSL2 内）**

   ```bash
   git clone https://github.com/Aratako/Irodori-TTS-Server.git ~/irodori-tts-server
   cd ~/irodori-tts-server
   uv sync --extra cu128
   ```

2. **`.env` の作成（VRAM 4GB 級 GPU 向けの設定例）**

   GTX 1650 など VRAM 4GB クラスの GPU で OOM を避けて安定動作させる場合の `~/irodori-tts-server/.env` 設定例です。VRAM に余裕のある GPU をお使いの場合は、上流リポジトリ（[Aratako/Irodori-TTS-Server](https://github.com/Aratako/Irodori-TTS-Server)）の既定設定を参照してください。

   ```env
   IRODORI_HOST=0.0.0.0
   IRODORI_PORT=8088
   IRODORI_HF_CHECKPOINT=Aratako/Irodori-TTS-v4.1-Small-MF
   IRODORI_CODEC_REPO=Aratako/Semantic-DACVAE-Japanese-32dim
   IRODORI_MODEL_NAME=irodori-tts
   IRODORI_MODEL_DEVICE=cuda
   IRODORI_CODEC_DEVICE=cpu
   IRODORI_MODEL_PRECISION=bf16
   IRODORI_CODEC_PRECISION=fp32
   IRODORI_COMPILE_MODEL=false
   IRODORI_PRELOAD=false
   IRODORI_ALLOW_NO_REF_VOICE=true
   IRODORI_DEFAULT_RESPONSE_FORMAT=wav
   IRODORI_EMPTY_CACHE_INTERVAL=5
   ```

3. **参照音声の配置（任意・推奨）**

   5〜10 秒程度のクリーンな WAV ファイル（例: `secretary.wav`）を `~/irodori-tts-server/voices/` に配置すると、`config.json` の `irodori.voice` にファイル名（拡張子なし）を指定して声質を安定させられます。

4. **サーバー起動とヘルスチェック**

   ```bash
   # WSL2 内で起動
   cd ~/irodori-tts-server
   PYTHONUNBUFFERED=1 ~/.local/bin/uv run --no-sync python -m irodori_openai_tts --host 0.0.0.0 --port 8088
   ```

   Windows 側の PowerShell から次が応答すれば準備完了です：

   ```powershell
   curl.exe -s http://127.0.0.1:8088/health
   ```

</details>

---

## 実験：Google Colab（L4 / T4 GPU）への一時切替

1. `colab/irodori_tts_server_colab.ipynb` を Google Colab で開き、L4 / T4 GPU ランタイムで実行して公開 URL（`https://xxxx.trycloudflare.com`）を取得します。
2. PowerShell から `-IrodoriUrl` を指定して起動します（ローカル WSL2 エンジンは起動しません）：

   ```
   .\start_tts.ps1 -Backend irodori -IrodoriUrl "https://xxxx.trycloudflare.com" -Voice none
   ```

3. 実験終了後は `Ctrl + C` で停止し、通常の `start_tts_irodori.cmd` でローカル運用へ戻ります。Colab 側は停止セルを実行しランタイムを接続解除してください。

---

## ライセンス

本プロジェクトのソースコードは MIT License のもとで公開されています。

### サードパーティ製品・生成音声に関する注意

- 本プロジェクトのリポジトリには各 TTS エンジン（VOICEVOX / Irodori-TTS / OpenAI 互換 API 等）や `lame` / `ffmpeg` のバイナリ本体・モデル・音声データを同梱していません。`scripts/fetch_lame.ps1` で取得または配布物に同梱する LAME バイナリのライセンス（LGPL）およびソース入手先については THIRD_PARTY_LICENSES.txt を参照してください。
- 本ブリッジ経由で生成された音声の利用条件・クレジット表記義務等については、接続先の各 TTS エンジンおよび音声モデルのライセンス・利用規約に従ってください。
- 本書に記載されている製品名・サービス名等は、各社・各開発者の商標または登録商標です。本プロジェクトはこれらの公式プロジェクトではありません。
