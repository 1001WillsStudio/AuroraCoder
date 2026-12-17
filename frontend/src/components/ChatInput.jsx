import React, { forwardRef, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { Send, RotateCcw, ArrowRightFromLine, AtSign, X } from 'lucide-react'
import useLanguage from '../hooks/useLanguage'
import { isPrimaryClick } from '../utils/composerGuard'
import { applyComposerResize } from '../utils/composerResize'
import { applyAtPick, enterActionForPicker, fileNameOf, MAX_ATTACHED_FILES, parseAtQuery, shouldApplySearchResults } from '../utils/attachedFiles'

/**
 * Chat input area with 4 visual modes:
 *
 * 1. Normal         — textarea + send button
 * 2. Streaming      — textarea with a Stop or queue button
 * 3. Queued         — disabled textarea with Stop and a separate queued-input action
 * 4. Hidden         — not rendered (subagent view)
 *
 * Workspace files can be attached as chips (`@` picker or the file-tree
 * "Add to chat" action). Chips travel with the send; they are not typed text.
 */
const ChatInput = forwardRef(({
  value,
  onChange,
  isStreaming,
  queuedInput: localQueuedInput,
  goalSteeringPending,
  goalSteeringReceived,
  goalSteeringStale,
  onRetrySteering,
  messagesCount,
  onSend,
  onQueueInput,
  onStop,
  onRestoreQueuedInput,
  onContinueInNewChat,
  attachedFiles = [],
  onAttachFile,
  onDetachFile,
  onSearchFiles,
}, ref) => {
  const { t } = useLanguage()
  const [atQuery, setAtQuery] = useState(null)
  const [hits, setHits] = useState([])
  const [activeHit, setActiveHit] = useState(0)
  const [searching, setSearching] = useState(false)
  const debounceRef = useRef(null)
  const pickerRef = useRef(null)
  const searchGenRef = useRef(0)

  const attached = Array.isArray(attachedFiles) ? attachedFiles : []
  const hasText = value.trim().length > 0
  const canSend = hasText || attached.length > 0
  const queuedInput = goalSteeringPending || localQueuedInput
  const pickerOpen = Boolean(atQuery) && !queuedInput

  // Grow with the draft up to CSS max-height so multiline text is not clipped.
  useLayoutEffect(() => {
    const node = ref && typeof ref !== 'function' ? ref.current : null
    applyComposerResize(node)
  }, [value, ref])

  useEffect(() => {
    if (!pickerOpen) return undefined
    const onPointerDown = (event) => {
      const picker = pickerRef.current
      const inputEl = typeof ref === 'object' ? ref?.current : null
      const target = event.target
      if (picker?.contains(target) || inputEl?.contains?.(target)) return
      if (typeof target.closest === 'function' && target.closest('.attach-file-btn')) return
      setAtQuery(null)
    }
    document.addEventListener('mousedown', onPointerDown)
    return () => document.removeEventListener('mousedown', onPointerDown)
  }, [pickerOpen, ref])

  useEffect(() => {
    if (!atQuery || !onSearchFiles) {
      searchGenRef.current += 1
      setHits([])
      setSearching(false)
      return undefined
    }
    const query = atQuery.query
    if (!query) {
      searchGenRef.current += 1
      setHits([])
      setSearching(false)
      return undefined
    }
    setSearching(true)
    if (debounceRef.current) clearTimeout(debounceRef.current)
    const gen = ++searchGenRef.current
    debounceRef.current = setTimeout(async () => {
      try {
        const result = await onSearchFiles(query)
        if (!shouldApplySearchResults(gen, searchGenRef.current)) return
        const files = Array.isArray(result?.files) ? result.files : []
        setHits(files.filter((f) => !attached.includes(f.path)))
        setActiveHit(0)
      } catch {
        if (!shouldApplySearchResults(gen, searchGenRef.current)) return
        setHits([])
      } finally {
        if (shouldApplySearchResults(gen, searchGenRef.current)) {
          setSearching(false)
        }
      }
    }, 120)
    return () => {
      if (debounceRef.current) clearTimeout(debounceRef.current)
    }
  }, [atQuery, attached, onSearchFiles])

  const pickHit = (hit) => {
    if (!hit?.path || !onAttachFile) return
    if (attached.length >= MAX_ATTACHED_FILES && !attached.includes(hit.path)) return
    onAttachFile(hit.path)
    if (atQuery) onChange(applyAtPick(value, atQuery))
    setAtQuery(null)
    setHits([])
    requestAnimationFrame(() => {
      const el = typeof ref === 'object' ? ref?.current : null
      el?.focus()
    })
  }

  const syncAtQuery = (text, cursor) => {
    setAtQuery(parseAtQuery(text, cursor))
  }

  const handleChange = (e) => {
    onChange(e.target.value)
    syncAtQuery(e.target.value, e.target.selectionStart)
  }

  const handleKeyDown = (e) => {
    if (pickerOpen && hits.length > 0) {
      if (e.key === 'ArrowDown') {
        e.preventDefault()
        setActiveHit((i) => (i + 1) % hits.length)
        return
      }
      if (e.key === 'ArrowUp') {
        e.preventDefault()
        setActiveHit((i) => (i - 1 + hits.length) % hits.length)
        return
      }
      if ((e.key === 'Enter' && !e.shiftKey) || (e.key === 'Tab' && !e.shiftKey)) {
        e.preventDefault()
        pickHit(hits[activeHit])
        return
      }
    }
    if (e.key === 'Escape' && atQuery) {
      e.preventDefault()
      setAtQuery(null)
      return
    }
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      if (e.repeat) return
      if (enterActionForPicker(pickerOpen, hits.length) !== 'send') return
      setAtQuery(null)
      if (isStreaming) {
        onQueueInput()
      } else {
        onSend()
      }
    }
  }

  const queuedPreview = () => {
    if (!queuedInput) return ''
    const text = (queuedInput.message || '').trim()
    if (text) return text.substring(0, 50) + (text.length > 50 ? '...' : '')
    const names = (queuedInput.attachedFiles || []).map(fileNameOf).filter(Boolean)
    if (names.length) {
      const joined = names.join(', ')
      return joined.substring(0, 50) + (joined.length > 50 ? '...' : '')
    }
    return '…'
  }

  const handleAtButton = () => {
    if (queuedInput) return
    const el = typeof ref === 'object' ? ref?.current : null
    const cursor = el ? el.selectionStart : value.length
    const prefix = cursor > 0 && !/\s$/.test(value.slice(0, cursor)) ? ' @' : '@'
    const next = `${value.slice(0, cursor)}${prefix}${value.slice(cursor)}`
    const nextCursor = cursor + prefix.length
    onChange(next)
    setAtQuery(parseAtQuery(next, nextCursor))
    requestAnimationFrame(() => {
      if (!el) return
      el.focus()
      el.setSelectionRange(nextCursor, nextCursor)
    })
  }

  return (
    <div className="input-container">
      {attached.length > 0 && (
        <div className="attached-file-chips" data-testid="chat-attached-files">
          {attached.map((path) => (
            <span key={path} className="attached-file-chip" title={path}>
              <AtSign size={12} />
              <span className="attached-file-chip-name">{fileNameOf(path)}</span>
              <button
                type="button"
                className="attached-file-chip-remove"
                onClick={() => onDetachFile?.(path)}
                title={t('chat.detachFile')}
                aria-label={t('chat.detachFile')}
              >
                <X size={12} />
              </button>
            </span>
          ))}
        </div>
      )}
      <div className="input-stack">
        {pickerOpen && (
          <div className="at-file-picker" ref={pickerRef} data-testid="chat-file-picker">
            {searching && hits.length === 0 ? (
              <div className="at-file-picker-empty">{t('chat.filePickerSearching')}</div>
            ) : hits.length === 0 ? (
              <div className="at-file-picker-empty">
                {atQuery.query ? t('chat.filePickerEmpty') : t('chat.filePickerHint')}
              </div>
            ) : (
              hits.map((hit, idx) => (
                <button
                  type="button"
                  key={hit.path}
                  className={`at-file-picker-item${idx === activeHit ? ' active' : ''}`}
                  onMouseDown={(e) => { e.preventDefault(); pickHit(hit) }}
                >
                  <span className="at-file-picker-name">{hit.name}</span>
                  <span className="at-file-picker-path">{hit.path}</span>
                </button>
              ))
            )}
          </div>
        )}
        <div className="input-wrapper">
          <textarea
            ref={ref}
            value={value}
            onChange={handleChange}
            onKeyDown={handleKeyDown}
            onClick={(e) => syncAtQuery(e.target.value, e.target.selectionStart)}
            onKeyUp={(e) => syncAtQuery(e.target.value, e.target.selectionStart)}
            placeholder={
              queuedInput
                ? t('chat.placeholder.queuedInput')
                : isStreaming
                  ? t('chat.placeholder.streaming')
                  : t('chat.placeholder.normal')
            }
            rows={1}
            disabled={!!queuedInput}
            className={`chat-input ${isStreaming ? 'streaming-mode' : ''} ${queuedInput ? 'pending-interrupt' : ''}`}
            data-testid="chat-input"
          />
          <div className="input-actions">
            {!queuedInput && (
              <button
                type="button"
                className="attach-file-btn"
                onClick={handleAtButton}
                title={attached.length >= MAX_ATTACHED_FILES ? t('chat.attachFileLimit') : t('chat.attachFileTitle')}
                data-testid="chat-attach"
              >
                <AtSign size={18} />
              </button>
            )}
            {isStreaming && (queuedInput || !canSend) && (
              <button className="stop-btn" onClick={(e) => { if (!isPrimaryClick(e)) return; onStop() }} title={t('chat.title.stop')} data-testid="chat-stop">
                <div className="stop-icon" />
              </button>
            )}
            {queuedInput ? (
              <button
                className="send-btn pending-btn"
                onClick={goalSteeringPending ? onRetrySteering : onRestoreQueuedInput}
                title={t(goalSteeringPending ? 'task.retryReceipt' : 'chat.title.cancelPending')}
                data-testid="chat-queued-action"
              >
                <RotateCcw size={18} />
              </button>
            ) : isStreaming && canSend ? (
              <button
                className="send-btn interrupt-btn"
                onClick={(e) => { if (!isPrimaryClick(e)) return; onQueueInput() }}
                title={t('chat.title.queueInput')}
                data-testid="chat-send"
              >
                <Send size={20} />
              </button>
            ) : !isStreaming && (
              <button
                className="send-btn"
                onClick={(e) => { if (!isPrimaryClick(e)) return; onSend() }}
                disabled={!canSend}
                data-testid="chat-send"
              >
                <Send size={20} />
              </button>
            )}
          </div>
        </div>
      </div>
      <div className="input-hint">
        {queuedInput
          ? t(goalSteeringPending ? 'task.awaitingReceipt' : 'chat.inputQueued', { msg: queuedPreview() })
          : goalSteeringStale
            ? t('task.steeringStale')
          : goalSteeringReceived && isStreaming
            ? t('task.steeringReceived')
          : isStreaming
            ? t('chat.hint.streaming')
            : messagesCount > 0
              ? <>
                  {t('chat.hint.normal')}
                  <button
                    className="continue-new-chat-link"
                    onClick={onContinueInNewChat}
                    title={t('chat.continueNewChatTitle')}
                  >
                    <ArrowRightFromLine size={13} />
                    {t('chat.continueNewChat')}
                  </button>
                </>
              : t('chat.hint.attach')}
      </div>
    </div>
  )
})

ChatInput.displayName = 'ChatInput'
export default ChatInput
