import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import test from 'node:test'
import { uploadWorkspace } from '../frontend/src/services/api.js'
import { planWorkspaceUpload } from '../frontend/src/utils/workspaceUpload.js'
import { setToken, clearToken } from '../frontend/src/utils/auth.js'

const JSZip = createRequire(new URL('../frontend/package.json', import.meta.url))('jszip')

function file(path, content = path) {
  return {
    webkitRelativePath: 'demo/' + path,
    name: path.split('/').at(-1),
    text: async () => content,
    arrayBuffer: async () => Buffer.from(content),
  }
}

function unreadable(path) {
  return { ...file(path), text: assert.fail, arrayBuffer: assert.fail }
}

function captureUpload(t) {
  const uploads = []
  t.mock.method(globalThis, 'fetch', async (url, { body, headers, method }) => {
    assert.equal(url, '/api/workspace/upload')
    assert.equal(method, 'POST')
    assert.equal(body.get('project_name'), 'demo')
    const zip = await JSZip.loadAsync(await body.get('archive').arrayBuffer())
    const paths = Object.keys(zip.files).filter(name => !zip.files[name].dir)
    uploads.push({ paths, headers })
    return Response.json({ files_uploaded: paths.length })
  })
  return uploads
}

test('review explains exclusions before uploading the ZIP and only includes selected exceptions', async t => {
  const uploads = captureUpload(t)
  setToken('test-only')
  t.after(clearToken)
  const input = [
    file('README.md'), file('.gitignore', 'secret.txt\n.env\nlocal/*\n!local/keep.txt\n'),
    unreadable('secret.txt'), unreadable('.env'), file('.env.example'),
    file('local/keep.txt'), file('local/notes.txt'), unreadable('local/other.txt'),
    unreadable('node_modules/pkg/index.js'), unreadable('node_modules/pkg/.gitignore'),
    unreadable('app/dist/bundle.js'), unreadable('.git/config'), unreadable('keys/id_rsa'),
  ]
  const result = await uploadWorkspace(input, plan => {
    assert.equal(uploads.length, 0)
    assert.equal(plan.total, input.length)
    const rows = Object.fromEntries(plan.skipped.map(row => [row.path, row]))
    assert.equal(rows['secret.txt'].reason, 'private')
    assert.equal(rows['.env'].reason, 'private')
    assert.equal(rows['local/notes.txt'].source, '.gitignore')
    assert.equal(rows['node_modules/'].count, 2)
    assert.equal(rows['app/dist/'].reason, 'generated')
    assert.equal(rows['.git/'].reason, 'git')
    // Even a stale or malformed selection cannot opt locked files in.
    return new Set(['local/notes.txt', '.env', 'secret.txt', 'node_modules/', 'keys/id_rsa'])
  })
  assert.equal(result.files_uploaded, 5)
  assert.deepEqual(uploads[0].paths.sort(), ['.env.example', '.gitignore', 'README.md', 'local/keep.txt', 'local/notes.txt'])
  assert.equal(uploads[0].headers.Authorization, 'Bearer test-only')
})

test('nested rules can override parent patterns, but not reopen an ignored parent directory', async () => {
  const plan = await planWorkspaceUpload([
    file('app/.gitignore', '!keep.log\nnotes.txt\n'),
    file('.gitignore', '*.log\ncache/\n'),
    unreadable('cache/.gitignore'), unreadable('cache/file.txt'),
    file('app/keep.log'), file('app/notes.txt'), file('notes.txt'),
  ])
  assert.deepEqual(plan.included.map(item => item.inProject), ['app/.gitignore', '.gitignore', 'app/keep.log', 'notes.txt'])
  assert.deepEqual(plan.skipped.map(row => [row.path, row.source]), [
    ['cache/.gitignore', '.gitignore'], ['cache/file.txt', '.gitignore'], ['app/notes.txt', 'app/.gitignore'],
  ])
})

test('cancelling and empty selections read no file bodies and send no requests', async t => {
  const uploads = captureUpload(t)
  assert.equal(await uploadWorkspace([unreadable('main.js'), unreadable('.env.local')], () => null), null)
  assert.equal(await uploadWorkspace([unreadable('.npmrc'), unreadable('build/a')], () => new Set()), null)
  assert.equal(await uploadWorkspace([], assert.fail), null)
  assert.deepEqual(uploads, [])
})

test('ordinary folders upload directly, Git metadata needs explicit opt-in on each upload', async t => {
  const uploads = captureUpload(t)
  const files = [file('main.js'), file('.git/config'), file('.git/HEAD')]
  await uploadWorkspace([files[0]], assert.fail)
  await uploadWorkspace(files, () => new Set(['.git/']))
  await uploadWorkspace(files, () => new Set())
  assert.deepEqual(uploads.map(u => u.paths), [
    ['main.js'], ['main.js', '.git/config', '.git/HEAD'], ['main.js'],
  ])
})

test('selecting a protected directory as the project root cannot bypass its exclusion', async () => {
  for (const [name, reason] of [['.ssh', 'private'], ['.aws', 'private'], ['node_modules', 'generated']]) {
    const entries = ['.gitignore', 'config'].map(path => ({
      ...unreadable(path), webkitRelativePath: name + '/' + path,
    }))
    const plan = await planWorkspaceUpload(entries)
    assert.equal(plan.included.length, 0)
    assert.equal(plan.skipped.length, 1)
    assert.equal(plan.skipped[0].reason, reason)
    assert.equal(plan.skipped[0].count, 2)
    assert.equal(plan.skipped[0].optional, undefined)
  }
})

test('source modules stay available while private keys and local environment files remain locked', async () => {
  const plan = await planWorkspaceUpload([
    file('src/credentials.ts'), file('secret.py'), file('.env.template'),
    unreadable('app/.env.production'), unreadable('keys/service.pem'), unreadable('.git/backups/.env'),
  ])
  assert.deepEqual(plan.included.map(item => item.inProject), ['src/credentials.ts', 'secret.py', '.env.template'])
  assert.equal(plan.skipped.length, 3)
  assert(plan.skipped.every(row => row.reason === 'private' && !row.optional))
})
