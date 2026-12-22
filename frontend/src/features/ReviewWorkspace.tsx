import { useEffect, useId, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import './reviewWorkspace.css'

export function WorkspaceHeading({ title, description, actions, level = 1 }: {
  title: string; description?: string; actions?: ReactNode; level?: 1 | 2
}) {
  const Heading = level === 1 ? 'h1' : 'h2'
  return <header className="workspace-heading">
    <div><Heading>{title}</Heading>{description && <p>{description}</p>}</div>
    {actions && <div className="workspace-actions">{actions}</div>}
  </header>
}

export function ReviewTableRegion({ caption, children }: { caption: string; children: ReactNode }) {
  const scroll = useRef<HTMLDivElement>(null)
  const hintId = useId()
  const [overflow, setOverflow] = useState(false)

  useEffect(() => {
    const region = scroll.current
    const table = region?.firstElementChild
    if (!region || !table) return

    const measure = () => setOverflow(region.scrollWidth > region.clientWidth)
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(region)
    observer.observe(table)
    return () => observer.disconnect()
  }, [])

  return <div className="review-table">
    {overflow && <p id={hintId} className="review-table-hint">↔ Cuộn ngang để xem thêm</p>}
    <div ref={scroll} className="review-table-scroll table-scroll table-scroll--bounded" role="region"
      aria-label={caption} aria-describedby={overflow ? hintId : undefined} tabIndex={0}>
      {children}
    </div>
  </div>
}

export function useReviewTabStrip(activeTab: string) {
  const strip = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const list = strip.current
    const selected = list?.querySelector('[aria-selected="true"]')
    if (!list || !selected) return

    const reveal = (tab: Element) => {
      const viewport = list.getBoundingClientRect()
      const target = tab.getBoundingClientRect()
      const inset = parseFloat(getComputedStyle(list).scrollPaddingLeft) || 0
      const left = viewport.left + list.clientLeft + inset
      const right = viewport.left + list.clientLeft + list.clientWidth - inset
      if (target.left < left) list.scrollLeft -= left - target.left
      else if (target.right > right) list.scrollLeft += target.right - right
    }
    const keepVisible = () => {
      const focused = list.contains(document.activeElement) && document.activeElement?.closest('[role="tab"]')
      reveal(focused || selected)
    }
    keepVisible()
    const observer = new ResizeObserver(keepVisible)
    observer.observe(list)
    observer.observe(selected)
    list.addEventListener('focusin', keepVisible)
    return () => {
      observer.disconnect()
      list.removeEventListener('focusin', keepVisible)
    }
  }, [activeTab])

  return strip
}
