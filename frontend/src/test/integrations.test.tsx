import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createHttpClient, createMockClient } from '../api/client';
import type { Integration } from '../api/types';
import { IntegrationsPage } from '../components/IntegrationsPage/IntegrationsPage';
import { renderApp } from './fixtures';

const drive: Integration = {
  integrationId: 'gdrive',
  name: 'Google Drive',
  status: null,
  accountLabel: null,
  configured: true,
};
const accountLabel = 'alice@example.invalid';
const connected: Integration = {
  ...drive,
  status: 'ACTIVE',
  accountLabel,
};
const apiUrl = 'http://localhost:8000';
const loginUrl = 'https://accounts.google.com/o/oauth2/v2/auth?state=offline-test';

afterEach(() => vi.unstubAllGlobals());

describe('integrations', () => {
  it('opens the integrations page from the chat sidebar', () => {
    renderApp(createMockClient());
    expect(screen.getByRole('link', { name: 'Integrations' })).toHaveAttribute(
      'href',
      '/integrations',
    );
  });

  it('starts OAuth with the backend URL when the switch is turned on', async () => {
    const user = userEvent.setup();
    const authorize = vi.fn();
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(Response.json([drive]))
      .mockResolvedValueOnce(Response.json({ authorizationUrl: loginUrl }));
    vi.stubGlobal('fetch', fetch);
    render(<IntegrationsPage client={createHttpClient(apiUrl)} authorize={authorize} />);

    const toggle = await screen.findByRole('switch', { name: 'Google Drive', checked: false });
    expect(
      screen.getByText('Connecting grants permission to read and download Drive files.'),
    ).toBeInTheDocument();
    await user.click(toggle);
    expect(fetch).toHaveBeenNthCalledWith(
      2,
      `${apiUrl}/integrations/gdrive/connect`,
      expect.objectContaining({ method: 'POST', credentials: 'include' }),
    );
    expect(authorize).toHaveBeenCalledWith(loginUrl);
    expect(toggle).not.toBeChecked();
  });

  it('turns a connected account off after the server confirms deletion', async () => {
    const user = userEvent.setup();
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(Response.json([connected]))
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockResolvedValueOnce(Response.json([drive]));
    vi.stubGlobal('fetch', fetch);
    render(<IntegrationsPage client={createHttpClient(apiUrl)} />);

    const toggle = await screen.findByRole('switch', { name: 'Google Drive', checked: true });
    expect(screen.getByText(accountLabel)).toBeInTheDocument();
    expect(screen.getByText('Connected · Can read and download files')).toBeInTheDocument();
    await user.click(toggle);
    expect(fetch).toHaveBeenNthCalledWith(
      2,
      `${apiUrl}/integrations/gdrive`,
      expect.objectContaining({ method: 'DELETE' }),
    );
    await waitFor(() => expect(toggle).not.toBeChecked());
    expect(screen.queryByText(accountLabel)).not.toBeInTheDocument();
  });

  it('lets a user renew or turn off a connection that needs sign-in', async () => {
    const user = userEvent.setup();
    const authorize = vi.fn();
    const client = {
      ...createMockClient(),
      listIntegrations: async (): Promise<Integration[]> => [
        { ...connected, status: 'NEEDS_REAUTH' },
      ],
      connectIntegration: vi.fn().mockResolvedValue(loginUrl),
      disconnectIntegration: vi.fn().mockResolvedValue(undefined),
    };
    render(<IntegrationsPage client={client} authorize={authorize} />);

    const toggle = await screen.findByRole('switch', { checked: true });
    expect(toggle).toBeEnabled();
    expect(screen.getByText('Sign-in required')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Reconnect' }));
    expect(client.connectIntegration).toHaveBeenCalledWith('gdrive');
    expect(authorize).toHaveBeenCalledWith(loginUrl);
  });

  it('shows an unconfigured app and lets the user return to chats', async () => {
    const client = {
      ...createMockClient(),
      listIntegrations: async (): Promise<Integration[]> => [{ ...drive, configured: false }],
    };
    render(<IntegrationsPage client={client} oauthOutcome="denied" />);

    expect(await screen.findByRole('switch')).toBeDisabled();
    expect(screen.getByText('Setup required')).toBeInTheDocument();
    expect(screen.getByText('Google Drive sign-in was canceled.')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Back to chats' })).toHaveAttribute('href', '/');
  });
  it('lists the app tools when its row is expanded, saying which ones research uses', async () => {
    const user = userEvent.setup();
    const tools = [
      {
        name: 'search_files',
        modelName: 'gdrive_search_files',
        description: 'Search the user’s Drive files.',
        permission: 'READ',
        offered: true,
      },
      {
        name: 'create_file',
        modelName: 'gdrive_create_file',
        description: 'Create a file.',
        permission: 'WRITE',
        offered: false,
      },
    ];
    const fetch = vi
      .fn()
      .mockResolvedValueOnce(Response.json([connected]))
      .mockResolvedValueOnce(Response.json(tools));
    vi.stubGlobal('fetch', fetch);
    render(<IntegrationsPage client={createHttpClient(apiUrl)} />);

    const toggle = await screen.findByRole('button', { name: 'Tools' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(fetch).toHaveBeenCalledTimes(1); // the list loads only when asked for
    await user.click(toggle);

    expect(await screen.findByText('gdrive_search_files')).toBeInTheDocument();
    expect(fetch).toHaveBeenNthCalledWith(
      2,
      `${apiUrl}/integrations/gdrive/tools`,
      expect.anything(),
    );
    expect(screen.getByText('2 tools · 1 read-only tools used in research')).toBeInTheDocument();
    expect(screen.getByText('Read · used in research')).toBeInTheDocument();
    expect(screen.getByText('Write · not used')).toBeInTheDocument();
    expect(screen.getByText('Create a file.')).toBeInTheDocument();
  });
});
