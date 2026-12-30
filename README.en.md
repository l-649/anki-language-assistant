# Anki Language Assistant

[简体中文](README.md) | English

A local web app for immersion-based language learning: turn **video subtitles, screenshots/photos, Chinese translations, or raw foreign-language text** into clean reading materials, mark unfamiliar words as you read, and export context-rich **Anki flashcards** with synthesized audio.

The app runs in your local browser with a Simplified Chinese interface and light/dark theme support. It is primarily built for **Japanese** learners and also supports **English**, keeping each language's corpus library, card queue, and card templates completely separate.

## Core Features

| Module | What It Does |
| --- | --- |
| **Video Subtitles** | Paste a public **Bilibili URL** or upload a **local video** (MP4, MKV, MOV, WebM, AVI, etc.), optionally trimming to a start/end time range. Extracts existing target-language subtitles first (with multi-track selection and preview); when unavailable, falls back to DeepSeek audio transcription (with pause, resume, and retry) or on-screen subtitle OCR. Outputs both a paragraph-formatted **Reading Markdown** and a timestamped **Subtitle Markdown**. |
| **Image OCR** | Click, drag and drop, or press `Ctrl+V` to paste screenshots directly, with multi-image batch recognition (PNG, JPG, WebP, GIF). Optional "target-language text only" filter ignores Chinese annotations and UI clutter. Mark vocabulary immediately, download `.md`, create a new corpus document, or append to an existing one. |
| **Translate & Organize** | **Chinese Translation**: translates Chinese text into natural Japanese or English reading Markdown.<br>**Direct Paste**: formats raw Japanese or English text (line breaks, paragraphs, headings) while strictly preserving original wording and existing bold marks. Save the full result or a selected excerpt to the corpus library. |
| **Corpus Library & Reading** | Persists all saved documents locally in SQLite so you can reopen and edit anytime. Switch between **Reading & Marking** and **Markdown Source** views or enter **Fullscreen Reading**. Highlight words via selection or `Ctrl+B` (plus touch tap-marking) with live character/word-mark counts. Japanese reading includes a one-click **Furigana toggle**. Click **Create Cards / Add to Queue** to filter marked terms and attach their original sentences automatically. |
| **Anki Card Maker & Export** | Import marked terms from any module, upload `.md` files (with optional CSV template validation), paste text directly, or add cards manually. Search, batch-select, **AI-generate cards**, or **create drafts**. The editor supports full-field editing, single-card AI completion, keyboard navigation (`Alt+←` / `Alt+→`), and **live front/back previews**. Built-in female/male **TTS audio generation** (word + example sentence, in-page playback, single-clip regeneration, local caching). Export to a custom target deck (including `::` subdecks) as **APKG**, **WeChat-friendly ZIP**, or **CSV**. |

## Interface & Workflow Walkthrough

The screenshots below follow a single excerpt from the *Tanaka Radio* (`田中ラジオ`) podcast all the way from reading and marking to finished Anki cards.

### 1. Japanese Reading & Marking (Toggleable Furigana)

Open a Japanese document in the **Corpus Library** (`语料库`), select a phrase and click **Mark Vocabulary** (`标记生词`) or press `Ctrl+B` to highlight it. Toggle **Furigana** (`假名注音`) on or off anytime to test kanji reading. Click **Make Cards** (`制卡`) in the top right to send selected terms with their source sentences to the card queue.

![Japanese reading and vocabulary marking view with furigana enabled](docs/screenshots/reading-furigana-on.png)

<details>
<summary>View the same document with furigana hidden</summary>

![Same Japanese document with furigana hidden while keeping vocabulary highlights](docs/screenshots/reading-furigana-off.png)

</details>

### 2. Anki Card Maker Workbench

#### Material Import & Card Queue

Use the left panel to upload `.md` files (optionally validating an existing CSV template) or paste text directly. The right panel manages queued terms with search filtering, select-all, manual card creation, batch **AI Generate** (`AI 生成卡片`), and **Create Drafts** (`创建草稿`).

![Anki Card Maker workbench showing material import and Japanese card queue](docs/screenshots/anki-workbench.png)

#### Card Editor, Audio Synthesis, Live Preview & Export

Review and refine every field in the editor—headword, Tokyo pitch accent, headword reading, loanword origin, part of speech, example highlight, Chinese meaning, example sentence with furigana, inflection notes, and translation. Generate female or male TTS audio for both the headword and example sentence and preview playback right in the page. Check the live front/back previews at the bottom, set your target deck, and export as **ZIP (WeChat transfer)**, **APKG**, or **CSV**.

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
| `DEEPSEEK_API_KEY` | Enables AI card generation, translation, text formatting, image OCR, audio transcription (ASR), and speech synthesis (TTS). Submitted content is sent to DeepSeek when these features are used. |
| `DEEPSEEK_MODEL` | Chat model name (defaults to `deepseek-flash`). Adjust according to models available on your account. |
| `DEEPSEEK_VISION_MODEL` | Vision model for image OCR and screen-subtitle OCR. Leave blank to inherit `DEEPSEEK_MODEL`. |
| `BILIBILI_SESSDATA` / `BILIBILI_COOKIES_FILE` | Enables fetching login-gated Bilibili subtitles (`cookies.txt` takes precedence over `SESSDATA`). The UI checks cookie validity automatically. |
| `BILIBILI_PROXY` | Proxy setting for Bilibili requests: leave blank to use the system/environment proxy, or set `direct` to bypass proxies. |

Additional runtime notes:

- **FFmpeg**: Video subtitle processing and MP3 pronunciation encoding require `ffmpeg` and `ffprobe` on your system `PATH` or inside `.tools/ffmpeg/bin/`.
- **Bundled card audio**: Click **Generate Current Audio** (`生成本卡发音`) or **Batch Generate Audio** (`批量生成发音`) before exporting `.apkg` or `.zip` to embed cached MP3 clips. CSV exports contain text/HTML only.

## English Learning Support

Switch the top language selector to **English** (`英语`) to run the same reading, marking, audio, and Anki export workflow with [examples/english.md](examples/english.md). English cards include **American IPA, part of speech, Chinese definitions, verb inflection notes, and bilingual examples**, stored separately from Japanese data.

## Local Data & Tests

- **Local storage**: Corpus documents (`subtitles.sqlite3`), card queues/drafts (`anki_workspace.sqlite3`), and pronunciation cache (`pronunciations/`) are stored locally under `data/`.
- **Run tests**:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

FFmpeg integration tests run automatically when `ffmpeg` and `ffprobe` are detected on the system.

Released under the [MIT License](LICENSE).
