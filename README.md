# LocalTTSBridge

複数のローカル／リモート TTS エンジン（**Irodori-TTS** / **VOICEVOX** / **OpenAI 互換 API**）を 1 つの統一 HTTP API（`POST /tts`）の背後にまとめ、**日本語テキスト正規化（数字・時刻・英語読み変換）**と **軽量 MP3（16 kHz / mono / 64 kbps）変換**を行って返却する汎用 TTS ブリッジサーバーです。

ESP32 / M5Stack などの組み込みガジェット（例: Muse Gadget SDK）から、PC アプリ・Web アプリ・スクリプトまで、クライアント側を特定の TTS エンジンに依存させずに音声合成を利用できます。

## 主な特徴
- **依存パッケージなし**: Python 3 標準ライブラリのみで動作
- **マルチバックエンド切替**: `irodori`（Irodori-TTS-Server）/ `voicevox`（VOICEVOX Engine）/ `openai_compat` を `config.json`・環境変数・起動引数で差し替え可能
- **日本語読み上げ正規化 (`text_normalizer.py` + `pronunciation.json`)**:
  - 時刻（`14:30`）・日付（`2026/11/29`）・助数詞・単位（`%`, `℃`, `GB` 等）・数値の音便を自然な日本語読みへ自動変換
  - 英単語・略語をカタカナ変換（`pronunciation.json` は編集・保存するだけでブリッジ再起動なしに自動反映）
- **ストリーム連結対応 MP3 出力**: `ffmpeg`（未導入の Windows 環境では WSL2 の `ffmpeg` を自動利用）により `-write_xing 0 -id3v2_version 0` 付きで純粋な MP3 フレームを生成し、複数文節を連結再生しても境界ノイズが発生しない
- **起動時ウォームアップ**: Irodori-TTS の初回モデルロード遅延によるクライアント側タイムアウトを防止
- **リモート切替対応**: ローカル（WSL2）をデフォルトとしつつ、Google Colab（L4 / T4 GPU）上の `Irodori-TTS-Server` 等へ `-IrodoriUrl` だけで一時切替可能

---

## ファイル構成
| ファイル | 役割 |
|---|---|
| `server.py` | 統一 HTTP TTS ブリッジサーバー本体（`POST /tts`, `GET /health`） |
| `text_normalizer.py` | 数字・時刻・日付・助数詞・英語・マークダウンの日本語読み正規化 |
| `pronunciation.json` | ユーザー読み辞書（ホットリロード対応） |
| `test_text_normalizer.py` | `text_normalizer.py` の単体テスト |
| `config.json` | ホスト・ポート・バックエンド・声質・MP3 出力設定 |
| `start_tts.ps1` | バックエンド（WSL2）＋ブリッジのワンショット起動・終了スクリプト |
| `start_tts.cmd` / `start_tts_irodori.cmd` / `start_tts_voicevox.cmd` | エクスプローラーからダブルクリック起動できるランチャー |
| `colab/irodori_tts_server_colab.ipynb` | Google Colab（L4 / T4）で `Irodori-TTS-Server` を起動する比較実験用ノートブック |

---

## 起動方法

### ワンショット起動（推奨・Windows + WSL2）
対象エンジン（未起動時のみ WSL2 側を自動起動）とブリッジサーバーをまとめて起動し、`Ctrl + C` でまとめて終了します。

- **エクスプローラーから**:
  - `start_tts.cmd`（`config.json` のデフォルトバックエンド＝`irodori` で起動）
  - `start_tts_irodori.cmd`（Irodori-TTS 指定で起動）
  - `start_tts_voicevox.cmd`（VOICEVOX 指定で起動）
- **PowerShell から**:
  ```powershell
  # デフォルト（config.json の backend に従う）
  .\start_tts.ps1

  # Irodori-TTS を声質（caption）指定で起動
  .\start_tts.ps1 -Backend irodori -Caption "明るい30代女性の声。秘書のように落ち着いた、丁寧で聞き取りやすい話し方。"

  # VOICEVOX を話者 ID 指定で起動
  .\start_tts.ps1 -Backend voicevox -Speaker 8
  ```

### 手動起動
事前にバックエンド（Irodori-TTS: `http://127.0.0.1:8088` または VOICEVOX: `http://127.0.0.1:50021`）を起動したうえで実行します。
```powershell
python server.py
# オプション例:
python server.py --backend irodori --voice secretary
python server.py --backend voicevox --speaker 3
```

---

## HTTP API

### `GET /health`
ブリッジおよび接続先バックエンドの稼働状態を JSON で返します。
```powershell
curl.exe -s http://127.0.0.1:8080/health
```

### `POST /tts`
UTF-8 テキスト（`text/plain; charset=utf-8` または `application/json` の `{"text": "..."}`）を受け取り、`audio/mpeg`（16 kHz / mono / 64 kbps MP3）を返します。
```powershell
curl.exe -s -X POST -H "Content-Type: text/plain; charset=utf-8" --data-binary "@test.txt" http://127.0.0.1:8080/tts -o out.mp3
```

---

## 声質カスタマイズ (`config.json`)
`irodori` セクションを編集することで、クライアント側を変更せずに声質や挙動を調整できます。
- **`voice`**: 参照音声名（デフォルト: `"secretary"`＝WSL2 `~/irodori-tts-server/voices/secretary.wav`）。参照音声＋`caption` のハイブリッド指定で、短文でのハルシネーション抑制と文節間の声質統一を両立できます（参照音声なしは `"none"`）。
- **`caption`**: VoiceDesign / スタイル制御用の説明文
- **`seed`**: 声のばらつきを抑える乱数シード（`null` でランダム）
- **`speed`**: 話速倍率（`1.0` が標準）
- **`chunking_enabled`**: クライアント側で文分割済みの場合は `false` 推奨
- **`trim_tail`**: 末尾の余分な無音・発話をトリム（推奨: `true`）
- **`warmup_on_start`**: 起動時に `warmup_text` を 1 回合成してモデルロードと参照音声エンコードを完了（推奨: `true`）

---

## 数字・英語の読み上げ正規化 (`pronunciation.json`)
`config.json` で `"normalize_text": true` が有効な場合、TTS エンジン送信前に `text_normalizer.py` が数字・時刻・日付・助数詞・単位・英単語を自然な日本語読みへ変換します。
- `pronunciation.json` に `"単語": "ヨミ"` を追加・保存すると、再起動なしで次のリクエストから即反映されます。
- 単体テスト実行:
  ```powershell
  python test_text_normalizer.py -v
  ```

---

## 実験：Google Colab（L4 / T4 GPU）への一時切替
1. `colab/irodori_tts_server_colab.ipynb` を Google Colab で開き、L4 / T4 GPU ランタイムで実行して公開 URL（`https://xxxx.trycloudflare.com`）を取得します。
2. PowerShell から `-IrodoriUrl` を指定して起動します（ローカル WSL2 エンジンは起動しません）：
   ```powershell
   .\start_tts.ps1 -Backend irodori -IrodoriUrl "https://xxxx.trycloudflare.com" -Voice none
   ```
3. 実験終了後は `Ctrl + C` で停止し、通常の `start_tts_irodori.cmd` でローカル運用へ戻ります。Colab 側は停止セルを実行しランタイムを接続解除してください。

---

## LAN 上のデバイス（M5Stack / ESP32 等）から接続する場合
Windows ファイアウォールで TCP `8080`（プライベートネットワーク）の受信を許可してください。
