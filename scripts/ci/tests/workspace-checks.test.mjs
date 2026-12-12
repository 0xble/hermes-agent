import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdtempSync, mkdirSync, writeFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { after, test } from 'node:test'

const runner = resolve(dirname(fileURLToPath(import.meta.url)), '../../run-workspace-checks.mjs')
const fixture = mkdtempSync(join(tmpdir(), 'workspace-checks-'))
after(() => rmSync(fixture, { recursive: true, force: true }))
writeFileSync(join(fixture, 'package.json'), JSON.stringify({ private: true, workspaces: ['packages/*'] }))
writeFileSync(join(fixture, 'pnpm-workspace.yaml'), 'packages:\n  - packages/*\n')
for (const [name, code] of [['pass', 0], ['fail', 7]]) {
  const dir = join(fixture, 'packages', name)
  mkdirSync(dir, { recursive: true })
  writeFileSync(join(dir, 'package.json'), JSON.stringify({
    name, version: '1.0.0', scripts: { check: 'node check.mjs' },
  }))
  writeFileSync(join(dir, 'check.mjs'), `console.log('executed-${name}'); process.exitCode = ${code}`)
}
const pnpm = process.platform === 'win32' ? 'pnpm.exe' : 'pnpm'
const install = spawnSync(pnpm, ['install', '--offline', '--ignore-scripts'], {
  cwd: fixture, encoding: 'utf8', env: { ...process.env, CI: 'false' },
})
assert.equal(install.status, 0, install.stdout + install.stderr)
function run(...args) {
  return spawnSync(process.execPath, [runner, ...args], { cwd: fixture, encoding: 'utf8' })
}
for (const args of [
  ['--concurrency', 'banana'], ['--concurrency'], ['--concurrency', 'Infinity'],
  ['--concurrency', '0'], ['--concurrency', '-1'], ['--concurrency', '1.5'],
  ['--skip'], ['--skip='], ['--unknown'], ['--concurrency', '2', '--concurrency', '3'],
]) {
  test(`rejects malformed arguments: ${args.join(' ')}`, () => {
    const result = run(...args)
    assert.notEqual(result.status, 0)
    assert.match(result.stderr, /argument|concurrency|skip/i)
    assert.doesNotMatch(result.stdout, /all .* checks passed|executed-/)
  })
}
test('runs every selected unit and aggregates failure', () => {
  const result = run('--concurrency', '1')
  assert.equal(result.status, 1)
  assert.match(result.stdout, /executed-pass/)
  assert.match(result.stdout, /executed-fail/)
  assert.match(result.stderr, /1 of 2 checks failed/)
})
test('explicit nonrelease selection can pass', () => {
  const result = run('--skip', 'packages/fail', '--concurrency', '2')
  assert.equal(result.status, 0, result.stderr)
  assert.match(result.stdout, /all 1 checks passed/)
})
test('filters before assigning units to shards', () => {
  const result = run('--skip', 'packages/fail', '--shard=1/1', '--list')
  assert.equal(result.status, 0, result.stderr)
  assert.match(result.stdout, /packages\/pass :: check/)
  assert.doesNotMatch(result.stdout, /packages\/fail :: check/)
})

test('defaults to a bounded per-job budget and honors explicit concurrency', () => {
  const budgetFixture = mkdtempSync(join(tmpdir(), 'workspace-budget-'))
  try {
    writeFileSync(join(budgetFixture, 'package.json'), JSON.stringify({ private: true, workspaces: ['packages/*'] }))
    writeFileSync(join(budgetFixture, 'pnpm-workspace.yaml'), 'packages:\n  - packages/*\n')
    for (let index = 0; index < 6; index++) {
      const dir = join(budgetFixture, 'packages', `unit-${index}`)
      mkdirSync(dir, { recursive: true })
      writeFileSync(join(dir, 'package.json'), JSON.stringify({
        name: `unit-${index}`, version: '1.0.0', scripts: { check: `node -e "console.log('executed-${index}')"` },
      }))
    }
    const setup = spawnSync(pnpm, ['install', '--offline', '--ignore-scripts'], {
      cwd: budgetFixture, encoding: 'utf8', env: { ...process.env, CI: 'false' },
    })
    assert.equal(setup.status, 0, setup.stdout + setup.stderr)
    for (const [workers, args, expected] of [
      [undefined, [], 4], ['2', [], 2], ['1', ['--concurrency', '3'], 3],
    ]) {
      const env = { ...process.env }
      delete env.HERMES_TEST_WORKERS
      if (workers !== undefined) env.HERMES_TEST_WORKERS = workers
      const result = spawnSync(process.execPath, [runner, ...args], { cwd: budgetFixture, env, encoding: 'utf8' })
      assert.equal(result.status, 0, result.stdout + result.stderr)
      assert.match(result.stdout, new RegExp(`up to ${expected} at a time`))
      assert.match(result.stdout, /all 6 checks passed/)
    }
    for (const budget of ['0', 'banana', '1.5', 'Infinity']) {
      const result = spawnSync(process.execPath, [runner], {
        cwd: budgetFixture, env: { ...process.env, HERMES_TEST_WORKERS: budget }, encoding: 'utf8',
      })
      assert.notEqual(result.status, 0)
      assert.match(result.stderr, /HERMES_TEST_WORKERS requires a positive integer/)
      assert.doesNotMatch(result.stdout, /executed-/)
    }
  } finally {
    rmSync(budgetFixture, { recursive: true, force: true })
  }
})

test('unmatched or all-unit skips cannot report success', () => {
  assert.equal(run('--skip', 'missing').status, 1)
  assert.equal(run('--skip', 'packages/').status, 1)
})

test('drops vitest history before checks while retaining installed packages and Vite transforms', () => {
  const root = mkdtempSync(join(tmpdir(), 'workspace-history-'))
  try {
    writeFileSync(join(root, 'package.json'), JSON.stringify({ private: true }))
    writeFileSync(join(root, 'pnpm-workspace.yaml'), 'packages:\n  - packages/*\n')
    const unit = join(root, 'packages', 'probe')
    mkdirSync(unit, { recursive: true })
    writeFileSync(join(unit, 'package.json'), JSON.stringify({
      name: 'probe', version: '1.0.0', scripts: { check: 'node check.mjs' },
    }))
    const setup = spawnSync(pnpm, ['install', '--offline', '--ignore-scripts'], {
      cwd: root, encoding: 'utf8', env: { ...process.env, CI: 'false' },
    })
    assert.equal(setup.status, 0, setup.stdout + setup.stderr)
    for (const base of [root, unit]) {
      for (const rel of ['.vite/vitest/results.json', '.vite/deps/_metadata.json', 'left-pad/package.json']) {
        const file = join(base, 'node_modules', rel)
        mkdirSync(dirname(file), { recursive: true })
        writeFileSync(file, '{}')
      }
    }
    writeFileSync(join(unit, 'check.mjs'), `
      import assert from 'node:assert/strict'
      import { existsSync } from 'node:fs'
      import { join } from 'node:path'
      for (const base of [process.cwd(), '../..']) {
        assert.equal(existsSync(join(base, 'node_modules/.vite/vitest')), false)
        assert.ok(existsSync(join(base, 'node_modules/.vite/deps/_metadata.json')))
        assert.ok(existsSync(join(base, 'node_modules/left-pad/package.json')))
      }
      console.log('history cleared before check')
    `)
    const result = spawnSync(process.execPath, [runner], { cwd: root, encoding: 'utf8' })
    assert.equal(result.status, 0, result.stdout + result.stderr)
    assert.match(result.stdout, /history cleared before check/)
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})
