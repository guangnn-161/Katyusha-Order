export const LEDGER_PAGE_SIZE = 50;

export function LedgerPager({ total, page, onPage }: { total: number; page: number; onPage: (page: number) => void }) {
  const pages = Math.max(1, Math.ceil(total / LEDGER_PAGE_SIZE));
  return <nav className="ledger-pager" aria-label="Ledger pages">
    <span aria-live="polite">{total ? page * LEDGER_PAGE_SIZE + 1 : 0}–{Math.min(total, (page + 1) * LEDGER_PAGE_SIZE)} of {total}</span>
    <button className="btn ghost sm" disabled={page === 0} onClick={() => onPage(page - 1)}>Previous</button>
    <span>Page {page + 1} / {pages}</span>
    <button className="btn ghost sm" disabled={page + 1 >= pages} onClick={() => onPage(page + 1)}>Next</button>
  </nav>;
}
