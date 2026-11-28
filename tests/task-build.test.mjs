import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const root = fileURLToPath(new URL('../', import.meta.url))

test('published task pages match their sources and unchanged builds retain their timestamp', (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'edgewise-task-build-'))
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }))
  fs.cpSync(path.join(root, 'content/tasks'), path.join(dir, 'content/tasks'), { recursive: true })
  fs.mkdirSync(path.join(dir, 'scripts'))
  fs.copyFileSync(path.join(root, 'scripts/build-tasks.mjs'), path.join(dir, 'scripts/build-tasks.mjs'))
  const build = () => execFileSync(process.execPath, ['scripts/build-tasks.mjs'], {
    cwd: dir, env: { ...process.env, EDGEWISE_SITE_ORIGIN: 'https://edgewise.app' },
  })
  build()
  const read = (base, file) => fs.readFileSync(path.join(base, 'public', file), 'utf8')
  const manifestFile = 'tasks/manifest.json'
  const manifest = JSON.parse(read(dir, manifestFile))
  assert.deepEqual(manifest.tasks, JSON.parse(read(root, manifestFile)).tasks)
  const taskDirs = manifest.tasks.map(task => task.slug)
  assert.deepEqual(fs.readdirSync(path.join(root, 'public/tasks')).sort(),
    [...taskDirs, 'index.html', 'manifest.json'].sort())
  for (const file of ['sitemap.xml', 'tasks/index.html', ...taskDirs.map(slug => `tasks/${slug}/index.html`)]) {
    assert.equal(read(dir, file), read(root, file))
  }
  const generated = read(dir, manifestFile)
  build()
  assert.equal(read(dir, manifestFile), generated)
  const tasksDir = path.join(dir, 'content/tasks')
  const source = path.join(tasksDir, fs.readdirSync(tasksDir).find(name => name.endsWith('.md')))
  fs.appendFileSync(source, '\n## Build fixture\nChanged text\n')
  build()
  const changed = JSON.parse(read(dir, manifestFile))
  assert.notDeepEqual(changed.tasks, manifest.tasks)
  assert.notEqual(changed.generatedAt, manifest.generatedAt)
})
