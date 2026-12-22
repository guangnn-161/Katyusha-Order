export function layout(rows) {
  const cells = Array(64).fill(null), legacy = []
  for (const row of rows) {
    if (!Array.isArray(row.cell)) { legacy.push(row); continue }
    const [x,y] = row.cell
    if (row.cell.length !== 2 || ![x,y].every(n=>Number.isInteger(n)&&n>=0&&n<=7)) continue
    const score = row.score ?? row.quality
    if (!Number.isFinite(score)) continue
    const i = 8*y+x
    if (!cells[i] || cells[i].score < score)
      cells[i] = {...row, score, details:row.details ?? row.item ?? row}
  }
  return {cells,legacy}
}

export function selectCell(cells, selection, i) {
  if (!cells[i]) return selection
  return selection.includes(i) ? selection.filter(n=>n!==i) : [...selection,i]
}

export function draftOf(cells, selection, id) {
  const chosen = selection.map(i=>cells[i]).filter(Boolean)
  return {parent_run_id:id, expressions:[...new Set(chosen.map(c=>c.details.expression).filter(Boolean))],
    source:chosen.map(c=>c.trial_id)}
}
