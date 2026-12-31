import { defineConfig } from 'vitest/config'

// Newer Node versions define their own `localStorage`, undefined unless given a
// file, which hides the one jsdom and happy-dom provide. Turn it off where it exists.
const flag = '--no-experimental-webstorage'
const execArgv = process.allowedNodeEnvironmentFlags.has(flag) ? [flag] : []

export default defineConfig({
  test: {
    environment: 'node',
    include: ['editor_src/__tests__/**/*.test.js'],
    pool: 'forks',
    poolOptions: { forks: { execArgv } },
  },
})
