// Rebuilds the dist/ and notebook-out/ of VS Code's built-in markdown-math
// extension with KaTeX 0.18.2, using the esbuild options of VS Code 1.150.0
// (extensions/esbuild-extension-common.mts, esbuild-webview-common.mts and
// markdown-math/esbuild*.mts). @vscode/markdown-it-katex 1.1.2 asks for
// katex ^0.16; it only calls katex.renderToString, which 0.18 keeps, so
// every build resolves `katex` to the 0.18.2 package here.
//
// Usage: node build.mjs <extension dir>
import esbuild from 'esbuild'
import fs from 'node:fs'
import path from 'node:path'
import { createRequire } from 'node:module'

const require = createRequire(import.meta.url)
const here = path.dirname(new URL(import.meta.url).pathname)
const extensionDir = process.argv[2]
if (!extensionDir || !fs.existsSync(path.join(extensionDir, 'package.json'))) {
  throw new Error('usage: node build.mjs <markdown-math extension dir>')
}
const katexDir = path.dirname(require.resolve('katex/package.json'))
if (require('katex/package.json').version !== '0.18.2') {
  throw new Error('expected katex 0.18.2')
}

const common = {
  bundle: true,
  minify: true,
  treeShaking: true,
  target: ['es2024'],
  logOverride: { 'import-is-undefined': 'error' },
  alias: { katex: katexDir },
  logLevel: 'warning',
}

await esbuild.build({
  ...common,
  platform: 'node',
  format: 'cjs',
  mainFields: ['module', 'main'],
  external: ['vscode', '@vscode/internal-github'],
  entryPoints: { extension: path.join(here, 'src', 'extension.ts') },
  outdir: path.join(extensionDir, 'dist'),
})

const notebookOut = path.join(extensionDir, 'notebook-out')
await esbuild.build({
  ...common,
  platform: 'browser',
  format: 'esm',
  entryPoints: [path.join(here, 'notebook', 'katex.ts')],
  outdir: notebookOut,
})
fs.copyFileSync(path.join(katexDir, 'dist', 'katex.min.css'), path.join(notebookOut, 'katex.min.css'))
fs.rmSync(path.join(notebookOut, 'fonts'), { recursive: true, force: true })
fs.mkdirSync(path.join(notebookOut, 'fonts'))
for (const file of fs.readdirSync(path.join(katexDir, 'dist', 'fonts'))) {
  if (file.endsWith('.woff2')) {
    fs.copyFileSync(path.join(katexDir, 'dist', 'fonts', file), path.join(notebookOut, 'fonts', file))
  }
}
