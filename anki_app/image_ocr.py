"""Image validation, DeepSeek Vision English OCR, and Markdown rendering."""

from __future__ import annotations

import base64
import json
import re
import time
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher

import httpx

from .deepseek import ENDPOINT, api_key, vision_model_name
from .languages import Language, MATERIAL_LABELS
from .markdown_source import clean_extracted_markdown, plain_text
from .utils import safe_stem
from .subtitle_language import filter_subtitle_text


IMAGE_FILE_LIMIT = 10 * 1024 * 1024
MAX_IMAGES_PER_BATCH = 10
VISION_KEY_MISSING = "图片文字识别需要 DeepSeek API Key。请在 .env 中配置后重启应用。"

ENGLISH_ONLY_PROMPT = """你是一个精准的英语学习材料提取工具。请仔细识别图片中的英文文本，并整理为干净的 Markdown 正文。
要求：
1. 只提取图片中的英文正文内容，忽略中文翻译或注释、手机状态栏、时间电量、页码、水印、应用界面按钮和装饰性符号。
2. 忠实保留原文英文措辞、标点和拼写，不要翻译、不要总结、不要改写，也不要编造图片中不存在的内容。
3. 将因窄列排版或截图造成的句中硬换行合并为流畅自然的英文段落；保留原有的小标题、列表项或对话分段结构。
4. 不要自动添加一级文档标题（# 标题），也不要用 ```markdown 代码块包裹结果；直接输出整理后的 Markdown 正文。
5. 如果图片中完全没有可识别的英文文本，只输出空内容。"""

ALL_TEXT_PROMPT = """你是一个精准的学习材料提取工具。请仔细识别图片中的全部可读文本，并整理为干净的 Markdown 正文。
要求：
1. 忠实保留图片中的正文内容（忽略手机状态栏、时间电量、水印和无关界面按钮），不要改写或编造。
2. 合并因窄列排版造成的句中硬换行，保留原有标题、段落和列表结构。
3. 不要自动添加一级文档标题（# 标题），也不要用 ```markdown 代码块包裹结果；直接输出整理后的 Markdown 正文。
4. 如果图片中没有可识别的文字，只输出空内容。"""

VIDEO_SUBTITLE_OCR_PROMPT = """这张图片是由同一段视频按时间顺序从上到下拼接的底部字幕区域截图（每条为连续时间点的画面底部）。
请按从上到下的顺序，精准识别并提取画面中出现的{material}字幕文本。
要求：
1. 只提取实际对白或旁白的{material}字幕。忽略片头片尾职员名单（如脚本、分镜、演出、人名）、片名、中文翻译、注释、水印、台标和背景文字。
2. 逐条检查每一张截图，即使只出现一帧的短字幕也须提取。相邻截图显示同一句字幕时只输出一次，即使个别字符识别存在差异也应对照画面，选出原文。
3. 忠实保留原{material}措辞、拼写和标点，不要翻译、不要改写、不要编造。
4. 只返回 JSON 对象，格式为 {{"lines": ["第一句字幕", "第二句字幕"]}}。
5. 如果图中没有任何{material}字幕，返回 {{"lines": []}}。"""

_OCR_COMPARE_STRIP_RE = re.compile(r"[\s。．.！？!?…、，,「」『』（）()\"'”’]+")
_JA_LINE_TERMINATOR_RE = re.compile(r"[。！？!?…]$")

_VISION_HTTP_MESSAGES = {
    400: "DeepSeek 无法识别这张图片的格式或内容，请更换清晰图片重试。",
    401: "DeepSeek 认证失败，请检查 .env 中的 DEEPSEEK_API_KEY。",
    402: "DeepSeek 账户余额不足，请充值后重试。",
    403: "当前 DeepSeek 账户无法使用图片识别接口。",
    413: "图片体积超过 DeepSeek 接口限制，请压缩图片后重试。",
    429: "DeepSeek 请求过于频繁，请稍后重试。",
    503: "DeepSeek 图片识别服务繁忙，请稍后重试。",
    504: "DeepSeek 图片识别超时，请重试。",
}

class ImageOCRError(Exception):
    """Error raised when image validation or DeepSeek vision extraction fails."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


def detect_image_mime(data: bytes) -> str:
    """Detect supported image MIME type from raw file magic bytes."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise ImageOCRError("仅支持 PNG、JPEG、WebP 或 GIF 格式的图片。", status_code=400)


def render_image_markdown(title: str, body: str) -> str:
    """Build a standalone Markdown document from a document title and extracted body."""
    clean_title = safe_stem(title, default="图片材料", max_length=100)
    clean_body = clean_extracted_markdown(body)
    if not clean_body:
        return f"# {clean_title}\n"
    return f"# {clean_title}\n\n{clean_body}\n"


def extract_image_english(data: bytes, *, english_only: bool = True, language: Language = "en") -> str:
    """Send an image to DeepSeek Vision and return extracted Markdown body text."""
    if not data:
        raise ImageOCRError("图片文件为空。", status_code=400)
    if len(data) > IMAGE_FILE_LIMIT:
        raise ImageOCRError("单张图片请控制在 10 MB 以内。", status_code=413)

    mime = detect_image_mime(data)
    key = api_key()
    if not key:
        raise ImageOCRError(VISION_KEY_MISSING, status_code=503)

    encoded = base64.b64encode(data).decode("ascii")
    material = MATERIAL_LABELS[language]
    system_prompt = ENGLISH_ONLY_PROMPT.replace("英文", material) if english_only else ALL_TEXT_PROMPT
    if english_only and language == "ja":
        system_prompt += "\n日文正文包含汉字、平假名、片假名及必要的字母数字；必须保留正文中的汉字。忽略独立的中文译文或注释。"
    user_prompt = f"请提取这张图片中的{material}正文并整理为 Markdown。" if english_only else "请提取这张图片中的全部文字并整理为 Markdown。"

    try:
        response = httpx.post(
            ENDPOINT,
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": vision_model_name(),
                "thinking": {"type": "disabled"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": user_prompt},
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:{mime};base64,{encoded}"},
                            },
                        ],
                    },
                ],
            },
            timeout=httpx.Timeout(120, connect=15),
        )
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        mapped_status = 502 if status >= 500 else (400 if status == 400 else 502)
        raise ImageOCRError(
            _VISION_HTTP_MESSAGES.get(status, f"DeepSeek 图片识别失败（HTTP {status}），请稍后重试。"),
            status_code=mapped_status,
        ) from error
    except httpx.TimeoutException as error:
        raise ImageOCRError("等待 DeepSeek 图片识别超时，请重试。", status_code=504) from error
    except httpx.RequestError as error:
        raise ImageOCRError("无法连接 DeepSeek 图片识别服务，请检查网络后重试。", status_code=502) from error
    except ImportError as error:
        raise ImageOCRError("当前网络使用 SOCKS 代理，请重新安装项目依赖后重试。", status_code=500) from error

    try:
        choice = response.json()["choices"][0]
        content = choice["message"]["content"]
        if not isinstance(content, str):
            raise ValueError
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise ImageOCRError("DeepSeek 返回的图片识别内容格式异常，请重试。", status_code=502) from error

    return clean_extracted_markdown(content)


def _ocr_compare_key(line: str) -> str:
    normalized = line.replace("～", "〜").replace("~", "〜").replace("－", "ー").casefold()
    return _OCR_COMPARE_STRIP_RE.sub("", normalized)


def _same_visible_caption(left: str, right: str) -> bool:
    if left == right:
        return True
    shorter, longer = sorted((len(left), len(right)))
    if shorter >= 4 and shorter / longer >= 0.7 and (left in right or right in left):
        return True
    # Long adjacent OCR readings that differ in very few characters usually
    # represent repeated frames of one subtitle, rather than new dialogue.
    return shorter >= 8 and SequenceMatcher(None, left, right, autojunk=False).ratio() >= 0.90


def merge_subtitle_ocr_lines(sheet_lines: list[list[str]], language: Language = "en") -> str:
    """Combine consecutive OCR observations, choosing the most frequent reading."""
    groups: list[list[tuple[str, str]]] = []
    for lines in sheet_lines:
        for raw in lines:
            line, _ = filter_subtitle_text(raw, language)
            line = plain_text(line)
            key = _ocr_compare_key(line)
            if not key:
                continue
            if groups and _same_visible_caption(groups[-1][0][0], key):
                groups[-1].append((key, line))
            else:
                groups.append([(key, line)])

    merged = []
    for group in groups:
        counts = Counter(key for key, _ in group)
        # Use the longest complete reading if the other observations are fragments.
        complete = [
            key for key in counts
            if not any(key != other and key in other for other in counts)
        ]
        best_key = max(complete, key=lambda key: (counts[key], len(key)))
        merged.append(max((line for key, line in group if key == best_key), key=len))

    if language == "ja":
        return "".join(line if _JA_LINE_TERMINATOR_RE.search(line) else f"{line}。" for line in merged)
    return " ".join(merged)


@dataclass(frozen=True)
class SubtitleLayoutSample:
    lines: list[str]
    bottom_line: bool


def _read_video_subtitles_vision(data: bytes, language: Language, *, inspect_layout: bool = False) -> SubtitleLayoutSample:
    """Read dialogue from the full subtitle area and optionally identify its layout."""
    if not data:
        return SubtitleLayoutSample([], False)
    mime = detect_image_mime(data)
    key = api_key()
    if not key:
        raise ImageOCRError(VISION_KEY_MISSING, status_code=503)

    encoded = base64.b64encode(data).decode("ascii")
    material = MATERIAL_LABELS[language]
    system_prompt = VIDEO_SUBTITLE_OCR_PROMPT.format(material=material)
    if language == "ja":
        system_prompt += "\n日文字幕包含汉字、平假名、片假名及必要标点；必须忠实保留原日文汉字与假名。若中日字幕上下排列，逐张确认日文原字幕所在行，只抄录该行；禁止抄录中文译文，禁止将中文翻译为日文充当字幕。"
    if inspect_layout:
        system_prompt += (
            "\n同时报告 bottom_line 布局标志。仅当多张截图中目标语种对白始终是紧贴每条截图底边"
            "的一行小字（完整字符位于单条截图高度的最后约1/5内），且另一语种译文在它上方、有明显分隔时，"
            "bottom_line 才为 true。多行字幕、位置不稳定、没有实际对白字幕或无法确认时必须为 false。"
            'JSON 格式为 {"lines":["实际对白"],"bottom_line":true}。'
        )

    try:
        for attempt in range(2):
            try:
                response = httpx.post(
                    ENDPOINT,
                    headers={"Authorization": f"Bearer {key}"},
                    json={
                        "model": vision_model_name(),
                        "thinking": {"type": "disabled"},
                        "response_format": {"type": "json_object"},
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": f"请提取这张拼接图中的所有{material}字幕并按 JSON 返回。"},
                                    {
                                        "type": "image_url",
                                        "image_url": {"url": f"data:{mime};base64,{encoded}"},
                                    },
                                ],
                            },
                        ],
                    },
                    timeout=httpx.Timeout(90, connect=15),
                )
                response.raise_for_status()
                choice = response.json()["choices"][0]
                if choice.get("finish_reason", "stop") != "stop":
                    raise ValueError("incomplete subtitle response")
                parsed = json.loads(choice["message"]["content"])
                if not isinstance(parsed, dict):
                    raise ValueError("invalid subtitle response")
                raw_lines = parsed["lines"]
                if not isinstance(raw_lines, list) or not all(isinstance(line, str) for line in raw_lines):
                    raise ValueError("invalid subtitle response")
                break
            except (KeyError, IndexError, TypeError, ValueError) as error:
                if attempt == 1:
                    raise ImageOCRError("DeepSeek 返回的画面字幕格式异常。", status_code=502) from error
                time.sleep(0.5)
            except (httpx.ConnectError, httpx.RemoteProtocolError):
                if attempt == 1:
                    raise
                time.sleep(0.5)
    except httpx.HTTPStatusError as error:
        status = error.response.status_code
        mapped_status = 502 if status >= 500 else (400 if status == 400 else 502)
        raise ImageOCRError(
            _VISION_HTTP_MESSAGES.get(status, f"DeepSeek 画面字幕识别失败（HTTP {status}）。"),
            status_code=mapped_status,
        ) from error
    except httpx.TimeoutException as error:
        raise ImageOCRError("等待 DeepSeek 画面字幕识别超时。", status_code=504) from error
    except httpx.RequestError as error:
        raise ImageOCRError("无法连接 DeepSeek 画面字幕识别服务。", status_code=502) from error
    except ImportError as error:
        raise ImageOCRError("当前网络使用 SOCKS 代理，请重新安装项目依赖后重试。", status_code=500) from error

    lines: list[str] = []
    for item in raw_lines:
        cleaned, _ = filter_subtitle_text(item, language)
        cleaned = plain_text(cleaned)
        if cleaned:
            lines.append(cleaned)
    return SubtitleLayoutSample(lines, bool(lines) and parsed.get("bottom_line") is True)


def _extract_video_subtitle_lines_vision(data: bytes, language: Language) -> list[str]:
    return _read_video_subtitles_vision(data, language).lines


def inspect_video_subtitle_layout(data: bytes, language: Language) -> SubtitleLayoutSample:
    return _read_video_subtitles_vision(data, language, inspect_layout=True)


_OCR_ENDPOINT = "https://api.deepseek.com/v1/tools/ocr"
_OCR_BOX = re.compile(r"<｜box｜>.*?<｜/box｜>", re.DOTALL)
_OCR_MARKER = re.compile(r"<｜[^｜]+｜>")


def extract_video_subtitle_lines(data: bytes, language: Language = "en", *, focused: bool = True) -> list[str]:
    """Read the original visible text using DeepSeek's dedicated OCR API.

    Dedicated OCR reads a verified, isolated subtitle row. Use contextual
    vision on the full subtitle band to distinguish dialogue from credits and translations.
    """
    if not data:
        return []
    if not focused:
        return _extract_video_subtitle_lines_vision(data, language)
    mime = detect_image_mime(data)
    key = api_key()
    if not key:
        raise ImageOCRError(VISION_KEY_MISSING, status_code=503)
    try:
        response = httpx.post(
            _OCR_ENDPOINT,
            headers={"Authorization": f"Bearer {key}"},
            data={"purpose": "text_recognition"},
            files={"file": ("sheet.jpg", data, mime)},
            timeout=httpx.Timeout(150, connect=15),
        )
        response.raise_for_status()
        pages = response.json()["pages"]
        if len(pages) != 1 or pages[0]["finish_reason"] != "stop":
            raise ValueError("incomplete OCR page")
        text = pages[0]["text"]
        if not isinstance(text, str):
            raise ValueError("invalid OCR text")
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError):
        return _extract_video_subtitle_lines_vision(data, language)

    text = _OCR_MARKER.sub("", _OCR_BOX.sub("", text))
    lines = []
    for raw in text.splitlines():
        cleaned, _ = filter_subtitle_text(raw, language)
        if cleaned:
            lines.append(plain_text(cleaned))
    if lines or not text.strip():
        return lines
    return _extract_video_subtitle_lines_vision(data, language)
