"use strict";

(() => {
  const { $, requestJson, showToast } = AppCommon;
  const entries = $("library-entries");
  if (!entries) return;

  const dateFormat = new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "short" });
  entries.querySelectorAll("time").forEach((time) => {
    time.textContent = dateFormat.format(new Date(time.dateTime));
  });

  entries.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-delete-subtitle]");
    if (!button) return;
    const entry = button.closest(".library-entry");
    const title = entry.querySelector(".library-entry-title").textContent;
    if (!window.confirm(`从语料库删除「${title}」？`)) return;

    button.disabled = true;
    try {
      const id = encodeURIComponent(button.dataset.deleteSubtitle);
      await requestJson(`/api/video/library/${id}`, { method: "DELETE" });
      const adjacent = entry.nextElementSibling || entry.previousElementSibling;
      entry.remove();
      entries.hidden = !entries.childElementCount;
      $("library-empty").hidden = !entries.hidden;
      (adjacent?.querySelector(".library-entry-title") || $("new-video")).focus();
      showToast("已删除文档", "success");
    } catch (error) {
      button.disabled = false;
      showToast(error.message, "error");
    }
  });
})();
