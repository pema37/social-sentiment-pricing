// frontend/components/features/embedded/__tests__/EmbeddedAccountLink.test.tsx
//
// Linking a shop to an account inside the Shopify admin (R10-D2, design R9 4.4.2), through the
// embedded gate: sign in (or create an account, then sign in) in the frame with no cookie; the
// preview and the armed confirmation; the claim with the LINKING TOKEN by the per-request bearer;
// then the exchange again (the session's retry). The linking token and the sign-in's refresh token
// never reach the bearer slot or the token module, and are dropped on success, cancel and failure.
// Also the claim banner of a ready app (the app's own session, no sign-in), where the keyboard
// focus goes when a step takes away the control the merchant used, and what a call that the server
// never answers ends in (2026-12-23: it had no time limit, and the card shows no button meanwhile).
//
// The real API client, token module and embedded session module run in embedded mode; only the
// global fetch is replaced, so every request is seen with its headers and credentials. The token
// module's setters are wrapped to record any call. setTimeout is faked (moving with real time) for
// the confirmation's one-second arming; document.hasFocus() and visibilityState are stand-ins.

import { describe, it, expect, vi, beforeAll, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { EmbeddedSession, EmbeddedSessionStatus } from '@/lib/hooks/use-embedded-session';
import { SIGN_IN_CALL_TIMEOUT_MS, embeddedSessionMessage, retryActionOf } from '@/lib/domain/embedded-session';
import { clearEmbeddedBearer, getEmbeddedBearer, registerEmbeddedRenewer, renewEmbeddedSession, setSessionMode } from '@/lib/auth/embedded-session';
import * as token from '@/lib/auth/token';
import { PASSWORD_MAX_LENGTH, RESET_MESSAGES } from '@/lib/domain/password-reset';
import { EmbeddedGate, EmbeddedSessionBanner } from '../EmbeddedGate';
import {
  ACCOUNT_LINK_STEP_TEXTS,
  ACCOUNT_LINK_TEXTS,
  CLAIM_BANNER_TEXT,
  CLAIM_PAGE_WARNING,
  CLAIM_REVIEW_TEXTS,
  RECONNECT_BANNER_TEXT,
  SHARED_ACCOUNT_WARNING,
} from '../gate-content';

vi.mock('@/lib/auth/token', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/auth/token')>();
  return {
    ...actual,
    setToken: vi.fn(actual.setToken),
    setTokens: vi.fn(actual.setTokens),
    setRefreshToken: vi.fn(actual.setRefreshToken),
  };
});

const API = 'https://api.example.test';
const LOGIN = `${API}/api/v1/auth/login`;
const REGISTER = `${API}/api/v1/auth/register`;
const ME = `${API}/api/v1/auth/me`;
const CLAIM_ID = '3f2b8c1e-5d4a-4b6f-9e21-7a8c9d0e1f23';
const NEW_CLAIM_ID = '9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d';
const CLAIM = `${API}/api/v1/integrations/${CLAIM_ID}/claim`;
const SHOP = 'cool-store.myshopify.com';
const EMAIL = 'merchant@example.test';
const PASSWORD = 'correct horse battery';
const PREVIEW = { integration_id: CLAIM_ID, platform: 'shopify', shop_domain: SHOP, account_email: EMAIL };
const ACCOUNT = { id: 'u-1', email: EMAIL, full_name: 'Mer Chant', role: 'USER', is_active: true };
const LINKING = 'linking-jwt';
const LINKING_REFRESH = 'linking-refresh-token';
const ARM_DELAY_MS = 1000;

type Answer = (init: RequestInit) => Response | Promise<Response>;

const fetchMock = vi.fn<typeof fetch>();
let routes: Map<string, Answer>;
const retry = vi.fn();
const refresh = vi.fn<(onAnswered?: () => void) => void>();
const connectStore = vi.fn();

function jsonAnswer(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

function answer(method: string, url: string, respond: Answer) {
  routes.set(`${method} ${url}`, respond);
}

function requests(): string[] {
  return fetchMock.mock.calls.map(([input, init]) => `${init?.method ?? 'GET'} ${String(input)}`);
}

function requestTo(method: string, url: string): RequestInit {
  const call = fetchMock.mock.calls.find(([input, init]) => String(input) === url && (init?.method ?? 'GET') === method);
  if (!call) throw new Error(`no ${method} ${url}`);
  return call[1] ?? {};
}

function authorizationOf(init: RequestInit): string | undefined {
  return (init.headers as Record<string, string> | undefined)?.Authorization;
}

function sessionOf(status: EmbeddedSessionStatus, extra: Partial<EmbeddedSession> = {}): EmbeddedSession {
  return {
    status,
    shop: SHOP,
    session: null,
    claimIntegrationId: status === 'needs_account' ? CLAIM_ID : null,
    install: { phase: 'idle', failure: null },
    relinked: false,
    message: embeddedSessionMessage(status),
    retryAction: retryActionOf(status),
    banner: null,
    retry,
    refresh,
    connectStore,
    ...extra,
  };
}

function renderGate(session: EmbeddedSession = sessionOf('needs_account')) {
  return render(
    <EmbeddedGate session={session}>
      <p>the app</p>
    </EmbeddedGate>
  );
}

/** Nothing outside the component ever held a linking token or a refresh token. */
function expectNoTokenStored() {
  expect(token.setToken).not.toHaveBeenCalled();
  expect(token.setTokens).not.toHaveBeenCalled();
  expect(token.setRefreshToken).not.toHaveBeenCalled();
  expect(token.getBearerToken()).toBeNull();
  expect(getEmbeddedBearer()).toBeNull();
}

function fill(label: string, value: string) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

async function signIn(email = EMAIL, password = PASSWORD) {
  fill('Email Address', email);
  fill('Password', password);
  fireEvent.click(screen.getByRole('button', { name: 'Sign in' }));
}

/** The route answers nothing until the test does it with the returned function. */
function stall(method: string, url: string): (response: Response) => Promise<void> {
  let give: (response: Response) => void = () => {};
  const answered = new Promise<Response>((resolve) => {
    give = resolve;
  });
  answer(method, url, () => answered);
  return async (response) => {
    await act(async () => {
      give(response);
      await new Promise((resolve) => setTimeout(resolve, 30));
    });
  };
}

/** Half of the time limit twice. Between the halves the card still waits (the clock runs too, so not one second before). */
async function waitUntilTheLimit(stillWaiting: () => void) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(SIGN_IN_CALL_TIMEOUT_MS / 2);
  });
  stillWaiting();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(SIGN_IN_CALL_TIMEOUT_MS / 2);
  });
}

/** The confirmation's button once the confirmation was shown for a second and the pointer moved. */
async function armedLinkButton(): Promise<HTMLButtonElement> {
  const button = (await screen.findByRole('button', { name: /connect store/i })) as HTMLButtonElement;
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
  expect(button.disabled).toBe(true);
  act(() => {
    vi.advanceTimersByTime(ARM_DELAY_MS);
  });
  fireEvent.pointerMove(button, { pointerType: 'mouse' });
  expect(button.disabled).toBe(false);
  return button;
}

beforeAll(() => {
  setSessionMode('embedded');
});

beforeEach(() => {
  routes = new Map();
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (input, init) => {
    const respond = routes.get(`${init?.method ?? 'GET'} ${String(input)}`);
    if (!respond) return jsonAnswer(599, { detail: `unexpected request ${String(input)}` });
    return respond(init ?? {});
  });
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'], shouldAdvanceTime: true });
  vi.spyOn(document, 'hasFocus').mockImplementation(() => true);
  vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => 'visible');
  retry.mockReset();
  refresh.mockReset();
  connectStore.mockReset();
  vi.mocked(token.setToken).mockClear();
  vi.mocked(token.setTokens).mockClear();
  vi.mocked(token.setRefreshToken).mockClear();
  clearEmbeddedBearer();

  answer('POST', LOGIN, () => jsonAnswer(200, { access_token: LINKING, refresh_token: LINKING_REFRESH, token_type: 'bearer' }));
  answer('GET', ME, () => jsonAnswer(200, ACCOUNT));
  answer('GET', CLAIM, () => jsonAnswer(200, PREVIEW));
  answer('POST', CLAIM, () => jsonAnswer(200, { ok: true, integration_id: CLAIM_ID, status: 'active' }));
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe('needs_account: sign in, confirm, claim with the linking token, exchange again', () => {
  it('links the store and runs the exchange again, with no cookie and nothing stored', async () => {
    renderGate();
    expect(screen.queryByText('the app')).toBeNull();
    expect(screen.getByText(SHOP)).toBeTruthy();

    await signIn();

    // The preview, as the server named it, with both warnings.
    expect(await screen.findByText(EMAIL)).toBeTruthy();
    expect(screen.getAllByText(SHOP).length).toBeGreaterThan(0);
    expect(screen.getByText(SHARED_ACCOUNT_WARNING)).toBeTruthy();
    expect(screen.getByText(CLAIM_PAGE_WARNING)).toBeTruthy();
    expectNoTokenStored();

    fireEvent.click(await armedLinkButton());

    await waitFor(() => expect(retry).toHaveBeenCalledTimes(1));
    expect(requests()).toEqual([`POST ${LOGIN}`, `GET ${ME}`, `GET ${CLAIM}`, `POST ${CLAIM}`]);

    const login = requestTo('POST', LOGIN);
    expect(login.credentials).toBe('omit');
    expect(authorizationOf(login)).toBeUndefined();
    expect(JSON.parse(String(login.body))).toEqual({ email: EMAIL, password: PASSWORD });

    for (const init of [requestTo('GET', ME), requestTo('GET', CLAIM), requestTo('POST', CLAIM)]) {
      expect(init.credentials).toBe('omit');
      expect(authorizationOf(init)).toBe(`Bearer ${LINKING}`);
    }
    // The refresh token of the sign-in went nowhere.
    expect(fetchMock.mock.calls.some(([, init]) => JSON.stringify(init ?? {}).includes(LINKING_REFRESH))).toBe(false);
    expectNoTokenStored();
  });

  it('the card says what each step asks for', async () => {
    const signInText = embeddedSessionMessage('needs_account') ?? '';
    const hold: { claim: () => void; preview: () => void } = { claim: () => {}, preview: () => {} };
    answer('GET', CLAIM, async () => {
      await new Promise<void>((resolve) => (hold.preview = resolve));
      return jsonAnswer(200, PREVIEW);
    });
    answer('POST', CLAIM, async () => {
      await new Promise<void>((resolve) => (hold.claim = resolve));
      return jsonAnswer(500, { detail: 'boom' });
    });
    renderGate();
    expect(screen.getByText(signInText)).toBeTruthy();
    await signIn();
    expect(screen.getByText(signInText)).toBeTruthy(); // signing in

    expect(await screen.findByText(ACCOUNT_LINK_STEP_TEXTS.reading)).toBeTruthy();
    expect(screen.queryByText(signInText)).toBeNull();
    await waitFor(() => expect(requests()).toContain(`GET ${CLAIM}`));
    hold.preview();

    expect(await screen.findByText('Check the store and the account, then confirm.')).toBeTruthy();
    expect(screen.queryByText(signInText)).toBeNull();
    fireEvent.click(await armedLinkButton());
    expect(screen.getByText(ACCOUNT_LINK_STEP_TEXTS.claiming)).toBeTruthy();
    expect(screen.queryByText(ACCOUNT_LINK_STEP_TEXTS.confirm)).toBeNull();

    await waitFor(() => expect(requests()).toContain(`POST ${CLAIM}`));
    hold.claim();
    await screen.findByText(ACCOUNT_LINK_TEXTS.claimFailed);
    expect(screen.getByText(signInText)).toBeTruthy(); // the form again
  });

  it('keeps the link button disabled until the confirmation was in front of the merchant for a second', async () => {
    renderGate();
    await signIn();
    const button = (await screen.findByRole('button', { name: /connect store/i })) as HTMLButtonElement;

    fireEvent.click(button);

    expect(button.disabled).toBe(true);
    expect(requests()).toEqual([`POST ${LOGIN}`, `GET ${ME}`, `GET ${CLAIM}`]);
  });

  it('Cancel drops the linking token: back to the sign-in form with a message, nothing claimed', async () => {
    renderGate();
    await signIn();
    await screen.findByText(EMAIL);

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(await screen.findByText(ACCOUNT_LINK_TEXTS.cancelled)).toBeTruthy();
    expect(screen.getByRole('form', { name: 'Sign in to ActualPrice' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /connect store/i })).toBeNull();
    expect(requests()).toEqual([`POST ${LOGIN}`, `GET ${ME}`, `GET ${CLAIM}`]);
    expect(retry).not.toHaveBeenCalled();
    expectNoTokenStored();

    // A new link needs a new sign-in: the next preview goes with the next sign-in's token.
    answer('POST', LOGIN, () => jsonAnswer(200, { access_token: 'linking-jwt-2', token_type: 'bearer' }));
    await signIn();
    await screen.findByText(EMAIL);
    const previews = fetchMock.mock.calls.filter(([input, init]) => String(input) === CLAIM && init?.method === 'GET');
    expect(previews.map(([, init]) => authorizationOf(init ?? {}))).toEqual([`Bearer ${LINKING}`, 'Bearer linking-jwt-2']);
  });

  it('a refused sign-in shows a fixed text and keeps the e-mail; no claim call', async () => {
    answer('POST', LOGIN, () => jsonAnswer(401, { detail: 'Incorrect email or password' }));
    renderGate();

    await signIn();

    expect(await screen.findByText(ACCOUNT_LINK_TEXTS.signInRefused)).toBeTruthy();
    expect((screen.getByLabelText('Email Address') as HTMLInputElement).value).toBe(EMAIL);
    expect((screen.getByLabelText('Password') as HTMLInputElement).value).toBe('');
    expect(requests()).toEqual([`POST ${LOGIN}`]);
    expect(retry).not.toHaveBeenCalled();
    expectNoTokenStored();
  });

  it.each([
    [403, ACCOUNT_LINK_TEXTS.accountInactive],
    [
      429,
      'Too many attempts. Try again in a few minutes, or reset your password and open the emailed link on this device.',
    ],
    [500, ACCOUNT_LINK_TEXTS.signInFailed],
  ])('a sign-in answered %s shows its fixed text', async (status, text) => {
    answer('POST', LOGIN, () => jsonAnswer(status, { detail: 'server words' }));
    renderGate();

    await signIn();

    expect(await screen.findByText(text)).toBeTruthy();
    expect(screen.queryByText('server words')).toBeNull();
  });

  it("an administrator's account is refused before anything is linked", async () => {
    answer('GET', ME, () => jsonAnswer(200, { ...ACCOUNT, role: 'ADMIN' }));
    renderGate();

    await signIn();

    expect(await screen.findByText(ACCOUNT_LINK_TEXTS.adminAccount)).toBeTruthy();
    expect(screen.getByRole('form', { name: 'Sign in to ActualPrice' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /connect store/i })).toBeNull();
    expect(requests()).not.toContain(`POST ${CLAIM}`);
    expect(retry).not.toHaveBeenCalled();
    expectNoTokenStored();

    // Another account can be used at once.
    answer('GET', ME, () => jsonAnswer(200, ACCOUNT));
    await signIn();
    expect(await screen.findByRole('button', { name: /connect store/i })).toBeTruthy();
    expect(screen.queryByText(ACCOUNT_LINK_TEXTS.adminAccount)).toBeNull();
  });

  it.each([
    ['the preview', CLAIM],
    ['the account', ME],
  ])('when %s cannot be read, the token is dropped and the merchant is asked to sign in again', async (_what, url) => {
    answer('GET', url, () => jsonAnswer(500, { detail: 'boom' }));
    renderGate();

    await signIn();

    expect(await screen.findByText(ACCOUNT_LINK_TEXTS.previewFailed)).toBeTruthy();
    expect(screen.getByRole('form', { name: 'Sign in to ActualPrice' })).toBeTruthy();
    expect(retry).not.toHaveBeenCalled();
    expectNoTokenStored();
  });

  it('a failed claim drops the token, asks to sign in again, and does not run the exchange', async () => {
    answer('POST', CLAIM, () => jsonAnswer(500, { detail: 'boom' }));
    renderGate();
    await signIn();
    await screen.findByText(EMAIL);

    fireEvent.click(await armedLinkButton());

    expect(await screen.findByText(ACCOUNT_LINK_TEXTS.claimFailed)).toBeTruthy();
    expect(screen.getByRole('form', { name: 'Sign in to ActualPrice' })).toBeTruthy();
    expect((screen.getByLabelText('Email Address') as HTMLInputElement).value).toBe(EMAIL);
    expect(retry).not.toHaveBeenCalled();
    expectNoTokenStored();
  });

  it.each(['GET', 'POST'])(
    'a 404 on the %s claim (the integration is gone) runs the exchange again and says why on the next card',
    async (method) => {
      answer(method, CLAIM, () => jsonAnswer(404, { detail: 'Not found' }));
      const view = renderGate();
      await signIn();
      if (method === 'POST') {
        await screen.findByText(EMAIL);
        fireEvent.click(await armedLinkButton());
      }

      await waitFor(() => expect(retry).toHaveBeenCalledTimes(1));
      expectNoTokenStored();

      // The exchange ran again: connecting, then the integration to claim now.
      view.rerender(
        <EmbeddedGate session={sessionOf('connecting')}>
          <p>the app</p>
        </EmbeddedGate>
      );
      view.rerender(
        <EmbeddedGate session={sessionOf('needs_account', { claimIntegrationId: NEW_CLAIM_ID })}>
          <p>the app</p>
        </EmbeddedGate>
      );
      expect(screen.getByText(ACCOUNT_LINK_TEXTS.claimGone)).toBeTruthy();
      expect(screen.getByRole('form', { name: 'Sign in to ActualPrice' })).toBeTruthy();
    }
  );

  it('"Forgot password?" opens the standalone page in a tab of its own', () => {
    renderGate();
    const link = screen.getByRole('link', { name: 'Forgot password?' });
    expect(link.getAttribute('href')).toBe('/forgot-password');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(link.getAttribute('rel')).toContain('noopener');
  });

  it('unmounting during the sign-in leaves nothing behind: no preview request, no exchange', async () => {
    let release: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
      release = resolve;
    });
    answer('POST', LOGIN, async () => {
      await answered;
      return jsonAnswer(200, { access_token: LINKING, refresh_token: LINKING_REFRESH, token_type: 'bearer' });
    });
    const view = renderGate();
    await signIn();

    view.unmount();
    expect(vi.getTimerCount()).toBe(0); // the call's time limit included
    release();
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 30));
    });

    expect(requests()).toEqual([`POST ${LOGIN}`]);
    expect(retry).not.toHaveBeenCalled();
    expectNoTokenStored();
  });
});

describe('needs_account: a call that is never answered ends after 30 seconds', () => {
  const signInForm = () => screen.queryByRole('form', { name: 'Sign in to ActualPrice' });
  const noForm = () => expect(signInForm()).toBeNull();

  it.each([
    ['the sign-in', 'POST', LOGIN, ACCOUNT_LINK_TEXTS.signInFailed, { access_token: LINKING }],
    ['the read of the account', 'GET', ME, ACCOUNT_LINK_TEXTS.previewFailed, ACCOUNT],
    ['the read of the connection', 'GET', CLAIM, ACCOUNT_LINK_TEXTS.previewFailed, PREVIEW],
  ])('%s: the form comes back, and a late answer is not used', async (_what, method, url, text, late) => {
    const answerNow = stall(method, url);
    renderGate();
    await signIn();
    await waitFor(() => expect(requests()).toContain(`${method} ${url}`));

    await waitUntilTheLimit(noForm);

    expect(screen.getByText(text)).toBeTruthy();
    expect((screen.getByLabelText('Email Address') as HTMLInputElement).value).toBe(EMAIL);
    const before = requests();
    await answerNow(jsonAnswer(200, late));
    expect(requests()).toEqual(before);
    expect(signInForm()).toBeTruthy();
    expect(screen.queryByRole('button', { name: /connect store/i })).toBeNull();
    expectNoTokenStored();
  });

  it('the claim: sign in again, and no exchange yet', async () => {
    const answerNow = stall('POST', CLAIM);
    renderGate();
    await signIn();
    fireEvent.click(await armedLinkButton());
    await waitFor(() => expect(requests()).toContain(`POST ${CLAIM}`));

    await waitUntilTheLimit(noForm);

    expect(screen.getByText(ACCOUNT_LINK_TEXTS.claimFailed)).toBeTruthy();
    expect(signInForm()).toBeTruthy();
    // It was made after all: signing in again finds the connection gone (404), which runs the exchange.
    await answerNow(jsonAnswer(200, { ok: true, integration_id: CLAIM_ID, status: 'active' }));
    expect(retry).not.toHaveBeenCalled();
    answer('GET', CLAIM, () => jsonAnswer(404, { detail: 'Integration not found' }));
    await signIn();
    await waitFor(() => expect(retry).toHaveBeenCalledTimes(1));
  });
});

describe('needs_account: create an account, then sign in', () => {
  function openRegister() {
    fireEvent.click(screen.getByRole('button', { name: 'Create an account' }));
  }

  function fillRegister(password = PASSWORD, confirm = PASSWORD) {
    fill('Full Name', 'Mer Chant');
    fill('Email Address', EMAIL);
    fill('Password', password);
    fill('Confirm Password', confirm);
    fireEvent.click(screen.getByRole('button', { name: 'Create account' }));
  }

  it('registers (201, no token), signs in with the same e-mail and password, then shows the preview', async () => {
    answer('POST', REGISTER, () => jsonAnswer(201, { id: 'u-1', email: EMAIL }));
    renderGate();
    openRegister();

    fillRegister();

    expect(await screen.findByText(EMAIL)).toBeTruthy();
    expect(requests()).toEqual([`POST ${REGISTER}`, `POST ${LOGIN}`, `GET ${ME}`, `GET ${CLAIM}`]);
    const register = requestTo('POST', REGISTER);
    expect(register.credentials).toBe('omit');
    expect(JSON.parse(String(register.body))).toEqual({ email: EMAIL, password: PASSWORD, full_name: 'Mer Chant' });
    expect(authorizationOf(requestTo('GET', CLAIM))).toBe(`Bearer ${LINKING}`);
    expectNoTokenStored();
  });

  it('a sign-up that is never answered ends after 30 seconds: the form again, filled in', async () => {
    const answerNow = stall('POST', REGISTER);
    renderGate();
    openRegister();
    fillRegister();
    const signUpForm = () => screen.queryByRole('form', { name: 'Create an ActualPrice account' });

    await waitUntilTheLimit(() => expect(signUpForm()).toBeNull());

    expect(screen.getByText(ACCOUNT_LINK_TEXTS.registerFailed)).toBeTruthy();
    expect(signUpForm()).toBeTruthy();
    expect((screen.getByLabelText('Email Address') as HTMLInputElement).value).toBe(EMAIL);
    await answerNow(jsonAnswer(201, { id: 'u-1', email: EMAIL }));
    expect(requests()).toEqual([`POST ${REGISTER}`]); // no sign-in behind the merchant's back
  });

  it('when the sign-in after the sign-up fails, shows the sign-in form with the e-mail filled in', async () => {
    answer('POST', REGISTER, () => jsonAnswer(201, { id: 'u-1', email: EMAIL }));
    answer('POST', LOGIN, () => jsonAnswer(500, { detail: 'boom' }));
    renderGate();
    openRegister();

    fillRegister();

    expect(await screen.findByText(ACCOUNT_LINK_TEXTS.registeredSignIn)).toBeTruthy();
    expect(screen.getByRole('form', { name: 'Sign in to ActualPrice' })).toBeTruthy();
    expect((screen.getByLabelText('Email Address') as HTMLInputElement).value).toBe(EMAIL);
  });

  it.each([
    ['too short', 'short', 'short', RESET_MESSAGES.passwordTooShort],
    ['too long', 'x'.repeat(PASSWORD_MAX_LENGTH + 1), 'x'.repeat(PASSWORD_MAX_LENGTH + 1), RESET_MESSAGES.passwordTooLong],
    ['not the same twice', PASSWORD, `${PASSWORD}!`, RESET_MESSAGES.passwordsDiffer],
  ])('checks the password before sending anything: %s', async (_name, password, confirm, text) => {
    renderGate();
    openRegister();

    fillRegister(password, confirm);

    expect(await screen.findByText(text)).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('an e-mail that is taken keeps the sign-up form with a fixed text', async () => {
    answer('POST', REGISTER, () => jsonAnswer(400, { detail: 'User already exists' }));
    renderGate();
    openRegister();

    fillRegister();

    expect(await screen.findByText(ACCOUNT_LINK_TEXTS.emailTaken)).toBeTruthy();
    expect(screen.getByRole('form', { name: 'Create an ActualPrice account' })).toBeTruthy();
    expect(requests()).toEqual([`POST ${REGISTER}`]);

    // "Sign in instead.": the sign-in form opens with that e-mail.
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(screen.getByRole('form', { name: 'Sign in to ActualPrice' })).toBeTruthy();
    expect((screen.getByLabelText('Email Address') as HTMLInputElement).value).toBe(EMAIL);
  });

  it.each([
    [429, ACCOUNT_LINK_TEXTS.tooManyAttempts],
    [422, ACCOUNT_LINK_TEXTS.registerInvalid],
    [500, ACCOUNT_LINK_TEXTS.registerFailed],
  ])('a sign-up answered %s keeps the name and the e-mail; only the passwords are empty', async (status, text) => {
    answer('POST', REGISTER, () => jsonAnswer(status, { detail: 'server words' }));
    renderGate();
    openRegister();

    fillRegister();

    expect(await screen.findByText(text)).toBeTruthy();
    const valueOf = (label: string) => (screen.getByLabelText(label) as HTMLInputElement).value;
    expect(valueOf('Full Name')).toBe('Mer Chant');
    expect(valueOf('Email Address')).toBe(EMAIL);
    expect(valueOf('Password')).toBe('');
    expect(valueOf('Confirm Password')).toBe('');
    expect(requests()).toEqual([`POST ${REGISTER}`]);
  });

  it('a sign-up with a password that too many people use says so, in a fixed text', async () => {
    const problem = { type: 'common_password', loc: ['body', 'password'], msg: 'server words' };
    answer('POST', REGISTER, () => jsonAnswer(422, { detail: [problem] }));
    renderGate();
    openRegister();

    fillRegister();

    expect(await screen.findByText(ACCOUNT_LINK_TEXTS.passwordTooCommon)).toBeTruthy();
    expect(screen.queryByText('server words')).toBeNull();
    expect((screen.getByLabelText('Email Address') as HTMLInputElement).value).toBe(EMAIL);
  });

  it('a sign-up with that password and a wrong e-mail address names both fields', async () => {
    const problems = [
      { type: 'value_error', loc: ['body', 'email'], msg: 'server words' },
      { type: 'common_password', loc: ['body', 'password'], msg: 'server words' },
    ];
    answer('POST', REGISTER, () => jsonAnswer(422, { detail: problems }));
    renderGate();
    openRegister();

    fillRegister();

    expect(await screen.findByText(ACCOUNT_LINK_TEXTS.registerInvalid)).toBeTruthy();
  });
});

describe('the claim banner of a ready app (its own session, no sign-in)', () => {
  const READY = (needsReconnect = false, extra: Partial<EmbeddedSession> = {}): EmbeddedSession =>
    sessionOf('ready', {
      banner: 'claim',
      session: {
        shop: SHOP,
        integrationId: '0b9f3c1e-5d2a-4f6b-9c8d-7e6f5a4b3c2d',
        integrationStatus: needsReconnect ? 'error' : 'active',
        needsReconnect,
        claimIntegrationId: CLAIM_ID,
      },
      ...extra,
    });

  beforeEach(async () => {
    const unregister = registerEmbeddedRenewer(async () => ({ outcome: 'renewed', accessToken: 'app-jwt', expiresIn: 300 }));
    await renewEmbeddedSession();
    unregister();
  });

  it('reviews and claims with the app JWT, then runs the exchange again keeping the app', async () => {
    render(<EmbeddedSessionBanner session={READY()} />);
    expect(screen.getByText(CLAIM_BANNER_TEXT)).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Review' }));
    expect(await screen.findByText(EMAIL)).toBeTruthy();
    expect(screen.getByText(SHARED_ACCOUNT_WARNING)).toBeTruthy();
    fireEvent.click(await armedLinkButton());

    await waitFor(() => expect(refresh).toHaveBeenCalledTimes(1));
    expect(requests()).toEqual([`GET ${CLAIM}`, `POST ${CLAIM}`]);
    expect(authorizationOf(requestTo('GET', CLAIM))).toBe('Bearer app-jwt');
    expect(authorizationOf(requestTo('POST', CLAIM))).toBe('Bearer app-jwt');
    expect(retry).not.toHaveBeenCalled();
  });

  describe('after the claim, until the exchange has answered', () => {
    /** Reviews and claims from the banner; the exchange has not answered yet. */
    async function claimed(session: EmbeddedSession = READY()) {
      const view = render(<EmbeddedSessionBanner session={session} />);
      fireEvent.click(screen.getByRole('button', { name: 'Review' }));
      const link = await armedLinkButton();
      link.focus();
      fireEvent.click(link);
      await screen.findByText(CLAIM_REVIEW_TEXTS.linked);
      return view;
    }

    /** The exchange that the n-th refresh asked for is over. */
    function exchangeIsOver(n: number) {
      act(() => refresh.mock.calls[n][0]?.());
    }

    it('says that the store is linked, with nothing to press; the answer takes the banner away', async () => {
      const view = await claimed(READY(true));

      expect(CLAIM_REVIEW_TEXTS.linked).toBe('Store linked. Updating...');
      expect(screen.getByRole('status').textContent).toBe(CLAIM_REVIEW_TEXTS.linked);
      expect(document.activeElement).toBe(screen.getByRole('status'));
      expect(screen.queryByRole('button')).toBeNull();
      expect(screen.queryByText(CLAIM_BANNER_TEXT)).toBeNull();

      const ready = READY();
      const linked = ready.session && { ...ready.session, claimIntegrationId: null };
      view.rerender(<EmbeddedSessionBanner session={{ ...ready, banner: null, session: linked }} />);
      exchangeIsOver(0);
      expect(view.container.textContent).toBe('');
      expect(refresh).toHaveBeenCalledTimes(1);
    });

    it('is not stuck when the exchange failed, or still names the connection: "Check again" asks once more', async () => {
      await claimed();
      exchangeIsOver(0);

      expect(screen.queryByText(CLAIM_REVIEW_TEXTS.linked)).toBeNull();
      const text = screen.getByRole('alert');
      expect(text.textContent).toBe(CLAIM_REVIEW_TEXTS.notUpdated);
      expect(document.activeElement).toBe(text);
      expect(screen.getAllByRole('button').map((button) => button.textContent)).toEqual(['Check again']);

      const again = screen.getByRole('button', { name: 'Check again' });
      again.focus();
      fireEvent.click(again);
      expect(refresh).toHaveBeenCalledTimes(2);
      expect(document.activeElement).toBe(screen.getByText(CLAIM_REVIEW_TEXTS.linked));
      expect(screen.queryByRole('button')).toBeNull();

      exchangeIsOver(1);
      expect(screen.getByRole('button', { name: 'Check again' })).toBeTruthy();
      expect(requests()).toEqual([`GET ${CLAIM}`, `POST ${CLAIM}`]); // the claim is never repeated
    });

    it('an answer to the first exchange does not end the second one', async () => {
      await claimed();
      exchangeIsOver(0);
      fireEvent.click(screen.getByRole('button', { name: 'Check again' }));

      exchangeIsOver(0);

      expect(screen.getByText(CLAIM_REVIEW_TEXTS.linked)).toBeTruthy();
    });

    it('a store that still needs a reconnect gets Reconnect next to "Check again"', async () => {
      await claimed(READY(true));
      exchangeIsOver(0);

      fireEvent.click(screen.getByRole('button', { name: 'Reconnect' }));

      expect(connectStore).toHaveBeenCalledTimes(1);
      expect(screen.getByRole('button', { name: 'Check again' })).toBeTruthy();
    });

    it('a newer connection named by the answer is offered for review', async () => {
      const view = await claimed();
      const ready = READY();
      const another = ready.session && { ...ready.session, claimIntegrationId: NEW_CLAIM_ID };
      view.rerender(<EmbeddedSessionBanner session={{ ...ready, session: another }} />);
      exchangeIsOver(0);

      expect(screen.getByText(CLAIM_BANNER_TEXT)).toBeTruthy();
      expect(screen.getByRole('button', { name: 'Review' })).toBeTruthy();
    });
  });

  it.each([
    ['the read of the connection', 'GET', CLAIM_REVIEW_TEXTS.previewFailed, PREVIEW],
    ['the claim', 'POST', CLAIM_REVIEW_TEXTS.claimFailed, { ok: true, integration_id: CLAIM_ID, status: 'active' }],
  ])('%s is never answered: after 30 seconds the banner offers Review again', async (_what, method, text, late) => {
    const answerNow = stall(method, CLAIM);
    render(<EmbeddedSessionBanner session={READY()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Review' }));
    if (method === 'POST') fireEvent.click(await armedLinkButton());
    await waitFor(() => expect(requests()).toContain(`${method} ${CLAIM}`));

    await waitUntilTheLimit(() => expect(screen.queryByRole('button', { name: 'Review' })).toBeNull());

    expect(screen.getByText(text)).toBeTruthy();
    await answerNow(jsonAnswer(200, late));
    expect(screen.getByRole('button', { name: 'Review' })).toBeTruthy();
    expect(refresh).not.toHaveBeenCalled();
  });

  it('Cancel hides the banner, claims nothing', async () => {
    render(<EmbeddedSessionBanner session={READY()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Review' }));
    await screen.findByText(EMAIL);

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(screen.queryByText(CLAIM_BANNER_TEXT)).toBeNull();
    expect(screen.queryByRole('button')).toBeNull();
    expect(requests()).toEqual([`GET ${CLAIM}`]);
    expect(refresh).not.toHaveBeenCalled();
  });

  it('a store that also needs a reconnect: the claim first, and Cancel gives the Reconnect banner', async () => {
    const view = render(<EmbeddedSessionBanner session={READY(true)} />);
    expect(screen.getByText(CLAIM_BANNER_TEXT)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Reconnect' })).toBeNull();
    const review = screen.getByRole('button', { name: 'Review' });
    review.focus();
    fireEvent.click(review);
    await screen.findByText(EMAIL);
    const cancel = screen.getByRole('button', { name: 'Cancel' });
    cancel.focus();

    fireEvent.click(cancel);

    expect(screen.queryByText(CLAIM_BANNER_TEXT)).toBeNull();
    expect(document.activeElement).toBe(screen.getByText(RECONNECT_BANNER_TEXT));
    const reconnect = screen.getByRole('button', { name: 'Reconnect' });
    reconnect.focus();
    fireEvent.click(reconnect);
    expect(connectStore).toHaveBeenCalledTimes(1);

    // The button gives way to "Opening Shopify...": the focus stays in the banner.
    view.rerender(<EmbeddedSessionBanner session={READY(true, { install: { phase: 'starting', failure: null } })} />);
    expect(document.activeElement).toBe(screen.getByText('Opening Shopify...'));
    expect(requests()).toEqual([`GET ${CLAIM}`]);
  });

  it.each([
    ['GET', CLAIM_REVIEW_TEXTS.previewFailed],
    ['POST', CLAIM_REVIEW_TEXTS.claimFailed],
  ])('a store that also needs a reconnect: a failed %s claim offers Reconnect next to Review', async (method, text) => {
    answer(method, CLAIM, () => jsonAnswer(500, { detail: 'boom' }));
    render(<EmbeddedSessionBanner session={READY(true)} />);
    fireEvent.click(screen.getByRole('button', { name: 'Review' }));
    if (method === 'POST') fireEvent.click(await armedLinkButton());

    const failure = await screen.findByText(text);
    expect(document.activeElement).toBe(failure);
    expect(screen.getByRole('button', { name: 'Review' })).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Reconnect' }));
    expect(connectStore).toHaveBeenCalledTimes(1);
  });

  it('a failed review of a store that needs no reconnect offers only Review', async () => {
    answer('GET', CLAIM, () => jsonAnswer(500, { detail: 'boom' }));
    render(<EmbeddedSessionBanner session={READY()} />);
    fireEvent.click(screen.getByRole('button', { name: 'Review' }));
    await screen.findByText(CLAIM_REVIEW_TEXTS.previewFailed);
    expect(screen.getAllByRole('button').map((button) => button.textContent)).toEqual(['Review']);
  });

  it('the confirmation takes the focus of Review; the banner takes none when it first shows', async () => {
    render(<EmbeddedSessionBanner session={READY(true)} />);
    expect(document.activeElement).toBe(document.body);
    const review = screen.getByRole('button', { name: 'Review' });
    review.focus();

    fireEvent.click(review);

    expect(document.activeElement).toBe(screen.getByText('Checking the store connection...'));
    const heading = await screen.findByRole('heading', { name: 'Link this store to the account?' });
    expect(document.activeElement).toBe(heading);
  });

  it('shows nothing outside ready', () => {
    const view = render(<EmbeddedSessionBanner session={{ ...READY(), status: 'session_refused', banner: null }} />);
    expect(view.container.textContent).toBe('');
  });
});

describe('the keyboard focus follows what the merchant did', () => {
  const FORM = { name: 'Sign in to ActualPrice' };

  /** A click as a browser gives it: the button has the focus when its handler runs. */
  function press(button: HTMLElement) {
    button.focus();
    expect(document.activeElement).toBe(button);
    fireEvent.click(button);
  }

  function gate(session: EmbeddedSession) {
    return (
      <EmbeddedGate session={session}>
        <p>the app</p>
      </EmbeddedGate>
    );
  }

  it('sign in, the confirmation and Cancel each keep the focus in the card, never on "Connect store"', async () => {
    renderGate();
    expect(document.activeElement).toBe(document.body);
    fill('Email Address', EMAIL);
    fill('Password', PASSWORD);

    press(screen.getByRole('button', { name: 'Sign in' }));

    expect(document.activeElement).toBe(screen.getByText('Signing in...'));
    const heading = await screen.findByRole('heading', { name: 'Link this store to the account?' });
    expect(document.activeElement).toBe(heading);

    press(screen.getByRole('button', { name: 'Cancel' }));

    expect(document.activeElement).toBe(screen.getByText(ACCOUNT_LINK_TEXTS.cancelled));
  });

  it('while the claim is made, the focus is on its status; after it, on the next card', async () => {
    let release: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
      release = resolve;
    });
    answer('POST', CLAIM, async () => {
      await answered;
      return jsonAnswer(200, { ok: true, integration_id: CLAIM_ID, status: 'active' });
    });
    const view = renderGate();
    await signIn();

    press(await armedLinkButton());

    expect(document.activeElement).toBe(screen.getByText('Linking your store...'));
    release();
    await waitFor(() => expect(retry).toHaveBeenCalledTimes(1));
    view.rerender(gate(sessionOf('connecting')));
    expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Connecting to Shopify' }));
  });

  it('a refused sign-in puts it on the message; changing the form, on the first field', async () => {
    answer('POST', LOGIN, () => jsonAnswer(401, { detail: 'no' }));
    renderGate();
    await signIn();
    const refusal = await screen.findByText(ACCOUNT_LINK_TEXTS.signInRefused);
    expect(document.activeElement).toBe(refusal);

    press(screen.getByRole('button', { name: 'Create an account' }));
    expect(document.activeElement).toBe(screen.getByLabelText('Full Name'));

    press(screen.getByRole('button', { name: 'Sign in' }));
    expect(screen.getByRole('form', FORM)).toBeTruthy();
    expect(document.activeElement).toBe(screen.getByLabelText('Email Address'));
  });

  it('"Try again" puts it on the title of each card that follows', () => {
    const view = renderGate(sessionOf('error'));
    expect(document.activeElement).toBe(document.body);

    press(screen.getByRole('button', { name: 'Try again' }));
    view.rerender(gate(sessionOf('connecting')));
    expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Connecting to Shopify' }));

    view.rerender(gate(sessionOf('needs_account')));
    expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Link this store to ActualPrice' }));
  });

  it('a card that took it on its title leaves it to the steps that follow', async () => {
    const view = renderGate(sessionOf('error'));
    press(screen.getByRole('button', { name: 'Try again' }));
    view.rerender(gate(sessionOf('needs_account')));
    expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Link this store to ActualPrice' }));
    fill('Email Address', EMAIL);
    fill('Password', PASSWORD);

    press(screen.getByRole('button', { name: 'Sign in' }));
    expect(document.activeElement).toBe(screen.getByText('Signing in...'));
    const heading = await screen.findByRole('heading', { name: 'Link this store to the account?' });
    expect(document.activeElement).toBe(heading);

    press(await armedLinkButton());
    expect(document.activeElement).toBe(screen.getByText('Linking your store...'));
  });

  it('after a claim that was gone, the new card puts it on the reason', async () => {
    answer('GET', CLAIM, () => jsonAnswer(404, { detail: 'Not found' }));
    const view = renderGate();
    await signIn();
    await waitFor(() => expect(retry).toHaveBeenCalledTimes(1));

    view.rerender(gate(sessionOf('connecting')));
    view.rerender(gate(sessionOf('needs_account', { claimIntegrationId: NEW_CLAIM_ID })));

    expect(document.activeElement).toBe(screen.getByText(ACCOUNT_LINK_TEXTS.claimGone));
  });

  it('cards that change on their own take no focus: the first sign-in, and a session lost later', () => {
    const view = renderGate(sessionOf('connecting'));
    view.rerender(gate(sessionOf('error')));
    expect(document.activeElement).toBe(document.body);

    // The merchant's "Try again" counts until the app opens, not for a later card.
    press(screen.getByRole('button', { name: 'Try again' }));
    view.rerender(gate(sessionOf('ready')));
    expect(screen.getByText('the app')).toBeTruthy();
    view.rerender(gate(sessionOf('session_refused')));
    expect(document.activeElement).toBe(document.body);
  });

  it('takes no focus while the merchant works in the admin around the frame', () => {
    const view = renderGate(sessionOf('error'));
    press(screen.getByRole('button', { name: 'Try again' }));
    vi.mocked(document.hasFocus).mockImplementation(() => false);

    view.rerender(gate(sessionOf('connecting')));

    expect(document.activeElement).toBe(document.body);
  });

  it('leaves the focus on a control the merchant is using: a password that is too short', async () => {
    renderGate();
    fireEvent.click(screen.getByRole('button', { name: 'Create an account' }));
    fill('Full Name', 'Mer Chant');
    fill('Email Address', EMAIL);
    fill('Password', 'short');
    fill('Confirm Password', 'short');
    const submit = screen.getByRole('button', { name: 'Create account' });

    press(submit);

    expect(await screen.findByText(RESET_MESSAGES.passwordTooShort)).toBeTruthy();
    expect(document.activeElement).toBe(submit);
  });
});
