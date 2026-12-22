export const superKey = (owner, name) => 'super:' + encodeURIComponent(owner) + ':' + name

export function restoreStudy(saved, runs) {
  if (!saved?.job_id || !Number.isInteger(saved.optimizer_id)) return null
  return runs.find(x=>x.optimizer_id===saved.optimizer_id && x.job_id===saved.job_id) ?? null
}

export function adaptiveRequest(draft) {
  const integer = value => /^\d+$/.test(value.trim()) && Number(value)<=2147483647
  const ratio = value => /^(?:\d+(?:\.\d*)?|\.\d+)$/.test(value.trim()) && Number(value)<=1
  const decays=draft.decays.split(','), truncations=draft.truncations.split(',')
  if (!integer(draft.budget) || +draft.budget<1 || +draft.budget>500 ||
      !integer(draft.random_seed) || !ratio(draft.max_turnover) || !ratio(draft.max_corr) ||
      !decays.every(integer) || !truncations.every(ratio) || !draft.test_period.trim()) return null
  return {...draft,decays:decays.map(Number),truncations:truncations.map(Number),
    random_seed:+draft.random_seed,budget:+draft.budget,max_turnover:+draft.max_turnover,max_corr:+draft.max_corr}
}
