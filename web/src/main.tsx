import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { QueryClientProvider } from '@tanstack/react-query'
import './index.css'
import App from './App.tsx'
import { queryClient } from '@/api/queryClient'
import { clientLogger } from '@/obs/logger'
import { installGlobalErrorHandlers } from '@/obs/install'
import { ErrorBoundary } from '@/shell/ErrorBoundary'
import { ThemeProvider } from '@/shell/theme'
import { AppToaster } from '@/shell/AppToaster'

clientLogger.start()
installGlobalErrorHandlers()

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        {/* `App` owns the router now (`createBrowserRouter` + `RouterProvider`),
            so there is no `<BrowserRouter>` here — having both is an error.

            `AppToaster` (the app's one sonner `<Toaster>`, configured in
            `shell/AppToaster.tsx`) therefore sits OUTSIDE the router as well
            as outside `<ErrorBoundary>`. Both are deliberate. Outside the
            boundary, because a crash anywhere in the app tree must not unmount
            the one surface left to report it. Outside the router is safe
            because nothing in the pill path uses a router hook: every call
            site goes through `notify`, and the pill carries only its title
            string (and an optional action button). Rich JSX descriptions
            render in the history drawer, which sits inside the router. If a
            pill ever needs to navigate, it has to move inside the router, not
            the other way round. `AppToaster.test.tsx` pins this ordering. */}
        <ErrorBoundary>
          <App />
        </ErrorBoundary>
        <AppToaster />
      </QueryClientProvider>
    </ThemeProvider>
  </StrictMode>,
)
