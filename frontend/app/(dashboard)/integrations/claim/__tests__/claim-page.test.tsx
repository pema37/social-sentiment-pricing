// frontend/app/(dashboard)/integrations/claim/__tests__/claim-page.test.tsx
//
// The claim page asks before it claims. A link to it used to claim the connection it named
// as soon as it loaded; now it reads GET /integrations/{id}/claim, shows the store and the
// account the backend names, and POSTs the claim once, after the merchant confirms.
//
// "Connect store" counts only a click the merchant could see coming (DoubleClickjacking: a
// pop-up that closes on the first click of a double-click, so that the second click lands on
// this page). It is enabled once the confirmation has been shown in the focused, visible window
// for a second without a break; it then acts only after the pointer moved, the screen was
// touched or a key was pressed (not held down from before) since; a framed copy of the page
// has no such button.
//
// Every request is answered by msw below; anything else fails the test (nothing leaves).
// setTimeout is faked (it also moves with real time, so msw and Testing Library work as
// usual); document.hasFocus() answers `focused` and document.visibilityState `visibility`.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  search: '',
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push }),
  useSearchParams: () => new URLSearchParams(mocks.search),
}));

import ClaimIntegrationPage from '@/app/(dashboard)/integrations/claim/page';

const API = process.env.NEXT_PUBLIC_API_URL ?? 'http://localhost:8000';
const ID = '3f2b8c1e-5d4a-4b6f-9e21-7a8c9d0e1f23';
const CLAIM = `${API}/api/v1/integrations/${ID}/claim`;
const SHOP = 'their-own-store.myshopify.com';
const ACCOUNT = 'merchant@example.test';
const ARM_DELAY_MS = 1000; // the page's: how long the confirmation is shown before it can be clicked

type Seen = { method: string; url: string };
let seen: Seen[];
let unexpected: Seen[];
let focused: boolean;
let visibility: DocumentVisibilityState;

function answerPreview(response: () => Response) {
  server.use(
    http.get(CLAIM, ({ request }) => {
      seen.push({ method: request.method, url: request.url });
      return response();
    })
  );
}

function answerClaim(response: () => Response) {
  server.use(
    http.post(CLAIM, ({ request }) => {
      seen.push({ method: request.method, url: request.url });
      return response();
    })
  );
}

const preview = (platform = 'shopify') => () =>
  HttpResponse.json({ integration_id: ID, platform, shop_domain: SHOP, account_email: ACCOUNT });
const claimed = () => HttpResponse.json({ ok: true, integration_id: ID, status: 'active' });
const posts = () => seen.filter(request => request.method === 'POST');

// ---- the merchant's window and hands -------------------------------------------------------

function focusWindow() {
  focused = true;
  fireEvent.focus(window);
}

function blurWindow() {
  focused = false;
  fireEvent.blur(window);
}

function setVisibility(state: DocumentVisibilityState) {
  visibility = state;
  fireEvent(document, new Event('visibilitychange'));
}

/** Time passes (synchronously: nothing else runs in between). */
function elapse(ms: number) {
  act(() => {
    vi.advanceTimersByTime(ms);
  });
}

function movePointer(target: Element = document.body) {
  fireEvent.pointerMove(target, { pointerType: 'mouse' });
}

/** A mouse click as a browser delivers it: the button pressed, then the click. */
function mouseClick(target: Element) {
  fireEvent.pointerDown(target, { pointerType: 'mouse' });
  fireEvent.click(target);
}

/** Lets a request that a click would have started reach msw. */
async function settle() {
  await act(async () => {
    await new Promise(resolve => setTimeout(resolve, 50));
  });
}

/** "Connect store", once it is on the page and its effects have run (React runs them after the DOM is updated). */
async function connectButton(): Promise<HTMLButtonElement> {
  const connect = (await screen.findByRole('button', { name: /connect store/i })) as HTMLButtonElement;
  await settle();
  return connect;
}

/**
 * The confirmation, rendered while the window was not focused (a pop-up in front of it, or
 * another application): nothing counts until `focusWindow()`.
 */
async function confirmationBehindAnotherWindow(platform = 'shopify'): Promise<HTMLButtonElement> {
  focused = false;
  answerPreview(preview(platform));
  answerClaim(claimed);
  render(<ClaimIntegrationPage />);
  return connectButton();
}

/** What a merchant does before clicking: the confirmation in front of them for a while, then the pointer on the button. */
async function readyToConfirm(): Promise<HTMLButtonElement> {
  const connect = await connectButton();
  elapse(ARM_DELAY_MS);
  movePointer(connect);
  expect(connect.disabled).toBe(false);
  return connect;
}

describe('ClaimIntegrationPage asks before it claims', () => {
  beforeEach(() => {
    seen = [];
    unexpected = [];
    focused = true;
    visibility = 'visible';
    mocks.push.mockReset();
    mocks.search = `integration_id=${ID}&platform=shopify`;
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'], shouldAdvanceTime: true });
    vi.spyOn(document, 'hasFocus').mockImplementation(() => focused);
    vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility);
    // Registered first, so every handler a test adds takes precedence over it.
    server.use(
      http.all('*', ({ request }) => {
        unexpected.push({ method: request.method, url: request.url });
        return HttpResponse.error();
      })
    );
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    expect(unexpected).toEqual([]);
  });

  it('makes no POST on load and shows the store and account the backend names', async () => {
    mocks.search = `integration_id=${ID}&platform=shopify&shop=evil-store.myshopify.com`;
    answerPreview(preview());
    answerClaim(claimed);

    render(<ClaimIntegrationPage />);

    expect(await screen.findByText(SHOP)).toBeTruthy();
    expect(screen.getByText(ACCOUNT)).toBeTruthy();
    expect(screen.queryByText(/evil-store/)).toBeNull();
    expect(screen.getByRole('button', { name: /connect store/i })).toBeTruthy();
    await settle();
    expect(seen).toEqual([{ method: 'GET', url: CLAIM }]);
    expect(mocks.push).not.toHaveBeenCalled();
  });

  it('shows the loading state while the preview is on its way', async () => {
    let release: () => void = () => {};
    const answered = new Promise<void>(resolve => {
      release = resolve;
    });
    server.use(
      http.get(CLAIM, async ({ request }) => {
        seen.push({ method: request.method, url: request.url });
        await answered;
        return preview()();
      })
    );

    render(<ClaimIntegrationPage />);

    expect(screen.getByText(/checking your store connection/i)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /connect store/i })).toBeNull();
    release();
    expect(await screen.findByText(SHOP)).toBeTruthy();
  });

  it('POSTs the claim once, after the merchant confirms, and keeps the redirect to Integrations', async () => {
    answerPreview(preview());
    answerClaim(claimed);
    render(<ClaimIntegrationPage />);
    const connect = await readyToConfirm();

    fireEvent.click(connect);
    fireEvent.click(connect);

    expect(await screen.findByText(/store connected/i)).toBeTruthy();
    elapse(1500);
    await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
    expect(mocks.push).toHaveBeenCalledWith(`/integrations?connected=true&integration_id=${ID}&platform=shopify`);
    expect(posts()).toEqual([{ method: 'POST', url: CLAIM }]);
  });

  it('names the platform and redirects with the platform the backend names', async () => {
    mocks.search = `integration_id=${ID}&platform=shopify`;
    answerPreview(preview('woocommerce'));
    answerClaim(claimed);
    render(<ClaimIntegrationPage />);
    const connect = await readyToConfirm();

    expect(screen.getByText('WooCommerce store')).toBeTruthy();
    fireEvent.click(connect);

    expect(await screen.findByText(/your woocommerce store has been linked/i)).toBeTruthy();
    elapse(1500);
    await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
    expect(mocks.push).toHaveBeenCalledWith(`/integrations?connected=true&integration_id=${ID}&platform=woocommerce`);
  });

  it('Cancel claims nothing and goes to Integrations', async () => {
    answerPreview(preview());
    answerClaim(claimed);
    render(<ClaimIntegrationPage />);

    fireEvent.click(await screen.findByRole('button', { name: /cancel/i }));

    expect(mocks.push).toHaveBeenCalledWith('/integrations');
    await settle();
    expect(posts()).toEqual([]);
  });

  it('a connection that cannot be claimed (404) is an error with nothing to confirm', async () => {
    answerPreview(() => HttpResponse.json({ detail: 'Integration not found or already claimed' }, { status: 404 }));

    render(<ClaimIntegrationPage />);

    expect(await screen.findByText(/connection failed/i)).toBeTruthy();
    expect(screen.getByText(/not found or is already linked to an account/i)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /connect store/i })).toBeNull();
    expect(posts()).toEqual([]);
  });

  it('a server error on the preview is an error with nothing to confirm', async () => {
    answerPreview(() => HttpResponse.json({ detail: 'boom' }, { status: 503 }));

    render(<ClaimIntegrationPage />);

    expect(await screen.findByText(/connection failed/i)).toBeTruthy();
    expect(screen.queryByRole('button', { name: /connect store/i })).toBeNull();
    expect(posts()).toEqual([]);
  });

  it('a claim the backend refuses is shown, and nothing redirects', async () => {
    answerPreview(preview());
    answerClaim(() =>
      HttpResponse.json({ detail: 'OAuth for this integration did not complete. Please reconnect.' }, { status: 400 })
    );
    render(<ClaimIntegrationPage />);

    fireEvent.click(await readyToConfirm());

    expect(await screen.findByText(/connection failed/i)).toBeTruthy();
    expect(screen.getByText('OAuth for this integration did not complete. Please reconnect.')).toBeTruthy();
    expect(posts()).toHaveLength(1);
    elapse(1500);
    expect(mocks.push).not.toHaveBeenCalled();
  });

  it.each([
    ['missing', 'platform=shopify'],
    ['a path', `integration_id=${encodeURIComponent('../products/sync/bulk?')}`],
    ['not an id', 'integration_id=7f3c'],
  ])('a link with an integration id that is %s makes no request at all', async (_kind, search) => {
    mocks.search = search;

    render(<ClaimIntegrationPage />);

    expect(await screen.findByText(/missing integration id/i)).toBeTruthy();
    await settle();
    expect(seen).toEqual([]);
  });
});

describe('"Connect store" counts only a click the merchant could see coming', () => {
  beforeEach(() => {
    seen = [];
    unexpected = [];
    focused = true;
    visibility = 'visible';
    mocks.push.mockReset();
    mocks.search = `integration_id=${ID}&platform=shopify`;
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'], shouldAdvanceTime: true });
    vi.spyOn(document, 'hasFocus').mockImplementation(() => focused);
    vi.spyOn(document, 'visibilityState', 'get').mockImplementation(() => visibility);
    server.use(
      http.all('*', ({ request }) => {
        unexpected.push({ method: request.method, url: request.url });
        return HttpResponse.error();
      })
    );
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    expect(unexpected).toEqual([]);
  });

  it('the second click of a double-click that brought the window to the front sends nothing', async () => {
    const connect = await confirmationBehindAnotherWindow();
    elapse(5 * ARM_DELAY_MS); // the pop-up is in front: an unfocused window does not count
    expect(connect.disabled).toBe(true);

    focusWindow(); // the pop-up closed on the first click
    elapse(150);
    movePointer(connect); // the hand moved a little between the two clicks
    mouseClick(connect);

    expect(connect.disabled).toBe(true);
    await settle();
    expect(posts()).toEqual([]);
    expect(screen.getByText(SHOP)).toBeTruthy();
  });

  it('after a second in the focused window and a pointer move, one click sends exactly one POST', async () => {
    const connect = await confirmationBehindAnotherWindow();
    focusWindow();

    elapse(ARM_DELAY_MS - 1);
    movePointer(connect);
    mouseClick(connect);
    expect(connect.disabled).toBe(true);

    elapse(1);
    expect(connect.disabled).toBe(false);
    movePointer(connect);
    mouseClick(connect);
    mouseClick(connect);

    expect(await screen.findByText(/store connected/i)).toBeTruthy();
    expect(posts()).toEqual([{ method: 'POST', url: CLAIM }]);
  });

  it('the window losing focus starts the count again', async () => {
    const connect = await confirmationBehindAnotherWindow();
    focusWindow();
    elapse(600);
    blurWindow();
    focusWindow();

    elapse(600);
    expect(connect.disabled).toBe(true);
    elapse(ARM_DELAY_MS - 600);
    expect(connect.disabled).toBe(false);
  });

  it('the window losing focus disables the button again', async () => {
    const connect = await confirmationBehindAnotherWindow();
    focusWindow();
    elapse(ARM_DELAY_MS);
    expect(connect.disabled).toBe(false);

    blurWindow();

    expect(connect.disabled).toBe(true);
  });

  it('a hidden page starts the count again, and does not count while hidden', async () => {
    const connect = await confirmationBehindAnotherWindow();
    focusWindow();
    elapse(600);
    setVisibility('hidden');
    elapse(5 * ARM_DELAY_MS);
    expect(connect.disabled).toBe(true);

    setVisibility('visible');
    elapse(ARM_DELAY_MS - 1);
    expect(connect.disabled).toBe(true);
    elapse(1);
    expect(connect.disabled).toBe(false);
  });

  it('an enabled button acts only on a click after the pointer moved since it was enabled', async () => {
    const connect = await confirmationBehindAnotherWindow();
    focusWindow();
    movePointer(connect); // before it was enabled: does not count
    elapse(ARM_DELAY_MS);

    mouseClick(connect);
    await settle();
    expect(posts()).toEqual([]);
    expect(screen.getByText(/move the pointer onto connect store and click it again/i)).toBeTruthy();

    movePointer(connect);
    mouseClick(connect);
    expect(await screen.findByText(/store connected/i)).toBeTruthy();
    expect(posts()).toEqual([{ method: 'POST', url: CLAIM }]);
  });

  it('leaving the window forgets the pointer move', async () => {
    const connect = await confirmationBehindAnotherWindow();
    focusWindow();
    elapse(ARM_DELAY_MS);
    movePointer(connect);
    blurWindow();
    focusWindow();
    elapse(ARM_DELAY_MS);

    mouseClick(connect);

    await settle();
    expect(posts()).toEqual([]);
  });

  it('a key press counts like a pointer move (keyboard users)', async () => {
    const connect = await confirmationBehindAnotherWindow();
    focusWindow();
    elapse(ARM_DELAY_MS);

    fireEvent.keyDown(connect, { key: 'Enter' });
    fireEvent.click(connect);

    expect(await screen.findByText(/store connected/i)).toBeTruthy();
    expect(posts()).toHaveLength(1);
  });

  it('a key held down since before the button was enabled does not count', async () => {
    const connect = await confirmationBehindAnotherWindow();
    focusWindow();
    fireEvent.keyDown(document.body, { key: ' ' });
    elapse(ARM_DELAY_MS);
    fireEvent.keyDown(document.body, { key: ' ', repeat: true }); // the same key, still down

    mouseClick(connect);

    await settle();
    expect(posts()).toEqual([]);
  });

  it('a tap counts on a touch screen, which has no pointer to move', async () => {
    const connect = await confirmationBehindAnotherWindow();
    focusWindow();
    elapse(ARM_DELAY_MS);

    fireEvent.pointerDown(connect, { pointerType: 'touch' });
    fireEvent.click(connect);

    expect(await screen.findByText(/store connected/i)).toBeTruthy();
    expect(posts()).toHaveLength(1);
  });

  it('a tap before the button was enabled does not count', async () => {
    const connect = await confirmationBehindAnotherWindow();
    focusWindow();
    fireEvent.pointerDown(connect, { pointerType: 'touch' });
    elapse(ARM_DELAY_MS);

    fireEvent.click(connect);

    await settle();
    expect(posts()).toEqual([]);
  });

  it('in a frame there is no "Connect store", only a link that opens the page in its own window', async () => {
    vi.stubGlobal('top', { name: 'the page around this one' });
    expect(window.self).not.toBe(window.top);
    answerPreview(preview());
    answerClaim(claimed);

    render(<ClaimIntegrationPage />);

    expect(await screen.findByText(SHOP)).toBeTruthy();
    elapse(5 * ARM_DELAY_MS);
    movePointer();
    expect(screen.queryByRole('button', { name: /connect store/i })).toBeNull();
    const ownWindow = screen.getByRole('link', { name: /open in a new window/i });
    expect(ownWindow.getAttribute('href')).toBe(`/integrations/claim?integration_id=${ID}`);
    expect(ownWindow.getAttribute('target')).toBe('_blank');
    expect(ownWindow.getAttribute('rel')).toContain('noopener');

    fireEvent.click(screen.getByRole('button', { name: /cancel/i }));
    expect(mocks.push).toHaveBeenCalledWith('/integrations');
    await settle();
    expect(posts()).toEqual([]);
  });
});
