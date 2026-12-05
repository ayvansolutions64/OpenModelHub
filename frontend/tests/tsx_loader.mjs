import fs from 'node:fs'
import { fileURLToPath, pathToFileURL } from 'node:url'
import path from 'node:path'
import ts from 'typescript'

export async function resolve(specifier, context, nextResolve) {
  if (specifier.startsWith('.') || specifier.startsWith('/')) {
    if (context.parentURL) {
      const parentDir = path.dirname(fileURLToPath(context.parentURL))
      const candidatePath = path.resolve(parentDir, specifier)

      for (const ext of ['', '.ts', '.tsx', '.js', '/index.ts', '/index.tsx']) {
        const full = candidatePath + ext
        if (fs.existsSync(full) && fs.statSync(full).isFile()) {
          return {
            url: pathToFileURL(full).href,
            shortCircuit: true,
          }
        }
      }
    }
  }
  return nextResolve(specifier, context)
}

export async function load(url, context, nextLoad) {
  if (url.endsWith('.css')) {
    return {
      format: 'module',
      shortCircuit: true,
      source: 'export default {}',
    }
  }
  if (url.endsWith('.tsx') || url.endsWith('.ts')) {
    const filePath = fileURLToPath(url)
    const source = fs.readFileSync(filePath, 'utf8')
    const transpiled = ts.transpileModule(source, {
      compilerOptions: {
        module: ts.ModuleKind.ESNext,
        target: ts.ScriptTarget.ESNext,
        jsx: ts.JsxEmit.ReactJSX,
      },
    })
    return {
      format: 'module',
      shortCircuit: true,
      source: transpiled.outputText,
    }
  }
  return nextLoad(url, context)
}
