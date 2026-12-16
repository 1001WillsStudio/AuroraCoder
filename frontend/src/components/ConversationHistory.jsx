import React, { useState, useEffect, useRef } from 'react'
import { History, X, Search, Trash2 } from 'lucide-react'
import { listConversations, getActiveStreams, searchSavedHistory } from '../services/api'
import useLanguage from '../hooks/useLanguage'
import { childCountForDelete } from '../utils/conversationDelete'
import { historySourcePath } from '../utils/historySource'

function relativeTime(isoString, t) {
  if (!isoString) return ''
  const now = Date.now()
  const then = new Date(isoString).getTime()
  const diff = Math.max(0, now - then)
  const seconds = Math.floor(diff / 1000)
  if (seconds < 60) return t('history.justNow')
  const minutes = Math.floor(seconds / 60)
  if (minutes < 60) return t('history.minutesAgo', { n: minutes })
  const hours = Math.floor(minutes / 60)
  if (hours < 24) return t('history.hoursAgo', { n: hours })
  const days = Math.floor(hours / 24)
  if (days < 7) return t('history.daysAgo', { n: days })
  return new Date(isoString).toLocaleDateString()
}

function statusDotClass(status, isActive) {
  if (isActive) return 'status-dot active'
  if (status === 'error' || status === 'interrupted') return 'status-dot error'
  return ''
}

function groupConversations(conversations) {
  const mainConvs = []
  const childrenByParent = new Map()

  for (const conv of conversations) {
    if (conv.parent_id) {
      const list = childrenByParent.get(conv.parent_id) || []
      list.push(conv)
      childrenByParent.set(conv.parent_id, list)
    } else {
      mainConvs.push(conv)
    }
  }

  for (const list of childrenByParent.values()) {
    list.sort((a, b) => (a.updated_at || '').localeCompare(b.updated_at || ''))
  }

  const result = []
  for (const main of mainConvs) {
    result.push(main)
    const children = childrenByParent.get(main.id)
    if (children) {
      for (const child of children) {
        result.push(child)
      }
    }
  }
  return result
}

function DeleteButton({ conv, onRequest, label }) {
  return (
    <button
      type="button"
      className="history-delete-btn"
      data-testid="conversation-delete"
      title={label}
      aria-label={label}
      onClick={(event) => {
        event.stopPropagation()
        onRequest(conv)
      }}
    >
      <Trash2 size={14} />
    </button>
  )
}

// ─── Inline "current session" view (always visible in sidebar) ──────────
function CurrentSession({ currentConversationId, conversations, activeIds, onSelect, onDeleteRequest, t }) {
  if (!currentConversationId) return null

  const current = conversations.find(c => c.id === currentConversationId)
  if (!current) return null

  const mainId = current.parent_id || current.id
  const main = current.parent_id
    ? conversations.find(c => c.id === mainId)
    : current

  if (!main) return null

  const children = conversations.filter(c => c.parent_id === mainId)
  const mainActive = activeIds.has(mainId)

  return (
    <div className="current-session">
      <div className="current-session-header">
        <span className="current-session-label">{t('history.current')}</span>
        {mainActive && <span className="status-dot active" />}
      </div>
      <div className="current-session-row">
        <button
          className={`current-session-main${mainId === currentConversationId ? ' selected' : ''}`}
          onClick={() => onSelect(mainId)}
          title={main.title}
          data-testid="conversation-item"
        >
          {main.title || t('history.untitled')}
        </button>
        <DeleteButton conv={main} onRequest={onDeleteRequest} label={t('history.delete')} />
      </div>

      {children.length > 0 && (
        <div className="current-session-children">
          {children.map(child => {
            const childActive = activeIds.has(child.id)
            const isSelected = child.id === currentConversationId
            return (
              <div key={child.id} className="current-session-row">
                <button
                  className={`current-session-child${childActive ? ' active' : ''}${isSelected ? ' selected' : ''}`}
                  onClick={() => onSelect(child.id)}
                  title={child.title}
                  data-testid="conversation-item"
                >
                  <span className="subagent-prefix">↳</span>
                  <span className="current-session-child-title">
                    {child.title || t('history.subagent')}
                  </span>
                  {childActive && <span className="status-dot active" />}
                </button>
                <DeleteButton conv={child} onRequest={onDeleteRequest} label={t('history.delete')} />
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}

// ─── Full history drawer (opens as a second panel) ──────────────────────
function HistoryDrawer({ conversations, activeIds, currentConversationId, onSelect, onClose, onDeleteRequest, triggerRef, confirmOpen, t }) {
  const [searchQuery, setSearchQuery] = useState('')
  const [searchResult, setSearchResult] = useState(null)
  const searchRef = useRef(null)
  const panelRef = useRef(null)
  const phrase = searchQuery.trim()
  const result = searchResult?.phrase === phrase ? searchResult : null

  useEffect(() => {
    searchRef.current?.focus()
  }, [])

  useEffect(() => {
    if (!phrase) return
    const controller = new AbortController()
    const timer = setTimeout(async () => {
      try {
        const { matches, keywords } = await searchSavedHistory(phrase, controller.signal)
        const sources = (Array.isArray(matches) ? matches : []).flatMap(match => {
          const href = historySourcePath(match)
          return href ? [{ ...match, href }] : []
        })
        if (!controller.signal.aborted) setSearchResult({ phrase, sources, keywords })
      } catch {
        if (!controller.signal.aborted) setSearchResult({ phrase, sources: [], failed: true })
      }
    }, 220)
    return () => {
      clearTimeout(timer)
      controller.abort()
    }
  }, [phrase])

  useEffect(() => {
    function handleClick(e) {
      if (triggerRef?.current?.contains(e.target)) return
      if (e.target.closest?.('.tree-confirm-overlay')) return
      if (panelRef.current && !panelRef.current.contains(e.target)) {
        onClose()
      }
    }
    const timer = setTimeout(() => document.addEventListener('mousedown', handleClick), 0)
    return () => {
      clearTimeout(timer)
      document.removeEventListener('mousedown', handleClick)
    }
  }, [onClose])

  useEffect(() => {
    function handleKey(e) {
      if (e.key === 'Escape' && !confirmOpen) onClose()
    }
    document.addEventListener('keydown', handleKey)
    return () => document.removeEventListener('keydown', handleKey)
  }, [onClose, confirmOpen])

  const grouped = groupConversations(conversations)

  const filtered = phrase
    ? grouped.filter(c => (c.title || '').toLowerCase().includes(phrase.toLowerCase()))
    : grouped

  return (
    <div className="history-drawer" ref={panelRef}>
      <div className="history-drawer-header">
        <h3>{t('history.history')}</h3>
        <button className="history-drawer-close" onClick={onClose}>
          <X size={16} />
        </button>
      </div>

      <div className="history-drawer-search">
        <Search size={14} />
        <textarea
          ref={searchRef}
          rows={2}
          placeholder={t('history.search')}
          aria-label={t('history.searchChats')}
          maxLength={250}
          value={searchQuery}
          onChange={e => {
            if (e.target.value.trim() !== phrase) setSearchResult(null)
            setSearchQuery(e.target.value)
          }}
        />
      </div>

      <div className="history-drawer-list">
        {phrase && !result && <div role="status" className="history-drawer-empty">{t('history.searchingMessages')}</div>}
        {result?.failed && <div role="status" className="history-drawer-empty">{t('history.messageSearchUnavailable')}</div>}
        {result?.keywords && result.sources.length > 0 && (
          <div role="status" className="history-drawer-empty">{t('history.keywordMatches')}</div>
        )}
        {result?.sources.map(source => (
          <a key={source.href} href={source.href} className="history-drawer-item history-message-result">
            <span className="history-drawer-item-body">
              <span className="history-drawer-item-title">{source.title || t('history.untitled')}</span>
              <span className="history-drawer-item-preview">{source.snippet}</span>
            </span>
          </a>
        ))}
        {filtered.length === 0 ? (!phrase || (result && !result.failed && !result.sources.length)) && (
          <div className="history-drawer-empty">
            {phrase ? t('history.noMatches') : t('history.noConversations')}
          </div>
        ) : (
          filtered.map(conv => {
            const isActive = activeIds.has(conv.id)
            const isCurrent = conv.id === currentConversationId
            const dotClass = statusDotClass(conv.status, isActive)
            const isSubagent = !!conv.parent_id

            return (
              <div
                key={conv.id}
                className={`history-drawer-item-row${isCurrent ? ' current' : ''}${isSubagent ? ' subagent' : ''}`}
              >
                <button
                  className={`history-drawer-item${isCurrent ? ' current' : ''}${isSubagent ? ' subagent' : ''}`}
                  onClick={() => { onSelect(conv.id); onClose() }}
                  data-testid="conversation-item"
                >
                  {dotClass && <span className={dotClass} />}
                  <div className="history-drawer-item-body">
                    <span className="history-drawer-item-title">
                      {isSubagent && <span className="subagent-prefix">↳ </span>}
                      {conv.title || t('history.untitled')}
                    </span>
                    <span className="history-drawer-item-meta">
                      {isActive && <span className="history-drawer-item-status">{t('history.running')}</span>}
                      <span>{relativeTime(conv.updated_at, t)}</span>
                    </span>
                  </div>
                </button>
                <DeleteButton conv={conv} onRequest={onDeleteRequest} label={t('history.delete')} />
              </div>
            )
          })
        )}
      </div>
    </div>
  )
}

// ─── Exported wrapper ───────────────────────────────────────────────────
export default function ConversationHistory({ currentConversationId, onSelect, onDelete, refreshTrigger, onDrawerToggle, closeTrigger }) {
  const { t } = useLanguage()
  const [conversations, setConversations] = useState([])
  const [activeIds, setActiveIds] = useState(new Set())
  const [loading, setLoading] = useState(false)
  const [drawerOpen, setDrawerOpen] = useState(false)
  const [pendingDelete, setPendingDelete] = useState(null)
  const [deleting, setDeleting] = useState(false)
  const [deleteError, setDeleteError] = useState('')
  const triggerRef = useRef(null)

  const loadTimerRef = useRef(null)
  const loadAbortRef = useRef(null)

  useEffect(() => {
    if (loadTimerRef.current) clearTimeout(loadTimerRef.current)
    if (loadAbortRef.current) loadAbortRef.current.abort()

    loadTimerRef.current = setTimeout(() => {
      const controller = new AbortController()
      loadAbortRef.current = controller

      setLoading(true)
      Promise.all([
        listConversations(),
        getActiveStreams(),
      ]).then(([convResult, activeResult]) => {
        if (controller.signal.aborted) return
        setConversations(convResult.conversations || [])
        setActiveIds(new Set((activeResult.active || []).map(a => a.conversation_id)))
      }).catch(e => {
        if (controller.signal.aborted) return
        console.warn('[ConversationHistory] Failed to load:', e.message)
      }).finally(() => {
        if (!controller.signal.aborted) setLoading(false)
      })
    }, 400)

    return () => {
      clearTimeout(loadTimerRef.current)
      if (loadAbortRef.current) loadAbortRef.current.abort()
    }
  }, [refreshTrigger])

  useEffect(() => {
    setDrawerOpen(false)
  }, [closeTrigger])

  useEffect(() => {
    function handleKey(e) {
      if (e.key === 'Escape' && pendingDelete) {
        e.stopPropagation()
        setPendingDelete(null)
        setDeleteError('')
      }
    }
    document.addEventListener('keydown', handleKey)
    return () => document.removeEventListener('keydown', handleKey)
  }, [pendingDelete])

  const mainCount = conversations.filter(c => !c.parent_id).length
  const pendingChildCount = pendingDelete
    ? childCountForDelete(conversations, pendingDelete.id)
    : 0
  const pendingTitle = pendingDelete?.title || t('history.untitled')

  const requestDelete = (conv) => {
    if (!conv?.id) return
    setDeleteError('')
    setPendingDelete(conv)
  }

  const confirmDelete = async () => {
    if (!pendingDelete?.id || !onDelete || deleting) return
    setDeleting(true)
    setDeleteError('')
    try {
      const result = await onDelete(pendingDelete.id)
      const gone = new Set(Array.isArray(result) && result.length ? result : [pendingDelete.id])
      setConversations(prev => prev.filter(c => !gone.has(c.id)))
      setPendingDelete(null)
    } catch (err) {
      setDeleteError(err?.message || t('history.deleteFailed'))
    } finally {
      setDeleting(false)
    }
  }

  return (
    <>
      <CurrentSession
        currentConversationId={currentConversationId}
        conversations={conversations}
        activeIds={activeIds}
        onSelect={onSelect}
        onDeleteRequest={requestDelete}
        t={t}
      />

      <button
        ref={triggerRef}
        className={`history-trigger${drawerOpen ? ' active' : ''}`}
        onClick={() => {
          const next = !drawerOpen
          setDrawerOpen(next)
          if (onDrawerToggle) onDrawerToggle(next)
        }}
      >
        <History size={16} />
        <span className="history-trigger-label">{t('history.allHistory')}</span>
        {mainCount > 0 && <span className="history-trigger-count">{mainCount}</span>}
      </button>

      {drawerOpen && (
        <HistoryDrawer
          conversations={conversations}
          activeIds={activeIds}
          currentConversationId={currentConversationId}
          onSelect={onSelect}
          onClose={() => setDrawerOpen(false)}
          onDeleteRequest={requestDelete}
          triggerRef={triggerRef}
          confirmOpen={Boolean(pendingDelete)}
          t={t}
        />
      )}

      {pendingDelete && (
        <div
          className="tree-confirm-overlay"
          data-testid="conversation-delete-confirm"
          onClick={() => {
            if (deleting) return
            setPendingDelete(null)
            setDeleteError('')
          }}
        >
          <div className="tree-confirm-dialog" onClick={e => e.stopPropagation()} role="dialog" aria-modal="true">
            <p>
              {pendingChildCount > 0
                ? t('history.deleteConfirmWithChildren', { title: pendingTitle, n: pendingChildCount })
                : t('history.deleteConfirm', { title: pendingTitle })}
            </p>
            {deleteError && <p className="history-delete-error">{deleteError}</p>}
            <div className="tree-confirm-actions">
              <button
                className="tree-confirm-cancel"
                disabled={deleting}
                onClick={() => {
                  setPendingDelete(null)
                  setDeleteError('')
                }}
              >
                {t('history.deleteCancel')}
              </button>
              <button
                className="tree-confirm-delete"
                data-testid="conversation-delete-confirm-btn"
                disabled={deleting}
                onClick={confirmDelete}
              >
                {deleting ? t('history.deleting') : t('history.delete')}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  )
}
