import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.jsx'
import { captureFrontendException, initFrontendSentry } from './observability/sentry'

initFrontendSentry()
window.addEventListener('unhandledrejection', (event) => {
  if (event?.reason) {
    captureFrontendException(
      event.reason instanceof Error ? event.reason : new Error(String(event.reason)),
      { route: window.location?.pathname }
    )
  }
})

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
