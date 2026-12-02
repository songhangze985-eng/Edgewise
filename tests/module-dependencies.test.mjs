import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { frontendDependencies } from '../scripts/module-dependencies.mjs'

test('local JavaScript modules form an acyclic graph including lazy imports', () => {
  const graph = frontendDependencies()
  const visited = new Set()
  const active = new Set()
  function visit(file) {
    assert.ok(!active.has(file), [...active, file].join(' → '))
    if (visited.has(file)) return
    active.add(file)
    for (const dependency of graph.get(file)) visit(dependency)
    active.delete(file)
    visited.add(file)
  }
  for (const file of graph.keys()) visit(file)
})

test('local imports include lazy loads, re-exports and shared JSON exactly once', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'edgewise-imports-'))
  t.after(() => fs.rmSync(root, { recursive: true, force: true }))
  fs.mkdirSync(path.join(root, 'src/lib'), { recursive: true })
  fs.writeFileSync(path.join(root, 'settings.json'), '{}')
  fs.writeFileSync(path.join(root, 'src/lib/index.jsx'), 'export const value = 1')
  fs.writeFileSync(path.join(root, 'src/lazy.js'), 'export default 1')
  fs.writeFileSync(path.join(root, 'src/view.js'), `
    export { value } from './lib'
    import './lib/index.jsx'
    export async function load() { return import('./lazy') }
    import settings from '../settings.json' with { type: 'json' }
  `)
  const graph = frontendDependencies(root)
  assert.deepEqual(graph.get('src/view.js'), ['settings.json', 'src/lazy.js', 'src/lib/index.jsx'])
  assert.deepEqual(graph.get('settings.json'), [])
  assert.deepEqual(graph.get('src/lib/index.jsx'), [])
})
