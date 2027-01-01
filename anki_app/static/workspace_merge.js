"use strict";

function sameWorkspaceValue(left, right) {
  if (left === right) return true;
  if (!left || !right || typeof left !== "object" || typeof right !== "object") return false;
  const keys = Object.keys(left);
  return keys.length === Object.keys(right).length && keys.every((key) => sameWorkspaceValue(left[key], right[key]));
}

// Compute a lossless incremental patch from base to current, or null if existing item order changed.
function diffAnkiWorkspace(base, current) {
  if (!base || !current) return null;

  const baseCandidates = base.candidates || [];
  const nextCandidates = current.candidates || [];
  const baseCandMap = new Map(baseCandidates.map((item) => [item.id, item]));
  const nextCandMap = new Map(nextCandidates.map((item) => [item.id, item]));

  const survivingBaseCandIds = baseCandidates.filter((item) => nextCandMap.has(item.id)).map((item) => item.id);
  const survivingNextCandIds = nextCandidates.filter((item) => baseCandMap.has(item.id)).map((item) => item.id);
  if (
    survivingBaseCandIds.length !== survivingNextCandIds.length
    || survivingBaseCandIds.some((id, index) => id !== survivingNextCandIds[index])
  ) {
    return null;
  }

  const deleteCandidates = baseCandidates.filter((item) => !nextCandMap.has(item.id)).map((item) => item.id);
  const upsertCandidates = nextCandidates.filter((item) => !sameWorkspaceValue(baseCandMap.get(item.id), item));

  const baseCards = base.cards || [];
  const nextCards = current.cards || [];
  const baseCardMap = new Map(baseCards);
  const nextCardMap = new Map(nextCards);

  const survivingBaseCardIds = baseCards.filter(([id]) => nextCardMap.has(id)).map(([id]) => id);
  const survivingNextCardIds = nextCards.filter(([id]) => baseCardMap.has(id)).map(([id]) => id);
  if (
    survivingBaseCardIds.length !== survivingNextCardIds.length
    || survivingBaseCardIds.some((id, index) => id !== survivingNextCardIds[index])
  ) {
    return null;
  }

  const deleteCards = baseCards.filter(([id]) => !nextCardMap.has(id)).map(([id]) => id);
  const upsertCards = nextCards.filter(([id, card]) => !sameWorkspaceValue(baseCardMap.get(id), card));

  const baseSelected = new Set(base.selected || []);
  const nextSelected = new Set(current.selected || []);
  const addSelected = [...nextSelected].filter((id) => !baseSelected.has(id));
  const removeSelected = [...baseSelected].filter((id) => !nextSelected.has(id));

  const baseGenerated = new Set(base.generated || []);
  const nextGenerated = new Set(current.generated || []);
  const addGenerated = [...nextGenerated].filter((id) => !baseGenerated.has(id));
  const removeGenerated = [...baseGenerated].filter((id) => !nextGenerated.has(id));

  const patch = {};
  if (deleteCandidates.length) patch.delete_candidates = deleteCandidates;
  if (upsertCandidates.length) patch.upsert_candidates = upsertCandidates;
  if (deleteCards.length) patch.delete_cards = deleteCards;
  if (upsertCards.length) patch.upsert_cards = upsertCards;
  if (addSelected.length) patch.add_selected = addSelected;
  if (removeSelected.length) patch.remove_selected = removeSelected;
  if (addGenerated.length) patch.add_generated = addGenerated;
  if (removeGenerated.length) patch.remove_generated = removeGenerated;
  if ((current.activeId ?? null) !== (base.activeId ?? null)) patch.activeId = current.activeId ?? null;
  if ((current.voiceId || "stella") !== (base.voiceId || "stella")) patch.voiceId = current.voiceId || "stella";

  return { empty: Object.keys(patch).length === 0, patch };
}

// Merge independent fields while keeping deletions and their related edits together.
function mergeAnkiWorkspace(base, local, remote, prefer = "") {
  function records(workspace) {
    const items = new Map();
    const selected = new Set(workspace.selected);
    const generated = new Set(workspace.generated);
    for (const item of workspace.candidates) items.set(item.id, { candidate: item });
    for (const [id, card] of workspace.cards) {
      items.set(id, { ...items.get(id), card });
    }
    for (const [id, item] of items) {
      item.selected = selected.has(id);
      item.generated = generated.has(id);
    }
    return items;
  }

  const before = records(base);
  const mine = records(local);
  const theirs = records(remote);
  const workspace = { candidates: [], cards: [], selected: [], generated: [] };
  let conflicts = 0;
  for (const id of new Set([...theirs.keys(), ...mine.keys()])) {
    let conflicted = false;
    function mergeValue(prior, own, other) {
      if (sameWorkspaceValue(prior, own)) return other;
      if (sameWorkspaceValue(prior, other) || sameWorkspaceValue(own, other)) return own;
      if ([prior, own, other].every((value) => value && typeof value === "object")) {
        const merged = {};
        for (const field of new Set([...Object.keys(own), ...Object.keys(other)])) {
          const value = mergeValue(prior[field], own[field], other[field]);
          if (value !== undefined) merged[field] = value;
        }
        return merged;
      }
      conflicted = true;
      return prefer === "local" ? own : other;
    }
    const item = mergeValue(before.get(id), mine.get(id), theirs.get(id));
    if (conflicted) conflicts++;
    if (!item) continue;
    if (item.candidate) workspace.candidates.push(item.candidate);
    if (item.card) workspace.cards.push([id, item.card]);
    if (item.selected) workspace.selected.push(id);
    if (item.generated) workspace.generated.push(id);
  }
  if (conflicts && !prefer) return { conflicts };
  const cardOrder = new Map([...new Set([...remote.cards, ...local.cards].map(([id]) => id))]
    .map((id, index) => [id, index]));
  workspace.cards.sort(([left], [right]) => cardOrder.get(left) - cardOrder.get(right));
  workspace.activeId = local.activeId === base.activeId ? remote.activeId : local.activeId;
  workspace.voiceId = local.voiceId === base.voiceId ? remote.voiceId : local.voiceId;
  return { workspace, conflicts };
}
