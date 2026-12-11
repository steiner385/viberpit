import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import tseslint from 'typescript-eslint'
import { defineConfig, globalIgnores } from 'eslint/config'
import noRawPalette from './eslint-rules/no-raw-palette.js'

export default defineConfig([
  globalIgnores(['dist']),
  {
    files: ['**/*.{ts,tsx}'],
    extends: [
      js.configs.recommended,
      tseslint.configs.recommended,
      reactHooks.configs.flat.recommended,
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      globals: globals.browser,
    },
  },
  {
    // Token discipline covers the whole tree (row 7, 2026-09); the chart
    // allowlist is the one exemption.
    files: ['src/**/*.{ts,tsx}'],
    ignores: ['src/features/pipeline/charts/**'],
    plugins: { viberpit: { rules: { 'no-raw-palette': noRawPalette } } },
    rules: { 'viberpit/no-raw-palette': 'error' },
  },
  {
    // Every notification goes through the facade so it lands in the bell history.
    files: ['src/**/*.{ts,tsx}'],
    ignores: [
      'src/shell/notify.ts',
      'src/shell/AppToaster.tsx',
      'src/shell/notify.test.ts',
      'src/shell/AppToaster.test.tsx',
    ],
    rules: {
      'no-restricted-imports': [
        'error',
        {
          paths: [
            {
              name: 'sonner',
              message:
                "Use notify from '@/shell/notify' — see docs/superpowers/specs/2026-12-11-notification-bell-design.md",
            },
          ],
        },
      ],
    },
  },
])
