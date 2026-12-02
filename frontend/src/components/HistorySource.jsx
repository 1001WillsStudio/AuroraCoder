import { useEffect, useState } from 'react'
import useLanguage from '../hooks/useLanguage'
import { readHistorySource } from '../services/api'
import { historyReferenceFromUrl } from '../utils/historySource'

function SourceCard({ reference }) {
  const { t } = useLanguage()
  const [page, setPage] = useState(null)
  const [error, setError] = useState(false)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    const controller = new AbortController()
    readHistorySource(reference, controller.signal).then(result => {
      if (!controller.signal.aborted) setPage(result)
    }).catch(() => {
      if (!controller.signal.aborted) setError(true)
    })
    return () => controller.abort()
  }, [reference.conversation_id, reference.index, reference.anchor])

  async function more() {
    if (busy || page?.next_offset == null) return
    setBusy(true)
    try {
      const next = await readHistorySource({ ...reference, offset: page.next_offset })
      setPage({ ...next, text: page.text + next.text })
      setError(false)
    } catch (failure) {
      if (failure.status === 409 || failure.status === 404) setPage(null)
      setError(true)
    } finally {
      setBusy(false)
    }
  }

  return <section className="task-checklist history-source" aria-label={t('history.exactSource')}>
    <strong>{t('history.exactSource')}</strong>
    {page && <><blockquote>{page.text}</blockquote>
      {page.next_offset != null && <button type="button" disabled={busy} onClick={more}>{t('goal.more')}</button>}
    </>}
    {error && <p role="status">{t('history.sourceUnavailable')}</p>}
    {!error && !page && <p role="status">{t('history.sourceLoading')}</p>}
  </section>
}

export default function HistorySource({ conversationId }) {
  const reference = historyReferenceFromUrl(window.location.search, conversationId)
  return reference && <SourceCard key={`${reference.conversation_id}/${reference.index}/${reference.anchor}`} reference={reference} />
}
