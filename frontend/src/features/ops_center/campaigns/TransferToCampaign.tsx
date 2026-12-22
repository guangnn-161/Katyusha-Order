import { Link } from 'react-router-dom'
import { campaignTransfer, type Market, type Source } from './sourceModel.mjs'
import type { AlphaLabDraft } from '../../generate/researchDraft'

export function TransferToCampaign({ market, source, account, review, disabled = false }: {
  market: Market; source: Source; account?: string; review?: AlphaLabDraft; disabled?: boolean
}) {
  const transfer = disabled ? null : campaignTransfer(market, source, account)
  return transfer && <Link className="btn ghost sm" to={transfer.href}
    state={review ? { ...transfer.state, alphaLabDraft: review } : transfer.state}>
    {review ? 'Xem bản nháp Chiến dịch Regular' : 'Chuyển vào chiến dịch'}
  </Link>
}
