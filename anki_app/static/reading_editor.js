"use strict";

function setupReadingEditor(prefix, { onChange, onViewChange, onExit } = {}) {
  const {
    $,
    countBoldTerms,
    countWords,
    countUnit,
    showToast,
    toggleMarkdownBold,
    learningLanguage,
    isFuriganaEnabled,
    setFuriganaEnabled,
    getCachedFurigana,
    fetchFuriganaBlocks,
    appendTextWithFurigana,
    getPlainSelectionOffsets,
  } = AppCommon;
  const element = (name) => $(prefix + "-" + name);
  const ESCAPABLE_CHARS = new Set("\\`*_{}[]<>~#.-+=");
  const resultPanel = element("result");
  const enterFullscreen = AppCommon.setupReadingFullscreen(resultPanel, () => {
    tapMarking.cancel();
    onExit?.();
  });
  const readingStage = element("reading-stage");
  const readingCanvas = element("reading-canvas");
  const selectionPopover = element("selection-popover");
  const popoverMarkBtn = element("popover-mark-btn");
  const editor = element("editor");
  const furiganaBtn = resultPanel.querySelector(".furigana-toggle");
  const markButton = element("mark-bold-btn");

  setupReadingCopy(readingCanvas);
  const tapMarking = setupTapMarking(
    resultPanel, readingCanvas, markButton, (index) => parsedBlocks[index], applyRichSelectionMark
  );

  let originalMarkdown = "";
  let editedMarkdown = "";
  let viewMode = "rich";
  let parsedBlocks = [];
  let normalized = "";
  let furiganaEnabled = isFuriganaEnabled();
  let furiganaRenderSeq = 0;

  /* ---------- Markdown parsing and reading editor ---------- */
  function findClosingMarker(raw, from, marker) {
    let i = from;
    while (i <= raw.length - 2) {
      if (raw[i] === "\\" && i + 1 < raw.length) {
        i += 2;
        continue;
      }
      if (raw[i] === marker[0] && raw[i + 1] === marker[1] && i > from && !/\s/.test(raw[i - 1])) {
        return i;
      }
      i += 1;
    }
    return -1;
  }

  function parseInlineSegments(raw, start = 0) {
    const segments = [];
    const charMap = [];
    let textBuf = "";
    let textStart = start;
    let i = start;

    function flushText(endPos) {
      if (!textBuf) return;
      segments.push({ kind: "text", plain: textBuf, rawStart: textStart, rawEnd: endPos });
      textBuf = "";
    }

    while (i < raw.length) {
      if (raw[i] === "\\" && i + 1 < raw.length && ESCAPABLE_CHARS.has(raw[i + 1])) {
        if (!textBuf) textStart = i;
        textBuf += raw[i + 1];
        charMap.push({ start: i, end: i + 2 });
        i += 2;
        continue;
      }

      const pair = raw.slice(i, i + 2);
      if ((pair === "**" || pair === "__") && i + 2 < raw.length && !/\s/.test(raw[i + 2])) {
        const closeIdx = findClosingMarker(raw, i + 2, pair);
        if (closeIdx !== -1) {
          flushText(i);
          const innerStart = i + 2;
          const innerEnd = closeIdx;
          let plain = "";
          for (let j = innerStart; j < innerEnd; j += 1) {
            if (raw[j] === "\\" && j + 1 < innerEnd && ESCAPABLE_CHARS.has(raw[j + 1])) {
              plain += raw[j + 1];
              charMap.push({ start: j, end: j + 2 });
              j += 1;
            } else {
              plain += raw[j];
              charMap.push({ start: j, end: j + 1 });
            }
          }
          segments.push({
            kind: "bold",
            marker: pair,
            plain,
            rawStart: i,
            rawEnd: closeIdx + 2,
            innerStart,
            innerEnd,
          });
          i = closeIdx + 2;
          textStart = i;
          continue;
        }
      }

      if (!textBuf) textStart = i;
      textBuf += raw[i];
      charMap.push({ start: i, end: i + 1 });
      i += 1;
    }

    flushText(raw.length);
    return { segments, charMap };
  }

  function parseBlock(raw, start) {
    const heading = raw.match(/^#{1,6}[ \t]+/);
    const isHeading = heading && !raw.trimEnd().includes("\n");
    const { segments, charMap } = parseInlineSegments(raw, isHeading ? heading[0].length : 0);
    const plain = segments.map((seg) => seg.plain).join("");
    return { type: isHeading ? "heading" : "paragraph", raw, start, end: start + raw.length, segments, charMap, plain };
  }

  function parseReadingBlocks(markdown) {
    const normalized = (markdown || "").replace(/\r\n/g, "\n");
    const blocks = [];
    const splitter = /\n[ \t]*\n+/g;
    let cursor = 0;

    function pushBlock(start, end) {
      const raw = normalized.slice(start, end);
      if (raw.trim()) blocks.push(parseBlock(raw, start));
    }

    let match;
    while ((match = splitter.exec(normalized)) !== null) {
      pushBlock(cursor, match.index);
      cursor = match.index + match[0].length;
    }
    pushBlock(cursor, normalized.length);
    return { normalized, blocks };
  }

  /* ---------- Reading Editor & Marking ---------- */
  function hidePopover() {
    selectionPopover.hidden = true;
  }

  function updateDocStats() {
    const text = editedMarkdown;
    const words = countWords(text);
    const bolds = countBoldTerms(text);
    element("doc-stats").textContent = `${words} ${countUnit} · ${bolds} 个标词`;
    element("reset-btn").hidden = text === originalMarkdown;
  }

  function setMarkdownText(nextText, immediate = true, changedBlock = null) {
    editedMarkdown = nextText;
    if (editor.value !== nextText) editor.value = nextText;
    if (changedBlock !== null) {
      readingCanvas.children[changedBlock].replaceWith(renderParagraph(parsedBlocks[changedBlock], changedBlock));
      tapMarking.refresh();
    } else if (viewMode === "rich") {
      renderRichReading();
    }
    updateDocStats();
    onChange?.({ immediate });
  }

  function updateBlockMarks(index, raw) {
    const prior = parsedBlocks[index];
    const next = parseBlock(raw, prior.start);
    const updated = normalized.slice(0, prior.start) + raw + normalized.slice(prior.end);
    // Only marker changes preserve the paragraph boundaries and pending ruby readings.
    if (next.plain !== prior.plain || /\n[ \t]*\n/.test(raw) || !raw.trim()) {
      setMarkdownText(updated);
      return;
    }
    normalized = updated;
    parsedBlocks[index] = next;
    const delta = next.end - prior.end;
    for (let i = index + 1; i < parsedBlocks.length; i++) {
      parsedBlocks[i].start += delta;
      parsedBlocks[i].end += delta;
    }
    setMarkdownText(updated, true, index);
  }

  function unmarkSegment(blockIdx, rawStart, rawEnd, innerStart, innerEnd, labelText) {
    const block = parsedBlocks[blockIdx];
    if (!block) return;
    const newBlockRaw =
      block.raw.slice(0, rawStart) + block.raw.slice(innerStart, innerEnd) + block.raw.slice(rawEnd);
    hidePopover();
    updateBlockMarks(blockIdx, newBlockRaw);
    if (labelText) showToast(`已取消标词：${labelText}`);
  }

  function updateFuriganaToggle() {
    if (!furiganaBtn) return;
    furiganaBtn.hidden = viewMode !== "rich";
    furiganaBtn.setAttribute("aria-pressed", String(furiganaEnabled));
    furiganaBtn.title = furiganaEnabled ? "点击隐藏假名注音" : "点击显示假名注音";
  }

  function renderParagraph(block, blockIdx) {
    const isHeading = block.type === "heading";
    const para = document.createElement(isHeading ? "h3" : "p");
    para.className = isHeading ? "reading-heading" : "reading-para";
    para.dataset.blockIdx = String(blockIdx);
    const blockSpans = learningLanguage === "ja" ? getCachedFurigana(block.plain) : null;
    let plainOffset = 0;

    for (const seg of block.segments) {
      if (seg.kind === "text") {
        appendTextWithFurigana(para, seg.plain, plainOffset, blockSpans);
        plainOffset += seg.plain.length;
      } else {
        const mark = document.createElement("mark");
        mark.className = "marked-term";
        mark.title = "点击取消标词";
        mark.dataset.plainText = seg.plain;
        appendTextWithFurigana(mark, seg.plain, plainOffset, blockSpans);
        plainOffset += seg.plain.length;
        mark.dataset.blockIdx = String(blockIdx);
        mark.dataset.rawStart = String(seg.rawStart);
        mark.dataset.rawEnd = String(seg.rawEnd);
        mark.dataset.innerStart = String(seg.innerStart);
        mark.dataset.innerEnd = String(seg.innerEnd);
        para.append(mark);
      }
    }
    return para;
  }

  function renderParagraphs() {
    const fragment = document.createDocumentFragment();
    parsedBlocks.forEach((block, index) => fragment.append(renderParagraph(block, index)));
    readingCanvas.replaceChildren(fragment);
    tapMarking.refresh();
  }

  function renderRichReading() {
    const seq = ++furiganaRenderSeq;
    ({ normalized, blocks: parsedBlocks } = parseReadingBlocks(editedMarkdown));
    const useFurigana = learningLanguage === "ja";
    readingCanvas.classList.toggle("has-furigana", useFurigana);
    readingCanvas.classList.toggle("hide-furigana", !furiganaEnabled);
    updateFuriganaToggle();
    renderParagraphs();
    if (useFurigana) {
      fetchFuriganaBlocks(parsedBlocks.map((block) => block.plain))
        .then((updated) => {
          if (updated && seq === furiganaRenderSeq && !readingStage.hidden) {
            preserveReadingPosition(readingCanvas, renderParagraphs);
          }
        })
        .catch(() => {});
    }
  }

  function getRichSelectionInfo() {
    const selection = window.getSelection();
    if (!selection || selection.isCollapsed || selection.rangeCount === 0) return null;
    const range = selection.getRangeAt(0);
    const startEl = range.startContainer.nodeType === 1 ? range.startContainer : range.startContainer.parentElement;
    const endEl = range.endContainer.nodeType === 1 ? range.endContainer : range.endContainer.parentElement;
    const startPara = startEl?.closest?.(".reading-para, .reading-heading");
    const endPara = endEl?.closest?.(".reading-para, .reading-heading");
    if (!startPara || !endPara || startPara !== endPara || !readingCanvas.contains(startPara)) {
      return { crossBlock: true };
    }

    const blockIdx = Number(startPara.dataset.blockIdx);
    const block = parsedBlocks[blockIdx];
    if (!block) return null;

    const { fullPlain, plainStart, plainEnd } = getPlainSelectionOffsets(startPara, range);
    const selectedRaw = fullPlain.slice(plainStart, plainEnd);
    if (!selectedRaw.trim()) return null;

    const leading = selectedRaw.match(/^\s*/)[0].length;
    const trailing = selectedRaw.match(/\s*$/)[0].length;
    let startIdx = plainStart + leading;
    let endIdx = plainEnd - trailing;

    const wordChar = /[A-Za-z0-9'’-]/;
    if (startIdx < endIdx && wordChar.test(fullPlain[startIdx])) {
      while (startIdx > 0 && wordChar.test(fullPlain[startIdx - 1])) startIdx -= 1;
    }
    if (startIdx < endIdx && wordChar.test(fullPlain[endIdx - 1])) {
      while (endIdx < fullPlain.length && wordChar.test(fullPlain[endIdx])) endIdx += 1;
    }
    if (startIdx >= endIdx || endIdx > block.charMap.length) return null;

    const mark = AppCommon.getReadingMark(blockIdx, block, startIdx, endIdx);
    return mark && { ...mark, range };
  }

  // Map the visible selection back to Markdown, excluding ruby annotations.
  function selectedMarkdown() {
    if (viewMode === "source") return editor.value.slice(editor.selectionStart, editor.selectionEnd);
    const selection = window.getSelection();
    if (!selection?.rangeCount || selection.isCollapsed) return "";
    const range = selection.getRangeAt(0);
    if (!readingCanvas.contains(range.commonAncestorContainer)) return "";
    const passages = [];
    for (const para of readingCanvas.children) {
      if (!range.intersectsNode(para)) continue;
      const block = parsedBlocks[Number(para.dataset.blockIdx)];
      const { plainStart, plainEnd } = getPlainSelectionOffsets(para, range);
      if (plainEnd <= plainStart) continue;
      const start = block.charMap[plainStart].start;
      const end = block.charMap[plainEnd - 1].end;
      const bold = block.segments.filter((seg) => seg.kind === "bold");
      const opening = bold.find((seg) => start >= seg.innerStart && start < seg.innerEnd);
      const closing = bold.find((seg) => end > seg.innerStart && end <= seg.innerEnd);
      passages.push((opening?.marker || "") + block.raw.slice(start, end) + (closing?.marker || ""));
    }
    return passages.join("\n\n").trim();
  }

  function updateSelectionPopover() {
    if (readingStage.hidden) {
      hidePopover();
      return;
    }
    const info = getRichSelectionInfo();
    if (!info || info.crossBlock) {
      hidePopover();
      return;
    }
    const rect = info.range.getBoundingClientRect();
    if (!rect.width && !rect.height) {
      hidePopover();
      return;
    }
    popoverMarkBtn.innerHTML = info.insideBold ? "取消标词" : "<strong>B</strong> 标为生词";
    const centerX = Math.min(window.innerWidth - 72, Math.max(72, rect.left + rect.width / 2));
    const topY = Math.max(48, rect.top);
    selectionPopover.style.left = `${centerX}px`;
    selectionPopover.style.top = `${topY}px`;
    selectionPopover.hidden = false;
  }

  function applyRichSelectionMark(info = getRichSelectionInfo()) {
    if (!info) {
      showToast("请先选中要学习的词或短语");
      return;
    }
    if (info.crossBlock) {
      showToast("请在同一个段落内划选词组");
      return;
    }

    const { blockIdx, block, cutStart, cutEnd, insideBold } = info;
    if (insideBold) {
      window.getSelection()?.removeAllRanges();
      unmarkSegment(blockIdx, insideBold.rawStart, insideBold.rawEnd, insideBold.innerStart, insideBold.innerEnd, insideBold.plain);
      return;
    }

    const cleanedInner = block.raw.slice(cutStart, cutEnd).replace(/(\*\*|__)/g, "").trim();
    if (!cleanedInner) return;

    const newBlockRaw = `${block.raw.slice(0, cutStart)}**${cleanedInner}**${block.raw.slice(cutEnd)}`;

    window.getSelection()?.removeAllRanges();
    hidePopover();
    updateBlockMarks(blockIdx, newBlockRaw);
  }

  function toggleSourceBoldSelection() {
    if (editor.hidden) return;
    if (!toggleMarkdownBold(editor)) {
      showToast("请先选中要学习的词或短语");
      return;
    }
    setMarkdownText(editor.value);
  }

  function setViewMode(nextMode, visible = true) {
    tapMarking.cancel();
    viewMode = nextMode;
    const isRich = viewMode === "rich";
    element("mode-rich").setAttribute("aria-pressed", String(isRich));
    element("mode-source").setAttribute("aria-pressed", String(!isRich));
    hidePopover();
    element("view-toggle").hidden = !visible;
    element("reading-tools").hidden = !visible;
    readingStage.hidden = !visible || !isRich;
    editor.hidden = !visible || isRich;
    if (!visible) return;
    if (isRich) {
      renderRichReading();
    } else {
      const value = editedMarkdown;
      if (editor.value !== value) editor.value = value;
      updateFuriganaToggle();
    }
    updateDocStats();
  }

  for (const mode of ["rich", "source"]) {
    element("mode-" + mode).addEventListener("click", () => {
      setViewMode(mode);
      onViewChange?.();
    });
  }
  furiganaBtn?.addEventListener("click", () => {
    furiganaEnabled = !furiganaEnabled;
    setFuriganaEnabled(furiganaEnabled);
    updateFuriganaToggle();
    readingCanvas.classList.toggle("hide-furigana", !furiganaEnabled);
  });

  readingCanvas.addEventListener("mouseup", () => setTimeout(updateSelectionPopover, 10));
  readingCanvas.addEventListener("keyup", () => setTimeout(updateSelectionPopover, 10));
  readingCanvas.addEventListener("scroll", hidePopover);

  readingCanvas.addEventListener("click", (event) => {
    const mark = event.target.closest(".marked-term");
    if (!mark) return;
    const selection = window.getSelection();
    if (selection && !selection.isCollapsed && selection.toString().trim()) return;
    unmarkSegment(
      Number(mark.dataset.blockIdx),
      Number(mark.dataset.rawStart),
      Number(mark.dataset.rawEnd),
      Number(mark.dataset.innerStart),
      Number(mark.dataset.innerEnd),
      mark.dataset.plainText || mark.textContent
    );
  });

  popoverMarkBtn.addEventListener("mousedown", (event) => {
    event.preventDefault();
    applyRichSelectionMark();
  });

  markButton.addEventListener("mousedown", (event) => {
    if (viewMode === "rich") event.preventDefault();
  });

  markButton.addEventListener("click", (event) => {
    if (viewMode !== "rich") return toggleSourceBoldSelection();
    const selection = getRichSelectionInfo();
    if (selection || !tapMarking.start(event)) applyRichSelectionMark(selection);
  });

  document.addEventListener("mousedown", (event) => {
    if (!selectionPopover.hidden && !selectionPopover.contains(event.target) && !readingCanvas.contains(event.target)) {
      hidePopover();
    }
  });

  document.addEventListener("keydown", (event) => {
    if (resultPanel.hidden || readingStage.hidden) return;
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "b") {
      const info = getRichSelectionInfo();
      if (info && !info.crossBlock) {
        event.preventDefault();
        applyRichSelectionMark(info);
      }
    }
  });

  editor.addEventListener("input", () => {
    setMarkdownText(editor.value, false);
  });

  editor.addEventListener("keydown", (event) => {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "b") {
      event.preventDefault();
      toggleSourceBoldSelection();
    }
  });

  element("reset-btn").addEventListener("click", () => {
    setMarkdownText(originalMarkdown);
    showToast("已恢复原稿");
  });

  return {
    enterFullscreen,
    selectedMarkdown,
    setVisible(visible) { setViewMode(viewMode, visible); },
    loadDocument(markdown, { edited = markdown, view = viewMode, visible = true } = {}) {
      originalMarkdown = markdown;
      editedMarkdown = edited;
      setViewMode(view === "source" ? "source" : "rich", visible);
    },
    get markdown() { return editedMarkdown; },
    get viewMode() { return viewMode; },
  };
}
