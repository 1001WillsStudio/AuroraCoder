import assert from 'node:assert/strict'
import test from 'node:test'
import config from '../frontend/vite.config.js'

// Vite uses the first matching prefix or regular expression.
function target(path) {
  const entry = Object.entries(config.server.proxy).find(([key]) =>
    key.startsWith('^') ? new RegExp(key).test(path) : path.startsWith(key)
  )
  return entry?.[1].target
}

test('desktop chat, Goals, history and login all reach the gateway', () => {
  const gateway = `http://localhost:${process.env.VITE_GATEWAY_PORT || '8081'}`
  for (const path of [
    '/api/auth/login', '/api/chat', '/api/conversations/id/stream', '/api/goals',
    '/api/history/search', '/api/conversation-browser/search', '/api/task-instruction',
    '/api/instance-info', '/api/workspace/info', '/api/providers', '/health',
  ]) {
    assert.equal(target(path), gateway, path)
  }
})

test('direct backend probes still use the backend port', () => {
  const backend = `http://localhost:${process.env.VITE_BACKEND_PORT || '8080'}`
  assert.equal(target('/api/health?probe=1'), backend)
  assert.equal(target('/api/reload'), backend)
})
