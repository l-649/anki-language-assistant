"use strict";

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

  function same(left, right) {
    if (left === right) return true;
    if (!left || !right || typeof left !== "object" || typeof right !== "object") return false;
    const keys = Object.keys(left);
    return keys.length === Object.keys(right).length && keys.every((key) => same(left[key], right[key]));
  }

  const before = records(base);
  const mine = records(local);
  const theirs = records(remote);
  const workspace = { candidates: [], cards: [], selected: [], generated: [] };
  let conflicts = 0;
  for (const id of new Set([...theirs.keys(), ...mine.keys()])) {
    let conflicted = false;
    function mergeValue(prior, own, other) {
      if (same(prior, own)) return other;
      if (same(prior, other) || same(own, other)) return own;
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
