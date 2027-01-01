"use strict";

(() => {
  const {
    $,
    requestJson,
    showStatus,
    downloadText,
    copyToClipboard,
    showToast,
    setupDropzone,
    sendToAnki,
    markdownForm,
    learningLanguage,
    languageStorageKey,
    setLearningLanguage,
  } = AppCommon;

  const upload = $("video-upload");
  const bilibiliForm = $("bilibili-form");
  const bilibiliAuthStatusEl = $("bilibili-auth-status");
  const bilibiliAuthTextEl = $("bilibili-auth-status-text");
  const bilibiliAuthRefreshBtn = $("bilibili-auth-refresh");
  const startTimeInput = $("video-start-time");
  const endTimeInput = $("video-end-time");
  const clearTimeRangeBtn = $("time-range-clear");
  const trackForm = $("track-form");
  const trackSelect = $("video-track");
  const statusEl = $("video-status");
  const progressWrap = $("video-progress-wrap");
  const progress = $("video-progress");
  const progressLabel = $("video-progress-label");
  const progressPct = $("video-progress-pct");
  const retry = $("video-retry");
  const pauseToggle = $("video-pause");
  const preview = $("video-preview");
  const resultPanel = $("video-result");
  const reader = setupReadingEditor("video", {
    onExit() {
      if (hasUnsavedLibraryChanges()) rememberLibraryDraft(result);
    },
    onChange() {
      if (result?.savedAt) {
        if (!hasUnsavedLibraryChanges()) {
          if (result.draftValue !== null) rememberLibraryDraft(result);
          result.draftConflict = false;
          result.saveFailed = false;
          showStatus("video-save-status");
        } else if (savedId === undefined) {
          rememberLibraryDraft(result);
        }
      }
      updateDocumentButtons();
    },
  });
  const saveButton = $("video-save");
  const readingSaveButton = $("video-reading-save");
  const sendButton = $("send-to-anki");
  const savedId = resultPanel.dataset.savedId;
  const narration = setupNarration();
  const sourceLabels = JSON.parse(resultPanel.dataset.sourceLabels);
  const workspaceKey = languageStorageKey("anki-video-workspace-v1");

  const activeStates = new Set([
    "queued",
    "probing",
    "subtitles",
    "audio",
    "transcribing",
    "remote_metadata",
    "remote_audio",
    "pausing",
  ]);

  const stateToStageIndex = {
    queued: 0,
    probing: 0,
    remote_metadata: 0,
    subtitles: 1,
    selecting: 1,
    remote_audio: 1,
    audio: 1,
    transcribing: 2,
    ready: 3,
  };

  let job = null;
  let result = null;
  let busy = false;
  let pausePending = false;
  let version = "reading";
  let pendingEditor = {};
  let resumeStatus = false;
  let usingBilibili = false;
  let lastStageIndex = 0;
  let startedAt = null;
  let elapsedBeforeRun = 0;
  let elapsedTimer = null;
  let videoDropzone = null;
  let restoringJobId = null;

  function rememberWorkspace() {
    const draft = {
      url: $("bilibili-url").value,
      startTime: startTimeInput?.value || "",
      endTime: endTimeInput?.value || "",
      localTab: !upload.hidden,
      remoteJob: usingBilibili,
      jobId: job?.id ?? restoringJobId,
      elapsedMs: elapsedBeforeRun + (startedAt === null ? 0 : Date.now() - startedAt),
      version,
      readingView: result ? reader.viewMode : pendingEditor.view,
      editedReading: result ? reader.markdown : pendingEditor.edited,
    };
    if (result && job) {
      draft.completed = {
        ...job,
        tracks: undefined,
        saved_at: result.savedAt,
        documents: {
          reading: result.reading,
          original_reading: result.originalReading === result.reading ? undefined : result.originalReading,
          subtitles: result.subtitles,
        },
      };
    }
    try {
      // Avoid storing the full document twice. Keep edits for the job-only fallback.
      const sameReading = draft.completed && draft.editedReading === draft.completed.documents.reading;
      sessionStorage.setItem(workspaceKey, JSON.stringify(sameReading ? { ...draft, editedReading: null } : draft));
    } catch {
      // Larger transcripts can be fetched again by job ID.
      delete draft.completed;
      try {
        sessionStorage.setItem(workspaceKey, JSON.stringify(draft));
      } catch {
        try {
          sessionStorage.setItem(workspaceKey, JSON.stringify({ ...draft, editedReading: null }));
        } catch { /* Browser storage unavailable. */ }
      }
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
    $("bilibili-url").value = draft.url || "";
    if (startTimeInput) startTimeInput.value = draft.startTime || "";
    if (endTimeInput) endTimeInput.value = draft.endTime || "";
    updateTimeRangeControls();
    setSourceTab(draft.localTab ? "local" : "bilibili");
    usingBilibili = Boolean(draft.remoteJob);
    version = draft.version === "subtitles" ? "subtitles" : "reading";
    pendingEditor = { view: draft.readingView, edited: draft.editedReading };
    if (draft.completed) {
      render(draft.completed, true);
    } else if (draft.jobId) {
      restoringJobId = draft.jobId;
      elapsedBeforeRun = Number.isFinite(draft.elapsedMs) ? Math.max(0, draft.elapsedMs) : 0;
      run(() => requestJson("/api/video/jobs/" + encodeURIComponent(draft.jobId)), true);
    }
  }

  /* ---------- Source Mode Tabs & Time Range ---------- */
  function setSourceTab(tab) {
    const isBilibili = tab === "bilibili";
    $("source-tab-bilibili").setAttribute("aria-selected", String(isBilibili));
    $("source-tab-local").setAttribute("aria-selected", String(!isBilibili));
    bilibiliForm.hidden = !isBilibili;
    upload.hidden = isBilibili;
    $("bilibili-start").hidden = !isBilibili;
    $("video-start").hidden = isBilibili;
  }

  function parseTimeInput(raw, label) {
    const text = (raw || "").trim().replace(/：/g, ":");
    if (!text) return null;
    let total;
    if (text.includes(":")) {
      const hms = text.match(/^(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)$/);
      const ms = text.match(/^(\d+):(\d{1,2}(?:\.\d+)?)$/);
      if (hms) {
        const hours = Number(hms[1]);
        const minutes = Number(hms[2]);
        const seconds = Number(hms[3]);
        if (minutes >= 60 || seconds >= 60) {
          throw new Error(`${label}中的分钟和秒数须小于 60，例如 01:02:30。`);
        }
        total = hours * 3600 + minutes * 60 + seconds;
      } else if (ms) {
        const minutes = Number(ms[1]);
        const seconds = Number(ms[2]);
        if (seconds >= 60) {
          throw new Error(`${label}中的秒数须小于 60，例如 01:30。`);
        }
        total = minutes * 60 + seconds;
      } else {
        throw new Error(`${label}格式不正确，请输入秒数（如 90）或 分:秒（如 01:30）。`);
      }
    } else if (/^\d+(?:\.\d+)?$/.test(text)) {
      total = Number(text);
    } else {
      throw new Error(`${label}格式不正确，请输入秒数（如 90）或 分:秒（如 01:30）。`);
    }
    if (!Number.isFinite(total) || total > 359999) {
      throw new Error(`${label}超出允许范围。`);
    }
    return Math.round(total * 1000) / 1000;
  }

  function readTimeRange() {
    let startSeconds = null;
    let endSeconds = null;
    try {
      startSeconds = parseTimeInput(startTimeInput?.value, "开始时间");
    } catch (error) {
      startTimeInput?.focus();
      throw error;
    }
    try {
      endSeconds = parseTimeInput(endTimeInput?.value, "结束时间");
    } catch (error) {
      endTimeInput?.focus();
      throw error;
    }
    if (endSeconds !== null) {
      const effectiveStart = startSeconds ?? 0;
      if (endSeconds <= effectiveStart) {
        endTimeInput?.focus();
        throw new Error(startSeconds === null ? "结束时间必须大于 0 秒。" : "结束时间必须大于开始时间。");
      }
    }
    if (startSeconds === 0 && endSeconds === null) {
      startSeconds = null;
    }
    return { startSeconds, endSeconds };
  }

  function updateTimeRangeControls() {
    if (!clearTimeRangeBtn) return;
    const hasValue = Boolean(startTimeInput?.value.trim() || endTimeInput?.value.trim());
    clearTimeRangeBtn.hidden = !hasValue;
    clearTimeRangeBtn.disabled = jobIsLocked();
  }

  /* ---------- Elapsed Timer ---------- */
  function formatElapsed(ms) {
    const totalSeconds = Math.max(0, Math.floor(ms / 1000));
    const minutes = String(Math.floor(totalSeconds / 60)).padStart(2, "0");
    const seconds = String(totalSeconds % 60).padStart(2, "0");
    return `${minutes}:${seconds}`;
  }

  function startTimer(keepElapsed = false) {
    stopTimer();
    if (!keepElapsed) elapsedBeforeRun = 0;
    startedAt = Date.now();
    const badge = $("video-elapsed");
    badge.hidden = false;
    badge.textContent = formatElapsed(elapsedBeforeRun);
    elapsedTimer = setInterval(() => {
      badge.textContent = formatElapsed(elapsedBeforeRun + Date.now() - startedAt);
    }, 1000);
  }

  function stopTimer() {
    if (elapsedTimer) {
      clearInterval(elapsedTimer);
      elapsedTimer = null;
    }
    if (startedAt !== null) {
      elapsedBeforeRun += Date.now() - startedAt;
      startedAt = null;
      $("video-elapsed").textContent = formatElapsed(elapsedBeforeRun);
    }
  }

  /* ---------- Pipeline Visual ---------- */
  function renderPipeline(state, pausedStage = null) {
    const items = $("video-pipeline").querySelectorAll("li");
    if (!state) {
      items.forEach((li) => {
        li.className = "";
      });
      return;
    }
    if (state === "ready") {
      items.forEach((li) => {
        li.className = "done";
      });
      return;
    }
    if (state === "failed") {
      items.forEach((li, index) => {
        if (index < lastStageIndex) li.className = "done";
        else if (index === lastStageIndex) li.className = "failed";
        else li.className = "";
      });
      return;
    }
    const paused = state === "paused" || state === "pausing";
    const idx = paused ? (stateToStageIndex[pausedStage] ?? lastStageIndex) : (stateToStageIndex[state] ?? 0);
    lastStageIndex = idx;
    items.forEach((li, index) => {
      if (index < idx) li.className = "done";
      else if (index === idx) li.className = state === "paused" ? "paused" : "active";
      else li.className = "";
    });
  }

  /* ---------- Status & Controls ---------- */
  function jobURL(suffix = "") {
    return "/api/video/jobs/" + job.id + suffix;
  }

  function libraryURL(id) {
    return `/api/video/library/${encodeURIComponent(id)}`;
  }

  function setStatus(message, error = false) {
    if (statusEl.textContent !== message) statusEl.textContent = message;
    statusEl.classList.toggle("error", error);
  }

  function jobIsLocked() {
    return busy || pausePending || activeStates.has(job?.state) || job?.state === "paused";
  }

  function updateControls() {
    const locked = jobIsLocked();
    const unavailable = locked || upload.dataset.toolsReady !== "true";
    $("learning-language").disabled = busy && !job;
    const hasVideoFile = Boolean(videoDropzone?.getFile());
    videoDropzone?.setDisabled(locked);
    $("bilibili-url").disabled = locked;
    if (startTimeInput) startTimeInput.disabled = locked;
    if (endTimeInput) endTimeInput.disabled = locked;
    updateTimeRangeControls();
    $("bilibili-start").disabled = unavailable;
    $("video-start").disabled = unavailable || !hasVideoFile;
    trackForm.querySelector("button").disabled = busy;
    trackSelect.disabled = busy;
    retry.hidden = !resumeStatus && !(job?.state === "failed" && job.retryable);
    retry.textContent = resumeStatus ? "继续查看进度" : (job?.total ? "重试剩余片段" : "重试");
    retry.disabled = busy || pausePending;

    const paused = job?.state === "paused";
    const pausing = job?.state === "pausing" || pausePending;
    pauseToggle.hidden = !paused && !activeStates.has(job?.state);
    pauseToggle.textContent = paused ? "继续提取" : (pausing ? "正在暂停…" : "暂停提取");
    pauseToggle.classList.toggle("primary", paused);
    pauseToggle.disabled = pausing || (paused && busy);
  }

  /* ---------- Result & Reading Editor ---------- */
  function currentDocumentText() {
    return version === "reading" ? reader.markdown : result.subtitles;
  }

  function hasUnsavedLibraryChanges() {
    return Boolean(result?.savedAt && (result.submitted !== null || reader.markdown !== result.reading));
  }

  function updateDocumentButtons() {
    if (!result) return;
    narration.sync(result, hasUnsavedLibraryChanges(), version === "reading");
    const isSaved = Boolean(result.savedAt);
    sendButton.textContent = isSaved ? "制卡" : "加入待制卡";
    const saving = Boolean(result.saving);
    const unchanged = isSaved && !hasUnsavedLibraryChanges();
    saveButton.disabled = readingSaveButton.disabled = saving || unchanged;
    readingSaveButton.textContent = saving ? "保存中" : unchanged ? "已保存" : result.saveFailed ? "重试保存" : "保存";
    if (saving) {
      saveButton.textContent = "正在保存…";
    } else if (unchanged) {
      saveButton.textContent = "已保存到语料库";
    } else if (isSaved && result.saveFailed) {
      saveButton.textContent = "重新保存";
    } else if (isSaved) {
      saveButton.textContent = "保存修改";
    } else {
      saveButton.textContent = "保存到语料库";
    }
  }

  function draftKey(entry) {
    return "anki-library-draft-v1:" + entry.id;
  }

  function rememberLibraryDraft(entry) {
    if (!entry.savedAt) return;
    const reading = reader.markdown;
    const key = draftKey(entry);
    try {
      if (reading === entry.reading && entry.submitted === null) {
        if (entry.draftValue !== null && localStorage.getItem(key) === entry.draftValue) {
          localStorage.removeItem(key);
        }
        entry.draftValue = null;
      } else {
        const draft = {
          reading,
          savedAt: entry.savedAt,
          submitted: entry.submitted !== null && entry.submitted !== reading ? entry.submitted : undefined,
          conflict: entry.draftConflict,
        };
        const value = JSON.stringify(draft);
        if (value !== entry.draftValue || entry.draftUnavailable) {
          try {
            localStorage.setItem(key, value);
            entry.draftValue = value;
          } catch (error) {
            if (draft.submitted === undefined) throw error;
            // Preserve the latest edits if there is only room for one copy.
            delete draft.submitted;
            const reduced = JSON.stringify(draft);
            localStorage.setItem(key, reduced);
            entry.draftValue = reduced;
          }
        }
      }
      entry.draftUnavailable = false;
    } catch {
      entry.draftUnavailable = true;
      showStatus("video-save-status", "浏览器无法暂存草稿，请确认保存成功后再退出。", true);
    }
  }

  function restoreLibraryDraft(entry) {
    if (!entry.savedAt) return null;
    try {
      entry.draftValue = localStorage.getItem(draftKey(entry));
      const draft = JSON.parse(entry.draftValue);
      if (typeof draft?.reading !== "string") return null;
      if (draft.reading !== entry.reading) {
        entry.draftConflict = draft.conflict || (
          draft.savedAt !== entry.savedAt && draft.submitted !== entry.reading
        );
      }
      return draft.reading;
    } catch {
      return null;
    }
  }

  function librarySaveBody(entry, reading) {
    const payload = { reading, update_only: Boolean(entry.savedAt), expected_saved_at: entry.savedAt };
    if (!entry.savedAt || entry.reading.length < 256) return JSON.stringify(payload);

    // Compare in UTF-16 without allocating a character array for either document.
    const before = entry.reading;
    const limit = Math.min(before.length, reading.length);
    let start = 0;
    while (start < limit && before[start] === reading[start]) start++;
    if (start && /[\uD800-\uDBFF]/.test(before[start - 1])) start--;
    let suffix = 0;
    while (suffix < limit - start && before[before.length - 1 - suffix] === reading[reading.length - 1 - suffix]) {
      suffix++;
    }
    if (suffix && /[\uDC00-\uDFFF]/.test(before[before.length - suffix])) suffix--;
    if (start + suffix > 64) {
      // Python offsets count each surrogate pair once. Only the original offsets need conversion.
      const end = before.length - suffix;
      const pairs = /[\uD800-\uDBFF][\uDC00-\uDFFF]/g;
      let startPoint = start;
      let endPoint = end;
      while (pairs.test(before) && pairs.lastIndex <= end) {
        if (pairs.lastIndex <= start) startPoint--;
        endPoint--;
      }
      payload.reading = { start: startPoint, end: endPoint, text: reading.slice(start, reading.length - suffix) };
    }
    return JSON.stringify(payload);
  }

  function persistLibraryEntry(automatic = false) {
    const entry = result;
    if (!entry || (entry.savedAt && !hasUnsavedLibraryChanges())) return;
    if (entry.saving) return entry.saving;
    if (entry.draftConflict && (automatic || !window.confirm("语料库已有更新。确认用本机草稿覆盖当前文档？"))) return;
    entry.saving = writeLibraryEntry(entry, automatic);
    updateDocumentButtons();
    return entry.saving;
  }

  function submitLibrarySave(entry, body) {
    return requestJson(libraryURL(entry.id), {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body,
      keepalive: new Blob([body]).size <= 60000,
    });
  }

  async function writeLibraryEntry(entry, automatic) {
    const reading = reader.markdown;
    const body = librarySaveBody(entry, reading);
    entry.submitted = reading;
    entry.saveFailed = false;
    showStatus("video-save-status", "");
    rememberLibraryDraft(entry);
    try {
      const saved = await submitLibrarySave(entry, body);
      entry.savedAt = saved.saved_at;
      entry.reading = reading;
      entry.submitted = null;
      entry.draftConflict = false;
      if (result === entry && !automatic) {
        const message = reader.markdown === reading ? "已保存到语料库" : "已保存提交时的内容，之后的修改仍在草稿中。";
        showToast(message, "success");
      }
    } catch (error) {
      entry.saveFailed = true;
      if (result === entry) showStatus("video-save-status", error.message, true);
    } finally {
      entry.saving = null;
      if (result === entry) {
        rememberLibraryDraft(entry);
        updateDocumentButtons();
      }
    }
  }

  async function leaveDocument(url, language) {
    const entry = result;
    narration.suspend();
    while (hasUnsavedLibraryChanges() && !entry.draftConflict) {
      // A manual save can finish with edits still waiting in the editor.
      await persistLibraryEntry(true);
      if (result !== entry) return;
      if (entry.saveFailed) {
        if (entry.draftUnavailable || !window.confirm("保存失败，最新修改已暂存到本机。仍要离开文档吗？")) {
          narration.resume();
          return;
        }
        break;
      }
    }
    if (language) setLearningLanguage(language);
    window.location.assign(url);
  }

  function saveOnPageHide() {
    if (!hasUnsavedLibraryChanges()) return;
    if (!result.saving && !result.draftConflict) return persistLibraryEntry(true);
    rememberLibraryDraft(result);
    if (result.saving && result.submitted !== reader.markdown) {
      // The page may be gone before the manual save returns its new revision.
      const body = JSON.stringify({
        reading: reader.markdown,
        expected_saved_at: result.savedAt,
        previous_submission: result.submitted,
        update_only: true,
      });
      submitLibrarySave(result, body).catch(() => {
        // The latest local draft will be restored on reopening.
      });
    }
  }

  function showVersion(next) {
    version = next;
    const reading = version === "reading";
    narration.sync(result, hasUnsavedLibraryChanges(), reading);
    $("video-reading").setAttribute("aria-pressed", String(reading));
    $("video-subtitles").setAttribute("aria-pressed", String(!reading));
    sendButton.hidden = !reading;
    reader.setVisible(reading);
    preview.hidden = reading;
    if (!reading) {
      preview.textContent = result.subtitles;
      preview.scrollTop = 0;
    }
    $("video-download").textContent = !result.subtitles ? "下载 .md" : reading ? "下载阅读版" : "下载字幕版";
  }

  function renderResult(entry) {
    $("video-anki-feedback").hidden = true;
    result = {
      id: entry.id,
      title: entry.title,
      savedAt: entry.saved_at,
      reading: entry.documents.reading,
      originalReading: entry.documents.original_reading ?? entry.documents.reading,
      subtitles: entry.documents.subtitles,
      saving: null,
      submitted: null,
      draftValue: null,
      draftUnavailable: false,
      draftConflict: false,
      saveFailed: false,
    };
    const draft = restoreLibraryDraft(result);
    reader.loadDocument(result.originalReading, {
      edited: draft ?? pendingEditor.edited ?? result.reading,
      view: pendingEditor.view ?? reader.viewMode,
      visible: false,
    });
    pendingEditor = {};
    showStatus("video-save-status", "");
    const source = sourceLabels[entry.source] || entry.source;
    const rangeSuffix = entry.time_range ? ` · 时间段 ${entry.time_range}` : "";
    $("video-result-meta").textContent = `${entry.title} · ${source}${rangeSuffix}`;
    resultPanel.hidden = false;
    $("video-versions").hidden = !result.subtitles;
    $("video-reading-canvas").classList.toggle("markdown-reading", !result.subtitles);
    showVersion(result.subtitles ? version : "reading");
    if (result.draftConflict) {
      showStatus("video-save-status", "语料库已有更新。本机草稿已恢复，手动保存前可先复制备份。", true);
    } else if (draft !== null && hasUnsavedLibraryChanges()) {
      showStatus("video-save-status", "已恢复本机草稿，尚未保存到语料库。");
    }
    if (draft !== null || hasUnsavedLibraryChanges()) rememberLibraryDraft(result);
    updateDocumentButtons();
  }

  async function openSavedResult(id) {
    const previous = result;
    const previousText = reader.markdown;
    try {
      if (!id) throw new Error("此语料文档不存在或已删除。");
      const entry = await requestJson(libraryURL(id), { cache: "no-store" });
      if (previous !== result || reader.markdown !== previousText) return;
      const language = entry.language || "en";
      if (language !== learningLanguage) {
        setLearningLanguage(language);
        window.location.reload();
        return;
      }
      renderResult(entry);
      showStatus("saved-video-status", "");
    } catch (error) {
      showStatus("saved-video-status", error.message, true);
    }
  }

  function showTrackSample() {
    const sample = job?.state === "selecting"
      ? job.tracks.find((track) => String(track.index) === trackSelect.value)?.sample : null;
    $("track-sample").hidden = !sample;
    $("track-sample").textContent = sample ? `字幕预览：「${sample}」` : "";
  }

  /* ---------- Job Rendering & Polling ---------- */
  function render(snapshot, reopening = false) {
    const isNewJob = snapshot.id !== job?.id;
    const newState = snapshot.state !== job?.state || isNewJob;
    job = snapshot;

    const titleMeta = $("video-job-title");
    titleMeta.hidden = !job.title;
    const rangeSuffix = job.time_range ? ` · 时间段 ${job.time_range}` : "";
    titleMeta.textContent = job.title ? `当前任务：${job.title}${rangeSuffix}` : "";

    renderPipeline(job.state, job.paused_stage);
    setStatus(job.message, job.state === "failed");

    const notice = $("video-notice");
    notice.hidden = !job.notice;
    notice.textContent = job.notice || "";
    $("use-local-video").hidden = !usingBilibili || job.state !== "failed";

    const isActive = activeStates.has(job.state);
    const isPaused = job.state === "paused";
    progressWrap.hidden = !isActive && !isPaused;
    progressWrap.classList.toggle("is-paused", isPaused);
    if (isActive || isPaused) {
      progressLabel.textContent = isPaused ? "已完成进度" : job.message;
      if (job.total) {
        progress.max = job.total;
        progress.value = job.completed;
        const pct = Math.round((job.completed / job.total) * 100);
        progressPct.textContent = `${job.completed} / ${job.total} 段 · ${pct}%`;
      } else if (isPaused) {
        progress.max = 1;
        progress.value = 0;
        progressPct.textContent = "已暂停";
      } else {
        progress.removeAttribute("value");
        progressPct.textContent = "处理中";
      }
    }
    if (!isActive) stopTimer();

    trackForm.hidden = job.state !== "selecting";
    if (job.state === "selecting" && newState) {
      trackSelect.replaceChildren(
        ...job.tracks.map(
          (track) =>
            new Option(track.title ? `轨道 ${track.index} · ${track.title}` : `轨道 ${track.index}`, String(track.index))
        )
      );
      if (job.can_transcribe) trackSelect.add(new Option("使用 DeepSeek 音频转写", "audio"));
    }
    showTrackSample();

    if (job.state === "ready" && newState) {
      renderResult(job);
      if (!reopening) showToast("材料文档已生成", "success");
    }
    if (job.state === "failed" && newState && usingBilibili && /412|登录态|cookie/i.test(job.message || "")) {
      checkBilibiliAuthStatus({ refresh: true });
    }
    updateControls();
  }

  async function follow(snapshot) {
    render(snapshot);
    while (activeStates.has(job.state)) {
      await new Promise((resolve) => setTimeout(resolve, 650));
      render(await requestJson(jobURL()));
    }
  }

  async function run(action, keepElapsed = false) {
    if (busy) return;
    resumeStatus = false;
    busy = true;
    startTimer(keepElapsed);
    updateControls();
    try {
      await follow(await action());
    } catch (error) {
      stopTimer();
      resumeStatus = activeStates.has(job?.state) || job?.state === "paused";
      if (job?.state !== "paused") {
        progressWrap.hidden = true;
        renderPipeline("failed");
      }
      setStatus(error.message, true);
      $("use-local-video").hidden = !usingBilibili;
    } finally {
      busy = false;
      updateControls();
    }
  }

  function startJob({ remote, message, send }) {
    if (jobIsLocked()) return;
    run(() => {
      restoringJobId = null;
      job = null;
      result = null;
      narration.sync(null, false, false);
      version = "reading";
      pendingEditor = { view: "rich" };
      usingBilibili = remote;
      lastStageIndex = 0;
      resultPanel.hidden = true;
      $("video-notice").hidden = true;
      $("use-local-video").hidden = true;
      $("video-job-title").hidden = true;
      trackForm.hidden = true;
      showTrackSample();
      renderPipeline("queued");
      progressWrap.hidden = false;
      progressWrap.classList.remove("is-paused");
      progress.removeAttribute("value");
      progressLabel.textContent = message;
      progressPct.textContent = "处理中";
      setStatus(message);
      updateControls();
      return send();
    });
  }

  async function toggleJobPause() {
    if (!job || pausePending) return;
    if (job.state === "paused") {
      run(() => requestJson(jobURL("/resume"), { method: "POST" }), true);
      return;
    }
    if (!activeStates.has(job.state) || job.state === "pausing") return;

    pausePending = true;
    updateControls();
    try {
      await requestJson(jobURL("/pause"), { method: "POST" });
      // Polling normally observes the server state; reconnect if polling had stopped.
      if (!busy) await run(() => requestJson(jobURL()), true);
    } catch (error) {
      if (activeStates.has(job?.state)) showToast(error.message, "error");
    } finally {
      pausePending = false;
      updateControls();
    }
  }

  /* ---------- Event Wiring ---------- */
  async function checkBilibiliAuthStatus({ refresh = false } = {}) {
    if (!bilibiliAuthStatusEl || !bilibiliAuthTextEl) return;
    bilibiliAuthStatusEl.className = "auth-status checking";
    bilibiliAuthTextEl.textContent = "正在检测 Bilibili Cookie 状态…";
    if (bilibiliAuthRefreshBtn) bilibiliAuthRefreshBtn.disabled = true;
    try {
      const data = await requestJson(refresh ? "/api/bilibili/auth-status?refresh=1" : "/api/bilibili/auth-status");
      const state = data.state || "unknown";
      if (state === "unconfigured") {
        bilibiliAuthStatusEl.hidden = true;
        return;
      }
      bilibiliAuthStatusEl.hidden = false;
      bilibiliAuthStatusEl.className = `auth-status ${state}`;
      bilibiliAuthTextEl.textContent = data.message || "已完成 Bilibili Cookie 状态检测。";
    } catch {
      bilibiliAuthStatusEl.hidden = false;
      bilibiliAuthStatusEl.className = "auth-status unknown";
      bilibiliAuthTextEl.textContent = "暂时无法校验 Bilibili Cookie 状态，请点击重试。";
    } finally {
      if (bilibiliAuthRefreshBtn) bilibiliAuthRefreshBtn.disabled = false;
    }
  }

  function bindJobControls() {
    videoDropzone = setupDropzone("video-file", {
      onChange: updateControls,
      onClear() {
        showToast("已取消所选视频文件");
      },
    });

    $("source-tab-bilibili").addEventListener("click", () => setSourceTab("bilibili"));
    $("source-tab-local").addEventListener("click", () => setSourceTab("local"));
    bilibiliAuthRefreshBtn?.addEventListener("click", () => checkBilibiliAuthStatus({ refresh: true }));
    checkBilibiliAuthStatus();

    $("use-local-video").addEventListener("click", () => {
      setSourceTab("local");
      $("video-file").focus();
    });

    const onTimeInput = () => updateTimeRangeControls();
    const onTimeKeydown = (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      if (jobIsLocked()) return;
      if (upload.hidden) {
        if (!$("bilibili-start").disabled) bilibiliForm.requestSubmit();
      } else if (!$("video-start").disabled) {
        upload.requestSubmit();
      }
    };
    startTimeInput?.addEventListener("input", onTimeInput);
    endTimeInput?.addEventListener("input", onTimeInput);
    startTimeInput?.addEventListener("keydown", onTimeKeydown);
    endTimeInput?.addEventListener("keydown", onTimeKeydown);
    clearTimeRangeBtn?.addEventListener("click", () => {
      if (startTimeInput) startTimeInput.value = "";
      if (endTimeInput) endTimeInput.value = "";
      updateTimeRangeControls();
    });

    upload.addEventListener("submit", (event) => {
      event.preventDefault();
      const videoFile = videoDropzone?.getFile();
      if (!videoFile) {
        setStatus("请先选择一个本地视频文件。", true);
        return;
      }
      let range;
      try {
        range = readTimeRange();
      } catch (error) {
        setStatus(error.message, true);
        return;
      }
      const form = new FormData();
      form.append("video", videoFile);
      form.append("language", learningLanguage);
      if (range.startSeconds !== null) form.append("start_seconds", String(range.startSeconds));
      if (range.endSeconds !== null) form.append("end_seconds", String(range.endSeconds));
      startJob({
        remote: false,
        message: "正在将视频上传到本机应用…",
        send: () => requestJson("/api/video/jobs", { method: "POST", body: form }),
      });
    });

    bilibiliForm.addEventListener("submit", (event) => {
      event.preventDefault();
      const url = $("bilibili-url").value.trim();
      let range;
      try {
        range = readTimeRange();
      } catch (error) {
        setStatus(error.message, true);
        return;
      }
      const payload = { url, language: learningLanguage };
      if (range.startSeconds !== null) payload.start_seconds = range.startSeconds;
      if (range.endSeconds !== null) payload.end_seconds = range.endSeconds;
      startJob({
        remote: true,
        message: "正在提交 Bilibili 链接…",
        send: () =>
          requestJson("/api/video/jobs/bilibili", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          }),
      });
    });

    trackForm.addEventListener("submit", (event) => {
      event.preventDefault();
      const value = trackSelect.value;
      run(() =>
        requestJson(jobURL("/track"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ index: value === "audio" ? null : Number(value) }),
        })
      );
    });

    trackSelect.addEventListener("change", showTrackSample);

    pauseToggle.addEventListener("click", toggleJobPause);
    retry.addEventListener("click", () => {
      const resume = resumeStatus;
      run(() => (resume ? requestJson(jobURL()) : requestJson(jobURL("/retry"), { method: "POST" })), resume);
    });
    updateControls();
  }

  $("video-reading").addEventListener("click", () => showVersion("reading"));
  $("video-subtitles").addEventListener("click", () => showVersion("subtitles"));

  for (const button of [saveButton, readingSaveButton]) {
    button.addEventListener("click", () => persistLibraryEntry());
  }

  $("video-copy").addEventListener("click", async () => {
    try {
      await copyToClipboard(currentDocumentText());
      showToast("已复制材料到剪贴板", "success");
    } catch {
      showToast("复制失败，请手动选中复制", "error");
    }
  });

  $("video-download").addEventListener("click", () => {
    if (!result.subtitles) {
      downloadText(reader.markdown, result.title + ".md");
      return;
    }
    downloadText(currentDocumentText(), `${result.title || "视频字幕"}-${version}.md`);
  });

  async function saveLibraryCandidates() {
    const dialog = $("video-anki-picker");
    const filter = $("video-anki-filter");
    const list = $("video-anki-candidates");
    const summary = $("video-anki-selection");
    const confirm = $("video-anki-confirm");
    const cancel = $("video-anki-cancel");
    const previous = $("video-anki-prev");
    const next = $("video-anki-next");
    const pickerURL = "/api/candidate-picker";
    const { id, title, savedAt, reading } = result;
    const markdown = reader.markdown;
    const savedQuery = new URLSearchParams({ expected_saved_at: savedAt });
    const selected = new Set();
    const clear = $("video-anki-clear");
    let pickerId;
    let current;
    let saved;
    let loading = false;
    let savingSelection = false;
    let controller;
    let searchTimer;
    let opening;
    let closed = false;

    function updateControls() {
      summary.textContent = current ? `已选 ${selected.size} / ${current.total} 项` : "";
      confirm.disabled = loading || savingSelection || selected.size === 0;
      cancel.disabled = savingSelection;
      clear.disabled = savingSelection || !selected.size;
      list.inert = savingSelection || loading;
      filter.disabled = savingSelection || !pickerId;
      previous.disabled = loading || savingSelection || !current || current.page <= 1;
      next.disabled = loading || savingSelection || !current || current.page >= current.pages;
      $("video-anki-pagination").hidden = !current || current.pages <= 1;
      $("video-anki-page").textContent = current
        ? `${current.page} / ${current.pages} 页 · ${current.filtered} 项` : "";
      list.setAttribute("aria-busy", String(loading));
    }

    function selectFrom(firstId = Infinity) {
      selected.clear();
      // Picker IDs are consecutive in document order, even on filtered pages.
      for (let id = firstId; id <= current.total; id++) selected.add(id);
      for (const input of list.querySelectorAll("input")) {
        input.checked = selected.has(Number(input.value));
      }
      updateControls();
    }

    function renderCandidates(candidates) {
      const rows = document.createDocumentFragment();
      for (const candidate of candidates) {
        const row = document.createElement("li");
        row.className = "candidate-item";
        const label = document.createElement("label");
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.value = candidate.id;
        checkbox.checked = selected.has(candidate.id);
        checkbox.addEventListener("change", () => {
          if (checkbox.checked) selected.add(candidate.id);
          else selected.delete(candidate.id);
          updateControls();
        });
        const info = document.createElement("span");
        const heading = document.createElement("span");
        heading.className = "candidate-word";
        const term = document.createElement("strong");
        term.textContent = candidate.term;
        const line = document.createElement("small");
        line.textContent = `第 ${candidate.line} 行`;
        heading.append(term, line);
        const example = document.createElement("span");
        example.className = "candidate-example";
        example.textContent = candidate.example;
        info.append(heading, example);
        label.append(checkbox, info);
        const range = document.createElement("button");
        range.type = "button";
        range.className = "link-button";
        range.textContent = candidate.id === 1 ? "全选" : "从此选到末尾";
        range.title = `选中全文第 ${candidate.id} 至 ${current.total} 项，替换已选范围`;
        range.setAttribute("aria-label", `${range.textContent} · ${range.title}`);
        range.addEventListener("click", () => selectFrom(candidate.id));
        row.append(label, range);
        rows.append(row);
      }
      if (!rows.hasChildNodes()) {
        const empty = document.createElement("li");
        empty.className = "empty";
        empty.textContent = current.total ? "没有匹配的标词。" : "请先在正文标记要学习的词或短语。";
        rows.append(empty);
      }
      list.replaceChildren(rows);
      list.scrollTop = 0;
    }

    function closePicker(id) {
      if (id) fetch(`${pickerURL}/${id}`, { method: "DELETE", keepalive: true }).catch(() => {});
    }

    function releasePickerOnExit() {
      if (!savingSelection) closePicker(pickerId);
    }

    async function createPicker() {
      if (markdown === reading) {
        const response = await fetch(libraryURL(id) + "/candidate-picker?" + savedQuery, { method: "POST" });
        if (response.status !== 409) return (await AppCommon.requireSuccess(response)).json();
      }
      // Extract from the displayed revision, including unsaved marks or a restored draft.
      const form = markdownForm(title || "视频字幕", markdown);
      form.set("language", learningLanguage);
      return requestJson(pickerURL, { method: "POST", body: form });
    }

    function openPicker() {
      opening ??= createPicker()
        .then((data) => {
          if (closed || !dialog.open) {
            closePicker(data.id);
            return null;
          }
          pickerId = data.id;
          return data;
        })
        .finally(() => { opening = null; });
      return opening;
    }

    async function pickerRequest(suffix, options) {
      let response = await fetch(`${pickerURL}/${pickerId}${suffix}`, options);
      if (response.status === 404 && !options?.signal?.aborted && dialog.open) {
        if (!await openPicker()) return null;
        response = await fetch(`${pickerURL}/${pickerId}${suffix}`, options);
      }
      return (await AppCommon.requireSuccess(response, "处理标词失败，请重试。")).json();
    }

    async function loadPage(page) {
      controller?.abort();
      const request = new AbortController();
      controller = request;
      loading = true;
      updateControls();
      showStatus("video-anki-picker-status", "正在读取标词…");
      try {
        const query = new URLSearchParams({ page, query: filter.value.trim() });
        const data = pickerId
          ? await pickerRequest(`?${query}`, { signal: request.signal, cache: "no-store" })
          : await openPicker();
        if (request.signal.aborted || !data) return;
        current = data;
        renderCandidates(data.candidates);
        showStatus("video-anki-picker-status");
      } catch (error) {
        if (!request.signal.aborted && dialog.open) {
          showStatus("video-anki-picker-status", error.message, true);
        }
      } finally {
        if (controller === request) {
          loading = false;
          updateControls();
        }
      }
    }

    function filterChanged() {
      clearTimeout(searchTimer);
      controller?.abort();
      loading = true;
      updateControls();
      searchTimer = setTimeout(() => loadPage(1), 180);
    }

    async function submit(event) {
      event.preventDefault();
      if (loading || savingSelection || !selected.size) return;
      savingSelection = true;
      updateControls();
      showStatus("video-anki-picker-status", "正在保存所选词条…");
      try {
        saved = await pickerRequest("/save", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ids: [...selected] }),
        });
        if (saved) dialog.close();
      } catch (error) {
        showStatus("video-anki-picker-status", error.message, true);
      } finally {
        savingSelection = false;
        updateControls();
      }
    }

    function preventCancelDuringSave(event) {
      if (savingSelection) event.preventDefault();
    }

    filter.value = "";
    list.replaceChildren();
    updateControls();
    const formElement = dialog.querySelector("form");
    clear.onclick = () => selectFrom();
    previous.onclick = () => loadPage(current.page - 1);
    next.onclick = () => loadPage(current.page + 1);
    filter.addEventListener("input", filterChanged);
    formElement.addEventListener("submit", submit);
    dialog.addEventListener("cancel", preventCancelDuringSave);
    window.addEventListener("pagehide", releasePickerOnExit);
    dialog.showModal();
    loadPage(1);
    await new Promise((resolve) => dialog.addEventListener("close", resolve, { once: true }));
    closed = true;
    controller?.abort();
    clearTimeout(searchTimer);
    closePicker(pickerId);
    filter.removeEventListener("input", filterChanged);
    formElement.removeEventListener("submit", submit);
    dialog.removeEventListener("cancel", preventCancelDuringSave);
    window.removeEventListener("pagehide", releasePickerOnExit);
    clear.onclick = previous.onclick = next.onclick = null;
    list.replaceChildren();
    return saved;
  }

  sendButton.addEventListener("click", () => {
    sendToAnki(sendButton, result.title || "视频字幕", reader.markdown, {
      saveSelected: result.savedAt ? saveLibraryCandidates : undefined,
    });
  });
  $("video-anki-cancel").addEventListener("click", () => $("video-anki-picker").close());
  $("video-anki-filter").addEventListener("keydown", (event) => {
    if (event.key === "Enter") event.preventDefault();
  });

  window.addEventListener("beforeunload", (event) => {
    if (hasUnsavedLibraryChanges()) rememberLibraryDraft(result);
    if (hasUnsavedLibraryChanges() && result.draftUnavailable) {
      event.preventDefault();
      event.returnValue = "";
    }
  });
  window.addEventListener("pagehide", narration.suspend);
  if (savedId === undefined) {
    bindJobControls();
    restoreWorkspace();
    window.addEventListener("pagehide", rememberWorkspace);
  } else {
    openSavedResult(savedId);
    document.addEventListener("click", (event) => {
      if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey ||
          event.shiftKey || event.altKey) return;
      const link = event.target.closest("a[href]");
      if (!link || link.target || link.hasAttribute("download") || link.origin !== location.origin) return;
      if (link.pathname === location.pathname && link.search === location.search && link.hash) return;
      narration.suspend();
      if (!hasUnsavedLibraryChanges()) return;
      event.preventDefault();
      leaveDocument(link.href);
    });
    $("learning-language").addEventListener("change", (event) => {
      if (!hasUnsavedLibraryChanges()) return;
      event.stopImmediatePropagation();
      const select = event.currentTarget;
      const language = select.value;
      select.value = learningLanguage;
      leaveDocument(select.dataset.libraryUrl, language);
    }, true);
    document.addEventListener("visibilitychange", () => {
      if (document.hidden && hasUnsavedLibraryChanges()) rememberLibraryDraft(result);
    });
    window.addEventListener("pagehide", saveOnPageHide);
    window.addEventListener("pageshow", (event) => {
      if (event.persisted && !result?.draftUnavailable) {
        openSavedResult(savedId);
      }
    });
  }
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) narration.resume();
  });
})();
