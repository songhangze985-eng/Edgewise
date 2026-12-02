import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { parseSync } from 'vite'

export function frontendDependencies(repo = fileURLToPath(new URL('../', import.meta.url))) {
  const files = fs.readdirSync(path.join(repo, 'src'), { recursive: true })
    .filter(file => /\.jsx?$/.test(file))
    .map(file => 'src/' + file.split(path.sep).join('/'))
  const modules = new Set(files)
  const graph = new Map()

  for (const file of files.sort()) {
    const code = fs.readFileSync(path.join(repo, file), 'utf8')
    const parsed = parseSync(file, code)
    if (parsed.errors.length) throw new Error(file + ': ' + parsed.errors[0].message)
    const edges = new Set()

    function collect(node) {
      if (!node || typeof node !== 'object') return
      if (['ImportDeclaration', 'ExportNamedDeclaration', 'ExportAllDeclaration', 'ImportExpression'].includes(node.type)) {
        const request = node.source?.value
        if (typeof request === 'string' && request.startsWith('.')) {
          const base = path.posix.join(path.posix.dirname(file), request)
          const target = [base, base + '.js', base + '.jsx', base + '/index.js', base + '/index.jsx']
            .find(candidate => modules.has(candidate))
          if (target) edges.add(target)
          if (base.endsWith('.json') && !base.startsWith('../') && fs.existsSync(path.join(repo, base))) {
            edges.add(base)
            graph.set(base, [])
          }
        }
      }
      Object.values(node).forEach(collect)
    }
    collect(parsed.program)
    graph.set(file, [...edges].sort())
  }
  return graph
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  console.log(JSON.stringify(Object.fromEntries(frontendDependencies())))
}
