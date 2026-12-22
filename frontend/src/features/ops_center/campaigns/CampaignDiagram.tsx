
import { useRef } from 'react'
import type { KeyboardEvent } from 'react'
import type { Node } from './observerApi'

export function CampaignDiagram({ nodes, selected, select }: {
  nodes: Node[]; selected?: string; select: (node: string) => void
}) {
  const buttons = useRef<(HTMLButtonElement | null)[]>([])
  function navigate(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const next = event.key === 'ArrowRight' || event.key === 'ArrowDown' ? (index + 1) % nodes.length
      : event.key === 'ArrowLeft' || event.key === 'ArrowUp' ? (index + nodes.length - 1) % nodes.length
      : event.key === 'Home' ? 0 : event.key === 'End' ? nodes.length - 1 : null
    if (next === null) return
    event.preventDefault()
    buttons.current[next]?.focus()
  }

  return <section className="campaign029-pane">
    <h3>Sơ đồ quy trình</h3>
    <ol className="campaign029-diagram" aria-label="Các bước trong chiến dịch">
      {nodes.map((node, index) => <li key={node.id}>
        <button ref={el => { buttons.current[index] = el }} type="button" aria-pressed={selected === node.id}
          aria-controls="campaign-stages"
          onKeyDown={event => navigate(event, index)} onClick={() => select(node.id)}>
          <strong>{node.label}</strong><span className="diagram-count">{node.count} mục</span>
          <small className={node.waiting ? 'diagram-wait' : undefined}>{node.waiting} đang chờ</small>
        </button>
      </li>)}
    </ol>
  </section>
}
