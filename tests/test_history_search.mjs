import assert from 'node:assert/strict'
import test from 'node:test'
import { searchSavedHistory } from '../frontend/src/services/api.js'

test('keyword matches follow an empty exact search and share its abort signal', async t => {
  const requests = []
  const { signal } = new AbortController()
  t.mock.method(globalThis, 'fetch', async (path, options) => {
    assert.equal(options.signal, signal)
    const params = new URL(path, 'http://localhost').searchParams
    assert.equal(params.get('q'), 'timeout 发布')
    requests.push(params.get('match'))
    return Response.json({ matches: requests.length === 2 ? [{ anchor: 'match' }] : [] })
  })
  const result = await searchSavedHistory('timeout 发布', signal)
  assert.deepEqual(requests, [null, 'keywords'])
  assert.equal(result.keywords, true)
  assert.equal(result.matches[0].anchor, 'match')
})

test('never broaden a multiline search, an exact match or an aborted request', async t => {
  const controller = new AbortController()
  t.mock.method(globalThis, 'fetch', async path => {
    const params = new URL(path, 'http://localhost').searchParams
    assert.equal(params.has('match'), false)
    if (params.get('q') === 'abort this') controller.abort()
    return Response.json({ matches: params.get('q') === 'exact phrase' ? [{}] : [] })
  })
  for (const query of ['error\nline two', 'exact phrase', 'abort this']) {
    assert.equal((await searchSavedHistory(query, controller.signal)).keywords, undefined)
  }
})
