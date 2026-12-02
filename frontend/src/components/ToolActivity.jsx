import React, { useState, useEffect, useRef } from 'react'
import { 
  Search, Globe, FileText, FilePlus, FileEdit, Trash2, 
  FolderOpen, Terminal, Package, CheckCircle, Loader2, XCircle,
  ChevronDown, ChevronRight, Eye, StopCircle,
  BookmarkPlus, BookmarkX, Brain, HelpCircle, ClipboardCheck
} from 'lucide-react'
import useLanguage from '../hooks/useLanguage'
import { historySourcePath, parseHistoryData, verifiedHistoryResults } from '../utils/historySource'
import {
  stripPanelMarkup,
  toolActivityFinishClass,
} from '../utils/toolActivityDisplay'

/**
 * User-friendly tool activity display
 * Shows what the agent is doing in a clear, visual way
 */
function ToolActivity({ toolCalls, toolResults, onStopTool, onLoadConversation, subagentChildIds }) {
  if (!toolCalls || toolCalls.length === 0) return null

  // subagentChildIds is now a map { tool_call_id → child_id }
  // For backward compatibility with older sessions, also support _fallback array
  const fallbackIds = subagentChildIds?._fallback || []
  let fallbackIdx = 0
  return (
    <div className="tool-activity-section" data-testid="tool-activity">
      {toolCalls.map((tc, idx) => {
        const toolResult = toolResults?.find(r => r.tool_call_id === tc.id)
        // Use tool_call_id → child_id map, fall back to index-based if no mapping
        const childId = tc.name === 'subagent'
          ? (subagentChildIds?.[tc.id] || fallbackIds[fallbackIdx++])
          : null
        return (
          <ToolActivityItem
            key={tc.id || idx}
            toolCall={tc}
            result={toolResult}
            onStop={onStopTool}
            onLoadConversation={onLoadConversation}
            childConversationId={childId}
          />
        )
      })}
    </div>
  )
}

function ToolActivityItem({ toolCall, result, onStop, onLoadConversation, childConversationId }) {
  const { t } = useLanguage()
  const [expanded, setExpanded] = useState(true)
  const [elapsedSeconds, setElapsedSeconds] = useState(0)
  const startTimeRef = useRef(Date.now())
  const isComplete = !!result
  const isTerminated = result?.isTerminated
  const displayResult = result
    ? { ...result, content: stripPanelMarkup(result.content) }
    : result
  const finishClass = toolActivityFinishClass(result)
  const isFailed = finishClass === 'failed'
  
  // Track elapsed time for running tools
  useEffect(() => {
    if (isComplete) return
    startTimeRef.current = Date.now()
    setElapsedSeconds(0)
    const interval = setInterval(() => {
      setElapsedSeconds(Math.floor((Date.now() - startTimeRef.current) / 1000))
    }, 1000)
    return () => clearInterval(interval)
  }, [isComplete, toolCall.id])
  
  // Parse arguments safely
  let args = {}
  try {
    const rawArgs = toolCall.arguments
    if (typeof rawArgs === 'string' && rawArgs.trim()) {
      args = JSON.parse(rawArgs) || {}
    } else if (typeof rawArgs === 'object') {
      args = rawArgs || {}
    }
  } catch (e) {
    console.debug('[ToolActivityItem] Failed to parse arguments:', e.message)
    args = {}
  }

  const sources = verifiedHistoryResults(toolCall.name, args, result?.content)
  const config = getToolConfig(toolCall.name, args, displayResult, t, sources)
  
  const formatElapsed = (seconds) => {
    if (seconds < 60) return `${seconds}s`
    return `${Math.floor(seconds / 60)}m ${seconds % 60}s`
  }
  
  const handleStopClick = (e) => {
    e.stopPropagation()
    if (onStop) onStop({ toolCall, toolName: toolCall.name, elapsedSeconds, config })
  }
  
  const handleHeaderClick = () => {
    // Subagent header navigates; all other tools toggle result visibility
    if (config.isSubagent && childConversationId && onLoadConversation) {
      onLoadConversation(childConversationId)
    } else if (config.hasExpandedView) {
      setExpanded(!expanded)
    }
  }

  const isClickable = (config.isSubagent && childConversationId) || config.hasExpandedView

  return (
    <div className={`tool-activity-item ${isComplete ? (finishClass || 'complete') : 'running'}`}>
      <div
        className={`tool-activity-header${isClickable ? ' clickable' : ''}${(config.isSubagent && childConversationId) ? ' clickable-subagent' : ''}`}
        onClick={isClickable ? handleHeaderClick : undefined}
        style={isClickable ? undefined : { cursor: 'default' }}
        title={config.hasExpandedView ? (expanded ? t('tool.hideOutput') : t('tool.showOutput')) : undefined}
      >
        <span className="tool-activity-icon">{config.icon}</span>
        <span className="tool-activity-label">{config.label}</span>
        <span className="tool-activity-detail">{config.detail}</span>

        {config.isSubagent && childConversationId && (
          <span className="subagent-view-link">{t('tool.viewSubagent')}</span>
        )}
        
        {!isComplete && (
          <span className="tool-activity-elapsed">{formatElapsed(elapsedSeconds)}</span>
        )}
        
        {config.hasExpandedView && (
          <span className="tool-activity-expand">
            {expanded ? <ChevronDown size={16} /> : <ChevronRight size={16} />}
          </span>
        )}
        
        <span className="tool-activity-status">
          {isComplete ? (
            isTerminated ? (
              <StopCircle size={16} className="status-terminated" />
            ) : isFailed ? (
              <XCircle size={16} className="status-failed" />
            ) : (
              <CheckCircle size={16} className="status-complete" />
            )
          ) : (
            <Loader2 size={16} className="status-running spin" />
          )}
        </span>
        
        {!isComplete && onStop && (
          <button 
            className="tool-stop-btn"
            onClick={handleStopClick}
            title={t('tool.stopTitle')}
          >
            <StopCircle size={14} />
            <span>{t('tool.stop')}</span>
          </button>
        )}
      </div>
      
      {config.hasExpandedView && expanded && (
        <div className="tool-activity-content">
          {!!sources.length && <ul className="tool-history-sources" aria-label={t('history.exactSource')}>
            {sources.map(source => <li key={historySourcePath(source)}>
              <a href={historySourcePath(source)} target="_blank" rel="noreferrer">
                {t('history.openSource')}{source.title ? ` · ${source.title}` : ''}
              </a>
            </li>)}
          </ul>}
          {config.expandedContent}
        </div>
      )}
    </div>
  )
}

/**
 * Get display configuration for each tool type.
 */
function getToolConfig(toolName, args, result, t, sources = []) {
  const resultContent = result?.content || ''

  /** Helper: standard "result preview" tool config shape. */
  function resultTool(icon, label, detail, { maxLines } = {}) {
    return {
      icon,
      label,
      detail,
      hasExpandedView: true,
      expandedContent: <ResultPreview content={resultContent} maxLines={maxLines} />
    }
  }

  function historyTool(icon, label, detail, rows) {
    const preview = resultTool(icon, label, detail)
    if (Array.isArray(rows)) {
      const visible = rows.filter(row => row && typeof row.conversation_id === 'string')
      preview.expandedContent = visible.length ? <ul className="tool-history-excerpts">
        {visible.map((row, index) => {
          const text = typeof row.snippet === 'string' ? row.snippet : row.text
          return <li key={`${row.conversation_id}/${index}`}>
            <strong>{typeof row.title === 'string' && row.title ? row.title : row.conversation_id}</strong>
            {typeof text === 'string' && text && <blockquote>{text}</blockquote>}
          </li>
        })}
      </ul> : <p>{t('history.noMatches')}</p>
    }
    return preview
  }

  switch (toolName) {
    case 'search_conversations':
      return historyTool(<Search size={16} />, t('history.searchChats'), args.query || '', parseHistoryData(resultContent)?.matches)

    case 'list_conversations':
      return historyTool(<FileText size={16} />, t('history.readChats'), '', parseHistoryData(resultContent)?.chats)

    case 'read_conversation':
    case 'read_conversation_batch':
      return historyTool(<FileText size={16} />, t('history.readChats'), '', sources.length ? sources : undefined)

    case 'list_task_results':
      return resultTool(<Terminal size={16} />, t('goal.listTerminalResults'), '')

    case 'read_original_tool_result': {
      const parsed = parseHistoryData(resultContent, 'Saved Goal result for reference only.\n')
      const configuration = resultTool(<Terminal size={16} />, t('goal.readTerminalResult'), '')
      if (typeof parsed?.text === 'string') configuration.expandedContent = <ResultPreview content={parsed.text} />
      return configuration
    }

    case 'google_search':
      return resultTool(<Search size={16} />, t('tool.searching'), `"${args.search_term || 'the web'}"`)

    case 'web_browser':
      return resultTool(<Globe size={16} />, t('tool.reading'), truncateUrl(args.target_url || 'webpage'))

    case 'read_file': {
      const readFiles = normalizeFileList(args.file)
      return resultTool(<Eye size={16} />, t('tool.readingFile'), formatFileDetail(readFiles), { maxLines: 100 })
    }

    case 'write_file':
      return {
        icon: <FilePlus size={16} />,
        label: t('tool.creatingFile'),
        detail: args.file || 'file',
        hasExpandedView: true,
        expandedContent: <FilePreview content={args.content} isNew={true} />
      }

    case 'edit_file': {
      const edits = args.edits || []
      const editCount = edits.length
      return {
        icon: <FileEdit size={16} />,
        label: t('tool.editingFile'),
        detail: `${args.file || 'file'}${editCount > 1 ? ` (${editCount} edits)` : ''}`,
        hasExpandedView: editCount > 0,
        expandedContent: (
          <div className="multi-edit-view">
            {edits.map((edit, i) => (
              <EditRangeView key={i} edit={edit} editIndex={edits.length > 1 ? i + 1 : null} />
            ))}
          </div>
        )
      }
    }

    case 'delete_file':
      return {
        icon: <Trash2 size={16} />,
        label: t('tool.deletingFile'),
        detail: args.file || 'file',
        hasExpandedView: false
      }

    case 'close_file': {
      if (args.keep != null) {
        const keepList = normalizeFileList(args.keep)
        if (keepList.length > 0) {
          return {
            icon: <FileText size={16} />,
            label: t('tool.closingAllExcept'),
            detail: keepList.join(', '),
            hasExpandedView: false
          }
        }
        return { icon: <FileText size={16} />, label: t('tool.closingAll'), detail: '', hasExpandedView: false }
      }
      const closeFiles = normalizeFileList(args.file)
      return {
        icon: <FileText size={16} />,
        label: t('tool.closingFile'),
        detail: formatFileDetail(closeFiles),
        hasExpandedView: false
      }
    }

    case 'list_directory':
      return resultTool(<FolderOpen size={16} />, t('tool.listingDirectory'), args.relative_workspace_path || '/')

    case 'search_files':
    case 'grep_search':
      return resultTool(
        <Search size={16} />,
        toolName === 'search_files' ? t('tool.searchingFiles') : t('tool.searchingInFiles'),
        `"${args.query || ''}"`
      )

    case 'run_terminal_command':
      return {
        icon: <Terminal size={16} />,
        label: t('tool.runningCommand'),
        detail: truncateCommand(args.command || ''),
        hasExpandedView: true,
        expandedContent: <CommandPreview command={args.command} output={resultContent} />
      }

    case 'subagent':
      return {
        icon: <Package size={16} />,
        label: t('tool.subagent'),
        detail: (args.task || '').slice(0, 60) + ((args.task || '').length > 60 ? '...' : ''),
        hasExpandedView: false,
        isSubagent: true
      }

    case 'tool_store':
      return resultTool(
        <Package size={16} />,
        args.action === 'search' ? t('tool.searchingTools') : t('tool.usingTool'),
        args.query || args.tool_name || '',
        { maxLines: 80 }
      )

    // ── Memory tools (memory/ — see src/core_tools/memory_tools.py) ──
    // `remember` and `report_findings` are pure local no-ops at call time
    // (no I/O happens here — see their docstrings): what's shown below is
    // just the nomination itself, judged later by memory/ops/extractor.py.
    // `recall`/`forget`/`log_gap` do real I/O synchronously, so their
    // result content (from memory_tools.py) is already a ready-to-show string.
    case 'remember':
      return {
        icon: <BookmarkPlus size={16} />,
        label: t('tool.remembering'),
        detail: args.description || '',
        hasExpandedView: true,
        expandedContent: (
          <MemoryFactPreview
            content={args.content}
            plane={args.plane}
            type={args.type}
            scope={args.scope}
            confidence={args.confidence}
            volatile={args.volatile}
            updatingId={args.memory_id}
          />
        )
      }

    case 'recall':
      return resultTool(<Brain size={16} />, t('tool.recallingMemory'), args.query ? `"${args.query}"` : '', { maxLines: 60 })

    case 'log_gap':
      return {
        icon: <HelpCircle size={16} />,
        label: t('tool.loggingGap'),
        detail: args.question || '',
        hasExpandedView: true,
        expandedContent: (
          <div className="memory-fact-preview">
            <MemoryBadgeRow badges={[
              args.priority && { key: 'priority', value: args.priority },
              args.strategy && { key: 'strategy', value: args.strategy },
              args.scope && { key: 'scope', value: args.scope },
            ]} />
          </div>
        )
      }

    case 'forget':
      return {
        icon: <BookmarkX size={16} />,
        label: t('tool.forgettingMemory'),
        detail: args.memory_id || '',
        hasExpandedView: false
      }

    case 'report_findings': {
      const resolved = !!args.resolved
      return {
        icon: <ClipboardCheck size={16} />,
        label: resolved ? t('tool.reportingFindings') : t('tool.reportingUnresolved'),
        detail: (resolved ? args.description : args.notes) || '',
        hasExpandedView: resolved,
        expandedContent: resolved ? (
          <MemoryFactPreview
            content={args.answer}
            plane={args.plane}
            type={args.type}
            scope={args.scope}
            confidence={args.confidence}
          />
        ) : null
      }
    }

    default:
      return {
        icon: <Package size={16} />,
        label: toolName?.replace(/_/g, ' ') || 'Tool',
        detail: defaultToolDetail(args),
        hasExpandedView: false
      }
  }
}

/**
 * Parse a remove_line_number string like "13-15" or "42" into { start, end }.
 */
function parseRemoveLineNumber(remove_line_number) {
  if (!remove_line_number) return { start: null, end: null }
  const parts = String(remove_line_number).split('-')
  const start = parseInt(parts[0], 10)
  const end = parts.length > 1 ? parseInt(parts[1], 10) : start
  return isNaN(start) ? { start: null, end: null } : { start, end: isNaN(end) ? start : end }
}

/**
 * Parse content_to_remove anchor string.
 * Multi-line format: "first_line\n[TO]\nlast_line"
 * Single-line format: just the line content (no [TO] marker)
 */
function parseContentToRemove(content_to_remove) {
  if (!content_to_remove) return { first: '', last: '', isMultiLine: false }
  const marker = '\n[TO]\n'
  const idx = content_to_remove.indexOf(marker)
  if (idx === -1) {
    // Single-line: no [TO] marker
    return { first: content_to_remove, last: content_to_remove, isMultiLine: false }
  }
  return {
    first: content_to_remove.slice(0, idx),
    last: content_to_remove.slice(idx + marker.length),
    isMultiLine: true
  }
}

/**
 * Displays a range-based edit: shows the replaced range context
 * and the full replacement content with line numbers.
 */
function EditRangeView({ edit, editIndex }) {
  const { t } = useLanguage()
  // Parse new-format fields
  const { remove_line_number, content_to_remove, replace_content } = edit
  const { start: start_line, end: end_line } = parseRemoveLineNumber(remove_line_number)
  const { first: start_content, last: end_content, isMultiLine } = parseContentToRemove(content_to_remove)

  const isDelete = !replace_content
  const effectiveEnd = end_line || start_line

  let locationLabel = ''
  if (start_line != null && effectiveEnd != null && start_line !== effectiveEnd) {
    locationLabel = `Lines ${start_line}–${effectiveEnd}`
  } else if (start_line != null) {
    locationLabel = `Line ${start_line}`
  }

  const rangeSpan = (effectiveEnd != null && start_line != null) ? (effectiveEnd - start_line + 1) : 1

  const lines = isDelete ? [] : (replace_content || '').split('\n')

  const showRemovedStart = !!start_content
  const showRemovedEnd = isMultiLine && effectiveEnd !== start_line && !!end_content
  const showEllipsis = rangeSpan > 2 && isMultiLine

  return (
    <div className="diff-view">
      {(editIndex || locationLabel) && (
        <div className="diff-location">
          {editIndex && <span className="diff-edit-index">{t('tool.editIndex', { n: editIndex })}</span>}
          {editIndex && locationLabel && <span className="diff-location-sep"> · </span>}
          {locationLabel && <span>{locationLabel}</span>}
          {isDelete && <span className="diff-delete-badge"> {t('tool.deletedBadge')}</span>}
        </div>
      )}
      {showRemovedStart && (
        <div className="diff-removed">
          <div className="diff-line removed">
            <span className="diff-line-num">{start_line}</span>
            <span className="diff-content">{start_content}</span>
          </div>
          {showEllipsis && (
            <div className="diff-line removed diff-line-ellipsis">
              <span className="diff-line-num">⋮</span>
              <span className="diff-content diff-ellipsis-text">({t('tool.moreLines', { n: rangeSpan - 2 })})</span>
            </div>
          )}
          {showRemovedEnd && (
            <div className="diff-line removed">
              <span className="diff-line-num">{effectiveEnd}</span>
              <span className="diff-content">{end_content}</span>
            </div>
          )}
        </div>
      )}
      {!isDelete && (
        <div className="diff-added">
          <LinePreview
            lines={lines}
            maxLines={30}
            moreClassName="diff-more"
            renderLine={(line, idx) => (
              <div key={idx} className="diff-line added">
                <span className="diff-line-num">{(start_line || 1) + idx}</span>
                <span className="diff-content">{line || ' '}</span>
              </div>
            )}
          />
        </div>
      )}
    </div>
  )
}

/**
 * Preview for new file content
 */
function FilePreview({ content, isNew }) {
  if (!content) return null
  const lines = content.split('\n')
  return (
    <div className="file-preview">
      <div className="file-preview-content">
        <LinePreview
          lines={lines}
          maxLines={20}
          moreClassName="file-preview-more"
          renderLine={(line, idx) => (
            <div key={idx} className={`file-line ${isNew ? 'new' : ''}`}>
              <span className="line-number">{idx + 1}</span>
              <span className="line-content">{line || ' '}</span>
            </div>
          )}
        />
      </div>
    </div>
  )
}

/**
 * A row of small metadata badges (plane/type/scope/confidence/...).
 * Falsy entries in `badges` are skipped so callers can pass conditional
 * fields inline without pre-filtering.
 */
function MemoryBadgeRow({ badges }) {
  const visible = (badges || []).filter(Boolean)
  if (visible.length === 0) return null
  return (
    <div className="memory-badge-row">
      {visible.map((b, i) => (
        <span key={i} className={`memory-badge memory-badge-${b.key}`}>{String(b.value)}</span>
      ))}
    </div>
  )
}

/**
 * Preview for a `remember` nomination or a resolved `report_findings`
 * finding — neither writes anything at call time (see memory_tools.py),
 * this just shows what was nominated for the end-of-session judgment pass.
 */
function MemoryFactPreview({ content, plane, type, scope, confidence, volatile: isVolatile, updatingId }) {
  const { t } = useLanguage()
  return (
    <div className="memory-fact-preview">
      <MemoryBadgeRow badges={[
        plane && { key: 'plane', value: plane },
        type && { key: 'type', value: type },
        scope && { key: 'scope', value: scope },
        confidence && { key: 'confidence', value: confidence },
        isVolatile && { key: 'volatile', value: t('tool.memoryVolatile') },
      ]} />
      {content && <div className="memory-fact-content">{content}</div>}
      {updatingId && (
        <div className="memory-fact-updating">{t('tool.memoryUpdating', { id: updatingId })}</div>
      )}
      <div className="memory-fact-pending">{t('tool.memoryPendingReview')}</div>
    </div>
  )
}

/**
 * Terminal command preview with output
 */
function CommandPreview({ command, output }) {
  return (
    <div className="command-preview">
      <div className="command-line">
        <span className="command-prompt">$</span>
        <code>{command}</code>
      </div>
      {output && (
        <pre className="command-output">{output.slice(0, 2000)}</pre>
      )}
    </div>
  )
}

/**
 * Generic result preview — displays tool output content in a scrollable block.
 */
function ResultPreview({ content, maxLines }) {
  const { t } = useLanguage()
  if (!content) {
    return <div className="result-preview-empty">{t('tool.noOutput')}</div>
  }
  const lines = String(content).split('\n')
  return (
    <div className="result-preview">
      <pre className="result-preview-content">
        <LinePreview
          lines={lines}
          maxLines={maxLines}
          moreClassName="result-preview-more"
          renderLine={(line, i) => <div key={i} className="result-line">{line || ' '}</div>}
        />
      </pre>
    </div>
  )
}

/**
 * Shared line-by-line preview with truncation.
 * Eliminates the "slice + hasMore + footer" duplication across
 * ResultPreview, FilePreview, and EditRangeView.
 */
function LinePreview({ lines, maxLines, moreClassName, renderLine, emptyFallback }) {
  const { t } = useLanguage()
  if (!lines || lines.length === 0) {
    return emptyFallback || null
  }
  const truncated = maxLines && lines.length > maxLines
  const displayLines = truncated ? lines.slice(0, maxLines) : lines
  return (
    <>
      {displayLines.map((line, idx) => renderLine(line, idx))}
      {truncated && (
        <div className={moreClassName}>{t('tool.moreLines', { n: lines.length - maxLines })}</div>
      )}
    </>
  )
}

/**
 * Utility functions
 */
function truncateUrl(url) {
  if (!url) return ''
  try {
    const parsed = new URL(url)
    return parsed.hostname + (parsed.pathname.length > 20 ? parsed.pathname.slice(0, 20) + '...' : parsed.pathname)
  } catch {
    return url.length > 40 ? url.slice(0, 40) + '...' : url
  }
}

function truncateCommand(cmd) {
  if (!cmd) return ''
  return cmd.length > 50 ? cmd.slice(0, 50) + '...' : cmd
}

/**
 * Normalize a file argument (string or list) into an array of strings.
 */
function normalizeFileList(value) {
  if (!value) return []
  if (typeof value === 'string') return [value]
  if (Array.isArray(value)) return value.filter(v => typeof v === 'string')
  return []
}

/**
 * Format a file list for display in the tool detail line.
 * Shows all filenames comma-separated so users can see exactly what was read/closed.
 */
function formatFileDetail(files) {
  if (!files || files.length === 0) return 'file'
  return files.join(', ')
}

/**
 * Generate a meaningful detail string for unknown tool args.
 */
function defaultToolDetail(args) {
  if (!args || Object.keys(args).length === 0) return ''
  // Pick the first string-like arg value as detail
  for (const [key, value] of Object.entries(args)) {
    if (typeof value === 'string' && value.length < 80 && value.length > 0) {
      return value
    }
    if (Array.isArray(value) && value.length > 0 && typeof value[0] === 'string') {
      return value.join(', ')
    }
  }
  return ''
}

export default ToolActivity
