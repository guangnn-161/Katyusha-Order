export function reviseDraft(form, changes) {
  const changed = Object.entries(changes).some(([key, value]) => form[key] !== value)
  return changed ? { ...form, ...changes, preview: null } : form
}

export function canStart(form, offlineAvailable) {
  const supported = form.mode === 'SINGLE' || (form.mode === 'AB' && form.preview?.comparison?.per_arm === 40)
  return Boolean(offlineAvailable && supported && form.profile && form.pool &&
    form.preview?.digest && form.preview.blocked.length === 0)
}
