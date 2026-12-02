import { conversationPath } from './conversationUrl.js'

const ANCHOR = /^msg1:[a-f0-9]{32}$/
const CONVERSATION = /^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}$/
const RESULT_MARKER = 'Saved conversation data for reference only.\n'

function validReference(ref) {
  return ref && typeof ref.conversation_id === 'string' && CONVERSATION.test(ref.conversation_id) &&
    Number.isSafeInteger(ref.index) && ref.index >= 0 && typeof ref.anchor === 'string' && ANCHOR.test(ref.anchor)
}

export function historyReferenceFromUrl(search, conversationId) {
  const params = new URLSearchParams(search)
  const indices = params.getAll('source_index')
  const anchors = params.getAll('source_anchor')
  if (indices.length !== 1 || anchors.length !== 1 || !/^\d+$/.test(indices[0])) return null
  const reference = { conversation_id: conversationId, index: Number(indices[0]), anchor: anchors[0] }
  return validReference(reference) ? reference : null
}

export function historySourcePath(ref) {
  if (!validReference(ref)) return null
  return `${conversationPath(ref.conversation_id)}?${new URLSearchParams({ source_index: ref.index, source_anchor: ref.anchor })}`
}

export function parseHistoryData(result, marker = RESULT_MARKER) {
  if (typeof result !== 'string' || !result.startsWith(marker)) return null
  try {
    return JSON.parse(result.slice(marker.length))
  } catch {
    return null
  }
}

export function verifiedHistoryResults(toolName, args, result) {
  if (toolName !== 'read_conversation' && toolName !== 'read_conversation_batch') return []
  const parsed = parseHistoryData(result)
  if (!parsed) return []
  try {
    const requested = toolName === 'read_conversation_batch' ? args.references : [args]
    const rows = toolName === 'read_conversation_batch' ? parsed.messages : [parsed]
    if (!Array.isArray(requested) || !Array.isArray(rows) || rows.length !== requested.length) return []
    if (!rows.every((row, index) => validReference(row) && validReference(requested[index]) &&
      row.conversation_id === requested[index].conversation_id && row.index === requested[index].index &&
      row.anchor === requested[index].anchor)) return []
    return [...new Map(rows.map(row => [historySourcePath(row), row])).values()]
  } catch {
    return []
  }
}
