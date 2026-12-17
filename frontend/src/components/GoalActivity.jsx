import { useEffect, useRef, useState } from 'react'
import useLanguage from '../hooks/useLanguage'
import { getGoalActivity } from '../services/api'

export default function GoalActivity({ task, conversationId, onOpenConversation }) {
  const { t } = useLanguage()
  const request = useRef(null)
  const [page, setPage] = useState(null)
  const [loading, setLoading] = useState(false)
  const [failed, setFailed] = useState(null)
  const chats = new Map((task.chats || []).map(chat => [chat.conversation_id, chat.title]))

  useEffect(() => () => request.current?.abort(), [])

  async function load(cursor = null) {
    if (request.current) return
    const controller = new AbortController()
    request.current = controller
    setLoading(true)
    setFailed(null)
    try {
      const next = await getGoalActivity(task.id, cursor, controller.signal)
      if (next.goal_id !== task.id || (cursor && page?.as_of_revision !== next.as_of_revision)) {
        throw new Error('The activity page changed.')
      }
      if (!controller.signal.aborted) {
        setPage(previous => {
          if (!cursor) return next
          if (previous?.next_cursor !== cursor) return previous
          return { ...next, events: [...previous.events, ...next.events] }
        })
      }
    } catch {
      if (!controller.signal.aborted) setFailed({ cursor })
    } finally {
      if (request.current === controller) request.current = null
      if (!controller.signal.aborted) setLoading(false)
    }
  }

  return (
    <details className="goal-activity" onToggle={event => {
      if (event.currentTarget.open && !page) load()
    }}>
      <summary data-testid="goal-activity-toggle">{t('goal.activity.title')}</summary>
      {page?.events.length > 0 && (
        <ul className="goal-activity-events">
          {page.events.map(event => (
            <li key={event.revision}>
              <span>{t('goal.activity.revision', { number: event.revision })} · {event.kinds
                .map(kind => t(`goal.activity.kind.${kind}`)).join(' · ')}</span>
              {event.conversation_id !== conversationId && chats.has(event.conversation_id) && (
                <button type="button" onClick={() => onOpenConversation(event.conversation_id)}>
                  {chats.get(event.conversation_id) || t('goal.activity.openChat')}
                </button>
              )}
              {event.occurred_at && <time dateTime={event.occurred_at}>{new Date(event.occurred_at).toLocaleString()}</time>}
            </li>
          ))}
        </ul>
      )}
      {page?.events.length === 0 && <p role="status">{t('goal.activity.empty')}</p>}
      {page?.dropped > 0 && <p>{t('goal.activity.retention', { count: page.dropped })}</p>}
      {loading && <p role="status">{t('goal.activity.loading')}</p>}
      {failed && <p role="alert">{t('goal.activity.failed')}</p>}
      {(page?.next_cursor || failed) && (
        <button type="button" onClick={() => load(failed ? failed.cursor : page?.next_cursor)} disabled={loading}
          data-testid="goal-activity-more">{t(failed ? 'goal.retry' : 'goal.activity.more')}</button>
      )}
      {page && task.revision > page.as_of_revision && (
        <button type="button" onClick={() => load()} disabled={loading}>{t('goal.activity.refresh')}</button>
      )}
    </details>
  )
}
