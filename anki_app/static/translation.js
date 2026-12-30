"use strict";

(() => {
  const { $, requestJson, showStatus, showToast, downloadText, copyToClipboard, sendToAnki, learningLanguage, materialLabel, languageStorageKey } = AppCommon;
  const mode = document.body.dataset.mode;
  const organize = mode === "organize";
  const action = organize ? "整理" : "翻译";
  const workspaceKey = languageStorageKey(organize ? "anki-organize-workspace-v1" : "anki-translation-workspace-v1");
  const deepseekReady = document.body.dataset.deepseekReady === "true";
  const titleInput = $("translate-doc-title");
  const textInput = $("translate-text");
  const startBtn = $("translate-start");
  const form = $("translate-form");
  const timeouts = JSON.parse(form.dataset.timeouts);
  const cancelBtn = $("translate-cancel");
  const reader = setupReadingEditor("translate", { onChange: rememberWorkspace, onViewChange: rememberWorkspace });
  setupLibraryDialog("translate", reader, organize ? "paste" : "translation",
    () => titleInput.value.trim() || (organize ? result.title : "中文译文.md"));

  let result = null;
  let abortController = null;
  let workspaceSaved = true;

  function updateControls() {
    const busy = Boolean(abortController);
    $("translate-count").textContent = `${textInput.value.length} / ${textInput.maxLength}`;
    titleInput.disabled = busy;
    $("learning-language").disabled = busy;
    textInput.disabled = busy;
    startBtn.disabled = busy || !deepseekReady || !textInput.value.trim();
    cancelBtn.hidden = !busy;
  }

  function showResult(options) {
    $("translate-saved").hidden = true;
    $("translate-anki-feedback").hidden = true;
    $("translate-result-meta").textContent = result.title;
    $("translate-empty").hidden = true;
    $("translate-result").hidden = false;
    reader.loadDocument(result.originalMarkdown, options);
  }

  function rememberWorkspace() {
    try {
      sessionStorage.setItem(workspaceKey, JSON.stringify({
        title: titleInput.value,
        text: textInput.value,
        result,
        editedMarkdown: result ? reader.markdown : null,
        viewMode: reader.viewMode,
      }));
      workspaceSaved = true;
      showStatus("translate-storage-status");
    } catch {
      workspaceSaved = false;
      showStatus("translate-storage-status", "浏览器无法暂存文档，请先复制或下载当前材料。", true);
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
    titleInput.value = draft.title || "";
    textInput.value = draft.text || "";
    if (draft.result && typeof draft.result.originalMarkdown === "string") {
      result = draft.result;
      showResult({
        edited: typeof draft.editedMarkdown === "string" ? draft.editedMarkdown : result.originalMarkdown,
        view: draft.viewMode,
      });
    }
  }

  async function processText() {
    const text = textInput.value.trim();
    if (abortController || !deepseekReady || !text) return;

    const controller = new AbortController();
    abortController = controller;
    updateControls();
    const seconds = Array.from(text).length <= timeouts.threshold ? timeouts.short : timeouts.long;
    const timer = setTimeout(() => controller.abort("timeout"), (seconds + 5) * 1000);
    showStatus("translate-status", `正在${action}…`);
    try {
      const data = await requestJson("/api/translate", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode, title: titleInput.value.trim(), text, language: learningLanguage }),
        signal: controller.signal,
      }, `${action}失败，请重试。`);
      controller.signal.throwIfAborted();
      result = { title: data.title, originalMarkdown: data.markdown };
      showResult({ view: "rich" });
      rememberWorkspace();
      showStatus("translate-status", `${action}完成，可以阅读并标注生词。`);
      showToast(`${materialLabel} Markdown 已生成`, "success");
    } catch (error) {
      if (controller.signal.reason === "timeout") {
        showStatus("translate-status", `等待${action}超时，原文已保留。`, true);
      } else if (controller.signal.aborted) {
        showStatus("translate-status", `已取消等待${action}。`);
      } else {
        showStatus("translate-status", error.message, true);
      }
    } finally {
      clearTimeout(timer);
      abortController = null;
      updateControls();
    }
  }

  form.addEventListener("submit", (event) => {
    event.preventDefault();
    processText();
  });
  cancelBtn.addEventListener("click", () => abortController?.abort());
  textInput.addEventListener("input", () => {
    updateControls();
    showStatus("translate-status");
    rememberWorkspace();
  });
  titleInput.addEventListener("input", rememberWorkspace);

  $("translate-copy").addEventListener("click", async () => {
    try {
      await copyToClipboard(reader.markdown);
      showToast("已复制 Markdown 到剪贴板", "success");
    } catch {
      showToast("复制失败，请手动选中复制", "error");
    }
  });
  $("translate-download").addEventListener("click", () => {
    downloadText(reader.markdown, `${result.title}.md`);
  });
  $("translate-send-to-anki").addEventListener("click", (event) => {
    sendToAnki(event.currentTarget, result.title, reader.markdown);
  });

  restoreWorkspace();
  updateControls();
  window.addEventListener("pagehide", rememberWorkspace);
  window.addEventListener("beforeunload", (event) => {
    if (!workspaceSaved) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
})();
