import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { createApiClient } from './api/client';
import { App } from './App';
import { IntegrationsPage } from './components/IntegrationsPage/IntegrationsPage';
import './styles/tokens.css';
import './styles/global.css';

const root = document.getElementById('root');
if (!root) throw new Error('Missing #root element');

const client = createApiClient(import.meta.env.VITE_API_BASE_URL);
const showIntegrations = window.location.pathname.replace(/\/+$/, '') === '/integrations';

createRoot(root).render(
  <StrictMode>
    {showIntegrations ? (
      <IntegrationsPage
        client={client}
        oauthOutcome={new URLSearchParams(window.location.search).get('oauth')}
      />
    ) : (
      <App client={client} />
    )}
  </StrictMode>,
);
