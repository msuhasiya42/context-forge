import { useId, useState } from 'react';
import type { ApiClient } from '../../api/client';
import { describeError } from '../../api/errors';
import type { Integration } from '../../api/types';
import { useAsyncResource } from '../../hooks/useAsyncResource';
import controls from '../../styles/controls.module.css';
import { AsyncContent } from '../AsyncContent/AsyncContent';
import { Disclosure } from '../Disclosure/Disclosure';
import { IntegrationTools } from './IntegrationTools';
import styles from './IntegrationsPage.module.css';
import { ProviderIcon } from './ProviderIcon';

interface IntegrationsPageProps {
  client: ApiClient;
  authorize?: (url: string) => void;
  oauthOutcome?: string | null;
}

function navigateToProvider(url: string) {
  window.location.assign(url);
}

export function IntegrationsPage({
  client,
  authorize = navigateToProvider,
  oauthOutcome,
}: IntegrationsPageProps) {
  const integrations = useAsyncResource(
    'integrations',
    client.listIntegrations,
    'Integrations are unavailable.',
  );

  return (
    <main className={styles.page}>
      <a className={styles.back} href="/">
        Back to chats
      </a>
      <h1>Integrations</h1>
      <p className={styles.intro}>Connect your accounts so research tasks can read from them.</p>
      {oauthOutcome === 'denied' && <p role="status">Google Drive sign-in was canceled.</p>}
      {oauthOutcome === 'failed' && (
        <p role="alert" className={controls.errorBanner}>
          Google Drive could not connect. Try signing in again.
        </p>
      )}
      <AsyncContent
        state={integrations.state}
        loadingText="Loading integrations…"
        emptyText="No integrations available."
        onRetry={integrations.retry}
      >
        {(entries) => (
          <ul className={styles.list}>
            {entries.map((entry) => (
              <IntegrationRow
                key={entry.integrationId}
                entry={entry}
                client={client}
                authorize={authorize}
                onChange={integrations.retry}
                refreshing={integrations.isLoading}
              />
            ))}
          </ul>
        )}
      </AsyncContent>
    </main>
  );
}

interface IntegrationRowProps {
  entry: Integration;
  client: ApiClient;
  authorize: (url: string) => void;
  onChange: () => void;
  refreshing: boolean;
}

function IntegrationRow({ entry, client, authorize, onChange, refreshing }: IntegrationRowProps) {
  const statusId = useId();
  const [working, setWorking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const { integrationId, name, configured, status, accountLabel } = entry;
  const connected = status !== null;

  async function change(turnOn: boolean) {
    setWorking(true);
    setError(null);
    try {
      if (turnOn && client.connectIntegration) {
        authorize(await client.connectIntegration(integrationId));
      } else if (!turnOn && client.disconnectIntegration) {
        await client.disconnectIntegration(integrationId);
        onChange();
      }
    } catch (failure) {
      setError(describeError(failure));
    } finally {
      setWorking(false);
    }
  }

  return (
    <li className={styles.card} aria-busy={working || refreshing}>
      <ProviderIcon integrationId={integrationId} />
      <div className={styles.details}>
        <h2>{name}</h2>
        <p id={statusId} className={styles.status}>
          {connectionStatus(entry)}
        </p>
        {integrationId === 'gdrive' && configured && status === null && (
          <p className={styles.status}>
            Connecting grants permission to read and download Drive files.
          </p>
        )}
        {accountLabel && <p className={styles.account}>{accountLabel}</p>}
      </div>
      <div className={styles.actions}>
        {status === 'NEEDS_REAUTH' && (
          <button
            type="button"
            className={controls.button}
            onClick={() => void change(true)}
            disabled={working || refreshing || !configured || !client.connectIntegration}
          >
            Reconnect
          </button>
        )}
        <button
          type="button"
          role="switch"
          aria-label={name}
          aria-checked={connected}
          aria-describedby={statusId}
          className={styles.switch}
          onClick={() => void change(!connected)}
          disabled={
            working ||
            refreshing ||
            (connected ? !client.disconnectIntegration : !configured || !client.connectIntegration)
          }
        >
          {connected ? 'On' : 'Off'}
        </button>
      </div>
      {error && (
        <p role="alert" className={styles.error}>
          {error}
        </p>
      )}
      <div className={styles.toolsSection}>
        <Disclosure summary="Tools">
          <IntegrationTools integrationId={integrationId} client={client} />
        </Disclosure>
      </div>
    </li>
  );
}

function connectionStatus(entry: Integration): string {
  if (entry.status === 'ACTIVE') {
    return entry.integrationId === 'gdrive'
      ? 'Connected · Can read and download files'
      : 'Connected · Read-only';
  }
  if (entry.status === 'NEEDS_REAUTH') return 'Sign-in required';
  return entry.configured ? 'Disconnected' : 'Setup required';
}
