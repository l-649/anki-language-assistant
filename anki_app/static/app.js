"use strict";

(() => {
  const {
    $,
    showStatus,
    postJson,
    requestJson,
    formatFileSize,
    countBoldTerms,
    toggleMarkdownBold,
    downloadBlob,
    showToast,
    setupDropzone,
    loadAnkiWorkspace,
    saveAnkiWorkspace,
    appendAnkiCandidates,
    markdownForm,
    extractAnkiCandidates,
    learningLanguage,
    languageStorageKey,
    materialLabel,
  } = AppCommon;

  const deepseekReady = document.body.dataset.deepseekReady === "true";
  const entryAudioReady = learningLanguage === "ja" || deepseekReady;
  const batchSize = Number(document.body.dataset.batchSize) || 8;
  const AUDIO_CONCURRENCY = 2;
  const GENERATE_CONCURRENCY = 2;
  const audioPayloadFields = ["language", "entry", "entry_reading", "pitch", "example", "example_reading"];
  const grammarButton = $("grammar-button");
  const pitchButton = $("apply-pitch");
  const markSeparator = " … ";
  const deckPreferenceKey = languageStorageKey("anki-target-deck-v1");
  const pasteDraftKey = languageStorageKey("anki-paste-draft-v1");
  const unsentWorkspaceKey = languageStorageKey("anki-unsent-workspace-v1");
  const exampleAudioKey = languageStorageKey("anki-example-audio");
  const exampleAudio = $("audio-example");
  try {
    exampleAudio.checked = localStorage.getItem(exampleAudioKey) !== "false";
  } catch { /* Keep the default when storage is unavailable. */ }
  const targetDeck = $("target-deck");
  const languageFields = learningLanguage === "ja" ? ["pitch", "entry_reading", "example_reading", "loanword_origin"] : ["ipa"];
  const generatedFields = [...languageFields, "part_of_speech", "meaning", "inflection", "translation"];
  const fieldNames = ["entry", ...generatedFields, "example", "focus"];
  const requiredFields = ["entry", learningLanguage === "ja" ? "pitch" : "ipa", "part_of_speech", "meaning", "example", "translation"];
  const state = {
    candidates: [],
    selected: new Set(),
    cards: new Map(),
    generated: new Set(),
    activeId: null,
    filterQuery: "",
    busy: false,
    loadingWorkspace: true,
    workspaceLoaded: false,
    lastUpdatedAt: null,
    lastExportedIds: [],
    extracting: false,
    workspaceSaved: true,
    pasteSaved: true,
    voiceId: "stella",
    generatingAudio: false,
    cancelAudio: false,
  };

  let previewRequest = null;
  let audioRevision = 0;
  let previewTimer = null;
  let extractAbortController = null;
  let markdownDropzone = null;
  let templateDropzone = null;
  let saveTimer = null;
  let pendingSave = false;
  let saveRevision = 0;
  let savedRevision = 0;
  let contentRevision = 0;
  let savingWorkspace = false;
  let workspaceBase = null;
  let workspaceConflict = null;
  let saveChain = Promise.resolve();
  let activeAudioState = { id: null, entry: null, example: null };
  let previewAudioInput = null;
  const previewClips = new Map();

  function workspaceSnapshot() {
    return {
      candidates: state.candidates.map((item) => ({ ...item })),
      selected: [...state.selected],
      cards: Array.from(state.cards, ([id, card]) => [id, { ...card }]),
      generated: [...state.generated],
      activeId: state.activeId,
      voiceId: state.voiceId,
    };
  }

  function restoreDeckPreference() {
    try {
      targetDeck.value = localStorage.getItem(deckPreferenceKey) ?? targetDeck.defaultValue;
    } catch {
      targetDeck.value = targetDeck.defaultValue;
    }
  }

  function applyWorkspace(workspace) {
    const {
      candidates = [],
      selected = [],
      cards = [],
      generated = [],
      activeId = null,
      voiceId = "stella",
      updated_at = null,
    } = workspace || {};
    state.candidates = candidates;
    state.selected = new Set(selected);
    state.cards = new Map(cards.map(([id, card]) => [
      id, Object.assign(state.cards.get(id) || {}, card, { language: card.language || learningLanguage }),
    ]));
    state.generated = new Set(generated);
    state.activeId = activeId ?? null;
    state.voiceId = voiceId === "tide" ? "tide" : "stella";
    state.lastUpdatedAt = updated_at;
    $("audio-voice").value = state.voiceId;
    syncExportCleanupVisibility();
  }

  async function restoreWorkspace({ silent = false } = {}) {
    const revision = saveRevision;
    if (!silent) {
      state.loadingWorkspace = true;
      syncControls();
    }
    try {
      const workspace = await loadAnkiWorkspace();
      if (silent && (revision !== saveRevision || !state.workspaceSaved || state.busy)) return false;
      const changed = !state.workspaceLoaded || workspace.updated_at !== state.lastUpdatedAt;
      state.workspaceLoaded = true;
      state.workspaceSaved = true;
      showStatus("workspace-storage-status");
      if (changed) {
        workspaceBase = workspace;
        applyWorkspace(workspace);
        return true;
      }
      return false;
    } catch (error) {
      if (!silent) {
        showStatus("workspace-storage-status", error.message, true);
      }
      return false;
    } finally {
      if (!silent) {
        state.loadingWorkspace = false;
      }
    }
  }

  function updateWorkspaceConflict(remote) {
    workspaceConflict = remote;
    $("workspace-conflict-actions").hidden = !remote;
    if (remote) $("workspace-retry-save").hidden = true;
  }

  function mergeRemoteWorkspace(remote, prefer = "") {
    const merged = mergeAnkiWorkspace(workspaceBase, workspaceSnapshot(), remote, prefer);
    if (!merged.workspace) {
      updateWorkspaceConflict(remote);
      showStatus("workspace-storage-status",
        `有 ${merged.conflicts} 项在两端同时修改。请选择这些项目要保留的版本，其他改动会自动合并。`, true);
      return false;
    }
    updateWorkspaceConflict(null);
    workspaceBase = remote;
    const focused = document.activeElement;
    const editingCard = state.activeId;
    const inCardForm = $("card-form").contains(focused);
    const selectionStart = focused?.selectionStart;
    const selectionEnd = focused?.selectionEnd;
    applyWorkspace({ ...merged.workspace, updated_at: remote.updated_at });
    renderEditor();
    if (inCardForm && editingCard === state.activeId) {
      focused.focus({ preventScroll: true });
      if (selectionStart !== null && selectionStart !== undefined) {
        focused.setSelectionRange(selectionStart, selectionEnd);
      }
    }
    return true;
  }

  function clearUnsentWorkspace() {
    try {
      sessionStorage.removeItem(unsentWorkspaceKey);
    } catch {}
  }

  function onlyPositionChanged() {
    return contentRevision <= savedRevision && Boolean(workspaceBase?.updated_at) && state.cards.has(state.activeId);
  }

  function preserveUnsentWorkspace() {
    if (!workspaceBase || saveRevision === savedRevision) return;
    const snapshot = workspaceSnapshot();
    try {
      sessionStorage.setItem(unsentWorkspaceKey, JSON.stringify({ base: workspaceBase, local: snapshot }));
    } catch {}
    if (savingWorkspace || workspaceConflict || !pendingSave) return;
    const positionOnly = onlyPositionChanged();
    const diff = positionOnly ? null : diffAnkiWorkspace(workspaceBase, snapshot);
    if (diff?.empty) return;
    const patchKeys = diff ? Object.keys(diff.patch) : [];
    const usePositionOnly = positionOnly || (
      patchKeys.length === 1 && patchKeys[0] === "activeId"
      && Boolean(workspaceBase?.updated_at) && state.cards.has(snapshot.activeId)
    );
    saveAnkiWorkspace(snapshot, {
      expectedUpdatedAt: workspaceBase.updated_at,
      keepalive: true,
      compact: true,
      positionOnly: usePositionOnly,
      patch: usePositionOnly ? null : (diff?.patch || null),
    })
      .catch(() => {});
  }

  function restoreUnsentWorkspace() {
    if (!workspaceBase) return;
    let draft;
    try {
      draft = JSON.parse(sessionStorage.getItem(unsentWorkspaceKey));
    } catch {
      return;
    }
    if (!draft?.base || !draft.local) return;
    const remote = workspaceBase;
    workspaceBase = draft.base;
    applyWorkspace({ ...draft.local, updated_at: draft.base.updated_at });
    contentRevision = ++saveRevision;
    state.workspaceSaved = false;
    if (mergeRemoteWorkspace(remote)) flushWorkspaceSave();
  }

  function flushWorkspaceSave({ prefer = "" } = {}) {
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    if (!workspaceBase) return saveChain;
    pendingSave = false;
    saveChain = saveChain.then(async () => {
      if (savedRevision === saveRevision) return;
      if (workspaceConflict && (!prefer || !mergeRemoteWorkspace(workspaceConflict, prefer))) return;
      savingWorkspace = true;
      try {
        for (let attempt = 0; attempt < 3; attempt++) {
          const positionOnly = onlyPositionChanged();
          const snapshot = positionOnly ? { ...workspaceBase, activeId: state.activeId } : workspaceSnapshot();
          const revision = saveRevision;
          const diff = positionOnly ? null : diffAnkiWorkspace(workspaceBase, snapshot);
          if (diff?.empty) {
            savedRevision = revision;
            state.workspaceSaved = revision === saveRevision;
            if (state.workspaceSaved) clearUnsentWorkspace();
            showStatus("workspace-storage-status");
            $("workspace-retry-save").hidden = true;
            return;
          }
          const patchKeys = diff ? Object.keys(diff.patch) : [];
          const usePositionOnly = positionOnly || (
            patchKeys.length === 1 && patchKeys[0] === "activeId"
            && Boolean(workspaceBase?.updated_at) && state.cards.has(snapshot.activeId)
          );
          try {
            const saved = await saveAnkiWorkspace(snapshot, {
              expectedUpdatedAt: workspaceBase.updated_at,
              compact: true,
              positionOnly: usePositionOnly,
              patch: usePositionOnly ? null : (diff?.patch || null),
              keepalive: usePositionOnly,
            });
            workspaceBase = { ...snapshot, updated_at: saved.updated_at };
            state.lastUpdatedAt = saved.updated_at;
            savedRevision = revision;
            state.workspaceSaved = revision === saveRevision;
            if (state.workspaceSaved) clearUnsentWorkspace();
            showStatus("workspace-storage-status");
            $("workspace-retry-save").hidden = true;
            return;
          } catch (error) {
            if (!error.workspace || attempt === 2) throw error;
            if (!mergeRemoteWorkspace(error.workspace)) return;
          }
        }
      } catch (error) {
        state.workspaceSaved = false;
        showStatus("workspace-storage-status", error.message, true);
        $("workspace-retry-save").hidden = false;
      } finally {
        savingWorkspace = false;
      }
    });
    return saveChain;
  }

  function rememberWorkspace({ immediate = true, positionOnly = false } = {}) {
    if (!state.workspaceLoaded) return;
    saveRevision++;
    if (!positionOnly) contentRevision = saveRevision;
    state.workspaceSaved = false;
    if (saveTimer) {
      clearTimeout(saveTimer);
      saveTimer = null;
    }
    if (immediate) {
      flushWorkspaceSave();
    } else {
      pendingSave = true;
      saveTimer = setTimeout(() => flushWorkspaceSave(), 260);
    }
  }

  function syncExportCleanupVisibility() {
    const cleanup = $("export-cleanup");
    if (!cleanup) return;
    if (state.lastExportedIds.length) {
      const candidates = new Set(state.candidates.map((item) => item.id));
      state.lastExportedIds = state.lastExportedIds.filter((id) => state.cards.has(id) || candidates.has(id));
    }
    cleanup.hidden = !state.lastExportedIds.length;
  }

  /* ---------- Utilities ---------- */
  function escapeRegExp(text) {
    return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function buildFocusRegex(focus) {
    if (!focus) return null;
    const left = learningLanguage === "en" && /[A-Za-z0-9]/.test(focus[0]) ? "(?<![A-Za-z0-9_])" : "";
    const right = learningLanguage === "en" && /[A-Za-z0-9]/.test(focus[focus.length - 1]) ? "(?![A-Za-z0-9_])" : "";
    try {
      return new RegExp(left + escapeRegExp(focus) + right, "i");
    } catch {
      return new RegExp(escapeRegExp(focus), "i");
    }
  }

  function focusRanges(text, focus) {
    if (learningLanguage !== "ja") {
      const match = buildFocusRegex(focus)?.exec(text);
      return match ? [[match.index, match.index + match[0].length]] : [];
    }
    const parts = text.includes(focus) ? [focus] : focus.split(markSeparator);
    const ranges = [];
    let end = 0;
    for (const part of parts) {
      const start = text.indexOf(part, end);
      if (!part || start < 0) return [];
      end = start + part.length;
      ranges.push([start, end]);
    }
    return ranges;
  }

  function appendHighlightedText(container, text, focus) {
    let cursor = 0;
    for (const [start, end] of focusRanges(text, focus)) {
      const mark = document.createElement("mark");
      mark.textContent = text.slice(start, end);
      container.append(text.slice(cursor, start), mark);
      cursor = end;
    }
    container.append(text.slice(cursor));
  }

  function isCardComplete(card) {
    return requiredFields.every((name) => Boolean(card[name] && card[name].trim()));
  }

  function filteredCandidates() {
    const q = state.filterQuery.trim().toLowerCase();
    if (!q) return state.candidates;
    return state.candidates.filter(
      (item) => item.term.toLowerCase().includes(q) || item.example.toLowerCase().includes(q)
    );
  }

  function selectedCandidates() {
    return state.candidates.filter((candidate) => state.selected.has(candidate.id));
  }

  function grammarInput() {
    if (state.selected.size < 2) return null;
    const items = selectedCandidates();
    const first = items[0];
    if (items.length < 2) return null;
    if (items.some((item) => item.source !== first.source || item.example !== first.example)) return null;
    const { example } = first;
    const marks = items.map(({ term }) => ({ term, start: example.indexOf(term) }));
    marks.sort((a, b) => a.start - b.start);
    let end = 0;
    for (const mark of marks) {
      if (!mark.term || mark.term.includes(markSeparator) || mark.start < end) return null;
      if (mark.start !== example.lastIndexOf(mark.term)) return null;
      end = mark.start + mark.term.length;
    }
    const term = marks.map((mark) => mark.term).join(markSeparator);
    if (term.length > 240 || example.includes(term)) return null;
    return { ...first, term };
  }

  function importSummary(found, added) {
    if (!found) return `未找到加粗的${materialLabel}词条。`;
    if (!added) return `这 ${found} 个词条已在待制卡清单中。`;
    const duplicates = found - added;
    return `已加入 ${added} 个词条。` + (duplicates ? `清单中已有 ${duplicates} 个相同词条。` : "");
  }

  /* ---------- Source Mode Tabs ---------- */
  function setSourceMode(mode, { focus = false } = {}) {
    const isFile = mode === "file";
    $("mode-file").setAttribute("aria-selected", String(isFile));
    $("mode-paste").setAttribute("aria-selected", String(!isFile));
    $("upload-form").hidden = !isFile;
    $("paste-form").hidden = isFile;
    if (!isFile && focus) {
      $("paste-markdown").focus();
    }
    syncControls();
  }

  function updatePasteControls() {
    const text = $("paste-markdown").value;
    const title = $("paste-title").value;
    const count = countBoldTerms(text);
    $("paste-bold-count").textContent = count + " 个标词";
    $("clear-paste").hidden = !text && !title;
  }

  function rememberPasteDraft() {
    const draft = {
      title: $("paste-title").value,
      text: $("paste-markdown").value,
      mode: $("upload-form").hidden ? "paste" : "file",
    };
    try {
      sessionStorage.setItem(pasteDraftKey, JSON.stringify(draft));
      state.pasteSaved = true;
      showStatus("paste-storage-status");
    } catch {
      state.pasteSaved = false;
      showStatus("paste-storage-status", "无法暂存粘贴的材料，请先复制正文或提取生词。", true);
    }
  }

  function restorePasteDraft() {
    let draft = null;
    try {
      draft = JSON.parse(sessionStorage.getItem(pasteDraftKey));
    } catch {}
    $("paste-title").value = draft?.title || "";
    $("paste-markdown").value = draft?.text || "";
    setSourceMode(draft?.mode === "paste" ? "paste" : "file");
    updatePasteControls();
  }

  function togglePasteMark() {
    if (!toggleMarkdownBold($("paste-markdown"))) {
      showStatus("upload-status", "请先在正文中选中一个单词或短语。");
      return;
    }
    showStatus("upload-status");
    updatePasteControls();
    rememberPasteDraft();
    syncControls();
  }

  /* ---------- Controls & Candidate Rendering ---------- */
  function syncControls(visible = filteredCandidates()) {
    const locked = state.busy || state.loadingWorkspace;
    const audioLocked = locked || state.generatingAudio;
    $("workspace-keep-local").disabled = locked;
    $("workspace-keep-remote").disabled = locked;
    $("workspace-retry-save").disabled = locked;
    const total = state.candidates.length;
    const visibleSelected = visible.filter((item) => state.selected.has(item.id)).length;
    const selectedCount = state.selected.size;

    const selectAll = $("select-all");
    selectAll.checked = visible.length > 0 && visibleSelected === visible.length;
    selectAll.indeterminate = visibleSelected > 0 && visibleSelected < visible.length;
    selectAll.disabled = locked || visible.length === 0;

    for (const checkbox of $("candidate-list").querySelectorAll("input[type='checkbox']")) {
      checkbox.checked = state.selected.has(Number(checkbox.value));
      checkbox.disabled = locked;
    }

    if (total) {
      const filterSuffix = state.filterQuery.trim() ? `（筛选显示 ${visible.length} 项）` : "";
      $("candidate-summary").textContent = `已选 ${selectedCount} / ${total} 项${filterSuffix}`;
    }

    const hasMdFile = Boolean(markdownDropzone?.getFile());
    const hasPasteText = Boolean($("paste-markdown").value.trim());

    $("mode-file").disabled = locked;
    $("learning-language").disabled = audioLocked;
    $("mode-paste").disabled = locked;
    $("file-read").disabled = locked || !hasMdFile;
    $("paste-read").disabled = locked || !hasPasteText;
    $("extract-button").disabled = locked || !hasMdFile;
    $("paste-extract-button").disabled = locked || !hasPasteText;
    $("cancel-extract-button").hidden = !state.extracting;
    $("cancel-paste-extract-button").hidden = !state.extracting;
    markdownDropzone?.setDisabled(locked);
    templateDropzone?.setDisabled(locked);
    $("paste-markdown").disabled = locked;
    $("paste-title").disabled = locked;
    $("paste-mark-bold").disabled = locked || !hasPasteText;
    $("clear-paste").disabled = locked;
    $("candidate-filter").disabled = locked;
    $("remove-candidates").disabled = locked || !selectedCount;
    $("draft-button").disabled = locked || !selectedCount;
    $("generate-button").disabled = locked || !selectedCount || !deepseekReady;
    if (grammarButton) {
      grammarButton.hidden = !grammarInput();
      grammarButton.disabled = locked || !deepseekReady;
    }
    $("card-fields").disabled = locked;
    $("add-card-button").disabled = locked;
    $("export-button").disabled = locked || !state.cards.size;
    targetDeck.disabled = locked;
    const packageDisabled = locked || !state.cards.size || !targetDeck.value.trim();
    $("export-apkg").disabled = packageDisabled;
    $("export-transfer").disabled = packageDisabled;
    const clearExportedBtn = $("clear-exported");
    if (clearExportedBtn) clearExportedBtn.disabled = locked;
    $("audio-voice").disabled = audioLocked;
    exampleAudio.disabled = audioLocked;
    $("entry-rerecord").disabled = audioLocked || !entryAudioReady;
    $("example-rerecord").disabled = audioLocked || !deepseekReady || !exampleAudio.checked;
    $("audio-batch").disabled = audioLocked || ![...state.cards.values()].some(hasAudioText);
    $("audio-cancel").hidden = !state.generatingAudio;
    $("audio-cancel").disabled = state.cancelAudio;

    syncActiveCardControls();
  }

  function syncActiveCardControls() {
    const locked = state.busy || state.loadingWorkspace;
    const audioLocked = locked || state.generatingAudio;
    const activeIndex = $("active-card").selectedIndex;
    $("audio-current").disabled = audioLocked || !hasAudioText(state.cards.get(state.activeId));
    $("prev-card").disabled = locked || activeIndex <= 0;
    $("next-card").disabled = locked || activeIndex < 0 || activeIndex >= state.cards.size - 1;
    $("regen-card").disabled = locked || !deepseekReady || !state.cards.has(state.activeId);
    $("remove-card").disabled = locked || !state.cards.has(state.activeId);

  }

  function renderCandidates() {
    const list = $("candidate-list");
    const visible = filteredCandidates();
    list.replaceChildren();

    for (const candidate of visible) {
      const row = document.createElement("li");
      row.className = "candidate-item";

      const label = document.createElement("label");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.value = String(candidate.id);

      const details = document.createElement("span");
      const word = document.createElement("span");
      word.className = "candidate-word";

      const wordLeft = document.createElement("span");
      wordLeft.className = "candidate-word-left";

      const term = document.createElement("strong");
      term.textContent = candidate.term;
      term.lang = learningLanguage;
      wordLeft.append(term);

      if (state.generated.has(candidate.id) || state.cards.has(candidate.id)) {
        const generated = state.generated.has(candidate.id);
        const badge = document.createElement("span");
        badge.id = "candidate-badge-" + candidate.id;
        badge.className = generated ? "candidate-badge ai" : "candidate-badge draft";
        badge.textContent = generated ? "已生成" : "草稿";
        wordLeft.append(badge);
      }

      const source = document.createElement("small");
      source.textContent = candidate.source.replace(/\.md$/i, "");
      source.title = `${candidate.source} · 第 ${candidate.line} 行`;

      const example = document.createElement("span");
      example.className = "candidate-example";
      example.lang = learningLanguage;
      appendHighlightedText(example, candidate.example, candidate.term);

      word.append(wordLeft, source);
      details.append(word, example);
      label.append(checkbox, details);
      row.append(label);
      list.append(row);
    }

    const empty = state.candidates.length === 0;
    const noMatch = !empty && visible.length === 0;
    list.hidden = empty || noMatch;
    $("candidate-no-match").hidden = !noMatch;
    $("candidate-summary").hidden = empty;
    $("candidate-toolbar").hidden = empty;
    $("candidate-actions").hidden = empty;
    $("candidate-empty").hidden = !empty;

    syncControls(visible);
  }

  /* ---------- Cards State & Editor ---------- */
  function createDraft(candidate) {
    return {
      ipa: "",
      pitch: "",
      entry_reading: "",
      example_reading: "",
      loanword_origin: "",
      ...Object.fromEntries(fieldNames.map((field) => [field, ""])),
      language: learningLanguage,
      entry: candidate.term,
      example: candidate.example,
      focus: candidate.term,
    };
  }

  function prepareCards(candidates) {
    for (const candidate of candidates) {
      if (!state.cards.has(candidate.id)) state.cards.set(candidate.id, createDraft(candidate));
    }
    rememberWorkspace();
  }

  const cardRows = new Map();

  function updateCardLabel(id, card) {
    const { option, index, pill } = cardRows.get(id);
    const label = card.entry || "未填写词条";
    option.textContent = `${index + 1} / ${state.cards.size} · ${label}`;
    pill.lastElementChild.textContent = `${index + 1}. ${label}`;
    pill.classList.toggle("complete", isCardComplete(card));
  }

  function renderCardRail() {
    cardRows.clear();
    const options = document.createDocumentFragment();
    const rail = document.createDocumentFragment();
    for (const [id, card] of state.cards.entries()) {
      const option = new Option("", String(id), false, id === state.activeId);
      options.append(option);
      const pill = document.createElement("button");
      pill.type = "button";
      pill.role = "option";
      pill.className = "card-pill";
      pill.setAttribute("aria-selected", "false");
      pill.dataset.cardId = String(id);

      const dot = document.createElement("span");
      dot.className = "pill-dot";
      dot.setAttribute("aria-hidden", "true");

      pill.append(dot, document.createElement("span"));
      rail.append(pill);
      cardRows.set(id, { index: cardRows.size, option, pill });
      updateCardLabel(id, card);
    }
    $("active-card").replaceChildren(options);
    $("card-rail").replaceChildren(rail);
  }

  function renderCardSummary() {
    const cards = [...state.cards.values()];
    const total = cards.length;
    const completed = cards.filter(isCardComplete).length;
    const incomplete = total - completed;
    $("card-summary").textContent =
      total + " 张卡片" + (incomplete ? ` · ${incomplete} 张待补全` : " · 已全部就绪");
    $("export-count").textContent = `全部 ${total} 张${incomplete ? `，${incomplete} 张待补全` : ""}`;
    const pct = total ? Math.round((completed / total) * 100) : 0;
    $("card-completion-bar").style.width = pct + "%";
  }

  function updateFocusHint(card) {
    const hint = $("focus-hint");
    if (!card || !card.focus.trim() || !card.example.trim()) {
      hint.hidden = true;
      return;
    }
    hint.hidden = focusRanges(card.example, card.focus.trim()).length > 0;
  }

  function audioOptions() {
    return { voice_id: state.voiceId, include_example: exampleAudio.checked };
  }

  function audioCardPayload(card) {
    const payload = {};
    for (const field of audioPayloadFields) {
      payload[field] = card?.[field] || (field === "language" ? learningLanguage : "");
    }
    return payload;
  }

  function sameAudioCard(card, payload) {
    if (!card || !payload) return false;
    return audioPayloadFields.every(
      (field) => (card[field] || (field === "language" ? learningLanguage : "")) === payload[field]
    );
  }

  async function runConcurrent(items, limit, worker, shouldStop = () => false) {
    let cursor = 0;
    const workers = Array.from({ length: Math.min(limit, items.length) }, async () => {
      while (!shouldStop()) {
        const index = cursor++;
        if (index >= items.length) break;
        await worker(items[index], index);
      }
    });
    await Promise.all(workers);
  }

  function hasAudioText(card) {
    return Boolean((entryAudioReady && card?.entry?.trim()) ||
      (deepseekReady && exampleAudio.checked && card?.example?.trim()));
  }

  function releasePreviewClip(kind) {
    const clip = previewClips.get(kind);
    if (!clip) return;
    previewClips.delete(kind);
    clip.request.abort();
    const player = $(`${kind}-audio`);
    player.onloadedmetadata = player.onerror = null;
    player.pause();
    if (clip.url) {
      player.removeAttribute("src");
      player.load();
      URL.revokeObjectURL(clip.url);
    }
    $(`${kind}-audio-retry`).hidden = true;
  }

  async function loadPreviewClip(kind, filename) {
    releasePreviewClip(kind);
    const player = $(`${kind}-audio`);
    const label = $(`${kind}-audio-label`);
    const retry = $(`${kind}-audio-retry`);
    const clip = { filename, request: new AbortController(), url: null };
    previewClips.set(kind, clip);
    player.hidden = true;
    retry.hidden = true;
    label.hidden = false;
    label.textContent = "正在加载试听…";

    function showLoadError() {
      if (previewClips.get(kind) !== clip) return;
      releasePreviewClip(kind);
      player.hidden = true;
      label.hidden = false;
      label.textContent = "试听加载失败";
      retry.hidden = false;
    }

    try {
      // Request the small clip as an authenticated page resource. Some mobile
      // players omit HTTP Basic credentials on their own media requests.
      const response = await AppCommon.requireSuccess(await fetch(`/api/audio/${encodeURIComponent(filename)}`, {
        credentials: "same-origin",
        signal: clip.request.signal,
      }));
      const audio = await response.blob();
      if (clip.request.signal.aborted) return;
      if (!audio.size || audio.type !== "audio/mpeg") throw new Error("无效的试听音频。");
      clip.url = URL.createObjectURL(audio);
      player.onerror = showLoadError;
      player.onloadedmetadata = () => {
        if (!Number.isFinite(player.duration) || player.duration <= 0) {
          showLoadError();
          return;
        }
        player.hidden = false;
        // Native controls display whole seconds, so show the true duration of short words.
        label.hidden = player.duration >= 1;
        label.textContent = label.hidden ? "" : `${player.duration.toFixed(2)} 秒`;
      };
      player.src = clip.url;
      player.load();
    } catch {
      showLoadError();
    }
  }

  function renderAudioPreview(audio = {}, card = state.cards.get(state.activeId), checking = false) {
    activeAudioState = {
      id: state.activeId,
      entry: audio.entry || null,
      example: audio.example || null,
    };
    for (const kind of ["entry", "example"]) {
      const player = $(`${kind}-audio`);
      const label = $(`${kind}-audio-label`);
      const disabled = kind === "example" && !exampleAudio.checked;
      const filename = !disabled && audio[kind];
      $(`${kind}-rerecord`).hidden = !filename || !(kind === "entry" ? entryAudioReady : deepseekReady);
      if (filename) {
        if (previewClips.get(kind)?.filename !== filename) loadPreviewClip(kind, filename);
      } else {
        releasePreviewClip(kind);
        $(`${kind}-audio-retry`).hidden = true;
        player.hidden = true;
        label.hidden = false;
        label.textContent = disabled ? "已关闭" : !card?.[kind]?.trim() ? "待填写" : checking ? "查询缓存…" : "待生成";
      }
    }
  }

  function schedulePreview(delay = 160) {
    clearTimeout(previewTimer);
    previewRequest?.abort();
    if (pitchButton) pitchButton.hidden = true;
    const card = state.cards.get(state.activeId);
    const options = audioOptions();
    const input = JSON.stringify([state.activeId, audioCardPayload(card), options]);
    if (previewAudioInput !== input) {
      previewAudioInput = input;
      renderAudioPreview({}, card, Boolean(card));
    }
    if (!card) return;
    updateFocusHint(card);
    const request = new AbortController();
    previewRequest = request;
    previewTimer = setTimeout(async () => {
      const audioAtRequest = audioRevision;
      try {
        const preview = await requestJson(`/api/preview?${new URLSearchParams(options)}`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(card),
          signal: request.signal,
        });
        if (request.signal.aborted) return;
        // The server emits fixed card HTML and escapes all editable text.
        $("front-preview").innerHTML = preview.front;
        $("back-preview").innerHTML = preview.back;
        if (pitchButton && preview.suggested_pitch) {
          pitchButton.value = preview.suggested_pitch;
          pitchButton.textContent = "采用词典音调 " + preview.suggested_pitch;
          pitchButton.hidden = false;
        }
        if (audioAtRequest === audioRevision) renderAudioPreview(preview.audio, card);
      } catch {
        if (request.signal.aborted) return;
        $("front-preview").textContent = "暂时无法预览。";
        $("back-preview").textContent = "";
        if (audioAtRequest === audioRevision && !previewClips.size) renderAudioPreview({}, card);
      }
    }, delay);
  }

  function loadActiveCard() {
    const card = state.cards.get(state.activeId);
    if (card) {
      for (const field of fieldNames) {
        $("card-form").elements.namedItem(field).value = card[field] || "";
      }
    }
    $("front-preview").replaceChildren();
    $("back-preview").replaceChildren();
    schedulePreview(0);
    const rail = $("card-rail");
    const previous = rail.querySelector(".active");
    const current = rail.children[$("active-card").selectedIndex];
    if (previous) {
      previous.classList.remove("active");
      previous.setAttribute("aria-selected", "false");
    }
    if (current) {
      current.classList.add("active");
      current.setAttribute("aria-selected", "true");
    }
  }

  function renderEditor() {
    if (!state.generatingAudio) showStatus("audio-status");
    $("editor").hidden = !state.cards.size;
    if (!state.cards.has(state.activeId)) {
      state.activeId = state.cards.keys().next().value ?? null;
    }
    renderCardSummary();
    renderCardRail();
    loadActiveCard();
    renderCandidates();
    syncExportCleanupVisibility();
  }

  function selectCard(id) {
    if (!state.cards.has(id) || state.activeId === id) return;
    state.activeId = id;
    $("active-card").value = String(id);
    rememberWorkspace({ immediate: false, positionOnly: true });
    loadActiveCard();
    syncActiveCardControls();
  }

  function switchCardByOffset(offset) {
    const picker = $("active-card");
    const target = picker.options[picker.selectedIndex + offset];
    if (target) selectCard(Number(target.value));
  }

  /* ---------- Extraction ---------- */
  function cancelExtraction() {
    if (extractAbortController) {
      extractAbortController.abort();
    }
  }

  async function extractFormData(formData) {
    extractAbortController = new AbortController();
    state.busy = true;
    state.extracting = true;
    syncControls();
    showStatus("upload-status", "正在读取材料并提取加粗词条…");
    try {
      if (pendingSave) await flushWorkspaceSave();
      else await saveChain;
      if (!state.workspaceSaved) throw new Error("请先处理待制卡清单的保存提示，再提取新词条。");
      const result = await extractAnkiCandidates(formData, extractAbortController.signal);
      let added = 0;
      if (result.candidates.length) {
        const saved = await appendAnkiCandidates(result);
        added = saved.added;
        workspaceBase = saved.workspace;
        applyWorkspace(saved.workspace);
        state.workspaceLoaded = true;
        state.workspaceSaved = true;
        showStatus("workspace-storage-status");
        if (added) showStatus("generation-status");
      }
      state.filterQuery = "";
      $("candidate-filter").value = "";
      renderEditor();
      const summary = importSummary(result.candidates.length, added);
      showStatus("upload-status", summary);
    } catch (error) {
      if (error.name === "AbortError") {
        showStatus("upload-status", "已取消提取。");
        showToast("已取消提取");
      } else {
        showStatus("upload-status", error.message, true);
      }
    } finally {
      extractAbortController = null;
      state.busy = false;
      state.extracting = false;
      syncControls();
    }
  }

  /* ---------- Fullscreen Markdown preview ---------- */
  let previewFile = null;
  let previewChanged = false;
  const previewReader = setupReadingEditor("import", {
    onExit() {
      $("import-result").hidden = true;
      if (previewChanged && previewFile && previewFile === markdownDropzone.getFile()) {
        markdownDropzone.replaceContent(previewReader.markdown);
      }
      previewReader.clearDocument();
      previewFile = null;
    },
    onChange() {
      previewChanged = true;
      if (!previewFile) {
        $("paste-markdown").value = previewReader.markdown;
        $("paste-markdown").dispatchEvent(new Event("input"));
      }
    },
  });

  function previewMarkdown(markdown, file = null) {
    previewFile = file;
    previewChanged = false;
    previewReader.loadDocument(markdown, { view: "rich" });
    $("import-result").hidden = false;
    previewReader.enterFullscreen();
    $("import-reading-canvas").scrollTop = 0;
  }

  $("file-read").addEventListener("click", async () => {
    const file = markdownDropzone.getFile();
    if (!file || file.size > 2 * 1024 * 1024) {
      showStatus("upload-status", "请选择 2 MB 以内的 Markdown 文件。", true);
      return;
    }
    try {
      const text = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer());
      if (file === markdownDropzone.getFile()) previewMarkdown(text, file);
    } catch {
      showStatus("upload-status", "读取失败，请确认文件使用 UTF-8 编码。", true);
    }
  });
  $("paste-read").addEventListener("click", () => previewMarkdown($("paste-markdown").value));

  /* ---------- Event Wiring ---------- */
  markdownDropzone = setupDropzone("markdown-file", {
    async inspectFile(file) {
      const size = formatFileSize(file.size);
      if (file.size > 2 * 1024 * 1024) {
        return { text: `${size} · 超过 2 MB 限制，请更换文件`, warn: true };
      }
      const text = await file.text();
      const count = countBoldTerms(text);
      if (count > 0) {
        return { text: `${size} · 约 ${count} 个标注词组`, warn: false };
      }
      return { text: `${size} · 未检测到 **加粗** 标记`, warn: true };
    },
    onChange() {
      syncControls();
    },
    onClear() {
      showStatus("upload-status");
      showToast("已取消所选材料文件");
    },
  });

  templateDropzone = setupDropzone("template-file", {
    onClear() {
      showToast("已恢复使用内置 Anki 模板");
    },
  });

  $("mode-file").addEventListener("click", () => {
    setSourceMode("file");
    rememberPasteDraft();
  });
  $("mode-paste").addEventListener("click", () => {
    setSourceMode("paste", { focus: true });
    rememberPasteDraft();
  });
  for (const name of ["paste-markdown", "paste-title"]) {
    $(name).addEventListener("input", () => {
      updatePasteControls();
      rememberPasteDraft();
      syncControls();
    });
  }
  $("paste-mark-bold").addEventListener("click", togglePasteMark);
  $("paste-markdown").addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "b") {
      event.preventDefault();
      togglePasteMark();
    }
  });

  $("clear-paste").addEventListener("click", () => {
    $("paste-title").value = "";
    $("paste-markdown").value = "";
    updatePasteControls();
    rememberPasteDraft();
    showStatus("upload-status");
    showToast("已清空粘贴内容");
    syncControls();
    $("paste-markdown").focus();
  });

  $("cancel-extract-button").addEventListener("click", cancelExtraction);
  $("cancel-paste-extract-button").addEventListener("click", cancelExtraction);

  $("upload-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const mdFile = markdownDropzone?.getFile();
    if (!mdFile) {
      showStatus("upload-status", "请先选择一个 .md 文件。", true);
      return;
    }
    const form = new FormData();
    form.append("markdown", mdFile);
    const tplFile = templateDropzone?.getFile();
    if (tplFile) form.append("template", tplFile);
    await extractFormData(form);
  });

  $("paste-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = $("paste-markdown").value;
    if (!text.trim()) {
      showStatus("upload-status", `请先粘贴${materialLabel}材料内容。`, true);
      return;
    }
    const title = $("paste-title").value.trim() || (learningLanguage === "ja" ? "japanese-notes" : "english-notes");
    const form = markdownForm(title, text);
    const tplFile = templateDropzone?.getFile();
    if (tplFile) form.append("template", tplFile);
    await extractFormData(form);
  });

  $("candidate-filter").addEventListener("input", (event) => {
    state.filterQuery = event.target.value;
    renderCandidates();
  });

  $("candidate-list").addEventListener("change", (event) => {
    const checkbox = event.target;
    if (checkbox.type !== "checkbox") return;
    const id = Number(checkbox.value);
    if (checkbox.checked) state.selected.add(id);
    else state.selected.delete(id);
    rememberWorkspace();
    syncControls();
  });

  $("select-all").addEventListener("change", (event) => {
    const visible = filteredCandidates();
    if (event.target.checked) {
      visible.forEach((item) => state.selected.add(item.id));
    } else {
      visible.forEach((item) => state.selected.delete(item.id));
    }
    rememberWorkspace();
    syncControls();
  });

  $("remove-candidates").addEventListener("click", () => {
    const count = state.selected.size;
    const hasCards = [...state.selected].some((id) => state.cards.has(id));
    if (hasCards && !window.confirm(`移除所选 ${count} 个词条及其卡片？`)) return;
    state.candidates = state.candidates.filter((item) => !state.selected.has(item.id));
    for (const id of state.selected) {
      state.cards.delete(id);
      state.generated.delete(id);
    }
    state.selected.clear();
    renderEditor();
    rememberWorkspace();
    showStatus("generation-status");
    showToast(`已移除 ${count} 个词条`);
  });

  $("draft-button").addEventListener("click", () => {
    prepareCards(selectedCandidates());
    renderEditor();
    showStatus("export-status");
    showStatus("generation-status", `已建立 ${state.cards.size} 张可编辑卡片草稿。`);
    $("editor").scrollIntoView({ behavior: "smooth", block: "start" });
  });

  function generationInput(candidate, card, overwrite = false) {
    if (candidate && (!card.example.trim() || card.example === candidate.example)) {
      // A draft with a custom highlight, translation or reading is tied to that exact wording.
      const preserve = (card.focus && card.focus !== candidate.term)
        || (!overwrite && (card.translation || card.example_reading));
      return { ...candidate, preserve_example: Boolean(preserve) };
    }
    const example = card.example.trim();
    return {
      id: candidate?.id ?? 1,
      term: card.focus.trim() || card.entry.trim() || candidate?.term,
      example,
      context: example,
      line: candidate?.line ?? 1,
      language: learningLanguage,
      preserve_example: true,
    };
  }

  function applyGeneration(card, input, generated, overwrite) {
    if (overwrite || card.entry === input.term) card.entry = generated.entry;
    if (!input.preserve_example) card.example = generated.example;
    if (!card.focus.trim() || (!input.preserve_example && card.focus === input.term)) card.focus = generated.focus;
    for (const field of generatedFields) {
      if (overwrite || !card[field]?.trim()) card[field] = generated[field] || "";
    }
  }

  $("generate-button").addEventListener("click", async () => {
    const candidates = selectedCandidates();
    const pending = candidates.filter((candidate) => !state.generated.has(candidate.id));
    let completed = candidates.length - pending.length;
    prepareCards(candidates);
    state.busy = true;
    renderEditor();
    showStatus("export-status");
    const batches = [];
    for (let start = 0; start < pending.length; start += batchSize) {
      batches.push(pending.slice(start, start + batchSize));
    }
    let failedBatches = 0;
    let lastError = "";
    const updateGenerationStatus = () => {
      const failText = failedBatches ? ` · ${failedBatches} 批失败` : "";
      showStatus("generation-status", `DeepSeek 正在生成 · ${completed} / ${candidates.length} 张${failText}`);
    };
    try {
      if (batches.length) {
        updateGenerationStatus();
        await runConcurrent(batches, GENERATE_CONCURRENCY, async (batch) => {
          const inputs = batch.map((item) => generationInput(item, state.cards.get(item.id)));
          try {
            const response = await postJson("/api/generate", { candidates: inputs });
            const cards = await response.json();
            batch.forEach((candidate, index) => {
              const draft = state.cards.get(candidate.id);
              if (!draft) return;
              applyGeneration(draft, inputs[index], cards[index], false);
              state.generated.add(candidate.id);
              updateCardLabel(candidate.id, draft);
              const badge = $("candidate-badge-" + candidate.id);
              if (badge) {
                badge.className = "candidate-badge ai";
                badge.textContent = "已生成";
              }
              completed++;
            });
            rememberWorkspace();
            renderCardSummary();
            if (batch.some((candidate) => candidate.id === state.activeId)) loadActiveCard();
            updateGenerationStatus();
          } catch (error) {
            failedBatches += 1;
            lastError = error.message || "生成失败";
            updateGenerationStatus();
          }
        });
      }
      if (failedBatches) {
        showStatus(
          "generation-status",
          `${lastError} 已完成 ${completed} / ${candidates.length} 张（${failedBatches} 批失败），可继续编辑或重试补齐。`,
          true
        );
      } else {
        showStatus("generation-status", `所选词条已完成 ${completed} 张卡片。`);
        showToast(`所选词条已完成 ${completed} 张卡片`, "success");
        $("editor").scrollIntoView({ behavior: "smooth", block: "start" });
      }
    } finally {
      state.busy = false;
      syncControls();
    }
  });

  function addManualCard(card) {
    const random = crypto.getRandomValues(new Uint32Array(2));
    const id = -(random[0] * 0x100000 + (random[1] >>> 12) + 1);
    state.cards.set(id, card);
    state.activeId = id;
  }

  function showAddedCard() {
    rememberWorkspace();
    renderEditor();
    $("editor").scrollIntoView({ behavior: "smooth", block: "start" });
  }

  $("add-card-button").addEventListener("click", () => {
    addManualCard(createDraft({ term: "", example: "" }));
    showAddedCard();
    $("card-form").elements.namedItem("entry").focus();
    showToast("已新增空白卡片");
  });

  grammarButton?.addEventListener("click", async () => {
    const input = grammarInput();
    if (!input || state.busy || !deepseekReady) return;
    const existing = [...state.cards].find(([, card]) => card.example === input.example && card.focus === input.term);
    if (existing) {
      selectCard(existing[0]);
      $("editor").scrollIntoView({ behavior: "smooth", block: "start" });
      showToast("已定位到这张语法卡");
      return;
    }
    state.busy = true;
    syncControls();
    showStatus("generation-status", "DeepSeek 正在分析同句标记…");
    try {
      const response = await postJson("/api/generate", { candidates: [{ ...input, preserve_example: true }] });
      const [card] = await response.json();
      const current = grammarInput();
      if (current?.id !== input.id || current.term !== input.term || current.example !== input.example) {
        showStatus("generation-status", "所选标记已变更，请重新选择。", true);
        return;
      }
      const hasDrafts = [...state.selected].some((id) => state.cards.has(id));
      if (hasDrafts) {
        addManualCard(card);
        showStatus("generation-status", "已另建一张语法卡，保留原有草稿。");
      } else {
        state.candidates = state.candidates.flatMap((item) => {
          if (item.id === input.id) return [input];
          return state.selected.has(item.id) ? [] : [item];
        });
        state.cards.set(input.id, card);
        state.generated.add(input.id);
        state.activeId = input.id;
        showStatus("generation-status", "已合并标记并生成一张语法卡。");
      }
      state.selected.clear();
      showAddedCard();
    } catch (error) {
      showStatus("generation-status", error.message, true);
    } finally {
      state.busy = false;
      syncControls();
    }
  });

  $("regen-card").addEventListener("click", async () => {
    const id = state.activeId;
    const card = state.cards.get(id);
    if (!card || !deepseekReady) return;
    const sourceCandidate = state.candidates.find((item) => item.id === id);
    const payloadCandidate = generationInput(sourceCandidate, card, true);
    if (!payloadCandidate.term || !payloadCandidate.example) {
      showStatus("export-status", `请先填写「${materialLabel}词条」和「${materialLabel}例句」，再使用 AI 补全此卡。`, true);
      return;
    }
    state.busy = true;
    syncControls();
    showStatus("export-status", "DeepSeek 正在补全当前卡片…");
    try {
      const response = await postJson("/api/generate", { candidates: [payloadCandidate] });
      const [generated] = await response.json();
      if (state.cards.get(id) !== card) {
        showStatus("export-status", "这张卡片已在另一端移除。", true);
        return;
      }
      applyGeneration(card, payloadCandidate, generated, true);
      if (sourceCandidate) state.generated.add(sourceCandidate.id);
      rememberWorkspace();
      renderEditor();
      showStatus("export-status");
      showToast("当前卡片已由 DeepSeek 补全", "success");
    } catch (error) {
      showStatus("export-status", error.message, true);
    } finally {
      state.busy = false;
      syncControls();
    }
  });

  $("card-rail").addEventListener("click", (event) => {
    const pill = event.target.closest(".card-pill");
    if (!pill || state.busy) return;
    selectCard(Number(pill.dataset.cardId));
  });

  $("active-card").addEventListener("change", (event) => {
    selectCard(Number(event.target.value));
  });

  $("prev-card").addEventListener("click", () => switchCardByOffset(-1));
  $("next-card").addEventListener("click", () => switchCardByOffset(1));

  document.addEventListener("keydown", (event) => {
    if (!state.cards.size || state.busy || !event.altKey) return;
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      switchCardByOffset(-1);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      switchCardByOffset(1);
    }
  });

  pitchButton?.addEventListener("click", () => {
    const field = $("card-pitch");
    field.value = pitchButton.value;
    field.dispatchEvent(new Event("input", { bubbles: true }));
  });

  $("card-form").addEventListener("submit", (event) => event.preventDefault());
  $("card-form").addEventListener("input", (event) => {
    const field = event.target.name;
    if (!fieldNames.includes(field)) return;
    const card = state.cards.get(state.activeId);
    if (!card) return;
    card[field] = event.target.value;
    if (!state.generatingAudio && ["entry", "example", "entry_reading", "example_reading", "pitch"].includes(field)) {
      showStatus("audio-status");
    }
    rememberWorkspace({ immediate: false });
    const { pill } = cardRows.get(state.activeId);
    showStatus("export-status");
    const completionChanged = pill.classList.contains("complete") !== isCardComplete(card);
    if (field === "entry" || completionChanged) updateCardLabel(state.activeId, card);
    if (completionChanged) renderCardSummary();
    schedulePreview();
  });

  $("remove-card").addEventListener("click", () => {
    const ids = [...state.cards.keys()];
    const currentIndex = ids.indexOf(state.activeId);
    state.cards.delete(state.activeId);
    state.generated.delete(state.activeId);
    state.selected.delete(state.activeId);
    const remaining = [...state.cards.keys()];
    state.activeId = remaining[Math.min(currentIndex, remaining.length - 1)] ?? null;
    rememberWorkspace();
    showStatus("generation-status");
    renderEditor();
    showToast("已移除当前卡片");
  });

  async function generatePronunciations(entries, regenerate = null) {
    const opts = audioOptions();
    const items = entries
      .filter(([, card]) => hasAudioText(card))
      .map(([id, card]) => ({
        id,
        payload: audioCardPayload(card),
        label: card.entry?.trim() || "未填写词条",
      }));
    if (state.busy || state.generatingAudio || !items.length) return;
    state.generatingAudio = true;
    state.cancelAudio = false;
    syncControls();
    showStatus("export-status");

    const partLabel = (kind) => (kind === "entry" ? "词条" : "例句");
    const sameOpts = () => {
      const currentOpts = audioOptions();
      return currentOpts.voice_id === opts.voice_id && currentOpts.include_example === opts.include_example;
    };
    const refreshActiveAudio = (cardIds, payload, audio) => {
      if (!sameOpts() || !cardIds.includes(state.activeId)) return;
      const currentCard = state.cards.get(state.activeId);
      if (cardIds[0] === state.activeId && sameAudioCard(currentCard, payload)) {
        audioRevision++;
        const merged = activeAudioState.id === state.activeId
          ? {
              entry: audio.entry || activeAudioState.entry,
              example: audio.example || activeAudioState.example,
            }
          : audio;
        renderAudioPreview(merged, currentCard);
      } else {
        schedulePreview(0);
      }
    };

    try {
      if (regenerate) {
        const item = items[0];
        showStatus("audio-status", `正在重新生成${partLabel(regenerate)}发音…`);
        const response = await postJson("/api/audio/generate", { card: item.payload, ...opts, regenerate });
        const audio = await response.json();
        if (sameOpts() && state.activeId === item.id && sameAudioCard(state.cards.get(state.activeId), item.payload)) {
          audioRevision++;
          renderAudioPreview(audio, state.cards.get(state.activeId));
        }
        const summary = `已重新生成${partLabel(regenerate)}发音。`;
        showStatus("audio-status", summary);
        showToast(summary, "success");
        return;
      }

      showStatus("audio-status", `正在检查 ${items.length} 张卡片的已有发音…`);
      const statusItems = [];
      for (let start = 0; start < items.length; start += 500) {
        if (state.cancelAudio) break;
        const chunk = items.slice(start, start + 500).map((item) => item.payload);
        const response = await postJson("/api/audio/status", { cards: chunk, ...opts });
        const data = await response.json();
        statusItems.push(...(data.items || []));
      }
      if (state.cancelAudio) {
        showStatus("audio-status", "已停止生成发音。");
        return;
      }

      let skippedClips = 0;
      const tasksByKey = new Map();
      const tasks = [];
      for (let i = 0; i < items.length; i++) {
        const item = items[i];
        const info = statusItems[i] || { audio: {}, missing: [], keys: {} };
        const missing = new Set(info.missing || []);
        for (const kind of opts.include_example && deepseekReady ? ["entry", "example"] : ["entry"]) {
          if (missing.has(kind)) {
            const key = info.keys?.[kind] || `${item.id}:${kind}`;
            const existingTask = tasksByKey.get(key);
            if (existingTask) {
              existingTask.cardIds.push(item.id);
            } else {
              const task = {
                key,
                cardIds: [item.id],
                payload: item.payload,
                kind,
                label: item.label,
              };
              tasksByKey.set(key, task);
              tasks.push(task);
            }
          } else if (info.audio?.[kind]) {
            skippedClips += 1;
          }
        }
        if (
          !missing.size && sameOpts() && state.activeId === item.id
          && sameAudioCard(state.cards.get(state.activeId), item.payload)
        ) {
          renderAudioPreview(info.audio, state.cards.get(state.activeId));
        }
      }

      if (!tasks.length) {
        const summary = items.length === 1
          ? `本卡 ${skippedClips} 段发音均已就绪，已跳过已有音频。`
          : `全部 ${items.length} 张卡片的 ${skippedClips} 段发音均已就绪，已跳过已有音频。`;
        showStatus("audio-status", summary);
        showToast(summary, "success");
        return;
      }

      let succeeded = 0;
      let totalTasks = tasks.length;
      const failed = [];
      const updateProgress = () => {
        if (state.cancelAudio) return;
        const parts = [`正在生成发音 · ${succeeded} / ${totalTasks} 段`];
        if (skippedClips) parts.push(`已跳过 ${skippedClips} 段`);
        if (failed.length) parts.push(`失败 ${failed.length} 段`);
        if (items.length > 1) parts.push("期间可继续编辑其他卡片");
        showStatus("audio-status", parts.join(" · "));
      };

      updateProgress();
      await runConcurrent(
        tasks,
        AUDIO_CONCURRENCY,
        async (task) => {
          if (state.cancelAudio) return;
          if (!task.cardIds.some((id) => state.cards.has(id))) {
            totalTasks -= 1;
            updateProgress();
            return;
          }
          try {
            const response = await postJson("/api/audio/generate", {
              card: task.payload,
              ...opts,
              part: task.kind,
            });
            const audio = await response.json();
            succeeded += 1;
            refreshActiveAudio(task.cardIds, task.payload, audio);
          } catch (error) {
            failed.push({
              label: task.label,
              kind: partLabel(task.kind),
              message: error.message || "生成失败",
            });
          } finally {
            updateProgress();
          }
        },
        () => state.cancelAudio
      );

      const skippedText = skippedClips ? `，已跳过 ${skippedClips} 段已有发音` : "";
      if (state.cancelAudio) {
        const failText = failed.length ? `，失败 ${failed.length} 段` : "";
        showStatus("audio-status", `已停止生成。本次生成 ${succeeded} 段${skippedText}${failText}。`, failed.length > 0);
      } else if (failed.length) {
        const detail = failed
          .slice(0, 2)
          .map((item) => `${item.label}（${item.kind}）：${item.message}`)
          .join("；");
        const more = failed.length > 2 ? ` 等 ${failed.length} 段` : "";
        showStatus(
          "audio-status",
          `已生成 ${succeeded} 段${skippedText}，${failed.length} 段失败（${detail}${more}）。已生成的发音可直接复用，重试将自动跳过。`,
          true
        );
      } else {
        const summary = `已生成 ${succeeded} 段发音${skippedText}。`;
        showStatus("audio-status", summary);
        showToast(summary, "success");
      }
    } catch (error) {
      showStatus(
        "audio-status",
        regenerate ? `${error.message} 已保留原发音。` : error.message,
        true
      );
    } finally {
      state.generatingAudio = false;
      state.cancelAudio = false;
      syncControls();
      schedulePreview(0);
    }
  }

  $("audio-voice").addEventListener("change", (event) => {
    state.voiceId = event.target.value;
    rememberWorkspace();
    showStatus("audio-status");
    showStatus("export-status");
    schedulePreview(0);
  });
  for (const kind of ["entry", "example"]) {
    $(`${kind}-audio-retry`).addEventListener("click", () => {
      if (activeAudioState[kind]) loadPreviewClip(kind, activeAudioState[kind]);
    });
  }
  exampleAudio.addEventListener("change", () => {
    try {
      localStorage.setItem(exampleAudioKey, String(exampleAudio.checked));
    } catch { /* Storage unavailable. */ }
    showStatus("audio-status");
    showStatus("export-status");
    syncControls();
    schedulePreview(0);
  });
  $("audio-current").addEventListener("click", () => {
    if (state.cards.has(state.activeId)) generatePronunciations([[state.activeId, state.cards.get(state.activeId)]]);
  });
  for (const kind of ["entry", "example"]) {
    $(`${kind}-rerecord`).addEventListener("click", () => {
      if (state.cards.has(state.activeId)) {
        generatePronunciations([[state.activeId, state.cards.get(state.activeId)]], kind);
      }
    });
  }
  $("audio-batch").addEventListener("click", () => generatePronunciations([...state.cards.entries()]));
  $("audio-cancel").addEventListener("click", () => {
    state.cancelAudio = true;
    $("audio-cancel").disabled = true;
    showStatus("audio-status", "正在等待当前发音请求完成后停止…");
  });
  $("entry-audio").addEventListener("play", () => $("example-audio").pause());
  $("example-audio").addEventListener("play", () => $("entry-audio").pause());

  targetDeck.addEventListener("input", () => {
    try {
      localStorage.setItem(deckPreferenceKey, targetDeck.value);
    } catch {}
    showStatus("export-status");
    syncControls();
  });

  async function exportWorkspace(format) {
    const apkg = format !== "csv";
    const deckName = targetDeck.value.trim();
    if (apkg && !deckName) return;
    const entries = [...state.cards.entries()];
    const invalidIndex = entries.findIndex(([, card]) => !card.entry.trim() || !card.example.trim());
    if (invalidIndex >= 0) {
      selectCard(entries[invalidIndex][0]);
      showStatus("export-status", `第 ${invalidIndex + 1} 张卡片缺少词条或例句，请补全后再导出。`, true);
      return;
    }
    const label = format === "zip" ? "传输 ZIP" : apkg ? "APKG" : "CSV";
    const url = format === "zip" ? "/api/export/apkg?transfer_zip=true" : apkg ? "/api/export/apkg" : "/api/export";
    state.busy = true;
    syncControls();
    showStatus("export-status", `正在生成 Anki ${label}…`);
    try {
      const sources = new Set(
        state.candidates.filter((item) => state.cards.has(item.id)).map((item) => item.source)
      );
      const response = await postJson(url, {
        source_name: sources.size === 1 ? sources.values().next().value : "待制卡清单",
        cards: [...state.cards.values()],
        ...audioOptions(),
        ...(apkg ? { deck_name: deckName } : {}),
      });
      const disposition = response.headers.get("Content-Disposition") || "";
      const filename = disposition.match(/filename\*=UTF-8''([^;]+)/)?.[1];
      downloadBlob(await response.blob(), filename ? decodeURIComponent(filename) : `anki.${format}`);
      const skipped = Number(response.headers.get("X-Duplicate-Cards") || 0);
      const count = state.cards.size - skipped;
      let message = `${label} 已生成，共 ${count} 张卡片。` + (skipped ? `已合并 ${skipped} 张重复卡片。` : "");
      if (apkg) {
        message += `目标牌组为 ${deckName}。`;
        const audioCount = Number(response.headers.get("X-Audio-Count") || 0);
        const missing = Number(response.headers.get("X-Audio-Missing") || 0);
        message += `已打包 ${audioCount} 段发音。` + (missing ? `还有 ${missing} 段发音待生成。` : "");
        if (format === "zip") message += "传到手机后解压，再导入其中的 APKG。";
      }
      state.lastExportedIds = entries.map(([id]) => id);
      syncExportCleanupVisibility();
      showStatus("export-status", message);
      showToast(`${label} 已下载`, "success");
    } catch (error) {
      showStatus("export-status", error.message, true);
    } finally {
      state.busy = false;
      syncControls();
    }
  }

  $("export-button").addEventListener("click", () => exportWorkspace("csv"));
  $("export-apkg").addEventListener("click", () => exportWorkspace("apkg"));
  $("export-transfer").addEventListener("click", () => exportWorkspace("zip"));

  $("clear-exported")?.addEventListener("click", () => {
    syncExportCleanupVisibility();
    const ids = state.lastExportedIds;
    if (!ids.length) return;
    if (!window.confirm(`从待制卡清单和卡片编辑区移除本次已导出的 ${ids.length} 项内容？未导出的词条会继续保留。`)) {
      return;
    }
    const idSet = new Set(ids);
    state.candidates = state.candidates.filter((item) => !idSet.has(item.id));
    for (const id of idSet) {
      state.cards.delete(id);
      state.generated.delete(id);
      state.selected.delete(id);
    }
    state.lastExportedIds = [];
    renderEditor();
    rememberWorkspace();
    showStatus("generation-status");
    showStatus("export-status");
    showToast(`已清理 ${ids.length} 项已导出内容`);
  });

  $("workspace-keep-local").addEventListener("click", () => flushWorkspaceSave({ prefer: "local" }));
  $("workspace-keep-remote").addEventListener("click", () => flushWorkspaceSave({ prefer: "remote" }));
  $("workspace-retry-save").addEventListener("click", () => flushWorkspaceSave());

  window.addEventListener("pagehide", preserveUnsentWorkspace);
  window.addEventListener("pagehide", () => {
    clearTimeout(previewTimer);
    previewRequest?.abort();
    releasePreviewClip("entry");
    releasePreviewClip("example");
  });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) schedulePreview(0);
  });

  window.addEventListener("beforeunload", (event) => {
    if (!state.workspaceSaved || !state.pasteSaved) {
      event.preventDefault();
      event.returnValue = "";
    }
  });

  async function syncWorkspaceFromServer() {
    if (state.busy || state.loadingWorkspace || pendingSave || !state.workspaceSaved) return;
    const changed = await restoreWorkspace({ silent: true });
    if (changed) renderEditor();
  }

  window.addEventListener("pageshow", async (event) => {
    if (event.persisted && state.workspaceSaved) {
      if (state.pasteSaved) restorePasteDraft();
      await syncWorkspaceFromServer();
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      syncWorkspaceFromServer();
    } else if (pendingSave) {
      flushWorkspaceSave();
    }
  });

  restoreDeckPreference();
  restorePasteDraft();
  renderEditor();
  restoreWorkspace().then(() => {
    restoreUnsentWorkspace();
    renderEditor();
  });
})();
