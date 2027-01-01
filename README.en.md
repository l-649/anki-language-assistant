# Anki Language Assistant

[简体中文](README.md) | English

A local web app for immersion-based language learning: turn **video subtitles, screenshots/photos, Chinese translations, or raw foreign-language text** into clean reading materials with on-demand narration, mark unfamiliar words as you read, and export context-rich **Anki flashcards** with synthesized audio.

The app runs in your local browser with a Simplified Chinese interface and light/dark theme support. It is primarily built for **Japanese** learners and also supports **English**, keeping each language's corpus library, card queue, and card templates completely separate.

## Core Features

| Module | What It Does |
| --- | --- |
| **Video Subtitles** | Paste a public **Bilibili URL** or upload a **local video** (MP4, MKV, MOV, WebM, AVI, etc.), optionally trimming to a start/end time range. Extracts existing target-language subtitles first (with multi-track selection and preview); when unavailable, falls back to DeepSeek audio transcription (with pause, resume, and retry) or on-screen subtitle OCR. Outputs both a paragraph-formatted **Reading Markdown** and a timestamped **Subtitle Markdown**. |
| **Image OCR** | Click, drag and drop, or press `Ctrl+V` to paste screenshots directly, with multi-image batch recognition (PNG, JPG, WebP, GIF). Optional "target-language text only" filter ignores Chinese annotations and UI clutter. Mark vocabulary immediately, download `.md`, create a new corpus document, or append to an existing one. |
| **Translate & Organize** | **Chinese Translation**: translates Chinese text into natural Japanese or English reading Markdown.<br>**Direct Paste**: formats raw Japanese or English text (line breaks, paragraphs, headings) while strictly preserving original wording and existing bold marks. Save the full result or a selected excerpt to the corpus library. |
| **Corpus Library & Reading** | Persists all saved documents locally in SQLite so you can reopen and edit anytime. Switch between **Reading & Marking** and **Markdown Source** views or enter **Fullscreen Reading**. Highlight words via selection or `Ctrl+B` (plus touch tap-marking) with live character/word-mark counts. Japanese reading includes a one-click **Furigana toggle**. Saved documents support on-demand **full-document narration MP3** generation (female/male voices, resumable segment generation with pause/resume, in-page playback, and automatic cleanup when text changes). Click **Create Cards / Add to Queue** to filter marked terms and attach their original sentences automatically. |
| **Anki Card Maker & Export** | Import marked terms from any module, upload `.md` files (with optional CSV template validation), paste text directly, or add cards manually. Search, batch-select, **AI-generate cards** (up to 2 concurrent batches with per-batch fault tolerance), or **create drafts**; Japanese also supports combining separated marks in the same sentence into a single **grammar card**. The editor supports full-field editing, single-card AI completion, one-click UniDic dictionary pitch accent adoption, keyboard navigation (`Alt+←` / `Alt+→`), incremental saving (uploading only changed cards), and **live front/back previews**. Built-in female/male **TTS audio** with an optional example-audio toggle (Japanese headwords use **VOICEVOX Nemo** with explicit Tokyo pitch accent control; example sentences and English use DeepSeek TTS with local audio quality checks). **Batch audio** runs up to 2 concurrent segment workers, skips cached clips, deduplicates shared sentences, isolates per-segment failures, and **keeps the editor unlocked** so you can keep editing other cards while audio generates. Export to a custom target deck (including `::` subdecks) as **APKG**, **WeChat-friendly ZIP**, or **CSV**. |

## Interface & Workflow Walkthrough

The screenshots below follow a single excerpt from the *Tanaka Radio* (`田中ラジオ`) podcast all the way from reading and marking to finished Anki cards.

### 1. Japanese Reading & Marking (Toggleable Furigana & Document Narration)

Open a Japanese document in the **Corpus Library** (`语料库`), select a phrase and click **Mark Vocabulary** (`标记生词`) or press `Ctrl+B` to highlight it. Toggle **Furigana** (`假名注音`) on or off anytime to test kanji reading. Saved documents also provide an on-demand **Document Narration** (`生成朗读音频`) bar above the reader with resumable generation and in-page playback. Click **Make Cards** (`制卡`) in the top right to send selected terms with their source sentences to the card queue.

![Japanese reading and vocabulary marking view with furigana enabled](docs/screenshots/reading-furigana-on.png)

<details>
<summary>View the same document with furigana hidden</summary>

![Same Japanese document with furigana hidden while keeping vocabulary highlights](docs/screenshots/reading-furigana-off.png)

</details>

### 2. Anki Card Maker Workbench

#### Material Import & Card Queue

Use the left panel to upload `.md` files (optionally validating an existing CSV template) or paste text directly. The right panel manages queued terms with search filtering, select-all, manual card creation, combining separated Japanese sentence marks into a **grammar card** (`合成一张语法卡`), batch **AI Generate** (`AI 生成卡片`), and **Create Drafts** (`创建草稿`).

![Anki Card Maker workbench showing material import and Japanese card queue](docs/screenshots/anki-workbench.png)

#### Card Editor, Audio Synthesis, Live Preview & Export

Review and refine every field in the editor—headword, Tokyo pitch accent (with one-click **Apply Dictionary Accent** / `采用词典音调`), headword reading, loanword origin, part of speech, example highlight, Chinese meaning, example sentence with furigana, inflection notes, and translation—with edits saved incrementally. The pronunciation toolbar lets you switch female/male voices, toggle **Example Audio** (`生成例句发音`), run single-card or concurrent batch audio generation (skipping cached clips while keeping other cards editable), re-record individual clips, and preview playback in page. Check the live front/back previews at the bottom, set your target deck, and export as **ZIP (WeChat transfer)**, **APKG**, or **CSV**.

![Anki card editor showing export controls, TTS audio synthesis, fields, and live front/back previews](docs/screenshots/anki-editor.png)

### 3. Finished Anki Card

This card comes from **リラックスして** marked in the reading view above. Cards include a warm off-white paper theme with automatic Anki night-mode support:

- **Front**: Displays the headword **リラックス** and the original podcast sentence (with **リラックスして** bolded), without spoiling the reading or definition.
- **Back**: Keeps the matching headword **リラックス**, followed by the loanword origin and Tokyo pitch accent (`relax ②`), part of speech (`名词；サ变动词；自动词`), Chinese meaning, inflection breakdown, ruby-annotated example sentence, Chinese translation, and audio replay buttons for both the word and the sentence.

| Anki Card Front | Anki Card Back |
| --- | --- |
| ![Anki card front showing リラックス and the podcast sentence](docs/screenshots/anki-front.png) | ![Anki card back showing リラックス, loanword origin, pitch accent, part of speech, meaning, inflection, furigana example, and audio buttons](docs/screenshots/anki-back.png) |

Download and import the [Japanese Demo Deck (.apkg)](examples/japanese-demo.apkg?raw=true) directly into Anki to try the layout and audio. The excerpt is from [*Tanaka Radio* Episode 1](https://www.bilibili.com/video/BV1xggEeLEyV/?p=1).

<details>
<summary>View the Video Subtitle Extraction screen</summary>

Supports switching between Bilibili links (with live Cookie status detection) and local video files, optional start/end time ranges, and a 4-stage live processing pipeline.

![Video subtitle extraction interface showing Bilibili/local video input, time range, and progress pipeline](docs/screenshots/video-workspace.jpg)

</details>

## Quick Start

The commands below run in Windows PowerShell and have been verified on Python 3.13.

```powershell
git clone https://github.com/l-649/anki-language-assistant.git
cd anki-language-assistant
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m anki_app.launcher
```

The launcher picks a free local port, opens your browser automatically, and exits cleanly once all app tabs are closed. On Windows, after installing dependencies, you can also:

- Double-click `启动语言学习助手.vbs` to launch silently without a console window;
- Run `创建桌面快捷方式.bat` to create a desktop shortcut.

### 3-Step Walkthrough

On first launch, switch the top-right language selector to **Japanese** (`日语`):

1. **Extract vocabulary**: Open **Anki Card Maker** (`Anki 制卡`), upload the [Japanese podcast Markdown](examples/japanese.md), and click **Extract Vocabulary** (`提取生词`)—or upload any `.md` file with `**bolded terms**`, or mark words in the corpus library first.
2. **Generate & review cards**: Select queued items and click **Create Drafts** (`创建草稿`) to fill them manually, or configure DeepSeek and click **AI Generate** (`AI 生成卡片`). Generate word/example audio as needed and inspect the live previews.
3. **Export & import into Anki**: Enter your target deck name and download **APKG** (or **ZIP** for easy transfer to mobile via WeChat), then open **File → Import** in Anki. For two-column **CSV** exports, choose comma-separated, enable **Allow HTML**, and map the two columns to Front and Back.

## Optional Configuration

Copy `.env.example` to `.env` in the project root, fill in the keys you need, and restart the app:

| Variable | Purpose |
| --- | --- |
| `DEEPSEEK_API_KEY` | Enables AI card generation, translation, text formatting, image OCR, audio transcription (ASR), document narration, and speech synthesis (TTS). Submitted content is sent to DeepSeek when these features are used. |
| `VOICEVOX_URL` | Optional **VOICEVOX Nemo** engine URL (defaults to `http://127.0.0.1:50021`) for pitch-accurate Japanese headword pronunciation. On Windows, if the official CPU engine is extracted to `.tools/voicevox-nemo/windows-cpu/`, the app starts it automatically on first use. |
| `DEEPSEEK_MODEL` | Chat model name (defaults to `deepseek-flash`). Adjust according to models available on your account. |
| `DEEPSEEK_VISION_MODEL` | Vision model for image OCR and screen-subtitle OCR. Leave blank to inherit `DEEPSEEK_MODEL`. |
| `BILIBILI_SESSDATA` / `BILIBILI_COOKIES_FILE` | Enables fetching login-gated Bilibili subtitles (`cookies.txt` takes precedence over `SESSDATA`). The UI checks cookie validity automatically. |
| `BILIBILI_PROXY` | Proxy setting for Bilibili requests: leave blank to use the system/environment proxy, or set `direct` to bypass proxies. |

Additional runtime notes:

- **FFmpeg**: Video subtitle processing, MP3 pronunciation encoding, and document narration assembly require `ffmpeg` and `ffprobe` on your system `PATH` or inside `.tools/ffmpeg/bin/`.
- **VOICEVOX Nemo (Japanese headword audio)**: Japanese headword clips are synthesized via a local or remote VOICEVOX Nemo engine with explicit Tokyo pitch accent control. Exported Japanese `.apkg` cards automatically include `VOICEVOX Nemo` attribution on the back, and existing legacy clips remain playable and exportable until replaced. Japanese example sentences, English audio, and document narration use DeepSeek TTS.
- **Bundled card audio**: Click **Generate Current Audio** (`生成本卡发音`) or **Batch Generate Audio** (`批量生成发音`) before exporting `.apkg` or `.zip` to embed cached MP3 clips. Uncheck **Example Audio** (`生成例句发音`) to synthesize and package headword clips only. CSV exports contain text/HTML only.

## English Learning Support

Switch the top language selector to **English** (`英语`) to run the same reading, narration, marking, audio, and Anki export workflow with [examples/english.md](examples/english.md). English cards include **American IPA, part of speech, Chinese definitions, verb inflection notes, and bilingual examples**, stored separately from Japanese data.

## Local Data & Tests

- **Local storage**: Corpus documents (`subtitles.sqlite3`), card queues/drafts (`anki_workspace.sqlite3`), card pronunciation cache (`pronunciations/`), and document narration audio (`narrations/`) are stored locally under `data/`.
- **Run tests**:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

FFmpeg integration tests run automatically when `ffmpeg` and `ffprobe` are detected on the system.

Released under the [MIT License](LICENSE).
