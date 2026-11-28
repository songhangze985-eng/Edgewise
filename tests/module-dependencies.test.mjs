import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import test from 'node:test'
import { parseSync } from 'vite'

test('local JavaScript modules form an acyclic graph including lazy imports', () => {
  const root = new URL('../src/', import.meta.url)
  const files = new Set(fs.readdirSync(root, { recursive: true }).filter(file => /\.jsx?$/.test(file)))
  const graph = new Map()
  for (const file of files) {
    const code = fs.readFileSync(new URL(file, root), 'utf8')
    const parsed = parseSync(file, code)
    assert.equal(parsed.errors.length, 0, file)
    const edges = []
    function collect(node) {
      if (!node || typeof node !== 'object') return
      if (['ImportDeclaration', 'ExportNamedDeclaration', 'ExportAllDeclaration', 'ImportExpression'].includes(node.type)) {
        const request = node.source?.value
        if (typeof request === 'string' && request.startsWith('.')) {
          const base = path.join(path.dirname(file), request)
          const target = [base, base + '.js', base + '.jsx', path.join(base, 'index.js'), path.join(base, 'index.jsx')]
            .find(candidate => files.has(candidate))
          if (target) edges.push(target)
        }
      }
      Object.values(node).forEach(collect)
    }
    collect(parsed.program)
    graph.set(file, edges)
  }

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
  for (const file of files) visit(file)
})
