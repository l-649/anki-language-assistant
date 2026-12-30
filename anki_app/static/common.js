"use strict";

const AppCommon = (() => {
  const ANKI_WORKSPACE_KEY = "anki-workspace-v1";
  const THEME_STORAGE_KEY = "anki-theme";
  const FURIGANA_STORAGE_KEY = "anki-ja-furigana";
  const KANJI_RE = /[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff々〆〇ヶ]/;
  const furiganaCache = new Map();
  const learningLanguage = document.body.dataset.learningLanguage === "ja" ? "ja" : "en";
  const materialLabel = learningLanguage === "ja" ? "日文" : "英文";
  const countUnit = learningLanguage === "ja" ? "字" : "词";

  const $ = (id) => document.getElementById(id);

  function languageStorageKey(key, language = learningLanguage) {
    return language === "ja" ? key + "-ja" : key;
  }

  function setLearningLanguage(language) {
    document.cookie = `anki-language=${language === "ja" ? "ja" : "en"}; path=/; max-age=31536000; SameSite=Lax`;
  }

  function initLanguageSwitch() {
    const select = $("learning-language");
    select.addEventListener("change", () => {
      setLearningLanguage(select.value);
      if ($("video-result")?.dataset.savedId !== undefined) {
        window.location.href = select.dataset.libraryUrl;
      } else {
        window.location.reload();
      }
    });
    window.addEventListener("pageshow", (event) => {
      const selected = document.cookie.split("; ").includes("anki-language=ja") ? "ja" : "en";
      if (event.persisted && selected !== learningLanguage) {
        window.location.reload();
      } else if (event.persisted) {
        refreshLanguageCounts();
      }
    });
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        refreshLanguageCounts();
      }
    });
  }

  function updateLanguageCounts(counts) {
    if (!counts || typeof counts !== "object") return;
    const select = $("learning-language");
    const navCount = $("nav-anki-count");
    if (!select) return;
    for (const option of select.options) {
      const count = Number(counts[option.value]) || 0;
      const label = option.value === "ja" ? "日语" : "英语";
      option.textContent = count && option.value !== learningLanguage ? `${label} (${count})` : label;
      if (option.value === learningLanguage && navCount) {
        navCount.textContent = count > 999 ? "999+" : String(count);
        navCount.hidden = !count;
        navCount.setAttribute("aria-label", `${count} 项待制卡内容`);
      }
    }
  }

  async function refreshLanguageCounts() {
    try {
      const counts = await requestJson("/api/workspace/counts", { cache: "no-store" });
      updateLanguageCounts(counts);
      return counts;
    } catch {
      return null;
    }
  }

  function showStatus(targetOrId, message = "", error = false) {
    const target = typeof targetOrId === "string" ? $(targetOrId) : targetOrId;
    if (!target) return;
    target.hidden = !message;
    target.textContent = message;
    target.classList.toggle("error", Boolean(error));
  }

  async function requireSuccess(response, fallback = "处理失败，请检查输入后重试。") {
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(typeof body?.detail === "string" ? body.detail : fallback);
    }
    return response;
  }

  async function postJson(url, body, fallback) {
    return requireSuccess(
      await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }),
      fallback
    );
  }

  async function requestJson(url, options = {}, fallback = "请求失败，请检查本地应用是否正在运行。") {
    const response = await fetch(url, options);
    const data = await response.json().catch(() => null);
    if (!response.ok || data === null) {
      throw new Error(typeof data?.detail === "string" ? data.detail : fallback);
    }
    return data;
  }

  function formatFileSize(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) return "";
    if (bytes < 1024) return bytes + " B";
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
    return (bytes / (1024 * 1024)).toFixed(1) + " MB";
  }

  function countBoldTerms(markdown) {
    if (!markdown) return 0;
    const matches = markdown.match(/(\*\*|__)(?=\S)(.+?)(?<=\S)\1/g);
    return matches ? matches.length : 0;
  }

  function toggleMarkdownBold(textarea) {
    const text = textarea.value;
    const selected = text.slice(textarea.selectionStart, textarea.selectionEnd);
    const term = selected.trim();
    textarea.focus();
    if (!term) return false;

    let start = textarea.selectionStart + selected.indexOf(term);
    let end = start + term.length;
    let replacement = `**${term}**`;
    const wrapped = term.match(/^(\*\*|__)([\s\S]+)\1$/);
    const surrounding = text.slice(start - 2, start);
    if (wrapped) {
      replacement = wrapped[2];
    } else if (["**", "__"].includes(surrounding) && text.slice(end, end + 2) === surrounding) {
      start -= 2;
      end += 2;
      replacement = term;
    }
    textarea.setRangeText(replacement, start, end, "select");
    return true;
  }

  function countWords(text) {
    if (!text) return 0;
    if (learningLanguage === "ja") {
      return text.match(/[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}]/gu)?.length || 0;
    }
    const matches = text.match(/[A-Za-z]+(?:['’-][A-Za-z]+)*/g);
    return matches ? matches.length : 0;
  }

  function downloadText(content, filename, mimeType = "text/markdown; charset=utf-8") {
    const blob = new Blob([content], { type: mimeType });
    downloadBlob(blob, filename);
  }

  function downloadBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function copyToClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.style.position = "fixed";
    textarea.style.opacity = "0";
    document.body.appendChild(textarea);
    textarea.select();
    document.execCommand("copy");
    textarea.remove();
  }

  function showToast(message, type = "info") {
    const region = $("toast-region");
    if (!region || !message) return;
    const toast = document.createElement("div");
    toast.className = "toast toast-" + type;
    toast.textContent = message;
    region.appendChild(toast);
    requestAnimationFrame(() => toast.classList.add("visible"));
    setTimeout(() => {
      toast.classList.remove("visible");
      setTimeout(() => toast.remove(), 220);
    }, 3000);
  }

  function setupDropzone(inputId, { inspectFile = null, onChange = null, onClear = null } = {}) {
    const input = $(inputId);
    const wrap = document.querySelector(`[data-dropzone="${inputId}"]`);
    if (!input || !wrap) return null;

    const emptyEl = wrap.querySelector("[data-dropzone-empty]");
    const cardEl = wrap.querySelector("[data-file-card]");
    const nameEl = wrap.querySelector("[data-file-name]");
    const metaEl = wrap.querySelector("[data-file-meta]");
    const replaceBtn = wrap.querySelector("[data-file-replace]");
    const clearBtn = wrap.querySelector("[data-file-clear]");

    let selectedFile = null;
    let inspectRevision = 0;

    function getFile() {
      return selectedFile || input.files?.[0] || null;
    }

    async function updateVisual(userTriggered = false) {
      const file = getFile();
      const revision = ++inspectRevision;
      if (emptyEl) emptyEl.hidden = Boolean(file);
      if (cardEl) cardEl.hidden = !file;

      if (file) {
        if (nameEl) nameEl.textContent = file.name;
        if (metaEl) {
          metaEl.textContent = formatFileSize(file.size) + " · 已就绪";
          metaEl.classList.remove("warn");
        }
        if (userTriggered) {
          showToast(`已选择：${file.name}`, "success");
        }
        if (inspectFile) {
          try {
            const info = await inspectFile(file);
            if (revision !== inspectRevision || !metaEl) return;
            if (info && info.text) {
              metaEl.textContent = info.text;
              metaEl.classList.toggle("warn", Boolean(info.warn));
            }
          } catch {
            // Keep basic size metadata if local inspection fails.
          }
        }
      } else if (metaEl) {
        metaEl.textContent = "";
        metaEl.classList.remove("warn");
      }

      if (onChange) onChange(file, userTriggered);
    }

    input.addEventListener("change", () => {
      selectedFile = (input.files && input.files[0]) || null;
      updateVisual(Boolean(selectedFile));
    });

    if (replaceBtn) {
      replaceBtn.addEventListener("click", () => {
        if (!input.disabled) input.click();
      });
    }

    if (clearBtn) {
      clearBtn.addEventListener("click", () => {
        if (input.disabled) return;
        selectedFile = null;
        input.value = "";
        updateVisual(false);
        if (onClear) onClear();
      });
    }

    ["dragenter", "dragover"].forEach((eventName) => {
      wrap.addEventListener(eventName, (event) => {
        event.preventDefault();
        if (!input.disabled) wrap.classList.add("dragging");
      });
    });

    ["dragleave", "dragend", "drop"].forEach((eventName) => {
      wrap.addEventListener(eventName, () => wrap.classList.remove("dragging"));
    });

    wrap.addEventListener("drop", (event) => {
      event.preventDefault();
      if (input.disabled) return;
      const files = event.dataTransfer?.files;
      if (files && files.length > 0) {
        selectedFile = files[0];
        try {
          const dt = new DataTransfer();
          dt.items.add(files[0]);
          input.files = dt.files;
        } catch {
          // Fallback to selectedFile when programmatic DataTransfer is disallowed.
        }
        updateVisual(true);
      }
    });

    updateVisual(false);
    return {
      getFile,
      replaceContent(text) {
        const file = getFile();
        selectedFile = new File([text], file.name, { type: "text/markdown" });
        updateVisual(false);
      },
      setDisabled(disabled) {
        input.disabled = disabled;
        if (replaceBtn) replaceBtn.disabled = disabled;
        if (clearBtn) clearBtn.disabled = disabled;
      },
    };
  }

  function setupReadingFullscreen(panel, onExit = () => {}) {
    const toggle = panel.querySelector(".fullscreen-toggle");
    const root = document.documentElement;
    const background = [];
    let opener;
    let scrollPosition;
    let native = false;

    function setActive(active) {
      if (panel.classList.contains("reading-fullscreen") === active) return;
      if (active) scrollPosition = window.scrollY;
      panel.querySelector(".selection-popover").hidden = true;
      panel.classList.toggle("reading-fullscreen", active);
      root.classList.toggle("reader-open", active);
      toggle.textContent = active ? "退出全屏" : "全屏阅读";
      toggle.setAttribute("aria-pressed", String(active));
      if (active) {
        opener = document.activeElement;
        for (let node = panel; node !== document.body; node = node.parentElement) {
          for (const other of node.parentElement.children) {
            if (other !== node && !other.inert && !other.matches("dialog, #toast-region")) {
              other.inert = true;
              background.push(other);
            }
          }
        }
        toggle.focus({ preventScroll: true });
        // Some mobile browsers force landscape when resuming native fullscreen.
        // The fixed reading panel already fills the viewport without changing orientation.
        const useViewport = navigator.userAgentData?.mobile || window.matchMedia("(pointer: coarse)").matches;
        if (!useViewport && document.fullscreenEnabled && !document.fullscreenElement) {
          native = true;
          root.requestFullscreen().catch(() => { native = false; });
        }
      } else {
        for (const other of background.splice(0)) other.inert = false;
        if (native && document.fullscreenElement === root) document.exitFullscreen().catch(() => {});
        native = false;
        onExit();
        opener?.focus({ preventScroll: true });
        window.scrollTo(0, scrollPosition);
      }
    }

    toggle.addEventListener("click", () => setActive(!panel.classList.contains("reading-fullscreen")));
    document.addEventListener("fullscreenchange", () => {
      if (native && !document.fullscreenElement) setActive(false);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !document.querySelector("dialog[open]")) setActive(false);
    });
    panel.querySelectorAll(".mark-button, .library-button").forEach((button) => {
      button.addEventListener("pointerdown", (event) => event.preventDefault());
    });
    return () => setActive(true);
  }

  function initThemeToggle() {
    const button = $("theme-toggle");
    if (!button) return;

    function currentTheme() {
      const explicit = document.documentElement.dataset.theme;
      if (explicit === "dark" || explicit === "light") return explicit;
      return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    }

    function applyTheme(theme, persist = false) {
      document.documentElement.dataset.theme = theme;
      button.setAttribute("aria-label", theme === "dark" ? "切换到浅色模式" : "切换到深色模式");
      if (persist) {
        try {
          localStorage.setItem(THEME_STORAGE_KEY, theme);
        } catch {}
      }
    }

    applyTheme(currentTheme(), false);
    button.addEventListener("click", () => {
      const next = currentTheme() === "dark" ? "light" : "dark";
      applyTheme(next, true);
    });
  }

  function readLegacySessionWorkspace(language = learningLanguage) {
    try {
      const key = languageStorageKey(ANKI_WORKSPACE_KEY, language);
      const workspace = JSON.parse(sessionStorage.getItem(key));
      if (workspace && ((workspace.candidates && workspace.candidates.length) || (workspace.cards && workspace.cards.length))) {
        return workspace;
      }
    } catch {}
    return null;
  }

  function clearLegacySessionWorkspace(language = learningLanguage) {
    try {
      sessionStorage.removeItem(languageStorageKey(ANKI_WORKSPACE_KEY, language));
    } catch {}
  }

  async function workspaceRequest(url, options, fallback) {
    const response = await fetch(url, options);
    if (response.status === 409) {
      const conflict = await response.json();
      if (conflict.workspace) {
        throw Object.assign(new Error(conflict.detail || fallback), { workspace: conflict.workspace });
      }
    }
    if (response.status === 404) {
      throw new Error("本地服务版本较旧，请关闭并重新启动应用后再试。");
    }
    await requireSuccess(response, fallback);
    return response.json();
  }

  async function saveAnkiWorkspace(workspace, {
    language = learningLanguage, expectedUpdatedAt = null, keepalive = false, compact = false, positionOnly = false,
  } = {}) {
    const path = positionOnly ? "/api/workspace/position" : compact ? "/api/workspace?compact=true" : "/api/workspace";
    const changes = positionOnly ? { activeId: workspace.activeId } : workspace;
    const data = await workspaceRequest(
      path,
      {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...changes, language, expected_updated_at: expectedUpdatedAt }),
        keepalive,
      },
      "无法保存待制卡清单，请检查本机磁盘空间和权限后重试。"
    );
    updateLanguageCounts(data.counts);
    return data;
  }

  async function loadAnkiWorkspace(language = learningLanguage) {
    const workspace = await workspaceRequest(
      `/api/workspace?language=${encodeURIComponent(language)}`,
      { cache: "no-store" },
      "无法读取本机待制卡清单，请检查本地应用是否正在运行。"
    );
    const legacy = readLegacySessionWorkspace(language);
    if (legacy) {
      if (!workspace.candidates?.length && !workspace.cards?.length) {
        try {
          const migrated = await saveAnkiWorkspace(legacy, { language, expectedUpdatedAt: workspace.updated_at });
          clearLegacySessionWorkspace(language);
          return migrated.workspace;
        } catch {
          // Keep legacy copy if migration fails so user does not lose data.
        }
      } else {
        clearLegacySessionWorkspace(language);
      }
    }
    return workspace;
  }

  async function appendAnkiCandidates(result, { language = learningLanguage } = {}) {
    const data = await workspaceRequest(
      "/api/workspace/candidates",
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          language,
          source_name: result.source_name || "未命名材料",
          candidates: result.candidates || [],
        }),
      },
      "无法保存到待制卡清单，请检查本机存储后重试。"
    );
    updateLanguageCounts(data.counts);
    return data;
  }

  function markdownForm(title, markdown) {
    const filename = title.toLowerCase().endsWith(".md") ? title : title + ".md";
    const form = new FormData();
    form.append("markdown", new File([markdown], filename, { type: "text/markdown" }));
    return form;
  }

  async function extractAnkiCandidates(form, signal) {
    form.set("language", learningLanguage);
    const response = await requireSuccess(await fetch("/api/extract", { method: "POST", body: form, signal }));
    return response.json();
  }

  async function sendToAnki(button, title, markdown, { saveSelected } = {}) {
    if (button.disabled) return;
    const feedback = $(button.dataset.ankiFeedback);
    const status = feedback.querySelector('[role="status"]');
    const link = feedback.querySelector("a");
    feedback.classList.remove("error");
    link.hidden = true;
    status.textContent = saveSelected ? "" : "正在提取并保存标注词条…";
    feedback.hidden = Boolean(saveSelected);
    button.disabled = true;
    try {
      let saved;
      if (saveSelected) {
        saved = await saveSelected(markdownForm(title, markdown));
        if (!saved) return;
        updateLanguageCounts(saved.counts);
      } else {
        const result = await extractAnkiCandidates(markdownForm(title, markdown));
        saved = result.candidates.length ? await appendAnkiCandidates(result) : { found: 0 };
      }
      const { found } = saved;
      feedback.hidden = false;
      if (!found) {
        status.textContent = "请先选中单词或短语并标为生词。";
      } else {
        const added = saved.added;
        const duplicates = found - added;
        const total = Number(saved.counts?.[learningLanguage]) || saved.workspace?.candidates?.length || found;
        status.textContent = added
          ? `已保存到待制卡清单（新增 ${added} 个，共 ${total} 项），退出后也会保留。${duplicates ? `已有 ${duplicates} 个相同词条。` : ""}`
          : `这 ${found} 个词条已在待制卡清单中。`;
        link.hidden = false;
      }
    } catch (error) {
      feedback.hidden = false;
      feedback.classList.add("error");
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  function isFuriganaEnabled() {
    if (learningLanguage !== "ja") return false;
    try {
      return localStorage.getItem(FURIGANA_STORAGE_KEY) !== "0";
    } catch {
      return true;
    }
  }

  function setFuriganaEnabled(enabled) {
    try {
      localStorage.setItem(FURIGANA_STORAGE_KEY, enabled ? "1" : "0");
    } catch {}
  }

  function toFuriganaSpans(pairs) {
    const spans = [];
    let offset = 0;
    for (const pair of pairs) {
      const base = String(pair[0] || "");
      const reading = String(pair[1] || "");
      if (!base) continue;
      spans.push({ start: offset, end: offset + base.length, base, reading });
      offset += base.length;
    }
    return spans;
  }

  function getCachedFurigana(text) {
    if (learningLanguage !== "ja" || !text) return null;
    if (!KANJI_RE.test(text)) return [{ start: 0, end: text.length, base: text, reading: "" }];
    return furiganaCache.get(text) || null;
  }

  async function fetchFuriganaBlocks(blocks) {
    if (learningLanguage !== "ja" || !Array.isArray(blocks) || !blocks.length) return false;
    const missing = [];
    const seen = new Set();
    for (const block of blocks) {
      if (!block || !KANJI_RE.test(block) || furiganaCache.has(block) || seen.has(block)) continue;
      seen.add(block);
      missing.push(block);
    }
    if (!missing.length) return false;

    const batchSize = 400;
    let updated = false;
    for (let i = 0; i < missing.length; i += batchSize) {
      const chunk = missing.slice(i, i + batchSize);
      const data = await requestJson(
        "/api/furigana",
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ blocks: chunk }),
        },
        "无法生成假名注音。"
      );
      const annotated = Array.isArray(data?.blocks) ? data.blocks : [];
      for (let j = 0; j < chunk.length; j += 1) {
        const source = chunk[j];
        const pairs = annotated[j];
        if (!Array.isArray(pairs)) continue;
        const spans = toFuriganaSpans(pairs);
        const joined = spans.map((item) => item.base).join("");
        if (joined === source) {
          furiganaCache.set(source, spans);
          updated = true;
        }
      }
    }
    return updated;
  }

  function appendTextWithFurigana(container, text, offsetInBlock, furiganaSpans) {
    if (!text) return;
    if (!furiganaSpans || !furiganaSpans.length) {
      container.append(document.createTextNode(text));
      return;
    }
    const sliceStart = offsetInBlock;
    const sliceEnd = offsetInBlock + text.length;
    let cursor = sliceStart;
    for (const span of furiganaSpans) {
      if (span.end <= sliceStart) continue;
      if (span.start >= sliceEnd) break;
      if (span.start > cursor) {
        container.append(document.createTextNode(text.slice(cursor - sliceStart, span.start - sliceStart)));
      }
      const partStart = Math.max(sliceStart, span.start);
      const partEnd = Math.min(sliceEnd, span.end);
      const partText = text.slice(partStart - sliceStart, partEnd - sliceStart);
      if (span.reading && partStart === span.start && partEnd === span.end) {
        const ruby = document.createElement("ruby");
        ruby.append(document.createTextNode(partText));
        const rt = document.createElement("rt");
        rt.textContent = span.reading;
        ruby.append(rt);
        container.append(ruby);
      } else {
        container.append(document.createTextNode(partText));
      }
      cursor = partEnd;
    }
    if (cursor < sliceEnd) {
      container.append(document.createTextNode(text.slice(cursor - sliceStart)));
    }
  }

  function plainOffsetAt(container, targetNode, targetOffset) {
    const boundary = document.createRange();
    boundary.setStart(targetNode, targetOffset);
    boundary.collapse(true);
    const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
    let offset = 0;
    let node;
    while ((node = walker.nextNode())) {
      if (node.parentElement?.closest("rt, rp")) continue;
      if (node === targetNode) {
        offset += targetOffset;
        break;
      }
      const len = node.nodeValue.length;
      if (boundary.comparePoint(node, len) <= 0) {
        offset += len;
      } else {
        break;
      }
    }
    return offset;
  }

  function getPlainSelectionOffsets(container, range) {
    const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
    let fullPlain = "";
    let node;
    while ((node = walker.nextNode())) {
      if (node.parentElement?.closest("rt, rp")) continue;
      fullPlain += node.nodeValue;
    }
    return {
      fullPlain,
      plainStart: plainOffsetAt(container, range.startContainer, range.startOffset),
      plainEnd: plainOffsetAt(container, range.endContainer, range.endOffset),
    };
  }

  function getReadingMark(blockIdx, block, start, end) {
    if (start < 0 || start >= end || end > block.charMap.length) return null;
    let cutStart = block.charMap[start].start;
    let cutEnd = block.charMap[end - 1].end;
    const insideBold = block.segments.find(
      (seg) => seg.kind === "bold" && cutStart >= seg.innerStart && cutEnd <= seg.innerEnd
    );
    for (const seg of block.segments) {
      if (seg.kind !== "bold" || seg.rawStart >= cutEnd || seg.rawEnd <= cutStart) continue;
      cutStart = Math.min(cutStart, seg.rawStart);
      cutEnd = Math.max(cutEnd, seg.rawEnd);
    }
    let previewStart = start;
    let previewEnd = end;
    while (previewStart > 0 && block.charMap[previewStart - 1].start >= cutStart) previewStart--;
    while (previewEnd < block.charMap.length && block.charMap[previewEnd].end <= cutEnd) previewEnd++;
    return { blockIdx, block, cutStart, cutEnd, insideBold, previewStart, previewEnd };
  }

  function initClientSession() {
    if (document.body?.dataset?.sessionTracking !== "1" || typeof EventSource === "undefined") {
      return;
    }
    const source = new EventSource("/api/client-session");
    const close = () => source.close();
    window.addEventListener("pagehide", close);
    window.addEventListener("beforeunload", close);
  }

  document.addEventListener("DOMContentLoaded", () => {
    initLanguageSwitch();
    initThemeToggle();
    initClientSession();
  });

  return {
    $,
    learningLanguage,
    materialLabel,
    countUnit,
    languageStorageKey,
    setLearningLanguage,
    showStatus,
    requireSuccess,
    postJson,
    requestJson,
    formatFileSize,
    countBoldTerms,
    toggleMarkdownBold,
    countWords,
    downloadText,
    downloadBlob,
    copyToClipboard,
    showToast,
    setupDropzone,
    setupReadingFullscreen,
    loadAnkiWorkspace,
    saveAnkiWorkspace,
    appendAnkiCandidates,
    markdownForm,
    extractAnkiCandidates,
    sendToAnki,
    isFuriganaEnabled,
    setFuriganaEnabled,
    getCachedFurigana,
    fetchFuriganaBlocks,
    appendTextWithFurigana,
    getPlainSelectionOffsets,
    getReadingMark,
  };
})();
