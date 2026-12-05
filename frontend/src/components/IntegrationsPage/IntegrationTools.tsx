import type { ApiClient } from '../../api/client';
import type { IntegrationTool } from '../../api/types';
import { useAsyncResource } from '../../hooks/useAsyncResource';
import { AsyncContent } from '../AsyncContent/AsyncContent';
import styles from './IntegrationsPage.module.css';

interface IntegrationToolsProps {
  integrationId: string;
  client: ApiClient;
}

/** The tools an app's MCP server offers. Mounted only while its row is expanded, so the list
 * is fetched when the user asks for it. */
export function IntegrationTools({ integrationId, client }: IntegrationToolsProps) {
  const listTools = client.listIntegrationTools;
  const tools = useAsyncResource(
    `integration-tools:${integrationId}`,
    listTools ? () => listTools(integrationId) : undefined,
    'Tool lists are unavailable.',
  );

  return (
    <AsyncContent
      state={tools.state}
      loadingText="Loading tools…"
      emptyText="Tools appear after the first connection syncs them."
      onRetry={tools.retry}
    >
      {(entries) => (
        <>
          <p className={styles.toolSummary}>{toolSummary(entries)}</p>
          <ul className={styles.tools}>
            {entries.map((tool) => (
              <li key={tool.name} className={styles.tool}>
                <div className={styles.toolHeader}>
                  <code className={styles.toolName}>{tool.modelName}</code>
                  {/* Text, not colour alone, says whether research can use the tool. */}
                  <span className={tool.offered ? styles.badgeOffered : styles.badge}>
                    {tool.offered ? 'Read · used in research' : 'Write · not used'}
                  </span>
                </div>
                <p className={styles.toolDescription}>{tool.description}</p>
              </li>
            ))}
          </ul>
        </>
      )}
    </AsyncContent>
  );
}

function toolSummary(tools: readonly IntegrationTool[]): string {
  const offered = tools.filter((tool) => tool.offered).length;
  return `${tools.length} tools · ${offered} read-only tools used in research`;
}
