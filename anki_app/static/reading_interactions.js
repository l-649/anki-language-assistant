"use strict";

function setupReadingCopy(canvas, getBlock) {
  if (canvas.lang !== "ja") return;
  document.addEventListener("copy", (event) => {
    if (!event.clipboardData || !canvas.classList.contains("has-furigana")) return;
    const selection = window.getSelection();
    if (!selection?.rangeCount || selection.isCollapsed) return;
    const range = selection.getRangeAt(0);
    if (!canvas.contains(range.commonAncestorContainer)) return;

    const passages = [];
    for (const paragraph of canvas.children) {
      if (!range.intersectsNode(paragraph)) continue;
      const { plainStart, plainEnd } = AppCommon.getPlainSelectionOffsets(paragraph, range);
      const block = getBlock(Number(paragraph.dataset.blockIdx));
      if (plainEnd > plainStart) passages.push(block.plain.slice(plainStart, plainEnd));
    }
    if (!passages.length) return;
    event.clipboardData.setData("text/plain", passages.join("\n\n"));
    event.preventDefault();
  });
}

function preserveReadingPosition(canvas, render) {
  const previousScroll = canvas.scrollTop;
  if (!previousScroll) return render();

  // Keep the same base-text character in view when delayed ruby readings arrive.
  const bounds = canvas.getBoundingClientRect();
  const top = Math.max(bounds.top, 0);
  const bottom = Math.min(bounds.bottom, window.innerHeight);
  const x = (Math.max(bounds.left, 0) + Math.min(bounds.right, window.innerWidth)) / 2;
  const caret = bottom > top ? document.caretRangeFromPoint?.(x, (top + bottom) / 2) : null;
  const block = caret?.startContainer.parentElement?.closest(".reading-para, .reading-heading");
  const index = Array.prototype.indexOf.call(canvas.children, block);
  const offset = index >= 0 ? AppCommon.getPlainSelectionOffsets(block, caret).plainStart : 0;
  const before = index >= 0 ? caret.getBoundingClientRect() : null;

  render();
  canvas.scrollTop = previousScroll;
  const updatedBlock = canvas.children[index];
  if (!before?.height || !updatedBlock) return;
  const walker = document.createTreeWalker(updatedBlock, NodeFilter.SHOW_TEXT);
  let remaining = offset;
  let node;
  while ((node = walker.nextNode())) {
    if (node.parentElement.closest("rt, rp")) continue;
    if (remaining < node.length) {
      const range = document.createRange();
      range.setStart(node, remaining);
      range.setEnd(node, remaining + 1);
      canvas.scrollTop += range.getBoundingClientRect().top - before.top;
      return;
    }
    remaining -= node.length;
  }
}

function setupTapMarking(panel, canvas, markButton, getBlock, applyMark) {
  if (canvas.lang !== "ja") return { start: () => false, cancel() {}, refresh() {} };

  const stage = canvas.parentElement;
  const popover = stage.querySelector(".selection-popover");
  const controls = panel.querySelector(".tap-mark-controls");
  const instructions = controls.querySelector(".tap-mark-instructions");
  const retry = panel.querySelector(".tap-mark-retry");
  const cancelButton = panel.querySelector(".tap-mark-cancel");
  const highlight = document.createElement("div");
  highlight.className = "tap-mark-preview";
  highlight.setAttribute("aria-hidden", "true");
  stage.append(highlight);

  const defaultLabel = markButton.innerHTML;
  const touchPrimary = window.matchMedia("(pointer: coarse)");
  const graphemes = typeof Intl.Segmenter === "function" ? new Intl.Segmenter("ja") : null;
  let active = false;
  let anchor = null;
  let pending = null;
  let pointerType;
  // WebKit can dispatch a mouse click after a touch pointer sequence.
  markButton.addEventListener("pointerdown", (event) => { pointerType = event.pointerType; });

  function* textNodes(paragraph) {
    const walker = document.createTreeWalker(paragraph, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      if (!node.parentElement.closest("rt, rp")) yield node;
    }
  }

  function textRects(paragraph, start, end) {
    const rects = [];
    let offset = 0;
    const range = document.createRange();
    for (const node of textNodes(paragraph)) {
      const next = offset + node.length;
      if (start < next && end > offset) {
        range.setStart(node, Math.max(start - offset, 0));
        range.setEnd(node, Math.min(end - offset, node.length));
        rects.push(...range.getClientRects());
      }
      if (end <= next) break;
      offset = next;
    }
    return rects;
  }

  function findCharacter(event, paragraph, fullPlain) {
    const x = event.clientX;
    const y = event.clientY;
    const caret = document.caretPositionFromPoint?.(x, y);
    const range = caret ? null : document.caretRangeFromPoint?.(x, y);
    const node = caret?.offsetNode ?? range?.startContainer;
    const ruby = event.target.closest("ruby");
    const boundary = document.createRange();
    if (ruby) {
      boundary.selectNodeContents(ruby);
    } else {
      if (!node || !paragraph.contains(node)) return null;
      boundary.setStart(node, caret?.offset ?? range.startOffset);
      boundary.collapse(true);
    }
    const { plainStart, plainEnd } = AppCommon.getPlainSelectionOffsets(paragraph, boundary);
    const candidates = new Set();
    if (ruby) {
      for (let i = plainStart; i < plainEnd; i++) candidates.add(i);
    } else {
      candidates.add(plainStart - 1);
      candidates.add(plainStart);
    }
    const segments = graphemes?.segment(fullPlain);
    let nearest = null;
    let distance = Infinity;
    for (let offset of candidates) {
      if (offset < 0 || offset >= fullPlain.length) continue;
      const segment = segments?.containing(offset);
      if (!segment && /[\udc00-\udfff]/.test(fullPlain[offset]) &&
          /[\ud800-\udbff]/.test(fullPlain[offset - 1] || "")) offset--;
      const start = segment?.index ?? offset;
      const letter = segment?.segment ?? String.fromCodePoint(fullPlain.codePointAt(start));
      if (!letter.trim()) continue;
      const end = start + letter.length;
      for (const rect of textRects(paragraph, start, end)) {
        if (!rect.width || x < rect.left - 2 || x > rect.right + 2 ||
            (!ruby && (y < rect.top - 2 || y > rect.bottom + 2))) continue;
        const dx = Math.abs(x - (rect.left + rect.right) / 2);
        if (dx < distance) {
          nearest = { start, end, letter };
          distance = dx;
        }
      }
    }
    return nearest;
  }

  function refresh() {
    if (!active && !highlight.hasChildNodes()) return;
    highlight.replaceChildren();
    const excerpt = pending ?? anchor;
    if (!excerpt) return;
    const paragraph = canvas.querySelector(`[data-block-idx="${excerpt.blockIdx}"]`);
    if (!paragraph) return;
    const origin = highlight.getBoundingClientRect();
    for (const rect of textRects(paragraph, excerpt.start, excerpt.end)) {
      const line = document.createElement("span");
      Object.assign(line.style, {
        left: `${rect.left - origin.left}px`,
        top: `${rect.top - origin.top}px`,
        width: `${rect.width}px`,
        height: `${rect.height}px`,
      });
      highlight.append(line);
    }
  }

  function reset() {
    anchor = pending = null;
    instructions.textContent = "点要标记的第一个字";
    markButton.textContent = "确认标词";
    markButton.disabled = true;
    retry.disabled = true;
    refresh();
  }

  function cancel() {
    if (!active) return;
    active = false;
    anchor = pending = null;
    panel.classList.remove("tap-marking");
    controls.hidden = retry.hidden = cancelButton.hidden = true;
    markButton.disabled = false;
    markButton.innerHTML = defaultLabel;
    refresh();
  }

  function start(event) {
    if (active) {
      if (pending) {
        const { mark } = pending;
        cancel();
        applyMark(mark);
      }
      return true;
    }
    const pointer = pointerType || event.pointerType;
    const touch = pointer === "touch" || pointer === "pen" || (!pointer && touchPrimary.matches);
    if (!touch || event.detail === 0 || !panel.classList.contains("reading-fullscreen")) return false;
    active = true;
    window.getSelection()?.removeAllRanges();
    popover.hidden = true;
    panel.classList.add("tap-marking");
    controls.hidden = retry.hidden = cancelButton.hidden = false;
    reset();
    return true;
  }

  canvas.addEventListener("click", (event) => {
    if (!active) return;
    event.stopImmediatePropagation();
    const paragraph = event.target.closest(".reading-para, .reading-heading");
    if (!paragraph || !canvas.contains(paragraph) || pending) return;
    const blockIdx = Number(paragraph.dataset.blockIdx);
    const block = getBlock(blockIdx);
    if (!block?.plain) return;
    const char = findCharacter(event, paragraph, block.plain);
    if (!char) return;
    if (!anchor) {
      anchor = { ...char, blockIdx };
      retry.disabled = false;
      instructions.textContent = `已选「${char.letter}」，点最后一个字`;
    } else if (anchor.blockIdx === blockIdx) {
      const start = Math.min(anchor.start, char.start);
      const end = Math.max(anchor.end, char.end);
      const mark = AppCommon.getReadingMark(blockIdx, block, start, end);
      if (!mark) return;
      pending = { blockIdx, start: mark.previewStart, end: mark.previewEnd, mark };
      const text = block.plain.slice(pending.start, pending.end);
      instructions.textContent = `「${text}」`;
      markButton.textContent = mark.insideBold ? "取消该标词" : "确认标词";
      markButton.disabled = false;
    } else {
      instructions.textContent = "请在同一段点最后一个字，可点重选";
    }
    refresh();
  }, true);

  retry.addEventListener("click", reset);
  cancelButton.addEventListener("click", cancel);
  canvas.addEventListener("scroll", refresh);
  window.addEventListener("resize", refresh);
  return { start, cancel, refresh };
}
