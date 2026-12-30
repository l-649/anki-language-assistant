# 语言学习助手

把视频字幕、图片文字或译文整理成学习材料，边读边标词，再带着原句做成 Anki 卡片。应用在本机浏览器中运行，界面为简体中文，以日语学习为主，也支持英语。

## 功能

| 入口 | 怎么用 |
| --- | --- |
| **视频字幕** | 粘贴 Bilibili 链接或上传本地视频，可指定开始和结束时间。优先读取目标语言的已有字幕，缺少可用字幕时可用 DeepSeek 转写音频，或用画面字幕识别补充。结果可保存到语料库，也可下载按段落整理的阅读版和带时间戳的字幕版 Markdown。 |
| **翻译与整理** | 在「中文翻译」粘贴中文，译成当前选择的日语或英语。在「直接粘贴」放入日文或英文原文，整理成 Markdown 阅读稿。可保留整篇结果，也可选中一段，新建语料文档或追加到已有文档。 |
| **图片识别** | 上传截图或照片，提取日文或英文文字，检查识别结果后可标词、下载 Markdown 或加入语料库。 |
| **语料库与 Anki 制卡** | 在本地保存和重开文档，阅读时标出生词。将带原句的词条加入待制卡清单，手动填写或用 AI 补全，然后预览并导出 `.apkg` 或 CSV。 |

## 日语阅读与制卡

在「语料库」打开日语文档，选中文字并点击「标记生词」，也可以按 `Ctrl+B`。标词会高亮，保存后可继续编辑或加入「待制卡」。下图以《田中ラジオ》播客的语料节选为例，点击「假名注音」可隐藏或重新显示汉字上方的读音。

![日语语料库的阅读标词界面，开启假名注音](docs/screenshots/reading-furigana-on.png)

<details>
<summary>查看同一篇文档关闭假名注音后的效果</summary>

![同一篇日语材料关闭假名注音，保留生词高亮](docs/screenshots/reading-furigana-off.png)

</details>

成品卡片取自上图标出的「リラックスして」。正面显示「リラックス」和播客原句，背面显示完整词形「リラックスする」、サ变动词的分类、词源、变形说明和例句译文。

| Anki 卡片正面 | Anki 卡片背面 |
| --- | --- |
| ![Anki 卡片正面，リラックス和播客原句](docs/screenshots/anki-front.png) | ![Anki 卡片背面，完整词形、词性、释义和发音按钮](docs/screenshots/anki-back.png) |

可将 [日语示例牌组](examples/japanese-demo.apkg?raw=true) 直接导入 Anki。背面两个播放按钮对应合成的词条发音和例句朗读。语料节选来自 [《田中ラジオ》第 1 集](https://www.bilibili.com/video/BV1xggEeLEyV/?p=1)。

## 快速开始

以下命令在 Windows PowerShell 中运行，已用 Python 3.13 验证。

```powershell
git clone https://github.com/l-649/anki-language-assistant.git
cd anki-language-assistant
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m anki_app.launcher
```

启动器会自动打开浏览器。完成安装后，也可双击 `启动语言学习助手.vbs`。首次使用时，在页面顶部将「学习语言」切换为「日语」。

1. 打开「Anki 制卡」，在「导入材料」上传 [播客例句 Markdown](examples/japanese.md)，点击「提取生词」。也可以上传自己的 `.md` 文件，用 `**生词**` 预先标记。
2. 在待制卡清单选择词条，点击「创建草稿」并填写卡片，或配置 DeepSeek 后点击「AI 生成卡片」。如从语料库开始，先在阅读页面点击「制卡」并选择要加入待制卡清单的词条。
3. 查看正反面预览，导出 `.apkg`，在 Anki 中通过「文件 → 导入」打开。也可以导出两字段 CSV。导入 CSV 时将两列映射到正面和背面，并启用 HTML。

### 可选配置

- **DeepSeek**。将 `.env.example` 复制为 `.env`，填写 `DEEPSEEK_API_KEY`，根据账号可用的模型设置 `DEEPSEEK_MODEL` 和 `DEEPSEEK_VISION_MODEL`，再重启应用。AI 制卡、整理与翻译、OCR、语音转写和发音合成需要相应的接口。调用这些功能时，相关材料会发送至 DeepSeek。
- **FFmpeg**。处理视频时需要 `ffmpeg` 和 `ffprobe`。将两者加入 `PATH`，或放进项目的 `.tools/ffmpeg/bin/`。部分 Bilibili 字幕需要登录，可按 `.env.example` 配置。
- **卡片音频**。在导出 `.apkg` 前生成词条或例句发音，导出时会打包已生成的音频。

## 英语支持

把顶部「学习语言」切换为「英语」后，可用 [英语示例 Markdown](examples/english.md) 走相同的标词、制卡和导入流程。英语卡片支持国际音标、词性、中文释义和双语例句。两个语言的语料库与待制卡清单独立保存。

## 本地数据与测试

语料库、制卡草稿和发音缓存保存在项目下的 `data/`。运行测试请使用 `.\.venv\Scripts\python.exe -m unittest discover -s tests`。FFmpeg 集成测试在系统检测到 FFmpeg 和 ffprobe 时运行。

项目代码采用 [MIT 许可证](LICENSE)。
