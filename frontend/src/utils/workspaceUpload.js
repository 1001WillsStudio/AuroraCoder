import ignore from 'ignore'

const GENERATED = new Set([
  'node_modules', 'dist', 'build', 'target', '.next', '.nuxt', '.venv', 'venv',
  '__pycache__', '.cache', '.pytest_cache', '.tox', 'coverage',
])
const PRIVATE_DIRS = new Set(['.ssh', '.aws', '.gnupg', '.kube'])
const PRIVATE_FILE = /^(?:\.npmrc|\.pypirc|\.netrc|\.git-credentials|id_(?:rsa|dsa|ecdsa|ed25519)|(?:secrets?|credentials)(?:\.(?:txt|json|ya?ml|toml|ini|xml))?|.*\.(?:key|pem|p12|pfx))$/i

function fixedExclusion(path, projectName) {
  const parts = [projectName, ...path.split('/')]
  const name = parts.pop().toLowerCase()
  let gitDir
  for (let i = 0; i < parts.length; i++) {
    const dir = parts[i].toLowerCase()
    if (!GENERATED.has(dir) && !PRIVATE_DIRS.has(dir) && dir !== '.git') continue
    const folder = (i ? parts.slice(1, i + 1).join('/') : projectName) + '/'
    if (dir === '.git') gitDir ??= folder
    else return { reason: GENERATED.has(dir) ? 'generated' : 'private', path: folder }
  }
  const env = /^\.env(?:\.|$)/.test(name) && !/^\.env\.(example|sample|template)$/.test(name)
  if (env || PRIVATE_FILE.test(name)) return { reason: 'private', path }
  if (gitDir || name === '.git') return { reason: 'git', path: gitDir || path }
}

// Apply rules relative to each .gitignore, including overrides in subfolders.
function ignoredBy(path, rules) {
  let source = null
  let start = 0
  while (start < path.length) {
    const dir = path.slice(0, start)
    const match = rules.get(dir)?.test(path.slice(start))
    if (match?.ignored) source = dir + '.gitignore'
    if (match?.unignored) source = null
    const slash = path.indexOf('/', start)
    if (slash < 0) break
    start = slash + 1
  }
  return source
}

export async function planWorkspaceUpload(fileList) {
  const projectName = fileList[0]?.webkitRelativePath?.split('/')[0] || 'project'
  const candidates = []
  const skipped = new Map()

  // Keep large excluded trees as a single row. Only optional rows retain files.
  function skip({ path, reason, source }, entry) {
    if (!skipped.has(path)) skipped.set(path, { path, reason, source, count: 0 })
    const row = skipped.get(path)
    row.count++
    if (reason === 'ignored' || reason === 'git') {
      row.optional ??= []
      row.optional.push(entry)
    }
  }

  for (const file of fileList) {
    const inProject = file.webkitRelativePath?.split('/').slice(1).join('/') || file.name
    const entry = { file, inProject }
    const exclusion = fixedExclusion(inProject, projectName)
    if (exclusion) skip(exclusion, entry)
    else candidates.push(entry)
  }

  const rules = new Map()
  const sources = candidates.filter(({ inProject }) => /(^|\/)\.gitignore$/.test(inProject))
  sources.sort((a, b) => a.inProject.length - b.inProject.length)
  for (const { file, inProject } of sources) {
    const dir = inProject.slice(0, -'.gitignore'.length)
    if (dir && ignoredBy(dir, rules)) continue
    rules.set(dir, ignore().add(await file.text()))
  }

  const included = []
  for (const entry of candidates) {
    const source = ignoredBy(entry.inProject, rules)
    if (source) skip({ path: entry.inProject, reason: 'ignored', source }, entry)
    else included.push(entry)
  }
  return { projectName, included, skipped: [...skipped.values()], total: fileList.length }
}

/** Resolve the review before reading file bodies or starting a network request. */
export async function workspaceUploadEntries(fileList, review) {
  const plan = await planWorkspaceUpload(fileList)
  const { included, skipped, projectName } = plan
  if (skipped.length) {
    const approved = await review(plan)
    if (!approved) return null
    for (const row of skipped) {
      if (row.optional && approved.has(row.path)) {
        for (const entry of row.optional) included.push(entry)
      }
    }
  }
  return included.length ? { projectName, entries: included } : null
}
