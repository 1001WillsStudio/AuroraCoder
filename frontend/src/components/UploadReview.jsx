import React, { useEffect, useRef, useState } from 'react'
import { FolderUp, Lock, X } from 'lucide-react'
import useLanguage from '../hooks/useLanguage'
import '../styles/upload-review.css'

const PAGE_SIZE = 50

export default function UploadReview({ plan, onDecision }) {
  const { t } = useLanguage()
  const dialog = useRef(null)
  const [selected, setSelected] = useState(new Set())
  const [limit, setLimit] = useState(PAGE_SIZE)

  useEffect(() => {
    const element = dialog.current
    element.showModal()
    return () => element.close()
  }, [])

  function toggle(path) {
    setSelected(previous => {
      const next = new Set(previous)
      if (next.has(path)) next.delete(path)
      else next.add(path)
      return next
    })
  }

  const count = plan.included.length + plan.skipped.reduce(
    (total, row) => total + (selected.has(row.path) ? row.count : 0), 0
  )
  const cancel = () => onDecision(null)

  return (
    <dialog className="upload-review" ref={dialog} aria-labelledby="upload-review-title"
      aria-describedby="upload-review-summary" onCancel={cancel}>
      <header>
        <FolderUp size={20} aria-hidden="true" />
        <h2 id="upload-review-title">{t('upload.review')}</h2>
        <button type="button" aria-label={t('footer.cancel')} onClick={cancel}><X size={18} /></button>
      </header>
      <p className="upload-project-name" dir="auto">{plan.projectName}</p>
      <p id="upload-review-summary" role="status">
        {t('upload.summary', { count, skipped: plan.total - count })}
      </p>
      <p>{t('upload.explain')}</p>
      <ul>
        {plan.skipped.slice(0, limit).map(row => (
          <li key={row.path}>
            <label>
              {row.optional
                ? <input type="checkbox" checked={selected.has(row.path)} onChange={() => toggle(row.path)} />
                : <Lock size={14} aria-hidden="true" />}
              <span>
                <code dir="auto">{row.path}</code>
                <small>{t('upload.' + row.reason, { source: row.source, count: row.count })}</small>
              </span>
            </label>
          </li>
        ))}
        {limit < plan.skipped.length && (
          <li><button type="button" onClick={() => setLimit(limit + PAGE_SIZE)}>
            {t('upload.more', { count: plan.skipped.length - limit })}
          </button></li>
        )}
      </ul>
      <footer>
        <button type="button" onClick={cancel}>{t('footer.cancel')}</button>
        <button type="button" disabled={!count} onClick={() => onDecision(selected)}>
          {t('upload.confirm', { count })}
        </button>
      </footer>
    </dialog>
  )
}
