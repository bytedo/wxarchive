import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import './index.css';
import { App } from './App';
import { ErrorBoundary } from './components/ui/ErrorBoundary';

// 捕获未处理全局异常，确保记录到宿主 runtime.log 便于真机排查
window.addEventListener('error', event => {
  console.error('[window.error]', event.message, event.filename, event.lineno, event.error);
});
window.addEventListener('unhandledrejection', event => {
  console.error('[unhandledrejection]', event.reason);
});

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ErrorBoundary>
      <App />
    </ErrorBoundary>
  </StrictMode>,
);
