"use strict";

function setupLibraryDialog(prefix, reader, source, getTitle) {
  const { $, requestJson, showStatus, showToast, learningLanguage } = AppCommon;
  const dialog = $("library-dialog");
  const target = $("library-target");
  const newTitle = $("library-title");
  const excerpt = $("library-markdown");
  const confirm = $("library-confirm");
  const feedback = $(prefix + "-saved");
  let lastDocumentId = null;

  function updateTarget() {
    const creating = target.value === "new";
    $("library-new").hidden = !creating;
    newTitle.required = creating;
    confirm.textContent = creating ? "新建并保存" : "追加到文末";
    confirm.disabled = !target.value;
  }

  target.addEventListener("change", updateTarget);
  $(prefix + "-library").addEventListener("click", async () => {
    const selected = reader.selectedMarkdown();
    excerpt.value = selected || reader.markdown;
    $("library-scope").textContent = selected ? "选中内容" : "完整文档";
    newTitle.value = getTitle().slice(0, newTitle.maxLength);
    target.replaceChildren(new Option("正在读取语料库…", ""));
    updateTarget();
    showStatus("library-status");
    dialog.showModal();
    const controller = new AbortController();
    dialog.addEventListener("close", () => controller.abort(), { once: true });
    try {
      const entries = await requestJson("/api/video/library?language=" + learningLanguage, {
        cache: "no-store", signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      target.replaceChildren(new Option("选择现有文档或新建文档", ""), new Option("＋ 新建 Markdown 文档", "new"));
      const labels = entries.map((entry) => entry.title.replace(/\.md$/i, "") + ".md");
      const counts = new Map();
      for (const label of labels) counts.set(label, (counts.get(label) || 0) + 1);
      entries.forEach((entry, index) => {
        const label = labels[index];
        const version = entry.is_document ? "" : "（阅读版）";
        const date = counts.get(label) > 1 ? " · " + new Date(entry.saved_at).toLocaleString("zh-CN") : "";
        target.add(new Option(label + version + date, entry.id));
      });
      const preferred = entries.find((entry) => entry.id === lastDocumentId)
        || (source === "translation" && counts.get("中文译文.md") === 1 && entries[labels.indexOf("中文译文.md")]);
      target.value = preferred?.id || (source === "translation" && entries.length ? "" : "new");
      updateTarget();
    } catch (error) {
      if (controller.signal.aborted) return;
      target.replaceChildren(new Option("读取失败", ""));
      showStatus("library-status", error.message, true);
    }
  });

  $("library-cancel").addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", (event) => {
    if (target.disabled) event.preventDefault();
  });
  $("library-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (confirm.disabled) return;
    const creating = target.value === "new";
    const fields = [target, newTitle, excerpt, confirm, $("library-cancel")];
    fields.forEach((field) => { field.disabled = true; });
    showStatus("library-status", "正在保存…");
    try {
      const saved = await requestJson("/api/library/documents", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source, language: learningLanguage, markdown: excerpt.value,
          identifier: creating ? null : target.value, title: creating ? newTitle.value : "",
        }),
      });
      lastDocumentId = saved.id;
      const message = creating ? "已在语料库新建文档" : "内容已追加到文末";
      feedback.querySelector("span").textContent = message;
      feedback.querySelector("a").search = new URLSearchParams({ saved: saved.id });
      feedback.hidden = false;
      dialog.close();
      showToast(message, "success");
    } catch (error) {
      showStatus("library-status", error.message, true);
    } finally {
      fields.forEach((field) => { field.disabled = false; });
    }
  });
}
