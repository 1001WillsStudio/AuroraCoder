import { useEffect, useId, useRef, useState } from 'react'
import { Target } from 'lucide-react'
import useLanguage from '../hooks/useLanguage'
import { listGoals, pauseGoal, readGoal, readTask, resumeGoal, saveNewGoal } from '../services/api'
import { newConversationId } from '../utils/uuid'
import { TaskCard } from './TaskChecklist'
import GoalActivity from './GoalActivity'

function goalFromAddress() {
  const ids = new URLSearchParams(window.location.search).getAll('goal')
  return ids.length === 1 && /^[A-Za-z0-9_-]{1,100}$/.test(ids[0]) ? ids[0] : null
}

export default function GoalDirectory({ conversationId, onOpenConversation, onVisibleGoalChange }) {
  const { t } = useLanguage()
  const panel = useId()
  const [initial] = useState(goalFromAddress)
  const [open, setOpen] = useState(Boolean(initial))
  const [selected, setSelected] = useState(initial)
  const [detail, setDetail] = useState(null)
  const [query, setQuery] = useState('')
  const [status, setStatus] = useState('')
  const [page, setPage] = useState(null)
  const [error, setError] = useState(null)
  const [revision, refresh] = useState(0)
  const [paging, setPaging] = useState(false)
  const [editor, setEditor] = useState(false)
  const [busy, setBusy] = useState(false)
  const pendingCreation = useRef(null)
  const listSignal = useRef(null)
  const operation = useRef(false)
  const visibleGoal = open && selected === detail?.id ? selected : null

  useEffect(() => {
    onVisibleGoalChange?.(visibleGoal)
    return () => onVisibleGoalChange?.(null)
  }, [visibleGoal, onVisibleGoalChange])

  useEffect(() => {
    const restore = () => {
      const id = goalFromAddress()
      setSelected(id)
      if (id) setOpen(true)
    }
    window.addEventListener('popstate', restore)
    return () => window.removeEventListener('popstate', restore)
  }, [])

  useEffect(() => {
    if (!open || selected || editor) return undefined
    const controller = new AbortController()
    listSignal.current = controller.signal
    setPage(null)
    setError(null)
    setPaging(false)
    listGoals({ query, status }, controller.signal).then(next => {
      if (!controller.signal.aborted) setPage(next)
    }).catch(() => {
      if (!controller.signal.aborted) setError('goal.loadFailed')
    })
    return () => controller.abort()
  }, [open, selected, editor, query, status, revision])

  useEffect(() => {
    if (!open || !selected) return undefined
    const controller = new AbortController()
    let timer
    setDetail(null)
    setError(null)
    const reload = () => readGoal(selected, controller.signal).then(({ task }) => {
      if (controller.signal.aborted) return
      setDetail(task)
      setError(null)
      if (task.status === 'active') timer = setTimeout(reload, 1500)
    }).catch(error => {
      if (!controller.signal.aborted) {
        if (error.status === 404) setDetail(null)
        setError(error.status === 404 ? 'goal.unavailable' : 'goal.loadFailed')
      }
    })
    reload()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [open, selected, revision])

  async function more() {
    const signal = listSignal.current
    if (paging || !page?.next_cursor || signal?.aborted) return
    setPaging(true)
    setError(null)
    try {
      const next = await listGoals({ query, status, cursor: page.next_cursor }, signal)
      if (!signal.aborted) setPage(current => ({ ...next, goals: [...new Map(
        [...current.goals, ...next.goals].map(goal => [goal.id, goal]),
      ).values()] }))
    } catch {
      if (!signal.aborted) setError('goal.loadFailed')
    } finally {
      if (!signal.aborted) setPaging(false)
    }
  }

  async function mutate(action) {
    if (operation.current) return
    operation.current = true
    setBusy(true)
    setError(null)
    try {
      await action()
    } catch {
      setError('goal.actionFailed')
    } finally {
      operation.current = false
      setBusy(false)
    }
  }

  function save(event) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    const objective = form.get('objective').trim()
    const criteria = [...new Set(form.get('criteria').split('\n').map(line => line.trim()).filter(Boolean))]
    if (!objective || criteria.length > 20 || criteria.some(line => Array.from(line).length > 500)) {
      setError('goal.invalid')
      return
    }
    mutate(async () => {
      const content = JSON.stringify([objective, criteria])
      if (pendingCreation.current?.content !== content) {
        pendingCreation.current = { address: newConversationId(), content }
      }
      const { address } = pendingCreation.current
      let saved
      try {
        saved = await saveNewGoal(address, objective, criteria)
      } catch (error) {
        const completed = await readTask(address).catch(() => null)
        if (completed?.task?.objective !== objective || JSON.stringify(completed.task.criteria) !== JSON.stringify(criteria)) throw error
        saved = completed
      }
      pendingCreation.current = null
      setEditor(false)
      setSelected(saved.task.id)
    })
  }

  function back() {
    const url = new URL(window.location.href)
    if (url.searchParams.get('goal') === selected) {
      url.searchParams.delete('goal')
      window.history.replaceState(window.history.state, '', url)
    }
    setSelected(null)
    setEditor(false)
    setError(null)
    pendingCreation.current = null
  }

  return (
    <section className="task-checklist goal-directory" aria-label={t('goal.directory')}>
      <button type="button" className="goal-directory-toggle" aria-expanded={open} aria-controls={panel}
        onClick={() => setOpen(value => !value)}>
        <Target size={16} aria-hidden="true" />{t('goal.directory')}
      </button>
      {open && <div className="goal-directory-body" id={panel}>
        {(selected || editor) && <button type="button" disabled={busy} onClick={back}>{t('goal.back')}</button>}
        {error && <p role="status">{t(error)} {(error === 'goal.loadFailed' || (selected && error === 'goal.actionFailed')) && (
          <button type="button" onClick={() => refresh(value => value + 1)}>
            {t(error === 'goal.actionFailed' ? 'goal.refresh' : 'goal.retry')}
          </button>
        )}</p>}
        {selected && (detail?.id === selected ? <>
          <TaskCard key={detail.id} task={detail} conversationId={conversationId} onOpenConversation={onOpenConversation} initiallyExpanded />
          <GoalActivity key={`activity-${detail.id}`} task={detail} conversationId={conversationId} onOpenConversation={onOpenConversation} />
          <div className="goal-directory-actions">
            <a href={`/?goal=${encodeURIComponent(detail.id)}`}>{t('goal.link')}</a>
            {detail.status === 'paused' && <button type="button" disabled={busy} onClick={() => mutate(async () => {
              const result = await resumeGoal(detail)
              refresh(value => value + 1)
              onOpenConversation(result.conversation_id)
            })}>{t('goal.run')}</button>}
            {detail.status === 'active' && <button type="button" disabled={busy} onClick={() => mutate(async () => {
              await pauseGoal(detail)
              refresh(value => value + 1)
            })}>{t('goal.pause')}</button>}
          </div>
        </> : !error && <p role="status">{t('goal.loading')}</p>)}
        {editor && <form className="goal-directory-editor" onSubmit={save}>
          <label>{t('goal.objective')}<textarea name="objective" required maxLength={3000} disabled={busy} rows="2" /></label>
          <label>{t('goal.criteria')}<textarea name="criteria" disabled={busy} rows="3" /></label>
          <button type="submit" disabled={busy}>{t('goal.save')}</button>
        </form>}
        {!selected && !editor && <>
          <div className="goal-directory-filters">
            <input type="search" aria-label={t('goal.search')} placeholder={t('goal.search')} value={query}
              onChange={event => setQuery(event.target.value)} maxLength={250} />
            <select aria-label={t('goal.status')} value={status} onChange={event => setStatus(event.target.value)}>
              <option value="">{t('goal.allStatuses')}</option>
              {['active', 'paused', 'completed'].map(value => <option key={value} value={value}>{t(`task.status.${value}`)}</option>)}
            </select>
            <button type="button" onClick={() => { setError(null); setEditor(true) }}>{t('goal.new')}</button>
          </div>
          {page?.goals.length ? <ul className="goal-directory-results">
            {page.goals.map(goal => <li key={goal.id}>
              <button type="button" onClick={() => setSelected(goal.id)}>
                <span>{goal.objective}</span>
                <small>{goal.verified_items}/{goal.total_items} · {t(`task.status.${goal.status}`)}</small>
              </button>
            </li>)}
          </ul> : !error && <p role="status">{t(page ? 'goal.empty' : 'goal.loading')}</p>}
          {page?.next_cursor && <button type="button" disabled={paging} onClick={more}>{t('goal.more')}</button>}
        </>}
      </div>}
    </section>
  )
}
