"use strict";

(() => {
  const {
    $,
    requestJson,
    formatFileSize,
    downloadText,
    copyToClipboard,
    showToast,
    sendToAnki,
    learningLanguage,
    materialLabel,
    languageStorageKey,
  } = AppCommon;

  const deepseekReady = document.body.dataset.deepseekReady === "true";
  const maxImageMb = Number(document.body.dataset.maxImageMb) || 10;
  const maxImageBytes = maxImageMb * 1024 * 1024;
  const maxImages = Number(document.body.dataset.maxImages) || 10;
  const workspaceKey = languageStorageKey("anki-image-workspace-v1");
  const ALLOWED_EXTENSIONS = new Set([".png", ".jpg", ".jpeg", ".webp", ".gif"]);
  const ALLOWED_MIMES = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);

  const fileInput = $("image-files");
  const dropzoneWrap = $("image-dropzone-wrap");
  const queueList = $("image-queue");
  const titleInput = $("image-doc-title");
  const englishOnlyCheck = $("image-english-only");
  const startBtn = $("image-start");
  const cancelBtn = $("image-cancel");
  const clearAllBtn = $("image-clear-all");
  const statusEl = $("image-status");
  const progressWrap = $("image-progress-wrap");
  const progressBar = $("image-progress");
  const progressLabel = $("image-progress-label");
  const progressPct = $("image-progress-pct");
  const resultPanel = $("image-result");
  const reader = setupReadingEditor("image", { onChange: rememberWorkspace, onViewChange: rememberWorkspace });
  setupLibraryDialog("image", reader, "image", () => titleInput.value.trim() || result.title);

  let nextItemId = 1;
  let queue = []; // [{ id, file, url }]
  let busy = false;
  let abortController = null;
  let result = null; // { title, originalMarkdown, imageCount, emptyCount }

  /* ---------- Utilities ---------- */
  function setStatus(message, error = false) {
    statusEl.textContent = message;
    statusEl.classList.toggle("error", Boolean(error));
  }

  function fileExtension(name) {
    const idx = (name || "").lastIndexOf(".");
    return idx >= 0 ? name.slice(idx).toLowerCase() : "";
  }

  function cleanStem(name) {
    const base = (name || "").replace(/^.*[\\/]/, "").replace(/\.[^.]+$/, "").trim();
    return base.replace(/[<>:"/\\|?*\x00-\x1f]/g, "_").replace(/^[.\s]+|[.\s]+$/g, "") || "图片材料";
  }

  function isSupportedImage(file) {
    if (!file) return false;
    if (file.type && ALLOWED_MIMES.has(file.type.toLowerCase())) return true;
    return ALLOWED_EXTENSIONS.has(fileExtension(file.name));
  }

  function rememberWorkspace() {
    const draft = {
      title: titleInput.value,
      englishOnly: englishOnlyCheck.checked,
      viewMode: reader.viewMode,
      result,
      editedMarkdown: result ? reader.markdown : null,
    };
    try {
      sessionStorage.setItem(workspaceKey, JSON.stringify(draft));
    } catch {
      // Ignore storage quota errors.
    }
  }

  function restoreWorkspace() {
    let draft;
    try {
      draft = JSON.parse(sessionStorage.getItem(workspaceKey));
    } catch {
      return;
    }
    if (!draft) return;
    if (typeof draft.title === "string") titleInput.value = draft.title;
    if (typeof draft.englishOnly === "boolean") englishOnlyCheck.checked = draft.englishOnly;
    if (draft.result && typeof draft.result.originalMarkdown === "string") {
      result = draft.result;
      showResultPanel({
        edited: typeof draft.editedMarkdown === "string" ? draft.editedMarkdown : result.originalMarkdown,
        view: draft.viewMode,
      });
    }
  }

  /* ---------- Image Queue Management ---------- */
  function updateControls() {
    const count = queue.length;
    fileInput.disabled = busy;
    $("learning-language").disabled = busy;
    titleInput.disabled = busy;
    englishOnlyCheck.disabled = busy;
    startBtn.disabled = busy || !deepseekReady || count === 0;
    startBtn.textContent = busy ? "正在识别…" : count > 1 ? `识别 ${count} 张图片` : `识别${materialLabel}`;
    cancelBtn.hidden = !busy;
    clearAllBtn.hidden = busy || count === 0;

    const badge = $("image-count-badge");
    badge.hidden = count === 0;
    badge.textContent = `${count} 张图片`;
  }

  function renderQueue() {
    queueList.replaceChildren();
    queueList.hidden = queue.length === 0;

    queue.forEach((item, index) => {
      const li = document.createElement("li");
      li.className = "image-queue-item";

      const thumb = document.createElement("img");
      thumb.className = "image-thumb";
      thumb.src = item.url;
      thumb.alt = item.file.name;

      const info = document.createElement("div");
      info.className = "image-item-info";

      const nameEl = document.createElement("span");
      nameEl.className = "image-item-name";
      nameEl.textContent = `${index + 1}. ${item.file.name}`;
      nameEl.title = item.file.name;

      const metaEl = document.createElement("span");
      metaEl.className = "image-item-meta";
      metaEl.textContent = formatFileSize(item.file.size);

      info.append(nameEl, metaEl);

      const actions = document.createElement("div");
      actions.className = "image-item-actions";

      const upBtn = document.createElement("button");
      upBtn.type = "button";
      upBtn.className = "button ghost icon-mini";
      upBtn.textContent = "↑";
      upBtn.title = "上移";
      upBtn.ariaLabel = `上移 ${item.file.name}`;
      upBtn.disabled = busy || index === 0;
      upBtn.addEventListener("click", () => moveQueueItem(index, -1));

      const downBtn = document.createElement("button");
      downBtn.type = "button";
      downBtn.className = "button ghost icon-mini";
      downBtn.textContent = "↓";
      downBtn.title = "下移";
      downBtn.ariaLabel = `下移 ${item.file.name}`;
      downBtn.disabled = busy || index === queue.length - 1;
      downBtn.addEventListener("click", () => moveQueueItem(index, 1));

      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "button subtle icon-mini";
      removeBtn.textContent = "×";
      removeBtn.title = "移除";
      removeBtn.ariaLabel = `移除 ${item.file.name}`;
      removeBtn.disabled = busy;
      removeBtn.addEventListener("click", () => removeQueueItem(item.id));

      actions.append(upBtn, downBtn, removeBtn);
      li.append(thumb, info, actions);
      queueList.append(li);
    });

    updateControls();
  }

  function addImages(fileList) {
    if (busy || !fileList || fileList.length === 0) return;
    let added = 0;
    let skippedFormat = 0;
    let skippedSize = 0;
    let skippedLimit = 0;

    for (const rawFile of Array.from(fileList)) {
      if (queue.length >= maxImages) {
        skippedLimit += 1;
        continue;
      }
      if (!isSupportedImage(rawFile)) {
        skippedFormat += 1;
        continue;
      }
      if (rawFile.size <= 0 || rawFile.size > maxImageBytes) {
        skippedSize += 1;
        continue;
      }
      const ext = fileExtension(rawFile.name) || ".png";
      const file = rawFile.name
        ? rawFile
        : new File([rawFile], `截图-${nextItemId}${ext}`, { type: rawFile.type || "image/png" });
      queue.push({
        id: nextItemId++,
        file,
        url: URL.createObjectURL(file),
      });
      added += 1;
    }

    renderQueue();
    if (added > 0) {
      showToast(`已添加 ${added} 张图片`, "success");
      setStatus(`已选择 ${queue.length} 张图片，点击提取按钮即可生成 Markdown。`);
    }
    if (skippedFormat > 0) {
      showToast(`已忽略 ${skippedFormat} 个不支持的文件（仅支持 PNG/JPG/WebP/GIF）`, "error");
    }
    if (skippedSize > 0) {
      showToast(`已忽略 ${skippedSize} 张空图片或超过 ${maxImageMb} MB 的图片`, "error");
    }
    if (skippedLimit > 0) {
      showToast(`单次最多处理 ${maxImages} 张图片，多余部分未添加`, "error");
    }
  }

  function moveQueueItem(index, delta) {
    const target = index + delta;
    if (busy || target < 0 || target >= queue.length) return;
    const [item] = queue.splice(index, 1);
    queue.splice(target, 0, item);
    renderQueue();
  }

  function removeQueueItem(id) {
    if (busy) return;
    const idx = queue.findIndex((item) => item.id === id);
    if (idx === -1) return;
    URL.revokeObjectURL(queue[idx].url);
    queue.splice(idx, 1);
    renderQueue();
    if (queue.length === 0) {
      setStatus(`请上传或粘贴包含${materialLabel}的图片。`);
    }
  }

  function clearQueue() {
    if (busy) return;
    queue.forEach((item) => URL.revokeObjectURL(item.url));
    queue = [];
    fileInput.value = "";
    renderQueue();
    setStatus("已清空图片列表。");
  }

  function showResultPanel(options) {
    $("image-anki-feedback").hidden = true;
    $("image-saved").hidden = true;
    if (!result) return;
    const metaParts = [result.title, `共 ${result.imageCount} 张图片`];
    if (result.emptyCount > 0) metaParts.push(`${result.emptyCount} 张未检测到文字`);
    $("image-result-meta").textContent = metaParts.join(" · ");
    resultPanel.hidden = false;
    reader.loadDocument(result.originalMarkdown, options);
  }

  /* ---------- Extraction Flow ---------- */
  async function extractImages() {
    if (busy || queue.length === 0) return;
    if (!deepseekReady) {
      setStatus("请先在 .env 中配置 DEEPSEEK_API_KEY 后重启应用。", true);
      return;
    }

    busy = true;
    abortController = new AbortController();
    const snapshot = [...queue];
    const total = snapshot.length;
    const englishOnly = englishOnlyCheck.checked;
    const docTitle = titleInput.value.trim() || cleanStem(snapshot[0].file.name);

    renderQueue();
    progressWrap.hidden = false;
    progressBar.max = total;
    progressBar.value = 0;
    progressPct.textContent = `0 / ${total}`;
    $("image-job-meta").hidden = false;
    $("image-job-meta").textContent = `当前文档：${docTitle}`;

    const sections = [];
    let emptyCount = 0;

    try {
      for (let i = 0; i < total; i += 1) {
        const item = snapshot[i];
        progressLabel.textContent = `正在识别第 ${i + 1} / ${total} 张：${item.file.name}`;
        progressPct.textContent = `${i} / ${total}`;
        setStatus(`正在调用 DeepSeek 识别第 ${i + 1} / ${total} 张图片…`);

        const form = new FormData();
        form.append("image", item.file, item.file.name);
        form.append("english_only", englishOnly ? "true" : "false");
        form.append("language", learningLanguage);

        const data = await requestJson(
          "/api/image/extract",
          { method: "POST", body: form, signal: abortController.signal },
          "图片识别失败，请重试。"
        );

        if (data.text && data.text.trim()) {
          sections.push(data.text.trim());
        } else {
          emptyCount += 1;
        }
        progressBar.value = i + 1;
        progressPct.textContent = `${i + 1} / ${total}`;
      }

      if (sections.length === 0) {
        setStatus(
          englishOnly
            ? `图片中未识别到${materialLabel}内容。若图片含双语或中文，可取消勾选「仅提取${materialLabel}正文」后重试。`
            : "图片中未识别到可读文字，请确认图片清晰度后重试。",
          true
        );
        return;
      }

      const markdown = `# ${docTitle}\n\n${sections.join("\n\n")}\n`;
      result = {
        title: docTitle,
        originalMarkdown: markdown,
        imageCount: total,
        emptyCount,
      };
      showResultPanel();
      setStatus(
        emptyCount > 0
          ? `提取完成（共 ${total} 张图片，其中 ${emptyCount} 张未检测到文字）。`
          : `提取完成，已整理 ${total} 张图片的${englishOnly ? materialLabel : "文字"}内容。`
      );
      showToast("Markdown 文档已生成", "success");
    } catch (error) {
      if (error?.name === "AbortError") {
        setStatus("已取消图片识别。");
      } else {
        setStatus(error instanceof Error ? error.message : "图片识别失败，请重试。", true);
      }
    } finally {
      busy = false;
      abortController = null;
      progressWrap.hidden = true;
      renderQueue();
    }
  }

  /* ---------- Event Wiring ---------- */
  fileInput.addEventListener("change", () => {
    if (fileInput.files && fileInput.files.length > 0) {
      addImages(fileInput.files);
      fileInput.value = "";
    }
  });

  ["dragenter", "dragover"].forEach((eventName) => {
    dropzoneWrap.addEventListener(eventName, (event) => {
      event.preventDefault();
      if (!busy) dropzoneWrap.classList.add("dragging");
    });
  });

  ["dragleave", "dragend", "drop"].forEach((eventName) => {
    dropzoneWrap.addEventListener(eventName, () => dropzoneWrap.classList.remove("dragging"));
  });

  dropzoneWrap.addEventListener("drop", (event) => {
    event.preventDefault();
    if (busy) return;
    if (event.dataTransfer?.files?.length) {
      addImages(event.dataTransfer.files);
    }
  });

  document.addEventListener("paste", (event) => {
    if (busy) return;
    const active = document.activeElement;
    if (active && (active.tagName === "INPUT" || active.tagName === "TEXTAREA")) {
      return;
    }
    const items = event.clipboardData?.items;
    if (!items) return;
    const pastedImages = [];
    for (const item of Array.from(items)) {
      if (item.kind === "file" && item.type.startsWith("image/")) {
        const file = item.getAsFile();
        if (file) pastedImages.push(file);
      }
    }
    if (pastedImages.length > 0) {
      event.preventDefault();
      addImages(pastedImages);
    }
  });

  $("image-form").addEventListener("submit", (event) => {
    event.preventDefault();
    extractImages();
  });

  cancelBtn.addEventListener("click", () => {
    abortController?.abort();
  });

  clearAllBtn.addEventListener("click", clearQueue);

  $("image-copy").addEventListener("click", async () => {
    try {
      await copyToClipboard(reader.markdown);
      showToast("已复制 Markdown 到剪贴板", "success");
    } catch {
      showToast("复制失败，请手动选中复制", "error");
    }
  });

  $("image-download").addEventListener("click", () => {
    const filename = `${cleanStem(result?.title || titleInput.value || "图片材料")}.md`;
    downloadText(reader.markdown, filename);
  });

  $("image-send-to-anki").addEventListener("click", (event) => {
    const title = result?.title || titleInput.value.trim() || "图片材料";
    sendToAnki(event.currentTarget, title, reader.markdown);
  });

  restoreWorkspace();
  updateControls();
  window.addEventListener("pagehide", () => {
    rememberWorkspace();
    queue.forEach((item) => URL.revokeObjectURL(item.url));
  });
})();
