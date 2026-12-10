import { defineConfig } from 'vitest/config'

import { workerSlotLimit } from '../scripts/vitest-worker-slots.mjs'

export default defineConfig(async () => ({
  test: {
    maxWorkers: await workerSlotLimit(),
    environment: 'node',
    // Root tests exercise real Git and subprocess fixtures; allow load headroom while
    // retaining a finite per-test bound instead of relying on Vitest's 5s default.
    testTimeout: 30_000,
    include: ['**/*.test.ts', '**/*.test.mjs'],
  },
}))
