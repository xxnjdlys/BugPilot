import { execFileSync } from 'node:child_process'
import { existsSync } from 'node:fs'
import { readFile, writeFile } from 'node:fs/promises'
import console from 'node:console'
import process from 'node:process'
import { fileURLToPath, URL } from 'node:url'
import openapiTS, { astToString } from 'openapi-typescript'
import ts from 'typescript'

const root = fileURLToPath(new URL('../../', import.meta.url))
const windows = process.platform === 'win32'
const local = `${root}.venv/${windows ? 'Scripts/python.exe' : 'bin/python'}`
const python =
  process.env.BUGPILOT_SCHEMA_PYTHON || (existsSync(local) ? local : windows ? 'python' : 'python3')
const schema = execFileSync(python, [`${root}scripts/openapi.py`], {
  cwd: root,
  encoding: 'utf8',
  maxBuffer: 8 * 1024 * 1024,
})
const output = new URL('../src/schema.d.ts', import.meta.url)
const generated = astToString(
  await openapiTS(JSON.parse(schema), {
    defaultNonNullable: false,
    transform: (node) =>
      node.format === 'binary' ? ts.factory.createTypeReferenceNode('Blob') : undefined,
  }),
)
if (process.argv.includes('--check')) {
  const existing = await readFile(output, 'utf8').catch((error) => {
    if (error.code === 'ENOENT') return null
    throw error
  })
  if (existing !== generated) {
    console.error('OpenAPI 类型已过期或缺失；请运行 npm run generate。')
    process.exitCode = 1
  }
} else {
  await writeFile(output, generated)
}
