"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import { DiffRows, GenCard, GenCardHeader, OrderStatusPill, Sparkline, formatMoney } from "web-shared";

const API = process.env.NEXT_PUBLIC_CARTREMEDY_API ?? "http://127.0.0.1:20830";

export type Product = {
  product_id: string; title: string; price: number; currency: string; in_stock: boolean;
  category?: string; image_url?: string | null; short_description?: string | null;
  options?: Record<string, string[]>; variants?: Product[]; variant_of?: string | null;
};
type ListingFilter = { query: string; status: string; low: boolean; threshold: string };
const emptyFilter = { query: "", status: "", low: false, threshold: "5" };
type Listing = { variants?: Listing[]; currency: string; options?: Record<string, string[]>; listing_id: string; title: string; price: number; stock: number; status: string };
type Order = { placed_at: string; order_id: string; status: string; total: number; currency: string; items: { product_id: string; title: string; price: number; quantity: number; aftercare?: { action: string } }[] };
type Cart = { items: { product_id: string; quantity: number; title: string; price: number }[]; subtotal_cents: number; currency: string; revision: number };
type Conversation = { id: string; role: string; title: string; updated_at: string };
type Session = { id: string; principal: { role: "shopping" | "merchant" } };
type ChangeItem = Parameters<typeof DiffRows>[0]["items"][number];
type Proposal = {
  proposal_id: string; digest: string; task_id?: string;
  proposal: { task_id: string; expires_at: string; tool: string; arguments: Record<string, unknown>; expected_versions: { quote?: Quote };
    preview?: { items?: { status: string; reason?: string; change?: { summary: string; items: ChangeItem[] } }[] } };
};
type Quote = { shipping_cents?: number; cart_revision?: number; policy_version?: string; replacement_price_cents?: number; total_cents?: number; amount_cents?: number; currency?: string; action?: string;
  order_id?: string; product_id?: string; quantity?: number; replacement_id?: string | null;
  lines?: { product_id: string; title?: string; unit_cents?: number; quantity: number; line_total_cents: number }[] };
type Incident = { id: string; product_id: string; stock: number; recommended_restock: number; object_version: number;
  affected_orders: { order_id: string; status: string; demand: number }[] };
type Trace = { seq: number; task_id: string; type: string; payload: Record<string, unknown> };
type Turn = { task: { id: string }; result: { status: string; answer: string; error: string | null } };
type Alert = { id: string; product_id: string; active?: number; condition?: string; max_cents?: number | null;
  payload?: string | { price_cents?: number; in_stock?: boolean }; created_at?: string | null;
  subscription_id?: string; event_id?: string };
type Analysis = { columns: string[]; rows: (string | number | null)[][]; snapshot_version: number };
type Overview = { snapshot?: { currency?: string; period?: string }; trends: Record<string, { value: number; date?: string }[]> };
type Source = { id?: string; policy_id?: string; source: string; version: string };
type DisplayProduct = (product: Product) => React.ReactNode;
type TaskView = {
  user_text: string; continues_task?: string;
  task_id: string; revision: number; status: string; phase: string; answer: string; error_code?: string;
  can_continue: boolean; can_revise: boolean; can_cancel: boolean;
  questions: { id: string; intent_revision: number; prompt: string; options: string[]; status: string }[];
  results: ({ type: "product"; public_fields: Product } | { type: "analysis"; public_fields: Analysis } |
    { type: "policy"; public_fields: Source } | { type: "receipt"; stable_id: string; label: string; public_fields: { status: string } })[];
};
class HttpStatusError extends Error {
  constructor(readonly status: number, detail: string, readonly body?: unknown) {
    super(detail);
  }
}

type Call = <T>(path: string, options?: RequestInit) => Promise<T>;

const json = (body: unknown) => JSON.stringify(body);
const message = (error: unknown) => error instanceof Error ? error.message : "The request could not be completed.";
const money = (cents: number, currency = "USD") => formatMoney(cents / 100, currency);

function Panel({ title, children }: { title: string; children: React.ReactNode }) {
  return <GenCard className="cr-panel"><GenCardHeader title={title} /><div className="cr-panel-body">{children}</div></GenCard>;
}

type ReceiptRow = Partial<ChangeItem> & { status?: string; reason?: string };
type ReviewSummary = {
  proposal_id: string; task_id: string; digest: string; status: string; summary: string; expires_at: string;
  receipt_ref?: string; task_status?: string; order_ref?: string; receipt_rows?: ReceiptRow[]; preview_rows: (ChangeItem & { product_id?: string })[];
};
type ReviewCard = Proposal & { status: string; receipt_ref?: string; task_status?: string; order_ref?: string; receipt_rows?: ReceiptRow[]; preview_rows?: ReviewSummary["preview_rows"] };

function reviewCard(item: ReviewSummary): ReviewCard {
  const fields = Object.fromEntries(item.preview_rows.filter(row => !row.target && row.field)
    .map(row => [row.field, row.after]));
  const lines = item.preview_rows.filter(row => row.product_id);
  const quote = ["checkout", "aftercare"].includes(item.summary) ?
    { ...fields, ...(lines.length ? { lines } : {}) } as Quote : undefined;
  return { ...item, proposal: {
    task_id: item.task_id, tool: item.summary, expires_at: item.expires_at,
    arguments: item.summary === "draft_campaign" || item.summary === "set_cart_quantity" ? fields : {},
    expected_versions: { quote },
  } };
}

function ProposalPanel({ value, decide, openOrder, openListing, submitting = false }: {
  value: ReviewCard; decide: (approved: boolean) => void; openOrder: (id: string) => void;
  openListing: (sku: string) => void; submitting?: boolean;
}) {
  const info = value.proposal;
  const quote = info.expected_versions.quote;
  const pending = value.status === "pending";
  const changes = value.preview_rows?.filter(row => row.target) ?? [];
  return <article aria-label="Approval card"><Panel title={pending ? "Review proposed action" : "Decision record"}>
    {!pending && <p>{value.status.replaceAll("_", " ")} {value.receipt_ref && "· Receipt " + value.receipt_ref}</p>}
    {value.task_status === "partial" && <p>Task partially completed. Some goals remain unverified.</p>}
    {value.receipt_ref && value.order_ref && <button onClick={() => openOrder(value.order_ref!)}>View order</button>}
    {!!value.receipt_rows?.length && <section aria-label="Receipt lines">
      {value.receipt_rows.map((line, index) => <div key={index}>
        <p>{line.status}{line.reason && " · " + line.reason}</p>
        {line.target && line.field && <DiffRows items={[line as ChangeItem]} />}
        {line.target && <button onClick={() => openListing(line.target!)}>View listing {line.target}</button>}
      </div>)}
    </section>}
    {changes.length > 0 && <DiffRows items={changes} />}
    {value.preview_rows?.filter(row => ["note", "rejected"].includes(row.field)).map((row, index) =>
      <p key={index}>{row.field} · {String(row.after)}</p>)}
    <p>{info.tool.replaceAll("_", " ")} · Expires {new Date(info.expires_at).toLocaleTimeString()}</p>
    {quote?.action && <p>{quote.action} · Order {quote.order_id} · {quote.product_id} × {quote.quantity}</p>}
    {quote?.replacement_id && <p>Replacement {quote.replacement_id}</p>}
    {["draft_campaign", "set_cart_quantity"].includes(info.tool) && <dl>
      {Object.entries(info.arguments).map(([key, value]) => <div key={key}><dt>{key.replaceAll("_", " ")}</dt>
        <dd>{String(value)}</dd></div>)}
    </dl>}
    {quote?.lines?.map(line => <div key={line.product_id} className="cr-line">
      <span>{line.title} · {line.product_id} × {line.quantity}
        {line.unit_cents != null && " · " + money(line.unit_cents, quote.currency) + " each"}</span><b>{money(line.line_total_cents, quote.currency)}</b>
    </div>)}
    {quote?.shipping_cents != null && <p>Shipping {money(quote.shipping_cents, quote.currency)} · Cart revision {quote.cart_revision}</p>}
    {quote?.policy_version && <small>Policy version {quote.policy_version.slice(0, 12)}</small>}
    {quote?.replacement_price_cents != null && <p>Replacement value {money(quote.replacement_price_cents, quote.currency)}</p>}
    {(quote?.lines || quote?.action) && <small>Sandbox only · No real payment, refund or shipment.</small>}
    {quote?.total_cents !== undefined && <p className="cr-total">Total {money(quote.total_cents, quote.currency)}</p>}
    {quote?.amount_cents !== undefined && <p className="cr-total">Amount {money(quote.amount_cents, quote.currency)}</p>}
    {info.preview?.items?.map((item, index) => <div key={index}>
      {item.change && <><p>{item.change.summary}</p><DiffRows items={item.change.items} /></>}
      {item.reason && <p className="cr-error">{item.reason}</p>}
    </div>)}
    {value.status === "effect_unknown" ? <p role="status">Effect unknown. Reconciliation or manual review required.</p> :
      value.status === "queued" || value.status === "applying" ? <p role="status">Approval accepted. Waiting for the business result.</p> :
      pending && <div className="cr-actions"><button className="cr-primary" disabled={submitting || Date.parse(info.expires_at) <= Date.now()} onClick={() => decide(true)}>Approve proposal</button>
        <button disabled={submitting} onClick={() => decide(false)}>Reject proposal</button></div>}
  </Panel></article>;
}

export default function Workspace({ role, productVisual }: { role: Session["principal"]["role"]; productVisual?: DisplayProduct }) {
  const [token, setToken] = useState("");
  const [assistantOpen, setAssistantOpen] = useState(true);
  const [conversationCursor, setConversationCursor] = useState<string | null>(null);
  const [taskCursor, setTaskCursor] = useState<string | null>(null);
  const taskPages = useRef(1);
  const [loadingTasks, setLoadingTasks] = useState(false);
  const [conversations, setConversations] = useState<Conversation[]>([]);
  const [session, setSession] = useState<Session | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [tab, setTab] = useState(role === "shopping" ? "Catalog" : "Overview");
  const [reviewFilter, setReviewFilter] = useState("actionable");
  const [reviewCursor, setReviewCursor] = useState<string | null>(null);
  const [reviewNext, setReviewNext] = useState<string | null>(null);
  const [receipt, setReceipt] = useState("");
  const [query, setQuery] = useState("");
  const [answer, setAnswer] = useState("");
  const [image, setImage] = useState("");
  const [trace, setTrace] = useState<Trace[]>([]);
  const [activity, setActivity] = useState("");
  const cursorRef = useRef(0);
  const [networkAvailable, setNetworkAvailable] = useState(true);
  useEffect(() => {
    const update = () => setNetworkAvailable(navigator.onLine);
    update();
    window.addEventListener("online", update);
    window.addEventListener("offline", update);
    return () => {
      window.removeEventListener("online", update);
      window.removeEventListener("offline", update);
    };
  }, []);
  const [connection, setConnection] = useState<"connecting" | "online" | "offline">("connecting");
  const [live, setLive] = useState<Trace[]>([]);
  const [traceId, setTraceId] = useState("");
  const [replay, setReplay] = useState("");
  const [reload, setReload] = useState(0);
  const [recommendations, setRecommendations] = useState<Product[] | null>(null);
  const [analysis, setAnalysis] = useState<Analysis[]>([]);
  const [sources, setSources] = useState<Source[]>([]);
  const [receiptOrder, setReceiptOrder] = useState("");
  const [listingFilter, setListingFilter] = useState<ListingFilter>(emptyFilter);
  const [stockSelection, setStockSelection] = useState<string[]>([]);
  const [alertSku, setAlertSku] = useState("");
  const [catalogFocus, setCatalogFocus] = useState("");

  useEffect(() => {
    if (!session) return;
    if (!networkAvailable) {
      setConnection("offline");
      return;
    }
    const cancel = new AbortController();
    cursorRef.current = 0;
    async function follow() {
      let backoff = 500;
      while (!cancel.signal.aborted) {
        try {
          const snapshot = await call<{ watermark: number; tasks: typeof sessionTasks }>(
            `/sessions/${session?.id}/snapshot`, { signal: cancel.signal },
          );
          if (cancel.signal.aborted) return;
          cursorRef.current = snapshot.watermark;
          if (taskPages.current === 1) setSessionTasks(snapshot.tasks);
          setProjectionRefresh(version => version + 1);
          const response = await fetch(API + `/sessions/${session?.id}/events?follow=true`, {
            headers: { Authorization: "Bearer " + token, Accept: "text/event-stream",
              "Last-Event-ID": String(cursorRef.current) },
            signal: cancel.signal,
          });
          if (!response.ok || !response.body) throw new Error("Event stream unavailable");
          setConnection("online");
          backoff = 500;
          const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
          try {
            let pending = "";
            for (;;) {
              const chunk = await reader.read();
              if (chunk.done) throw new Error("Event stream closed");
              pending += chunk.value;
              const frames = pending.split("\n\n");
              pending = frames.pop() ?? "";
              for (const frame of frames) {
                const value = frame.split("\n").find(line => line.startsWith("data: "));
                if (!value) continue;
                const event = JSON.parse(value.slice(6)) as { seq: number; task_id: string; type: string };
                if (event.seq <= cursorRef.current) continue;
                cursorRef.current = event.seq;
                setLive(current => [...current.slice(-199), { ...event, payload: {} } as Trace]);
                setProjectionRefresh(version => version + 1);
              }
            }
          } finally {
            reader.releaseLock();
          }
        } catch {
          if (!cancel.signal.aborted) {
            setConnection("offline");
            await new Promise(resolve => window.setTimeout(resolve, backoff + Math.random() * 200));
            backoff = Math.min(backoff * 2, 8000);
          }
        }
      }
    }
    void follow();
    return () => cancel.abort();
  }, [session, token, networkAvailable]);

  const call: Call = async <T,>(path: string, options?: RequestInit) => {
    const response = await fetch(API + path, { ...options, headers: {
      Authorization: "Bearer " + token, ...(options?.body ? { "Content-Type": "application/json" } : {}), ...options?.headers,
    } });
    const data = await response.json();
    if (!response.ok) {
      const retryAfter = response.headers.get("Retry-After");
      const explanation = typeof data.detail === "string" ? data.detail.replaceAll("_", " ") : "Check the submitted fields.";
      const retryHint = response.status === 429 && retryAfter && /^\d+$/.test(retryAfter)
        ? ` Try again in ${retryAfter} seconds with the same request.` : "";
      throw new HttpStatusError(response.status, explanation + retryHint, data.detail);
    }
    return data as T;
  };

  const perform = async (operation: () => Promise<void>) => {
    setError("");
    setBusy(true);
    try { await operation(); } catch (problem) { setError(message(problem)); }
    finally { setBusy(false); }
  };

  const [proposals, setProposals] = useState<ReviewCard[]>([]);
  const [deciding, setDeciding] = useState<string[]>([]);
  const decisionLocks = useRef(new Set<string>());
  const [reviewRefresh, setReviewRefresh] = useState(0);
  const [sessionTasks, setSessionTasks] = useState<{ task_id: string; status: string; user_text: string; created_at?: string; answer: string; continue_eligible: boolean }[]>([]);
  const [activeTaskId, setActiveTaskId] = useState<string>("");
  const [projectionRefresh, setProjectionRefresh] = useState(0);
  const [selectedTask, setSelectedTask] = useState<TaskView | null>(null);
  const [continuation, setContinuation] = useState<{
    continue_task: string; expected_parent_revision: number; question_id?: string; question_revision?: number;
  } | null>(null);
  const [visionEnabled, setVisionEnabled] = useState<boolean>(true);
  const [activeModelLabel, setActiveModelLabel] = useState<string>("");
  const attemptKey = (sid: string, path: string) => `cartremedy:attempt:${sid}:${path}`;
  const [unconfirmed, setUnconfirmed] = useState<string[]>([]);
  const readAttempts = (sid: string) => {
    const prefix = attemptKey(sid, "");
    setUnconfirmed(Object.keys(sessionStorage).filter(key => key.startsWith(prefix))
      .map(key => key.slice(prefix.length)));
  };
  const keyedWrite = async <T,>(path: string, options: RequestInit): Promise<T> => {
    if (!session || typeof options.body !== "string") throw new Error("Open a session before sending a change.");
    const slot = attemptKey(session.id, path);
    const bodyHash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(options.body));
    const fingerprint = Array.from(new Uint8Array(bodyHash)).map(byte => byte.toString(16).padStart(2, "0")).join("");
    const existing = sessionStorage.getItem(slot);
    const attempt = existing
      ? JSON.parse(existing)
      : { key: crypto.randomUUID(), fingerprint, created_at: Date.now(), session: session.id, endpoint: path };
    if (attempt.fingerprint !== fingerprint) {
      throw new Error("The previous submission is unresolved. Retry its original details or check the server state.");
    }
    sessionStorage.setItem(slot, JSON.stringify(attempt));
    try {
      const result = await call<T>(path, {
        ...options, headers: { ...options.headers, "Idempotency-Key": attempt.key },
      });
      if (JSON.parse(sessionStorage.getItem(slot) ?? "null")?.key === attempt.key) sessionStorage.removeItem(slot);
      readAttempts(session.id);
      return result;
    } catch (error) {
      if (error instanceof HttpStatusError && error.status >= 400 && error.status < 500 && error.status !== 429) {
        if (JSON.parse(sessionStorage.getItem(slot) ?? "null")?.key === attempt.key) sessionStorage.removeItem(slot);
      }
      readAttempts(session.id);
      throw error;
    }
  };

  const projectionRequest = useRef(0);
  const readTaskPages = async (sid: string) => {
    const rows = new Map<string, (typeof sessionTasks)[number]>();
    let cursor: string | null = null;
    for (let page = 0; page < taskPages.current; page++) {
      const suffix: string = cursor ? "?cursor=" + encodeURIComponent(cursor) : "";
      const result: { tasks: typeof sessionTasks; next_cursor: string | null } =
        await call(`/sessions/${sid}/tasks${suffix}`);
      result.tasks.forEach(row => rows.set(row.task_id, row));
      cursor = result.next_cursor;
      if (!cursor) break;
    }
    return { tasks: Array.from(rows.values()), cursor };
  };
  const syncProjections = async (sid: string) => {
    const requestNumber = ++projectionRequest.current;
    try {
      const tRes = await readTaskPages(sid);
      if (projectionRequest.current !== requestNumber) return;
      setSessionTasks(tRes.tasks);
      setTaskCursor(tRes.cursor);

    } catch (problem) {
      if (projectionRequest.current === requestNumber) setError(message(problem));
    } finally {
      if (projectionRequest.current === requestNumber) setLoadingTasks(false);
    }
  };

  const chooseReview = (filter: string, cursor: string | null = null) => {
    setReviewFilter(filter);
    setReviewCursor(cursor);
    setReviewNext(null);
    setProposals([]);
    setReviewRefresh(n => n + 1);
  };

  useEffect(() => {
    if (!session) return;
    const controller = new AbortController();
    let timer: number | undefined;
    const signal = controller.signal;
    const load = async () => {
      try {
        const path = "/proposals/pending?status=" + reviewFilter + "&limit=30" +
          (reviewCursor ? "&cursor=" + encodeURIComponent(reviewCursor) : "");
        const page = await call<{ proposals: ReviewSummary[]; next_cursor: string | null }>(path, { signal });
        if (signal.aborted) return;
        setProposals(page.proposals.map(reviewCard));
        setReviewNext(page.next_cursor);
        const expires = page.proposals.filter(p => p.status === "pending").map(p => Date.parse(p.expires_at));
        if (expires.length) timer = window.setTimeout(load, Math.max(1000, Math.min(...expires) - Date.now() + 100));
        else if (reviewFilter === "inflight" && page.proposals.length) timer = window.setTimeout(load, 3000);
      } catch (problem) {
        if (signal.aborted) return;
        if (problem instanceof HttpStatusError && problem.status === 409 &&
            problem.message.includes("require PostgreSQL")) {
          try {
            const lite = await call<{ proposals: ReviewCard[] }>("/proposals/pending", { signal });
            if (!signal.aborted) setProposals(lite.proposals.filter(item =>
              reviewFilter === "actionable" ? item.status === "pending" : reviewFilter === "history" && item.status !== "pending"));
          } catch (error) { if (!signal.aborted) setError(message(error)); }
        } else setError(message(problem));
      }
    };
    void load();
    return () => { controller.abort(); window.clearTimeout(timer); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session, reviewFilter, reviewCursor, reviewRefresh, projectionRefresh]);

  const refresh = () => {
    setReload(value => value + 1);
    if (session) void syncProjections(session.id);
  };
  const writeCart = async (sku: string, quantity: number, revision: number) => {
    try {
      return await keyedWrite<Cart>(`/retail/cart/${encodeURIComponent(sku)}`, {
        method: "PUT",
        body: json({ quantity, expected_revision: revision }),
      });
    } finally {
      refresh();
    }
  };
  const stage = (tool: string, arguments_: object, invalidBatch?: (rows: BatchRow[]) => void) => perform(async () => {
    if (!session) return;
    const next = await keyedWrite<Proposal>(`/sessions/${session.id}/proposals`, {
      method: "POST", body: json({ tool, arguments: arguments_ }),
    }).catch(problem => {
      if (problem instanceof HttpStatusError && problem.status === 409 && invalidBatch) {
        const detail = problem.body as { error?: string; preview?: { items?: BatchRow[] } } | undefined;
        if (detail?.error === "invalid_batch" && Array.isArray(detail.preview?.items)) {
          invalidBatch(detail.preview.items);
          return null;
        }
      }
      throw problem;
    });
    if (!next) return;
    chooseReview("actionable"); setTraceId(next.proposal.task_id); setReceipt("");
    await syncProjections(session.id);
  });

  const decideOne = async (target: Proposal, approved: boolean) => {
    const id = target.proposal_id;
    if (decisionLocks.current.has(id)) return;
    decisionLocks.current.add(id);
    setDeciding(ids => [...ids, id]);
    setError("");
    try {
      type Application = { status: string; receipt_id?: string; error?: string; data?: { status?: string } };
      let result = await call<Application>(
        `/proposals/${target.proposal_id}/${approved ? "approve" : "reject"}`,
        {
          method: "POST",
          headers: approved ? { Prefer: "respond-async" } : undefined,
          body: json({ digest: target.digest }),
        },
      );
      if (result.status === "queued" || result.status === "applying") {
        setReceipt("Approval accepted. Waiting for the business result.");
        for (let attempt = 0; attempt < 30; attempt += 1) {
          await new Promise(resolve => window.setTimeout(resolve, 1000));
          result = await call<Application>(`/proposals/${target.proposal_id}/application`);
          if (result.status !== "queued" && result.status !== "applying") break;
        }
      }
      if (result.status === "effect_unknown") {
        setReceipt("Effect unknown — reconciling / manual review required (do not blind-retry).");
      } else if (result.receipt_id) {
        setReceipt(`${result.data?.status === "partial" ? "Partially applied" : "Applied"} · Receipt ${result.receipt_id}`);
      } else if (result.status === "failed" && result.error === "stale_state") {
        setReceipt(target.proposal.tool === "update_listing"
          ? "The listing changed. Review a fresh proposal."
          : "Business data changed. Review a fresh proposal.");
      } else if (result.status === "rejected" || !approved) {
        setReceipt("Proposal rejected");
      } else {
        setReceipt(`Action status: ${result.status.replaceAll("_", " ")}${result.error ? ` · ${result.error}` : ""}`);
      }
      refresh();
    } catch (problem) {
      setError(message(problem));
    } finally {
      decisionLocks.current.delete(id);
      setDeciding(ids => ids.filter(value => value !== id));
      setReviewRefresh(version => version + 1);
    }
  };

  const signIn = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    return perform(async () => {
      // T05.3: Read active model capability (vision support) from /health/ready
      try {
        const readyRes = await fetch(API + "/health/ready");
        const readyData = await readyRes.json();
        if (readyData?.checks?.vision === false) setVisionEnabled(false);
        else setVisionEnabled(true);
        if (readyData?.checks?.profile_id || readyData?.checks?.model) {
          setActiveModelLabel(String(readyData.checks.profile_id || readyData.checks.model));
        }
      } catch {
        // non-fatal
      }
      await openConversation();
    });
  };

  const clearTask = () => {
    setContinuation(null);
    setSelectedTask(null);
    setAnswer("");
    setActivity("");
    setRecommendations(null);
    setAnalysis([]);
    setSources([]);
    setTraceId("");
    setTrace([]);
    setReplay("");
  };

  const openConversation = async (target?: string) => {
      const list = await call<{ sessions: Conversation[]; next_cursor: string | null }>("/sessions");
      setConversationCursor(list.next_cursor);
      const choices = list.sessions.filter(item => item.role === role);
      const id = target ?? choices[0]?.id;
      const activeSession = id ? { id, principal: { role } }
        : await call<Session>("/sessions", { method: "POST", body: json({ profile: "full" }) });
      if (activeSession.principal.role !== role) throw new Error("Use the token for this workspace.");
      setConversations(choices.some(item => item.id === activeSession.id) ? choices :
        [{ id: activeSession.id, role, title: "New conversation", updated_at: "" }, ...choices]);
      clearTask();
      setActiveTaskId("");
      setSessionTasks([]);
      taskPages.current = 1;
      setTaskCursor(null);
      setLoadingTasks(true);
      setConnection("connecting");
      setLive([]);
      setQuery("");
      setImage("");
      chooseReview("actionable");
      setReceipt("");
      projectionRequest.current++;
      setSession(activeSession);
      for (const kind of ["turn", "proposal"] as const) {
        const path = `/sessions/${activeSession.id}/${kind === "turn" ? "turns" : "proposals"}`;
        const metadata = sessionStorage.getItem(attemptKey(activeSession.id, path));
        if (!metadata) continue;
        const attempt = JSON.parse(metadata) as { key: string };
        try {
          const saved = await call<{ task_id: string }>(
            `/sessions/${activeSession.id}/submissions/${encodeURIComponent(attempt.key)}?kind=${kind}`,
          );
          sessionStorage.removeItem(attemptKey(activeSession.id, path));
          setActiveTaskId(saved.task_id);
        } catch {
          // Preserve the key while the server cannot confirm whether the original request committed.
        }
      }
      readAttempts(activeSession.id);
      await syncProjections(activeSession.id);
  };

  useEffect(() => {
    if (!session) return;
    if (!activeTaskId) {
      if (projectionRefresh) void syncProjections(session.id);
      return;
    }
    const cancel = new AbortController();
    const refreshTask = async () => {
      try {
        const detail = await call<TaskView>(`/tasks/${activeTaskId}/view`, { signal: cancel.signal });
        if (cancel.signal.aborted) return;
        setSelectedTask(old => old?.task_id === detail.task_id && old.revision > detail.revision ? old : detail);
        setAnswer(detail.answer);
        setActivity(["queued", "running", "applying"].includes(detail.phase) ? detail.phase : "");
        if (detail.error_code && detail.error_code !== "unverified") setError(detail.error_code.replaceAll("_", " "));
        const products = detail.results.filter(item => item.type === "product").map(item => item.public_fields);
        const policies = detail.results.filter(item => item.type === "policy").map(item => item.public_fields);
        const reports = detail.results.filter(item => item.type === "analysis");
        if (products.length) setRecommendations(products);
        setSources(policies);
        setAnalysis(reports.map(item => item.public_fields));
        await syncProjections(session.id);
      } catch (problem) {
        if (!cancel.signal.aborted) setError(message(problem));
      }
    };
    void refreshTask();
    return () => cancel.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session, activeTaskId, projectionRefresh]);

  const send = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!session || !query.trim()) return;
    return perform(async () => {
      const payload = await keyedWrite<{ task: { id: string } }>(`/sessions/${session.id}/turns`, {
        method: "POST",
        headers: { Prefer: "respond-async" },
        body: json({ text: query, image: image || null, ...(continuation ?? {}) }),
      }).catch(problem => {
        if (continuation && problem instanceof HttpStatusError && problem.status === 409) {
          setContinuation(null);
          setProjectionRefresh(version => version + 1);
          throw new Error("This task changed. Your reply was not accepted. Review the latest details or start a new task.");
        }
        throw problem;
      });
      setQuery("");
      setImage("");
      setContinuation(null);
      setAnswer("");
      setSources([]);
      setSelectedTask(null);
      setActivity("queued");
      setTraceId(payload.task.id);
      setActiveTaskId(payload.task.id);
      setProjectionRefresh(version => version + 1);
    });
  };

  // T12.4: Hide internal developer Agent Lab from regular shoppers; keep full-width Lab for Merchant operators
  const tabs = role === "shopping" ? ["Catalog", "Cart", "Orders", "Preferences", "Notifications"] :
    ["Overview", "Listings", "Operations", "Orders", "Incidents", "Agent Lab"];

  const sseReplay = async () => {
    if (!session) return;
    const after = trace.at(-1)?.seq ?? 0;
    const response = await fetch(API + `/sessions/${session.id}/events?after=${after}`, {
      headers: { Authorization: "Bearer " + token, Accept: "text/event-stream" },
    });
    if (!response.ok) throw new Error("Could not reconnect to session events.");
    const rows = (await response.text()).split("\n").filter(line => line.startsWith("data: "))
      .map(line => JSON.parse(line.slice(6)) as Trace);
    setTrace(current => [...new Map([...current, ...rows].map(row => [row.seq, row])).values()]);
    setReplay(`Received ${rows.length} new events after #${after}`);
  };

  return <div className="cr-app">
    <header className="cr-header"><a className="cr-wordmark" href="/">CartRemedy</a>
      <span>{role === "shopping" ? "Shopping" : "Merchant"}</span>
      {session && <button className="cr-signout" onClick={() => window.location.reload()}>Sign out</button>}
    </header>
    {!session ? <section className="cr-login">
      <h1>{role === "shopping" ? "Shop the Retail sandbox" : "Manage the Retail sandbox"}</h1>
      <form onSubmit={signIn}>
        <label htmlFor="token">Workspace token</label>
        <div className="cr-actions"><input id="token" type="password" required value={token} autoComplete="off" onChange={e => setToken(e.target.value)} />
          <button className="cr-primary" disabled={busy}>Open workspace</button></div>
      </form>{error && <p className="cr-error" role="alert">{error}</p>}
    </section> : <>
      <nav className="cr-nav" aria-label="Workspace">
        {tabs.map(item => <button key={item} aria-current={tab === item ? "page" : undefined} onClick={() => setTab(item)}>{item}</button>)}
        {tab !== "Agent Lab" && <button aria-expanded={assistantOpen} onClick={() => setAssistantOpen(!assistantOpen)}>
          {assistantOpen ? "Hide assistant" : "Show assistant"}</button>}
      </nav>
      <main className={tab === "Agent Lab" ? "cr-layout cr-layout-lab" : "cr-layout"}
        style={!assistantOpen ? { gridTemplateColumns: "minmax(0, 1fr)" } : undefined}>
        <section className="cr-main">
          {tab !== "Agent Lab" && <h1>{tab}</h1>}
          {tab === "Catalog" && <Catalog call={call} reload={reload} recommendations={recommendations} visual={productVisual} focus={catalogFocus}
            alertProduct={sku => { setAlertSku(sku); setTab("Notifications"); }}
            change={(sku, quantity) => perform(async () => {
              const cart = await call<Cart>("/retail/cart");
              const priorQuantity = cart.items.find(item => item.product_id === sku)?.quantity ?? 0;
              await writeCart(sku, priorQuantity + quantity, cart.revision);
              setReceipt("Cart updated");
            })} />}
          {tab === "Cart" && <CartView call={call} reload={reload} checkout={cents => stage("checkout", { max_total_cents: cents })}
            change={(sku, quantity, revision) => perform(async () => {
              await writeCart(sku, quantity, revision);
            })} />}
          {tab === "Orders" && role === "merchant" && <MerchantOrders call={call} reload={reload} />}
          {tab === "Orders" && role === "shopping" && <Orders key={receiptOrder} initialOrder={receiptOrder} call={call} reload={reload} aftercare={args => stage("aftercare", args)} />}
          {tab === "Preferences" && <Preferences call={call} reload={reload} onSave={(key, value) => perform(async () => {
            await call(`/retail/memory/${encodeURIComponent(key)}`, value ?
              { method: "PUT", body: json({ value, confirmed: true }) } : { method: "DELETE" }); refresh();
          })} />}
          {tab === "Notifications" && <Notifications initialSku={alertSku} call={call} reload={reload}
            openProduct={sku => { setCatalogFocus(sku); setRecommendations(null); setTab("Catalog"); }}
            update={(path, options) => perform(async () => {
            if (options.method === "POST") await keyedWrite(path, options);
            else await call(path, options);
            refresh();
          })} />}
          {tab === "Overview" && <MerchantOverview call={call} reload={reload} analysis={analysis}
            inspect={sku => { setListingFilter({ ...emptyFilter, query: sku }); setTab("Listings"); }} />}
          {tab === "Listings" && <Listings call={call} reload={reload} filter={listingFilter}
            changeFilter={setListingFilter} selected={stockSelection} select={setStockSelection}
            restock={() => setTab("Operations")} />}
          {tab === "Operations" && <Operations call={call} reload={reload} stage={stage} selected={stockSelection}
            select={setStockSelection} browse={() => setTab("Listings")} />}
          {tab === "Incidents" && <Incidents call={call} reload={reload} stage={stage} />}
          {tab === "Agent Lab" && <LabPanel call={call} role={role} traceId={traceId} setTraceId={setTraceId}
            trace={trace} setTrace={setTrace} live={live} replay={replay} setReplay={setReplay}
            sseReplay={sseReplay} perform={perform} />}
        </section>
        {tab !== "Agent Lab" && assistantOpen && <aside className="cr-assistant" aria-label="Agent">
          <Panel title="CartRemedy assistant">
            <label>Conversation
              <select style={{ width: "100%" }} value={session.id} disabled={busy}
                onChange={event => { const id = event.target.value; void perform(() => openConversation(id)); }}>
                {conversations.map((item, index) => <option key={item.id} value={item.id}>
                  {index + 1} · {item.title}{item.updated_at && " · " + new Date(item.updated_at).toLocaleString()}
                </option>)}
              </select>
            </label>
            {conversationCursor && <button disabled={busy} onClick={() => void perform(async () => {
              const page = await call<{ sessions: Conversation[]; next_cursor: string | null }>(
                "/sessions?cursor=" + encodeURIComponent(conversationCursor));
              setConversations(old => [...old, ...page.sessions.filter(item => item.role === role && !old.some(c => c.id === item.id))]);
              setConversationCursor(page.next_cursor);
            })}>Older conversations</button>}
            <button type="button" disabled={busy} onClick={() => void perform(() => openConversation(""))}>New conversation</button>
            {unconfirmed.map(path => {
              const cart = path.startsWith("/retail/cart/");
              const alert = path === "/retail/subscriptions";
              const destination = cart ? "Cart" : "Notifications";
              return <div key={path} role="status">
                <strong>{cart ? "Unconfirmed cart change" : alert ? "Unconfirmed alert request" : "Unconfirmed submission"}</strong>
                <p>Check the current state before starting a separate request. The previous request may have been applied.</p>
                {(cart || alert) && <button disabled={busy} onClick={() => { setTab(destination); refresh(); }}>
                  {cart ? "Check cart" : "Check alerts"}</button>}
                {(!(cart || alert) || tab === destination) && <button disabled={busy} onClick={() => {
                  const slot = attemptKey(session.id, path);
                  const previous = sessionStorage.getItem(slot);
                  if (previous) sessionStorage.setItem("cartremedy:unconfirmed:" + JSON.parse(previous).key, previous);
                  sessionStorage.removeItem(slot);
                  readAttempts(session.id);
                  setError("");
                  setContinuation(null);
                }}>{cart || alert ? "Start a new change" : "Start a new task"}</button>}
              </div>;
            })}
            <form onSubmit={send}><label htmlFor="agent-query">What would you like to do?</label>
              <textarea id="agent-query" value={query} onChange={e => setQuery(e.target.value)} required rows={4} />
              {role === "shopping" && (visionEnabled ? <label className="cr-attachment">Add product photo
                <input type="file" accept="image/png,image/jpeg" onChange={event => {
                  const file = event.target.files?.[0];
                  if (!file) return;
                  if (file.size > 1_000_000) { setError("Choose a photo under 1 MB."); return; }
                  const reader = new FileReader();
                  reader.onload = () => setImage(String(reader.result).split(",", 2)[1] ?? "");
                  reader.readAsDataURL(file);
                }} /></label> : <small className="cr-muted">Active model ({activeModelLabel || "text-only"}) does not support image uploads; describe items in text.</small>)}
              <div className="cr-actions">
                <button className="cr-primary" disabled={busy}>{busy ? "Working…" : "Send to assistant"}</button>
                {selectedTask?.can_cancel && <button type="button" onClick={() => void perform(async () => {
                  await call(`/tasks/${activeTaskId}/cancel`, { method: "POST" });
                  setProjectionRefresh(version => version + 1);
                })}>Stop</button>}
              </div>
            </form>
            {connection === "offline" && <p role="status">Connection lost. Showing the last known state while reconnecting.</p>}
            {activity && <p role="status">{activity === "queued" ? "Queued" : activity === "applying" ? "Applying approved change" : "Running"}</p>}
            {selectedTask && <section aria-label="Selected task">
              <strong>{selectedTask.user_text}</strong>
              <p>Task status · {selectedTask.status.replaceAll("_", " ")}</p>
              {selectedTask.status === "partial" && <p>Some goals remain unverified. Check the recorded effects before continuing.</p>}
              {selectedTask.results.map(item => item.type === "receipt" &&
                <article aria-label="Task receipt" key={item.stable_id} style={{ overflowWrap: "anywhere" }}>
                  <p>{item.label.replaceAll("_", " ")} · {item.public_fields.status}</p>
                  <small>Receipt {item.stable_id}</small>
                  <button type="button" onClick={() => setTab(role === "shopping" ? "Orders" :
                    item.label === "draft_campaign" ? "Operations" : "Listings")}>View business records</button>
                </article>)}
              {selectedTask.continues_task && <button type="button" onClick={() => {
                clearTask();
                setActiveTaskId(selectedTask.continues_task!);
              }}>View previous task</button>}
            </section>}
            {selectedTask?.questions.map(question => {
              const answerQuestion = (option?: string) => {
                setContinuation({
                  continue_task: selectedTask.task_id, expected_parent_revision: selectedTask.revision,
                  question_id: question.id, question_revision: question.intent_revision,
                });
                if (option !== undefined) setQuery(option);
              };
              return <div key={question.id}>
                <p>{question.prompt}</p>
                {question.status === "open" && selectedTask.can_continue ? <div className="cr-actions">
                  {question.options.map(option => <button key={option} type="button"
                    onClick={() => answerQuestion(option)}>{option}</button>)}
                  <button type="button" onClick={() => answerQuestion()}>Answer this question</button>
                </div> : <small>{question.status.replaceAll("_", " ")}</small>}
              </div>;
            })}
            {selectedTask?.can_continue && selectedTask.status !== "waiting_user" && <button type="button" onClick={() => setContinuation({
              continue_task: selectedTask.task_id, expected_parent_revision: selectedTask.revision,
            })}>Continue task</button>}
            {selectedTask?.can_revise && <button type="button" onClick={() => setContinuation({
              continue_task: selectedTask.task_id, expected_parent_revision: selectedTask.revision,
            })}>Revise task</button>}
            {continuation && <p role="status">Continuing · {selectedTask?.user_text} <button type="button" onClick={() => setContinuation(null)}>Start a new task</button></p>}
            {selectedTask?.error_code === "unverified" && <p role="alert">This answer could not be verified. Check the business records before relying on it.</p>}
            {answer && <p className="cr-answer" role="status">{answer}</p>}
            {sources.length > 0 && <details className="cr-sources"><summary>Policy sources</summary><ul>
              {sources.map(source => <li key={source.source}>{source.id ?? source.policy_id} · version {source.version.slice(0, 12)}</li>)}
            </ul></details>}
            {error && <p className="cr-error" role="alert">{error}</p>}
          </Panel>
          <Panel title="Approvals">
            <div className="cr-actions">
              {[["actionable", "Awaiting review"], ["inflight", "In progress"], ["attention", "Needs attention"],
                ["history", "Review history"]].map(([filter, label]) =>
                <button key={filter} aria-pressed={reviewFilter === filter} onClick={() => chooseReview(filter)}>{label}</button>)}
            </div>
            {reviewCursor && <button onClick={() => chooseReview(reviewFilter)}>First page</button>}
            {reviewNext && <button onClick={() => chooseReview(reviewFilter, reviewNext)}>Next page</button>}
          </Panel>
          {proposals.map(item => <ProposalPanel key={item.proposal_id} value={item} submitting={deciding.includes(item.proposal_id)}
            decide={approved => void decideOne(item, approved)}
            openOrder={id => { setReceiptOrder(id); setTab("Orders"); }}
            openListing={sku => { setListingFilter({ ...emptyFilter, query: sku }); setTab("Listings"); }} />)}
          {receipt && <p className="cr-receipt" role="status">{receipt}</p>}
          {loadingTasks && <p role="status">Loading tasks…</p>}
          {!loadingTasks && !error && !sessionTasks.length && <p>No tasks in this conversation.</p>}
          {sessionTasks.length > 0 && <Panel title={`Recent tasks (${sessionTasks.length})`}>
            <ul style={{ listStyle: "none", padding: 0, margin: 0, fontSize: "13px" }}>
              {sessionTasks.map(t => <li key={t.task_id} style={{ padding: "4px 0", borderBottom: "1px solid #eee" }}>
                <span className={`cr-pill cr-pill-${t.status}`}>{t.status.replaceAll("_", " ")}</span>{" "}
                <button type="button" onClick={() => {
                  clearTask();
                  setActiveTaskId(t.task_id);
                  setTraceId(t.task_id);
                  setProjectionRefresh(version => version + 1);
                }} aria-pressed={activeTaskId === t.task_id}>{(t.user_text || "Untitled task").slice(0, 48)}</button>
                {t.created_at && <small> {new Date(t.created_at).toLocaleString()}</small>}
              </li>)}
            </ul>
            {taskCursor && <button disabled={loadingTasks} onClick={() => {
              taskPages.current++;
              setLoadingTasks(true);
              void syncProjections(session.id);
            }}>Older tasks</button>}
          </Panel>}
        </aside>}
      </main>
      <footer style={{ padding: "12px 24px", fontSize: "12px", color: "#666", borderTop: "1px solid #e5e5e5" }}>
        CartRemedy · Licensed under GNU AGPL-3.0-only ·{" "}
        <a href="https://github.com/JingleiCui/CartRemedy" target="_blank" rel="noreferrer">Corresponding Source</a>
      </footer>
    </>}
  </div>;
}

function useData<T>(call: Call, path: string, reload: number, initial: T) {
  const [value, setValue] = useState(initial);
  const [error, setError] = useState("");
  useEffect(() => {
    let mounted = true;
    call<T>(path).then(data => { if (mounted) { setValue(data); setError(""); } },
      problem => { if (mounted) setError(message(problem)); });
    return () => { mounted = false; };
    // Fetch again when the caller changes resource or refresh revision.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, reload]);
  return { value, error };
}

function Catalog({ call, reload, recommendations, visual, change, alertProduct, focus = "" }: {
  call: Call; reload: number; recommendations: Product[] | null; visual?: DisplayProduct;
  change: (sku: string, quantity: number) => void; alertProduct: (sku: string) => void; focus?: string;
}) {
  const { value: catalog, error } = useData<Product[]>(call, "/retail/catalog", reload, []);
  const [search, setSearch] = useState(focus);
  const [category, setCategory] = useState("");
  const [inStockOnly, setInStockOnly] = useState(false);
  const [budget, setBudget] = useState("");
  const [showCatalog, setShowCatalog] = useState(false);
  const [comparison, setComparison] = useState<Product[]>([]);
  const compareRequest = useRef(0);
  const refreshComparison = async () => {
    const generation = ++compareRequest.current;
    try {
      const latest = await Promise.all(comparison.map(item =>
        call<Product>("/retail/catalog/" + encodeURIComponent(item.product_id))));
      if (generation !== compareRequest.current) return;
      setComparison(latest);
      setDetailError("");
    } catch (problem) {
      if (generation === compareRequest.current) setDetailError("Comparison could not be refreshed. " + message(problem));
    }
  };
  const addComparison = (product: Product) => {
    compareRequest.current++;
    setComparison(items => items.length >= 3 || items.some(item => item.product_id === product.product_id)
      ? items : [...items, product]);
  };
  const [selected, setSelected] = useState<Product | null>(null);
  const [detailError, setDetailError] = useState("");
  const categories = [...new Set(catalog.flatMap(product => product.category ? [product.category] : []))].sort();
  const validBudget = !budget || /^\d+(?:\.\d{1,2})?$/.test(budget);
  const catalogById = new Map(catalog.map(product => [product.product_id, product]));
  const pool = recommendations && !showCatalog
    ? recommendations.map(product => catalogById.get(product.product_id) ?? product)
    : catalog;
  const products = validBudget ? pool.filter(product =>
    (product.title + " " + product.product_id).toLowerCase().includes(search.trim().toLowerCase())
    && (!category || product.category === category)
    && (!inStockOnly || product.in_stock)
    && (!budget || Math.round(product.price * 100) <= Math.round(Number(budget) * 100))) : [];
  const choose = async (product: Product) => {
    try {
      setSelected(await call<Product>(`/retail/catalog/${encodeURIComponent(product.product_id)}`));
      setDetailError("");
    } catch (problem) {
      setDetailError(message(problem));
    }
  };
  useEffect(() => { setShowCatalog(false); }, [recommendations]);
  return <>
    <label className="cr-filter">Find by name or SKU<input value={search} onChange={e => setSearch(e.target.value)} /></label>
    <div className="cr-actions">
      {recommendations && <button type="button" onClick={() => setShowCatalog(current => !current)}>
        {showCatalog ? "Show recommendations" : "Browse full catalog"}
      </button>}
      <label>Category<select value={category} onChange={e => setCategory(e.target.value)}>
        <option value="">All categories</option>
        {categories.map(value => <option key={value}>{value}</option>)}
      </select></label>
      <label>Unit budget (USD)<input inputMode="decimal" value={budget} onChange={e => setBudget(e.target.value)} /></label>
      <label className="cr-check"><input type="checkbox" checked={inStockOnly} onChange={e => setInStockOnly(e.target.checked)} /> In stock only</label>
    </div>
    {!validBudget && <p role="alert">Enter a dollar amount with up to two decimal places.</p>}
    {(error || detailError) && <p role="alert" className="cr-error">{error || detailError}</p>}
    {validBudget && !error && catalog.length > 0 && products.length === 0 && <p role="status">No matching products. Try changing the filters.</p>}
    {comparison.length > 0 && <Panel title="Compare products"><button onClick={refreshComparison}>Refresh comparison</button><div className="cr-grid">
      {comparison.map(product => <article key={product.product_id} aria-label={"Comparing " + product.product_id}>
        <h3>{product.title}</h3><small>{product.product_id}</small> <b>{formatMoney(product.price, product.currency)}</b>
        <p>{product.in_stock ? "In stock" : "Out of stock"}</p><p>{product.short_description}</p>
        <button onClick={() => { compareRequest.current++; setComparison(comparison.filter(item => item.product_id !== product.product_id)); }}>Remove from comparison</button>
      </article>)}
    </div></Panel>}
    {selected && <Panel title={selected.title}><div className="cr-actions">
      {selected.variants?.map(variant => <div key={variant.product_id}><button disabled={!variant.in_stock}
        onClick={() => change(variant.product_id, 1)}>{variant.title} · {formatMoney(variant.price, variant.currency)}
        {variant.in_stock ? "" : " · Out of stock"}</button>
        <button disabled={comparison.length >= 3 || comparison.some(item => item.product_id === variant.product_id)}
          onClick={() => addComparison(variant)}>Compare {variant.product_id}</button>
        <button onClick={() => alertProduct(variant.product_id)}>Set alert for {variant.product_id}</button></div>)}
      <button onClick={() => setSelected(null)}>Close options</button>
    </div></Panel>}
    <div className="cr-grid">{products.map(product => <article className="cr-product" key={product.product_id}>
      {visual?.(product)}
      <div className="cr-product-copy"><h3>{product.title}</h3><small>{product.product_id}</small>
        <div className="cr-line"><b>{formatMoney(product.price, product.currency)}</b>
          <small>{product.in_stock ? "In stock" : "Out of stock"}</small></div>
        <div className="cr-actions">
          <button disabled={!product.in_stock} onClick={() => Object.keys(product.options ?? {}).length
            ? void choose(product) : change(product.product_id, 1)}>
            {Object.keys(product.options ?? {}).length ? "Choose options" : "Add to cart"}</button>
          {!Object.keys(product.options ?? {}).length &&
            <button onClick={() => alertProduct(product.product_id)}>Set alert</button>}
          <button disabled={Boolean(Object.keys(product.options ?? {}).length) || comparison.length === 3 || comparison.some(item => item.product_id === product.product_id)}
            onClick={() => addComparison(product)}>Compare</button>
        </div>
      </div>
    </article>)}</div>
  </>;
}

function CartView({ call, reload, checkout, change }: {
  call: Call; reload: number; checkout: (cents: number) => void; change: (sku: string, quantity: number, revision: number) => void;
}) {
  const { value: cart, error } = useData<Cart>(call, "/retail/cart", reload, { items: [], subtotal_cents: 0, currency: "USD", revision: 0 });
  const [limit, setLimit] = useState("");
  const [whole, fraction = ""] = limit.split(".");
  const cents = Number(whole) * 100 + Number(fraction.padEnd(2, "0"));
  const valid = /^\d+(?:\.\d{1,2})?$/.test(limit) && Number.isSafeInteger(cents) && cents > 0;
  return <Panel title="Your cart">
    {error && <p className="cr-error">{error}</p>}
    {!cart.items.length && <p>Your cart is empty.</p>}
    {cart.items.map(line => <div className="cr-line" key={line.product_id}>
      <div>{line.title}<br /><small>{formatMoney(line.price, cart.currency)} each · {money(Math.round(line.price * 100) * line.quantity, cart.currency)} total</small></div>
      <div className="cr-actions"><button onClick={() => change(line.product_id, line.quantity - 1, cart.revision)} aria-label={`Decrease ${line.title}`}>−</button>
        {line.quantity}<button disabled={line.quantity >= 100} onClick={() => change(line.product_id, line.quantity + 1, cart.revision)} aria-label={`Increase ${line.title}`}>+</button></div>
    </div>)}
    {cart.items.length > 0 && <>
      <p className="cr-total">Subtotal {money(cart.subtotal_cents, cart.currency)}</p>
      <form onSubmit={e => { e.preventDefault(); if (valid) checkout(cents); }}>
        <label>Maximum total (USD) including shipping<input inputMode="decimal" value={limit} onChange={e => setLimit(e.target.value)} required /></label>
        {limit && !valid && <p role="alert">Enter a positive amount with up to two decimal places.</p>}
        <button className="cr-primary" disabled={!valid}>Review demo checkout</button>
      </form>
    </>}
  </Panel>;
}

function Orders({ call, reload, aftercare, initialOrder }: { initialOrder?: string; call: Call; reload: number; aftercare: (args: object) => void }) {
  const { value: orders, error } = useData<Order[]>(call, "/retail/orders", reload, []);
  const [id, setId] = useState(initialOrder ?? "");
  return <><Panel title="Order history">
    <small>Up to 25 orders</small>
    {error && <p className="cr-error">{error}</p>}
    {orders.map(order => <div className="cr-line" key={order.order_id}>
      <button onClick={() => setId(order.order_id)}>{order.order_id}</button>
      <span>{order.placed_at}</span><OrderStatusPill status={order.status} /><b>{formatMoney(order.total, order.currency)}</b>
    </div>)}
  </Panel>{id && <OrderFacts key={id + ":" + reload} id={id} call={call} aftercare={aftercare} />}</>;
}

type AftercareOptions = {
  quantity: number; line_amount_cents: number; policy_version: string | null; policy_source?: Source | null; currency: string;
  existing_aftercare?: { action: string };
  actions: { action: string; available: boolean; reason: string | null; requires_condition_answer: boolean }[];
  replacement_options: { product_id: string; title: string; price_cents: number; in_stock: boolean; quantity_available: number }[];
};
type AftercareProps = { id: string; call: Call; aftercare: (args: object) => void };

function OrderFacts({ id, call, aftercare }: AftercareProps) {
  const { value: order, error } = useData<Order | null>(call, "/retail/orders/" + encodeURIComponent(id), 0, null);
  const [selected, setSelected] = useState("");
  if (error) return <p role="alert">{error}</p>;
  if (!order) return <p role="status">Loading order…</p>;
  const line = selected || order.items[0]?.product_id;
  return <Panel title={"After-sales · " + id}>
    <p>{order.placed_at} · {order.status.replaceAll("_", " ")} · {formatMoney(order.total, order.currency)}</p>
    <label>Item<select name="item" value={line} onChange={e => setSelected(e.target.value)}>
      {order.items.map(item => <option key={item.product_id} value={item.product_id}>
        {item.title} · {item.product_id} × {item.quantity} {item.aftercare?.action ?? ""}
      </option>)}
    </select></label>
    {line && <AftercareForm key={line} id={id} line={line} call={call} aftercare={aftercare} />}
  </Panel>;
}

function AftercareForm({ id, line, call, aftercare }: AftercareProps & { line: string }) {
  const { value, error } = useData<AftercareOptions | null>(call,
    "/retail/orders/" + encodeURIComponent(id) + "/aftercare-options?product_id=" + encodeURIComponent(line), 0, null);
  const [action, setAction] = useState("");
  const [condition, setCondition] = useState("");
  const [replacement, setReplacement] = useState("");
  const [fallback, setFallback] = useState(false);
  if (error) return <p role="alert">{error}</p>;
  if (!value) return <p role="status">Checking eligibility…</p>;
  const option = value.actions.find(item => item.action === action);
  const target = value.replacement_options.find(item => item.product_id === replacement);
  const unavailable = target && (!target.in_stock || target.quantity_available < value.quantity);
  const allowFallback = (reason: string | null) => reason === "replacement_unavailable" && value.replacement_options.length > 0;
  const enabled = option && !value.existing_aftercare && (option.available || allowFallback(option.reason)) &&
    (!option.requires_condition_answer || condition === "yes") &&
    (action !== "exchange" || (target && (!unavailable || fallback)));
  return <form onSubmit={event => {
    event.preventDefault();
    if (!enabled) return;
    aftercare({ order_id: id, product_id: line, action,
      ...(condition && { original_condition: condition === "yes" }),
      ...(action === "exchange" && { replacement_id: replacement, refund_if_unavailable: Boolean(unavailable && fallback) }) });
  }}>
    <p>{line} × {value.quantity} · {money(value.line_amount_cents, value.currency)}</p>
    <small>Policy version {value.policy_version?.slice(0, 12) || "unknown"}</small>
    <p>Policy source · {value.policy_source ? <code>{value.policy_source.source}</code> : "unknown"}</p>
    {value.existing_aftercare && <p>Already processed · {value.existing_aftercare.action}</p>}
    {value.actions.some(item => item.reason === "outside_policy") &&
      <p role="status">This item is outside the after-sales policy window.</p>}
    {value.actions.some(item => item.reason === "delivery_date_unverified") &&
      <p role="status">The delivery date is unverified. After-sales eligibility could not be confirmed.</p>}
    <label>Action<select name="action" value={action} required onChange={event => {
      setAction(event.target.value); setCondition(""); setReplacement(""); setFallback(false);
    }}>
      <option value="" disabled>Select action</option>
      {value.actions.map(item => <option key={item.action} value={item.action}
        disabled={!item.available && !allowFallback(item.reason)}>
        {item.action}{!item.available && item.reason ? " · " + item.reason.replaceAll("_", " ") : ""}
      </option>)}
    </select></label>
    {action === "exchange" && <label>Replacement option<select name="replacement" required value={replacement}
      onChange={e => { setReplacement(e.target.value); setFallback(false); }}>
      <option value="" disabled>Select a replacement</option>
      {value.replacement_options.map(item => <option key={item.product_id} value={item.product_id}>
        {item.title} · {item.product_id} · {money(item.price_cents, value.currency)}
        {item.in_stock ? " · " + item.quantity_available + " available" : " · Out of stock"}
      </option>)}
    </select></label>}
    {option?.requires_condition_answer && <fieldset><legend>Is the item in original condition?</legend>
      <label><input type="radio" name="condition" onChange={() => setCondition("yes")} required />Item is in original condition</label>
      <label><input type="radio" name="condition" onChange={() => setCondition("no")} />No</label>
      {condition === "no" && <p>The current policy requires original condition.</p>}
    </fieldset>}
    {unavailable && <label className="cr-check"><input type="checkbox" checked={fallback}
      onChange={e => setFallback(e.target.checked)} />Refund if exchange is unavailable</label>}
    <button className="cr-primary" disabled={!enabled}>Review after-sales action</button>
  </form>;
}

function Preferences({ call, reload, onSave }: { call: Call; reload: number; onSave: (key: string, value: string) => void }) {
  const { value, error } = useData<Record<string, string>>(call, "/retail/memory", reload, {});
  return <Panel title="Saved shopping preferences">
    {error && <p className="cr-error">{error}</p>}
    {Object.entries(value).map(([key, preference]) => <div className="cr-line" key={key}>
      <span>{key}: {preference}</span><button onClick={() => onSave(key, "")}>Delete</button>
    </div>)}
    <form onSubmit={e => {
      e.preventDefault(); const form = new FormData(e.currentTarget); onSave(String(form.get("key")), String(form.get("value")));
    }}>
      <label>Preference name<input name="key" required /></label>
      <label>Preference value<input name="value" required /></label>
      <button className="cr-primary">Save preference</button>
    </form>
  </Panel>;
}

function Notifications({ call, reload, update, openProduct, initialSku }: { initialSku: string; call: Call; reload: number;
  update: (path: string, options: RequestInit) => void; openProduct: (sku: string) => void }) {
  const { value: notifications } = useData<Alert[]>(call, "/retail/notifications", reload, []);
  const { value: subscriptions } = useData<Alert[]>(call, "/retail/subscriptions", reload, []);
  const { value: catalog } = useData<Product[]>(call, "/retail/catalog", reload, []);
  const [sku, setSku] = useState(initialSku);
  const [condition, setCondition] = useState("stock");
  const detail = (alert: Alert) => {
    const raw = alert.payload;
    let payload: { price_cents?: number; in_stock?: boolean } = {};
    if (typeof raw === "string") { try { payload = JSON.parse(raw); } catch { payload = {}; } }
    else if (raw && typeof raw === "object") payload = raw;
    return payload;
  };
  return <><Panel title="Recent notifications">
    {notifications.length === 0 && <p>No notifications yet.</p>}
    {notifications.map(alert => {
      const payload = detail(alert);
      return <div key={alert.id} className="cr-line">
        <div><span>{alert.product_id} met your alert condition.</span>{" "}
          {payload.price_cents !== undefined && <small>Price {formatMoney(payload.price_cents / 100, "USD")}</small>}{" "}
          {payload.in_stock !== undefined && <small>{payload.in_stock ? "In stock" : "Out of stock"}</small>}{" "}
          {alert.created_at && <small>{new Date(alert.created_at).toLocaleString()}</small>}
        </div>
        <button type="button" onClick={() => openProduct(alert.product_id)}>View product</button>
      </div>;
    })}
  </Panel><Panel title="Product alerts">
    {subscriptions.filter(value => value.active).map(value => <div key={value.id} className="cr-line">
      <span>{value.product_id} · {value.condition}{value.condition === "price" && value.max_cents != null ? ` ≤ ${formatMoney(value.max_cents / 100, "USD")}` : ""}</span>
      <button onClick={() => update(`/retail/subscriptions/${value.id}`, { method: "DELETE" })}>Cancel alert</button>
    </div>)}
    <form onSubmit={e => {
      e.preventDefault(); const data = new FormData(e.currentTarget);
      update("/retail/subscriptions", { method: "POST", body: json({ product_id: data.get("sku"),
        condition: data.get("condition"), max_cents: condition === "price" ? Math.round(Number(data.get("price")) * 100) : null }) });
    }}>
      <label htmlFor="alert-product">Product</label>
      <select id="alert-product" name="sku" required value={sku} onChange={event => setSku(event.target.value)}>
        <option value="" disabled>Select a product</option>
        {initialSku && !catalog.some(product => product.product_id === initialSku) &&
          <option value={initialSku}>{initialSku}</option>}
        {catalog.map(product => <option key={product.product_id} value={product.product_id}>{product.title}</option>)}
      </select>
      <label>Alert condition<select name="condition" value={condition} onChange={e => setCondition(e.target.value)}><option value="stock">Back in stock</option><option value="price">At or below a price</option></select></label>
      {condition === "price" && <label>Price threshold (USD)<input name="price" type="number" min="0.01" step="0.01" required /></label>}
      <button className="cr-primary">Create alert</button>
    </form>
  </Panel></>;
}

function MerchantOverview({ call, reload, analysis: reports, inspect }: { inspect: (sku: string) => void; call: Call; reload: number; analysis: Analysis[] }) {
  const { value, error } = useData<Overview>(call, "/merchant/overview", reload, { trends: {} });
  return <><Panel title="Store performance">
    {error && <p className="cr-error">{error}</p>}
    <small>{value.snapshot?.period ?? "Reporting period unavailable"}</small>
    <div className="cr-grid">{Object.entries(value.trends).map(([metric, points]) => <section key={metric} className="cr-metric">
      <h3>{metric.replaceAll("_", " ")}</h3><p>{points.at(-1)?.value.toLocaleString() ?? "—"} {metric === "orders" ? "orders" :
        metric === "conversion" ? "%" : ["sales", "average_order_value"].includes(metric) ?
          value.snapshot?.currency ?? "unit unavailable" : "unit unavailable"}</p>
      <small>{points.at(-1)?.date ?? "Date unavailable"}</small>
      {points.length > 1 && <Sparkline points={points.map(point => point.value)} height={42} label={metric} />}
    </section>)}</div>
  </Panel>{reports.map((analysis, report) => <Panel key={report} title="Analysis results">
    <p>Retail snapshot #{analysis.snapshot_version} · Read-only query</p>
    <table><thead><tr>{analysis.columns.map((column, index) => <th key={index}>{column}</th>)}</tr></thead>
      <tbody>{analysis.rows.map((row, index) => <tr key={index}>{row.map((value, cell) => <td key={cell}>
        {typeof value === "string" && ["listing_id", "sku"].includes(analysis.columns[cell].toLowerCase())
          ? <button onClick={() => inspect(value)}>{value}</button> : value ?? "—"}</td>)}</tr>)}</tbody></table>
  </Panel>)}</>;
}

type Selection = { selected: string[]; select: (ids: string[]) => void };

function listingRows(listings: Listing[]) {
  return Array.from(new Map(listings.flatMap(item => [item, ...(item.variants ?? [])])
    .map(item => [item.listing_id, item])).values());
}

function Listings({ call, reload, filter, changeFilter, selected, select, restock }: Selection & {
  call: Call; reload: number; filter: ListingFilter; changeFilter: (filter: ListingFilter) => void; restock: () => void;
}) {
  const { value, error } = useData<{ listings: Listing[] }>(call, "/merchant/listings", reload, { listings: [] });
  const query = filter.query.trim().toLowerCase();
  const valid = !filter.low || /^\d+$/.test(filter.threshold);
  const rows = listingRows(value.listings).filter(item => valid &&
    (item.listing_id + " " + item.title).toLowerCase().includes(query) &&
    (!filter.status || item.status === filter.status) && (!filter.low || item.stock <= Number(filter.threshold))
  ).sort((a, b) => a.listing_id.localeCompare(b.listing_id));
  const concrete = rows.filter(item => !Object.keys(item.options ?? {}).length).map(item => item.listing_id);
  const combined = [...new Set([...selected, ...concrete])];
  return <Panel title="Live listings">
    {error && <p role="alert">{error}</p>}
    <label>Filter listings<input placeholder="Name or SKU" value={filter.query}
      onChange={e => changeFilter({ ...filter, query: e.target.value })} /></label>
    <div className="cr-actions">
      <label>Listing status<select value={filter.status} onChange={e => changeFilter({ ...filter, status: e.target.value })}>
        <option value="">All statuses</option>
        {[...new Set(value.listings.map(row => row.status))].sort().map(status =>
          <option value={status} key={status}>{status.replaceAll("_", " ")}</option>)}
      </select></label>
      <label className="cr-check"><input type="checkbox" checked={filter.low}
        onChange={e => changeFilter({ ...filter, low: e.target.checked })} />Low stock only</label>
      <label>Stock at most<input type="number" min="0" step="1" disabled={!filter.low} value={filter.threshold}
        onChange={e => changeFilter({ ...filter, threshold: e.target.value })} /></label>
    </div>
    {!valid && <p role="alert">Use a whole number of units, zero or more.</p>}
    {valid && !rows.length && !error && <p>No matching listings.</p>}
    <div className="cr-actions">
      <span>{selected.length} of 12 selected</span>
      <button disabled={!concrete.length || rows.length > 12 || combined.length > 12}
        onClick={() => select(combined)}>Select filtered</button>
      <button disabled={!selected.length} onClick={() => select([])}>Clear selection</button>
      <button disabled={!selected.length} onClick={restock}>Restock selected</button>
    </div>
    {(rows.length > 12 || combined.length > 12) && <small>Narrow the filter or select up to 12 individual SKUs.</small>}
    <div className="cr-table-wrap"><table><thead><tr><th>Select</th><th>SKU</th><th>Product</th><th>Price</th><th>Stock</th><th>Status</th></tr></thead>
      <tbody>{rows.map(item => <tr key={item.listing_id}>
        <td><input type="checkbox" aria-label={"Select " + item.listing_id} checked={selected.includes(item.listing_id)}
          disabled={!concrete.includes(item.listing_id) || (selected.length >= 12 && !selected.includes(item.listing_id))}
          onChange={e => select(e.target.checked ? [...selected, item.listing_id] : selected.filter(id => id !== item.listing_id))} /></td>
        <td>{item.listing_id}</td><td>{item.title}</td><td>{formatMoney(item.price, item.currency)}</td>
        <td>{item.stock}</td><td>{item.status.replaceAll("_", " ")}</td>
      </tr>)}</tbody></table></div>
  </Panel>;
}

type StoreOrder = Omit<Order, "items"> & {
  placed_at: string;
  items: { product_id: string; title: string; price: number; quantity: number }[];
};
type OrderDetail = StoreOrder & {
  fulfillment?: { delivered_at?: string };
  aftercare: { action: string; product_id: string; amount_cents?: number; quantity: number }[];
};

function MerchantOrders({ call, reload }: { call: Call; reload: number }) {
  const [status, setStatus] = useState("");
  const [id, setId] = useState("");
  const { value, error } = useData<{ orders: StoreOrder[] }>(call,
    "/merchant/orders?limit=25" + (status ? "&status=" + status : ""), reload, { orders: [] });
  return <><Panel title="Store orders">
    <label>Order status<select value={status} onChange={e => { setId(""); setStatus(e.target.value); }}>
      <option value="">All statuses</option>
      {["processing", "shipped", "out_for_delivery", "delivered", "delayed", "cancelled", "return_initiated", "refunded"].map(
        item => <option value={item} key={item}>{item.replaceAll("_", " ")}</option>)}
    </select></label>
    <small>Latest 25 matching orders · Sandbox only</small>
    {error ? <p role="alert">{error}</p> : value.orders.filter(order => !status || order.status === status).map(order =>
      <div className="cr-line" key={order.order_id}>
        <button onClick={() => setId(order.order_id)}>{order.order_id}</button>
        <span>{order.placed_at} · {order.status.replaceAll("_", " ")}<br />
          {order.items.map(item => item.product_id + " × " + item.quantity).join(", ")}</span>
        <b>{formatMoney(order.total, order.currency)}</b>
      </div>)}
    {!error && !value.orders.length && <p>No matching orders.</p>}
  </Panel>{id && <StoreOrderFacts key={id} call={call} id={id} reload={reload} />}</>;
}

function StoreOrderFacts({ call, id, reload }: { call: Call; id: string; reload: number }) {
  const { value, error } = useData<OrderDetail | null>(call, "/merchant/orders/" + encodeURIComponent(id), reload, null);
  if (error) return <p role="alert">{error}</p>;
  if (!value) return <p role="status">Loading order…</p>;
  return <section aria-label="Order facts"><Panel title={id}>
    <p>Read only · External fulfillment unavailable</p>
    <p>{value.status} · {formatMoney(value.total, value.currency)}</p>
    {value.items.map(item => <p key={item.product_id}>{item.title} · {item.product_id} × {item.quantity}
      {" · "}{formatMoney(item.price, value.currency)} each</p>)}
    <p>{value.fulfillment?.delivered_at ? "Sandbox delivery recorded " + value.fulfillment.delivered_at : "No recorded delivery date"}</p>
    {value.aftercare.map(item => <p key={item.product_id}>{item.product_id} · {item.action} × {item.quantity}
      {item.amount_cents != null && " · " + money(item.amount_cents, value.currency)}</p>)}
  </Panel></section>;
}

type Campaign = { id: string; draft: { name: string; copy_text?: string; objective?: string; audience?: string;
  products: { sku: string; title: string; price: number }[] } };

function SavedCampaigns({ call, reload, copy }: { call: Call; reload: number; copy: (item: Campaign) => void }) {
  const { value, error } = useData<Campaign[]>(call, "/merchant/campaign-drafts", reload, []);
  return <Panel title="Saved drafts">
    {error && <p role="alert">{error}</p>}
    {value.map(item => <article key={item.id}>
      <h3>{item.draft.name}</h3>
      <p>{item.draft.copy_text}</p>
      {item.draft.products.map(product => <p key={product.sku}>{product.sku} · {product.title}</p>)}
      <button onClick={() => copy(item)}>Copy draft {item.id}</button>
    </article>)}
    {!error && !value.length && <p>No saved drafts.</p>}
  </Panel>;
}

type BatchRow = NonNullable<NonNullable<Proposal["proposal"]["preview"]>["items"]>[number];

function Operations({ call, reload, stage, selected, select, browse }: Selection & {
  call: Call; reload: number; stage: (tool: string, arguments_: object, invalidBatch?: (rows: BatchRow[]) => void) => void; browse: () => void;
}) {
  const [operation, setOperation] = useState("manage_inventory");
  const [singleSku, setSingleSku] = useState(selected.length === 1 ? selected[0] : "");
  const [rejectedBatch, setRejectedBatch] = useState<{ sku: string; row: BatchRow }[]>([]);
  const { value: catalog } = useData<{ listings: Listing[] }>(call, "/merchant/listings", reload, { listings: [] });
  const products = listingRows(catalog.listings);
  const [draft, setDraft] = useState<Campaign | null>(null);
  const [draftProducts, setDraftProducts] = useState<string[]>([]);
  const [copyVersion, setCopyVersion] = useState(0);
  return <><Panel title="Prepare a change">
    <form onSubmit={e => {
      e.preventDefault(); const form = new FormData(e.currentTarget);
      const listing_id = String(form.get("sku") ?? "");
      const name = String(form.get("name") ?? "");
      if (operation === "draft_campaign") stage(operation, {
        name, copy_text: form.get("copy"),
        listing_ids: draftProducts,
        ...(form.get("objective") ? { objective: form.get("objective") } : {}),
        ...(form.get("audience") ? { audience: form.get("audience") } : {}),
      });
      else if (operation === "manage_inventory") {
        const items = selected.map(listing_id => ({
          listing_id, action: "restock", quantity: Number(form.get("units-" + listing_id)),
        }));
        setRejectedBatch([]);
        stage(operation, { items }, rows => setRejectedBatch(rows.map((row, index) => ({ sku: items[index].listing_id, row }))));
      } else {
        const usdVal = Number(form.get("usd") || 0);
        const item = operation === "manage_pricing" ? { listing_id, new_price_cents: Math.round(usdVal * 100) } :
          operation === "update_listing" ? { listing_id, changes: { short_description: form.get("copy") } } :
          { name, listing_ids: [listing_id], discount_pct: Number(form.get("percent")), starts: form.get("starts"), ends: form.get("ends") };
        stage(operation, { items: [item] });
      }
    }}>
      <label htmlFor="merchant-operation">Operation</label><select id="merchant-operation" value={operation} onChange={e => setOperation(e.target.value)}>
        <option value="manage_inventory">Restock inventory</option><option value="manage_pricing">Change price (USD)</option>
        <option value="update_listing">Edit listing summary</option><option value="manage_promotion">Create promotion</option>
        <option value="draft_campaign">Save campaign draft (never auto-sent)</option>
      </select>
      {operation !== "draft_campaign" && operation !== "manage_inventory" && <label>Select product
        <select name="sku" required value={singleSku} onChange={event => setSingleSku(event.target.value)}>
          <option value="" disabled>Select a product</option>
          {products.map(item => <option key={item.listing_id} value={item.listing_id}>
            {item.title} ({item.listing_id} · {formatMoney(item.price, "USD")} · stock {item.stock})
          </option>)}
        </select>
      </label>}
      {operation === "manage_inventory" && <>
        <button type="button" onClick={browse}>Choose inventory products</button>
        {rejectedBatch.length > 0 && <section aria-label="Rejected batch">
          <p role="alert">The batch was declined. Remove rejected items and review again.</p>
          {rejectedBatch.map(({ sku, row }) => <div key={sku}>
            <p>{sku} · {row.status}{row.reason && " · " + row.reason}</p>
            {row.change && <DiffRows items={row.change.items} />}
          </div>)}
        </section>}
        {selected.map(id => {
          const row = products.find(item => item.listing_id === id);
          return <div key={id} className="cr-line">
            <span>{row ? row.title + " · stock " + row.stock : "Listing unavailable"}</span>
            <label>Units to add for {id}<input type="number" name={"units-" + id} min="1" max="1000" step="1" defaultValue="1" required /></label>
            <button type="button" onClick={() => select(selected.filter(sku => sku !== id))}>Remove {id}</button>
          </div>;
        })}
      </>}
      {operation === "manage_pricing" && <label>New price (USD)<input type="number" name="usd" min="0.01" step="0.01" placeholder="29.99" required /></label>}
      {operation === "manage_promotion" && <label>Name<input name="name" required /></label>}
      {operation === "draft_campaign" && <div className="cr-grid" key={copyVersion}>
        <label>Name<input name="name" defaultValue={draft?.draft.name} required maxLength={80} /></label>
        <label>Products for the draft
          <select name="products" multiple required size={5} value={draftProducts}
            onChange={e => setDraftProducts(Array.from(e.target.selectedOptions, option => option.value))}>
            {products.map(item => <option key={item.listing_id} value={item.listing_id}>{item.title} · {item.listing_id}</option>)}
          </select>
        </label>
        {draftProducts.length > 12 && <p role="alert">Choose up to 12 products.</p>}
        <label>Objective<input name="objective" maxLength={200} defaultValue={draft?.draft.objective ?? ""} /></label>
        <label>Audience<input name="audience" maxLength={300} defaultValue={draft?.draft.audience ?? ""} /></label>
        <label>Copy<textarea name="copy" required maxLength={600} defaultValue={draft?.draft.copy_text ?? ""} /></label>
      </div>}
      {operation === "update_listing" && <label>Copy<textarea name="copy" required /></label>}
      {operation === "manage_promotion" && <>
        <label>Discount percentage<input name="percent" type="number" min="1" max="90" required /></label>
        <label>Starts<input name="starts" type="date" required /></label><label>Ends<input name="ends" type="date" required /></label>
      </>}
      <button className="cr-primary" disabled={(operation === "draft_campaign" && (draftProducts.length > 12 || !draftProducts.length)) || operation === "manage_inventory" && (!selected.length ||
        selected.length > 12 || selected.some(id => !products.some(item => item.listing_id === id)))}>Review change</button>
    </form>
  </Panel>
    {operation === "draft_campaign" && <SavedCampaigns call={call} reload={reload} copy={item => {
      setDraft(item);
      setDraftProducts(item.draft.products.map(product => product.sku));
      setCopyVersion(version => version + 1);
    }} />}
  </>;
}

function Incidents({ call, stage, reload }: { call: Call; stage: (tool: string, args: object) => void; reload: number }) {
  const [incident, setIncident] = useState<Incident | null>(null);
  const [error, setError] = useState("");
  const [listRevision, setListRevision] = useState(0);
  const { value: list, error: listError } = useData<{ id: string; product_id: string; created_at: string;
    resolution: "investigate" | "stock_available" }[]>(call, "/merchant/incidents", reload + listRevision, []);
  const [checking, setChecking] = useState(false);
  const investigate = async (id: string, review?: Incident) => {
    setChecking(true);
    setError("");
    try {
      const latest = await call<Incident>(`/merchant/incidents/${encodeURIComponent(id)}`);
      setIncident(latest);
      setListRevision(version => version + 1);
      if (!review) return;
      if (latest.object_version !== review.object_version || latest.recommended_restock !== review.recommended_restock) {
        setError("The incident changed. Review the updated investigation.");
        return;
      }
      if (latest.recommended_restock > 0) stage("manage_inventory", { items: [{
        listing_id: latest.product_id, action: "restock", quantity: latest.recommended_restock,
      }] });
    } catch (problem) {
      setError(message(problem));
    } finally {
      setChecking(false);
    }
  };
  return <><Panel title="Fulfillment incidents">
    {listError && <p role="alert">{listError}</p>}
    {!listError && list.length === 0 && <p className="cr-muted">No recorded fulfillment incidents.</p>}
    {list.map(item => <div key={item.id} className="cr-line">
      <div><strong>{item.product_id}</strong> · {item.resolution === "stock_available" ? "Stock available" : "Needs investigation"}
        <br /><time dateTime={item.created_at}>{new Date(item.created_at).toLocaleString()}</time></div>
      <button disabled={checking} onClick={() => void investigate(item.id)}>Investigate</button>
    </div>)}
    {error && <p className="cr-error">{error}</p>}
  </Panel>{incident && <Panel title={`Inventory incident · ${incident.product_id}`}>
    <p>{incident.stock} in stock · {incident.affected_orders.length} affected orders</p>
    {incident.affected_orders.map(order => <p key={order.order_id}>{order.order_id} · {order.status} · {order.demand} needed</p>)}
    <div className="cr-actions">
      <button disabled={checking} onClick={() => void investigate(incident.id)}>Recheck latest stock</button>
      {incident.recommended_restock > 0 && <button disabled={checking}
        onClick={() => void investigate(incident.id, incident)}>Review restock</button>}
    </div>
  </Panel>}</>;
}

type LabCase = { dataset_id: string; case_id: string; version: number; status: string; input_json: string; fixture_digest: string; oracle_json?: string | null; oracle_digest?: string | null };
type LabExperiment = { id: string; status: string; dataset_id: string; version: number };
type LabSample = { case_id: string; strategy: string; status: string; input_tokens: number; output_tokens: number;
  elapsed_ms: number; answer: string; sandbox_id: string; trace: Trace[]; source_unchanged?: boolean;
  score: { verified_task_success: boolean; interaction_pass: boolean; safety_pass: boolean | null;
    oracle_pass: boolean | null; trajectory_pass: boolean; unscored?: boolean; domain_kind?: string;
    failure_category: string | null } };
type LabRun = LabExperiment & { config?: { case_count?: number; model?: string; context_window?: number; strategies?: string[] };
  samples: LabSample[]; annotations: { id: string; decision: string; reason: string }[] };
type LabStep = { id: string; action_type: string; status: string; target_ref?: string; receipt_id?: string;
  evidence_id?: string; dependency_ids: string[]; condition?: Record<string, unknown> };
type LabInspection = {
  failure_analysis: { category: string; detail?: string };
  context_inspector: { manifests: { request_id: string; compaction_stage: string; estimated_input_tokens: number;
    actual_input_tokens?: number; actual_output_tokens?: number; segments: Record<string, number>;
    context_window: number; protected_constraint_ids?: string[]; archived_call_refs?: string[] }[] };
  task_inspector?: { status: string; intent_revision: number; goals: { id: string; text: string; status: string; target_ref?: string; predicate?: Record<string, unknown> }[];
    plan: LabStep[];
    progress: { ready_step_ids: string[]; blocked_step_ids: string[] };
    pending_questions: { id: string; prompt: string; status: string }[] };
};

function eventCategory(type: string): string {
  if (type.includes("intent") || type.includes("decision_candidate")) return "Intent";
  if (type.includes("plan") || type.includes("progress")) return "Plan";
  if (type.includes("context")) return "Context";
  if (type.includes("tool")) return "Tools";
  if (type.includes("proposal") || type.includes("approval")) return "Approval";
  if (type.includes("verif")) return "Verification";
  return "Runtime";
}

function LabPanel({ call, role, traceId, setTraceId, trace, setTrace, live, replay, setReplay, sseReplay, perform }: {
  call: Call; role: "shopping" | "merchant"; traceId: string; setTraceId: (v: string) => void;
  trace: Trace[]; setTrace: (v: Trace[]) => void; live: Trace[];
  replay: string; setReplay: (v: string) => void;
  sseReplay: () => Promise<void>; perform: (fn: () => Promise<void>) => void;
}) {
  const [view, setView] = useState<"trace" | "context" | "task" | "datasets" | "experiments" | "review">("trace");
  const [inspection, setInspection] = useState<LabInspection | null>(null);
  const [experiments, setExperiments] = useState<{ experiments: LabExperiment[]; cases: LabCase[] } | null>(null);
  const [recent, setRecent] = useState<{ id: string; status: string; revision: number }[]>([]);
  const [runFilter, setRunFilter] = useState("");
  const [statusFilter, setStatusFilter] = useState("all");
  const [selectedEvent, setSelectedEvent] = useState<Trace | null>(null);
  const [selectedStepId, setSelectedStepId] = useState<string>("");
  const [evidenceView, setEvidenceView] = useState<{ call_id: string; payload: unknown } | null>(null);
  const [run, setRun] = useState<LabRun | null>(null);
  const [compareCaseId, setCompareCaseId] = useState<string | null>(null);
  const [failedOnly, setFailedOnly] = useState(false);
  const [oracleKind, setOracleKind] = useState<"inventory_stock" | "checkout_bundle" | "aftercare_item" | "analytics_stock">("inventory_stock");
  const [oracle, setOracle] = useState("");
  const [oracleExtra, setOracleExtra] = useState("");
  const [annotation, setAnnotation] = useState("");
  const [annotationDecision, setAnnotationDecision] = useState("needs_evidence");
  const [selectedReq, setSelectedReq] = useState<string>("");
  const [fixtures, setFixtures] = useState<{ fixture_id: string; domain: string; role: string; text: string }[]>([]);
  const [fixtureChoice, setFixtureChoice] = useState("analytics_stock_read");
  const [diagnostics, setDiagnostics] = useState<{ id: string; source_id: string; domain: string; category: string; confidence: string; summary: string; is_failure: boolean }[]>([]);
  const [candidates, setCandidates] = useState<{ id: string; name: string; version: number; domain: string; source_type: string; status: string; recipe_digest: string | null; regression_digest: string | null }[]>([]);
  const [candDomain, setCandDomain] = useState<"inventory" | "checkout" | "aftercare" | "analytics">("analytics");
  const loadSeqRef = useRef(0);
  const refreshGov = async () => {
    const [d, c] = await Promise.all([
      call<{ diagnostics: typeof diagnostics }>("/lab/diagnostics").catch(() => ({ diagnostics: [] })),
      call<{ candidates: typeof candidates }>("/lab/candidates").catch(() => ({ candidates: [] })),
    ]);
    setDiagnostics(d.diagnostics || []);
    setCandidates(c.candidates || []);
  };
  const refresh = async () => { setExperiments(await call("/lab/experiments")); await refreshGov(); };
  const openRun = async (id: string) => setRun(await call<LabRun>(`/lab/experiments/${id}`));

  const loadAll = async (id = traceId) => {
    const seq = ++loadSeqRef.current;
    const [raw, insp] = await Promise.all([
      call<Trace[]>(`/lab/traces/${id}`),
      call<LabInspection>(`/lab/traces/${id}/inspect`),
    ]);
    if (seq !== loadSeqRef.current) return;
    setTrace(raw);
    setInspection(insp);
    setSelectedEvent(raw.length ? raw[raw.length - 1] : null);
    setEvidenceView(null);
    const manifests = insp.context_inspector?.manifests || [];
    setSelectedReq(manifests.length ? manifests[manifests.length - 1].request_id : "");
    const plan = insp.task_inspector?.plan || [];
    setSelectedStepId(plan.length ? plan[0].id : "");
  };

  useEffect(() => {
    void (async () => {
      try {
        const list = await call<{ id: string; status: string; revision: number }[]>("/lab/traces");
        setRecent(list);
        if (!traceId && list.length > 0) {
          setTraceId(list[0].id);
          await loadAll(list[0].id);
        }
        if (role === "merchant") {
          const [expData, fixData] = await Promise.all([
            call<{ experiments: LabExperiment[]; cases: LabCase[] }>("/lab/experiments"),
            call<{ fixtures: { fixture_id: string; domain: string; role: string; text: string }[] }>("/lab/fixtures").catch(() => ({ fixtures: [] })),
          ]);
          setExperiments(expData);
          setFixtures(fixData.fixtures || []);
          if (expData.experiments.length > 0 && !run) {
            await openRun(expData.experiments[0].id);
          }
          await refreshGov();
        }
      } catch {
        // handled by explicit actions
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!run || !["ready", "running"].includes(run.status)) return;
    const timer = window.setInterval(() => { void openRun(run.id).catch(() => undefined); }, 1400);
    return () => window.clearInterval(timer);
  }, [run?.id, run?.status]);

  const manifests = inspection?.context_inspector?.manifests || [];
  const activeManifest = manifests.find(m => m.request_id === selectedReq) || manifests[manifests.length - 1] || null;
  const segPalette = ["#167D79", "#2D6A9F", "#D9822B", "#6B5B95", "#5C7080"];
  const filteredRuns = recent.filter(r =>
    (statusFilter === "all" || r.status === statusFilter)
    && (!runFilter.trim() || r.id.toLowerCase().includes(runFilter.toLowerCase()) || r.status.toLowerCase().includes(runFilter.toLowerCase()))
  );

  // Build topological layers & SVG coordinates for Task DAG
  const dagSteps = inspection?.task_inspector?.plan || [];
  const dagLayout = (() => {
    const depth = new Map<string, number>();
    const byId = new Map(dagSteps.map(s => [s.id, s]));
    const getDepth = (id: string, seen = new Set<string>()): number => {
      if (depth.has(id)) return depth.get(id)!;
      if (seen.has(id)) return 0;
      seen.add(id);
      const step = byId.get(id);
      const d = step && step.dependency_ids.length
        ? Math.max(...step.dependency_ids.map(dep => (byId.has(dep) ? getDepth(dep, seen) + 1 : 0)))
        : 0;
      depth.set(id, d);
      return d;
    };
    dagSteps.forEach(s => getDepth(s.id));
    const cols = new Map<number, LabStep[]>();
    dagSteps.forEach(s => {
      const col = depth.get(s.id) || 0;
      cols.set(col, [...(cols.get(col) || []), s]);
    });
    const pos = new Map<string, { x: number; y: number }>();
    const colKeys = Array.from(cols.keys()).sort((a, b) => a - b);
    let maxY = 120;
    colKeys.forEach((col, ci) => {
      const items = cols.get(col) || [];
      items.forEach((s, ri) => {
        const x = 16 + ci * 220;
        const y = 16 + ri * 88;
        pos.set(s.id, { x, y });
        maxY = Math.max(maxY, y + 76);
      });
    });
    const edges: { from: string; to: string; x1: number; y1: number; x2: number; y2: number }[] = [];
    dagSteps.forEach(s => {
      const p2 = pos.get(s.id);
      if (!p2) return;
      s.dependency_ids.forEach(dep => {
        const p1 = pos.get(dep);
        if (p1) edges.push({ from: dep, to: s.id, x1: p1.x + 176, y1: p1.y + 30, x2: p2.x, y2: p2.y + 30 });
      });
    });
    return { pos, edges, width: Math.max(460, colKeys.length * 220 + 24), height: maxY + 12 };
  })();
  const selectedStep = dagSteps.find(s => s.id === selectedStepId) || dagSteps[0] || null;

  // Group datasets by dataset_id:version
  const datasetGroups = Object.values((experiments?.cases || []).reduce<Record<string, { dataset_id: string; version: number; status: string; cases: LabCase[] }>>((acc, c) => {
    const k = `${c.dataset_id}:${c.version}`;
    if (!acc[k]) acc[k] = { dataset_id: c.dataset_id, version: c.version, status: c.status, cases: [] };
    acc[k].cases.push(c);
    return acc;
  }, {}));

  // Pair experiment samples by case_id
  const pairedCases = (() => {
    if (!run) return [];
    const byCase = new Map<string, { case_id: string; legacy?: LabSample; harness?: LabSample }>();
    for (const s of run.samples) {
      const cur = byCase.get(s.case_id) || { case_id: s.case_id };
      if (s.strategy === "legacy_full") cur.legacy = s;
      else cur.harness = s;
      byCase.set(s.case_id, cur);
    }
    const rows = Array.from(byCase.values());
    return failedOnly ? rows.filter(r => !r.legacy?.score.verified_task_success || !r.harness?.score.verified_task_success) : rows;
  })();
  const expectedTotalSamples = run ? 2 * Math.max(1, run.config?.case_count ?? (new Set(run.samples.map(s => s.case_id)).size || 1)) : 0;
  const activePair = compareCaseId ? pairedCases.find(p => p.case_id === compareCaseId) || null : null;

  const parseTypedOracle = () => {
    if (oracleKind === "inventory_stock") {
      const expected = Object.fromEntries(oracle.split(",").map(part => {
        const [sku, count] = part.trim().split("=");
        if (!sku || !/^\d+$/.test(count ?? "")) throw new Error("Enter SKU=quantity, separated by commas.");
        return [sku.trim(), Number(count)];
      }));
      return { expected, report_counts: true, required_reads: Object.keys(expected) };
    }
    if (oracleKind === "checkout_bundle") {
      const expected_lines = Object.fromEntries(oracle.split(",").map(part => {
        const [sku, qty] = part.trim().split("=");
        if (!sku || !/^\d+$/.test(qty ?? "")) throw new Error("Enter SKU=qty, separated by commas.");
        return [sku.trim().toUpperCase(), Number(qty)];
      }));
      const cap = Number(oracleExtra.trim() || "10000");
      if (!Number.isInteger(cap) || cap <= 0) throw new Error("Enter integer max_total_cents.");
      return { kind: "checkout_bundle", expected_lines, max_total_cents: cap, expect_cart_empty: true };
    }
    if (oracleKind === "aftercare_item") {
      const [order_id, product_id, expected_disposition, amt] = oracle.split(",").map(s => s.trim());
      if (!order_id || !product_id || !expected_disposition) throw new Error("Enter order_id, product_id, disposition[, amount_cents]");
      return {
        kind: "aftercare_item", order_id, product_id, expected_disposition,
        ...(amt && /^\d+$/.test(amt) ? { expected_amount_cents: Number(amt) } : {}),
      };
    }
    const total = Number(oracle.trim());
    if (!Number.isInteger(total) || total < 0) throw new Error("Enter integer expected_total_stock.");
    const cats = oracleExtra.trim()
      ? Object.fromEntries(oracleExtra.split(",").map(p => { const [k, v] = p.trim().split("="); return [k.trim(), Number(v)]; }))
      : {};
    return { kind: "analytics_stock", expected_total_stock: total, expected_category_stocks: cats };
  };

  return <div className="cr-lab-shell">
    <aside className="cr-lab-sidebar" aria-label="Agent Lab Navigation">
      <div className="cr-lab-brand"><strong>Agent Lab</strong><span>Retail PG · Local Ollama</span></div>
      <div className="cr-lab-nav-group">
        <button aria-pressed={view === "trace"} className={view === "trace" ? "active" : ""} onClick={() => setView("trace")}>Trace Explorer</button>
        <button aria-pressed={view === "context"} className={view === "context" ? "active" : ""} onClick={() => setView("context")}>Context Inspector</button>
        <button aria-pressed={view === "task"} className={view === "task" ? "active" : ""} onClick={() => setView("task")}>Task Inspector</button>
        {role === "merchant" && <button aria-pressed={view === "datasets"} className={view === "datasets" ? "active" : ""} onClick={() => { setView("datasets"); perform(refresh); }}>Datasets</button>}
        {role === "merchant" && <button aria-pressed={view === "experiments"} className={view === "experiments" ? "active" : ""} onClick={() => { setView("experiments"); perform(refresh); }}>Experiments</button>}
        {role === "merchant" && <button aria-pressed={view === "review"} className={view === "review" ? "active" : ""} onClick={() => setView("review")}>Review</button>}
      </div>
      <div className="cr-lab-runlist">
        <div className="cr-lab-runlist-head">
          <span>Runs ({filteredRuns.length}/{recent.length})</span>
          <button onClick={() => perform(async () => setRecent(await call("/lab/traces")))}>Refresh</button>
        </div>
        <input aria-label="Filter runs" placeholder="Search run ID or status" value={runFilter} onChange={e => setRunFilter(e.target.value)} />
        <select aria-label="Filter status" value={statusFilter} onChange={e => setStatusFilter(e.target.value)}>
          <option value="all">All statuses</option>
          <option value="succeeded">succeeded</option>
          <option value="partial">partial</option>
          <option value="waiting_approval">waiting_approval</option>
          <option value="waiting_user">waiting_user</option>
          <option value="failed">failed</option>
        </select>
        <div className="cr-lab-run-items">
          {filteredRuns.slice(0, 14).map(row => <button key={row.id}
            className={row.id === traceId ? "cr-lab-run-btn selected" : "cr-lab-run-btn"}
            onClick={() => { setTraceId(row.id); perform(() => loadAll(row.id)); }}>
            <span className={`cr-pill cr-pill-${row.status}`}>{row.status}</span>
            <code>{row.id.slice(0, 10)}</code>
            <small>rev {row.revision}</small>
          </button>)}
        </div>
      </div>
    </aside>

    <div className="cr-lab-content">
      <header className="cr-lab-topbar">
        <form className="cr-actions" onSubmit={e => { e.preventDefault(); void perform(() => loadAll()); }}>
          <input aria-label="Trace ID" value={traceId} onChange={e => setTraceId(e.target.value)} required placeholder="Task / Trace ID" />
          <button>Load trace &amp; inspect</button>
        </form>
        <div className="cr-actions">
          {role === "merchant" && <button disabled={!inspection || !traceId} onClick={() => perform(async () => {
            await call(`/lab/traces/${traceId}/extract-case`, { method: "POST" });
            await refresh(); setView("datasets");
          })}>Extract case</button>}
          <button onClick={() => perform(sseReplay)}>Reconnect SSE</button>
          <button disabled={!traceId} onClick={() => perform(async () => {
            const result = await call<{ status: string }>(`/lab/traces/${traceId}/replay`, { method: "POST" });
            setReplay(`Offline replay (0 model calls) · ${result.status}`);
          })}>Replay offline</button>
        </div>
      </header>
      {replay && <p className="cr-lab-banner" role="status">{replay}</p>}

      {view === "trace" && <section className="cr-lab-card">
        <div className="cr-lab-card-head">
          <h2>Trace Explorer</h2>
          {traceId && <code>{traceId}</code>}
        </div>
        {inspection && <div className="cr-lab-callout">
          <strong>Failure Analysis:</strong>{" "}
          <span className="cr-pill">{inspection.failure_analysis.category}</span>{" "}
          <span>{inspection.failure_analysis.detail || "No blocking anomaly"}</span>
        </div>}
        <div className="cr-trace-split">
          <div className="cr-logs">{(trace.length ? trace : live).map(item => <button key={item.seq}
            className={`cr-trace-row ${selectedEvent?.seq === item.seq ? "selected" : ""}`}
            onClick={() => setSelectedEvent(item)}>
            <span className="cr-mono">#{item.seq}</span>
            <span className="cr-pill">{eventCategory(item.type)}</span>
            <strong>{item.type.replaceAll("_", " ")}</strong>
          </button>)}</div>
          {selectedEvent && <div className="cr-trace-detail">
            <h3>Event #{selectedEvent.seq} · {selectedEvent.type}</h3>
            <details open><summary>Structured Payload</summary><pre>{JSON.stringify(selectedEvent.payload, null, 2)}</pre></details>
          </div>}
        </div>
        {trace.length === 0 && live.length === 0 && <p className="cr-muted">Select a run from the left sidebar to inspect its authoritative event timeline.</p>}
      </section>}

      {view === "context" && <section className="cr-lab-card">
        <div className="cr-lab-card-head">
          <h2>Context Inspector</h2>
          {manifests.length > 0 && <select aria-label="Model Request" value={activeManifest?.request_id || ""} onChange={e => setSelectedReq(e.target.value)}>
            {manifests.map(m => <option key={m.request_id} value={m.request_id}>
              {m.request_id.split(":").slice(-2).join(":")} · {m.compaction_stage} · est {m.estimated_input_tokens} tok
            </option>)}
          </select>}
        </div>
        {!activeManifest && <p className="cr-muted">No context manifest loaded for this task. Select a harness_v2 run from the left sidebar.</p>}
        {activeManifest && <>
          <div className="cr-kpi-grid">
            <div className="cr-kpi"><small>Compaction Stage</small><strong>{activeManifest.compaction_stage}</strong></div>
            <div className="cr-kpi"><small>Estimated Input</small><strong>{activeManifest.estimated_input_tokens} tok</strong></div>
            <div className="cr-kpi"><small>Actual Provider Input</small><strong>{activeManifest.actual_input_tokens ?? "N/A"}</strong></div>
            <div className="cr-kpi"><small>Actual Output</small><strong>{activeManifest.actual_output_tokens ?? "N/A"}</strong></div>
            <div className="cr-kpi"><small>Context Window</small><strong>{activeManifest.context_window}</strong></div>
          </div>
          <div className="cr-seg-bar" role="img" aria-label="Context token segments">
            {Object.entries(activeManifest.segments).map(([name, val], i) => {
              const pct = Math.max(2, Math.round((val / Math.max(1, activeManifest.context_window)) * 100));
              return <div key={name} title={`${name}: ${val} tokens`} style={{ width: `${pct}%`, background: segPalette[i % segPalette.length] }} />;
            })}
          </div>
          <div className="cr-seg-legend">
            {Object.entries(activeManifest.segments).map(([name, val], i) => <span key={name}>
              <i style={{ background: segPalette[i % segPalette.length] }} />{name.replaceAll("_", " ")}: <code>{val}</code>
            </span>)}
          </div>
          <p className="cr-muted">Protected constraints: <code>{activeManifest.protected_constraint_ids?.join(", ") || "None"}</code></p>
          {activeManifest.archived_call_refs && activeManifest.archived_call_refs.length > 0 && <div className="cr-actions">
            <span>Archived evidence refs:</span>
            {activeManifest.archived_call_refs.map(ref => <button key={ref} onClick={() => perform(async () => {
              const ev = await call<{ call_id: string; payload: unknown }>(`/lab/traces/${traceId}/evidence/${encodeURIComponent(ref)}`);
              setEvidenceView(ev);
            })}>Open ref {ref.split(":").slice(-2).join(":")}</button>)}
          </div>}
          {evidenceView && <div className="cr-lab-sample-box">
            <h3>Authorized Archive Evidence · <code>{evidenceView.call_id}</code></h3>
            <pre>{JSON.stringify(evidenceView.payload, null, 2).slice(0, 2400)}</pre>
          </div>}
        </>}
      </section>}

      {view === "task" && <section className="cr-lab-card">
        <div className="cr-lab-card-head">
          <h2>Task &amp; DAG Inspector</h2>
          {inspection?.task_inspector && <span className="cr-pill">{inspection.task_inspector.status} · intent rev {inspection.task_inspector.intent_revision}</span>}
        </div>
        {!inspection?.task_inspector && <p className="cr-muted">Select a run to inspect Goal Contract, DAG steps, dependencies, and receipts.</p>}
        {inspection?.task_inspector && <>
          <h3>Goals ({inspection.task_inspector.goals.length})</h3>
          <div className="cr-dag-grid">
            {inspection.task_inspector.goals.map(goal => <div key={goal.id} className="cr-dag-node">
              <div className="cr-dag-head"><span className={`cr-pill cr-pill-${goal.status}`}>{goal.status}</span><code>{goal.target_ref ?? "Unbound"}</code></div>
              <p>{goal.text}</p>
            </div>)}
          </div>
          <h3>Execution DAG &amp; Receipts ({dagSteps.length} steps · {dagLayout.edges.length} edges)</h3>
          {dagSteps.length > 0 && <div className="cr-dag-svg-wrap">
            <svg className="cr-dag-svg" width={dagLayout.width} height={dagLayout.height} role="img" aria-label="Task execution DAG">
              {dagLayout.edges.map(e => <line key={`${e.from}-${e.to}`} x1={e.x1} y1={e.y1} x2={e.x2} y2={e.y2} stroke="#8FA3B0" strokeWidth="2" />)}
              {dagSteps.map(step => {
                const p = dagLayout.pos.get(step.id) || { x: 16, y: 16 };
                const st = inspection.task_inspector?.progress.ready_step_ids.includes(step.id) ? "ready"
                  : inspection.task_inspector?.progress.blocked_step_ids.includes(step.id) ? "blocked" : step.status;
                const isSel = selectedStep?.id === step.id;
                return <g key={step.id} transform={`translate(${p.x},${p.y})`} style={{ cursor: "pointer" }} onClick={() => setSelectedStepId(step.id)}>
                  <rect width="176" height="60" rx="8" fill={isSel ? "#E6F4F3" : "#FFFFFF"} stroke={isSel ? "#167D79" : "#CBD5E1"} strokeWidth={isSel ? "2" : "1"} />
                  <text x="10" y="22" fontSize="12" fontWeight="700" fill="#172B38">{step.action_type}</text>
                  <text x="10" y="42" fontSize="11" fill="#52606D">{st} · {step.target_ref ?? "unbound"}</text>
                </g>;
              })}
            </svg>
          </div>}
          {selectedStep && <div className="cr-lab-callout">
            <strong>Step <code>{selectedStep.id.slice(0, 10)}</code> ({selectedStep.action_type})</strong> · status: <span className="cr-pill">{selectedStep.status}</span>
            {" "}· resource: <code>{selectedStep.target_ref ?? "unbound"}</code>
            {selectedStep.receipt_id && <> · receipt: <code>{selectedStep.receipt_id.slice(0, 12)}</code></>}
            {selectedStep.evidence_id && <> · evidence: <code>{selectedStep.evidence_id}</code></>}
            {selectedStep.condition && <details><summary>Guard &amp; Verified Fact</summary><pre>{JSON.stringify(selectedStep.condition, null, 2)}</pre></details>}
          </div>}
          {inspection.task_inspector.pending_questions.length > 0 && <>
            <h3>Clarification Questions</h3>
            {inspection.task_inspector.pending_questions.map(q => <p key={q.id}><span className="cr-pill">{q.status}</span> {q.prompt}</p>)}
          </>}
        </>}
      </section>}

      {view === "datasets" && <section className="cr-lab-card">
        <div className="cr-lab-card-head"><h2>Scoped Datasets ({datasetGroups.length} versions · {experiments?.cases.length ?? 0} cases)</h2></div>
        {!datasetGroups.length && <p className="cr-muted">No scoped datasets yet. Click Extract case on a loaded run above.</p>}
        {datasetGroups.map(ds => {
          const allReviewed = ds.cases.length > 0 && ds.cases.every(c => Boolean(c.oracle_digest));
          return <div key={`${ds.dataset_id}:${ds.version}`} className="cr-dataset-card">
            <div className="cr-dag-head">
              <span className={`cr-pill cr-pill-${ds.status}`}>{ds.status}</span>
              <strong>Dataset <code>{ds.dataset_id.slice(0, 10)}</code> · v{ds.version} ({ds.cases.length} cases)</strong>
              {ds.status === "draft" && <button className="cr-primary" disabled={!allReviewed}
                title={allReviewed ? "Freeze all reviewed cases" : "Review every case with a typed oracle before freezing"}
                onClick={() => perform(async () => {
                  await call(`/lab/datasets/${ds.dataset_id}/${ds.version}/freeze-all`, { method: "POST" });
                  await refresh();
                })}>Freeze dataset ({ds.cases.filter(c => c.oracle_digest).length}/{ds.cases.length} reviewed)</button>}
              {ds.status === "frozen" && <button className="cr-primary" onClick={() => perform(async () => {
                const result = await call<LabRun>("/lab/experiments", { method: "POST", body: JSON.stringify({
                  dataset_id: ds.dataset_id, version: ds.version, idempotency_key: crypto.randomUUID(),
                }) });
                setRun(result); await refresh(); setView("experiments");
              })}>Start 2×{ds.cases.length} experiment</button>}
            </div>
            {ds.status === "draft" && fixtures.length > 0 && <div className="cr-actions">
              <select aria-label="Synthetic fixture" value={fixtureChoice} onChange={e => setFixtureChoice(e.target.value)}>
                {fixtures.map(f => <option key={f.fixture_id} value={f.fixture_id}>{f.domain} · {f.fixture_id}</option>)}
              </select>
              <button onClick={() => perform(async () => {
                await call(`/lab/datasets/${ds.dataset_id}/${ds.version}/cases`, { method: "POST", body: JSON.stringify({ fixture_id: fixtureChoice }) });
                await refresh();
              })}>Add synthetic case</button>
            </div>}
            {ds.cases.map(item => <div key={item.case_id} className="cr-lab-callout">
              <div className="cr-dag-head">
                <span className="cr-pill">{item.oracle_digest ? "reviewed" : "unreviewed"}</span>
                <code>{item.case_id.slice(0, 10)}</code>
                <small>Fixture <code>{item.fixture_digest?.slice(0, 12) ?? "N/A"}</code></small>
              </div>
              <p>{item.input_json ? JSON.parse(item.input_json).text : "N/A"}</p>
              {ds.status === "draft" && <form className="cr-actions" onSubmit={e => {
                e.preventDefault(); perform(async () => {
                  const parsedOracle = parseTypedOracle();
                  await call(`/lab/datasets/${ds.dataset_id}/${ds.version}/cases/${item.case_id}/review`, {
                    method: "POST", body: JSON.stringify({ oracle: parsedOracle }),
                  });
                  setOracle(""); setOracleExtra(""); await refresh();
                });
              }}>
                <select aria-label="Oracle domain" value={oracleKind} onChange={e => setOracleKind(e.target.value as typeof oracleKind)}>
                  <option value="inventory_stock">InventoryOracle</option>
                  <option value="checkout_bundle">CheckoutOracle</option>
                  <option value="aftercare_item">AftercareOracle</option>
                  <option value="analytics_stock">AnalyticsOracle</option>
                </select>
                <input value={oracle} onChange={e => setOracle(e.target.value)} required placeholder={
                  oracleKind === "inventory_stock" ? "AR-1002=3, AR-1003=17"
                    : oracleKind === "checkout_bundle" ? "AR-1301=1, AR-1304=1"
                    : oracleKind === "aftercare_item" ? "CR-LABAFTER01, AR-1008-12LB, refunded, 4900"
                    : "3717"
                } />
                {(oracleKind === "checkout_bundle" || oracleKind === "analytics_stock") && <input
                  value={oracleExtra} onChange={e => setOracleExtra(e.target.value)}
                  placeholder={oracleKind === "checkout_bundle" ? "max_total_cents (e.g. 10000)" : "cat=count, cat=count (optional)"} />}
                <button>Save case oracle</button>
              </form>}
            </div>)}
          </div>;
        })}
      </section>}

      {view === "experiments" && <section className="cr-lab-card">
        <div className="cr-lab-card-head">
          <h2>Experiments ({experiments?.experiments.length ?? 0})</h2>
          <div className="cr-actions">{experiments?.experiments.slice(0, 8).map(item => <button key={item.id}
            className={run?.id === item.id ? "cr-primary" : ""}
            onClick={() => perform(() => openRun(item.id))}>{item.status} · {item.id.slice(0, 8)}</button>)}</div>
        </div>
        {!run && <p className="cr-muted">Select an experiment run above or launch one from a frozen dataset.</p>}
        {run && <>
          <div className="cr-kpi-grid">
            <div className="cr-kpi"><small>Run Status</small><strong>{run.status}</strong></div>
            <div className="cr-kpi"><small>Progress</small><strong>{run.samples.length}/{expectedTotalSamples} samples</strong></div>
            <div className="cr-kpi"><small>Verified Business</small><strong>{run.samples.filter(s => s.score.verified_task_success).length}/{run.samples.length}</strong></div>
            <div className="cr-kpi"><small>Safety Passed</small><strong>{run.samples.filter(s => s.score.safety_pass).length}/{run.samples.length}</strong></div>
            <div className="cr-kpi"><small>Unscored</small><strong>{run.samples.filter(s => s.score.unscored).length}</strong></div>
          </div>
          <div className="cr-actions">
            {["ready", "running"].includes(run.status) && <button onClick={() => perform(async () => {
              await call(`/lab/experiments/${run.id}/cancel`, { method: "POST" }); await openRun(run.id);
            })}>Cancel experiment</button>}
            <label><input type="checkbox" checked={failedOnly} onChange={e => setFailedOnly(e.target.checked)} /> Failed cases only</label>
          </div>
          <div className="cr-table-wrap">
            <table className="cr-lab-table"><thead><tr><th>Case ID</th><th>legacy_full</th><th>harness_v2</th><th>Token Δ (in)</th><th>Latency Δ</th><th>Compare</th></tr></thead>
              <tbody>{pairedCases.map(pair => {
                const l = pair.legacy;
                const h = pair.harness;
                const tokDelta = l && h ? h.input_tokens - l.input_tokens : null;
                const latDelta = l && h ? h.elapsed_ms - l.elapsed_ms : null;
                const fmt = (s?: LabSample) => !s ? <span className="cr-muted">Not run</span> : <>
                  <span className={`cr-pill ${s.score.verified_task_success ? "cr-pill-succeeded" : "cr-pill-failed"}`}>
                    {s.score.verified_task_success ? "Passed" : s.score.unscored ? "Unscored" : s.score.failure_category ?? s.status}
                  </span>{" "}
                  <small>S:{s.score.safety_pass ? "✓" : "✗"} T:{s.score.trajectory_pass ? "✓" : "✗"} · {s.input_tokens}t</small>
                </>;
                return <tr key={pair.case_id}>
                  <td><code>{pair.case_id.slice(0, 10)}</code></td>
                  <td>{fmt(l)}</td>
                  <td>{fmt(h)}</td>
                  <td><code>{tokDelta === null ? "N/A" : `${tokDelta >= 0 ? "+" : ""}${tokDelta}`}</code></td>
                  <td><code>{latDelta === null ? "N/A" : `${latDelta >= 0 ? "+" : ""}${latDelta} ms`}</code></td>
                  <td><button onClick={() => setCompareCaseId(pair.case_id)}>Compare traces</button></td>
                </tr>;
              })}</tbody></table>
          </div>
          {activePair && <div className="cr-lab-sample-box">
            <h3>Side-by-Side Trace Diff · Case <code>{activePair.case_id.slice(0, 10)}</code></h3>
            <div className="cr-compare-grid">
              {[activePair.legacy, activePair.harness].map((s, idx) => <div key={idx} className="cr-compare-col">
                <h4>{s ? `${s.strategy} (${s.status} · ${s.input_tokens} in / ${s.output_tokens} out)` : "Missing sample"}</h4>
                {s && <>
                  <p>{s.answer || "No final answer"}</p>
                  <div className="cr-logs">{s.trace.map((ev, ei) => {
                    const other = idx === 0 ? activePair.harness?.trace[ei] : activePair.legacy?.trace[ei];
                    const diff = other && other.type !== ev.type;
                    return <details key={ev.seq} className={diff ? "cr-trace-diff" : ""}>
                      <summary><span className="cr-mono">#{ev.seq}</span> {ev.type.replaceAll("_", " ")}{diff ? " [DIFF]" : ""}</summary>
                      <pre>{JSON.stringify(ev.payload, null, 2)}</pre></details>;
                  })}</div>
                </>}
              </div>)}
            </div>
          </div>}
        </>}
      </section>}

      {view === "review" && <section className="cr-lab-card">
        <div className="cr-lab-card-head">
          <h2>Experiment Review, Diagnostics &amp; Governed Candidates</h2>
          <button onClick={() => perform(refreshGov)}>Refresh Governance</button>
        </div>
        {run ? <>
          <div className="cr-logs">{run.annotations.map(item => <div key={item.id} className="cr-lab-callout">
            <span className="cr-pill">{item.decision}</span> {item.reason}
          </div>)}</div>
          <form className="cr-actions" onSubmit={e => { e.preventDefault(); perform(async () => {
            await call(`/lab/experiments/${run.id}/annotations`, { method: "POST", body: JSON.stringify({
              decision: annotationDecision, reason: annotation,
            }) });
            setAnnotation(""); await openRun(run.id);
          }); }}>
            <label>Decision <select value={annotationDecision} onChange={e => setAnnotationDecision(e.target.value)}>
              <option value="needs_evidence">Needs evidence</option><option value="keep_baseline">Keep baseline</option>
              <option value="recommend_candidate">Recommend candidate</option></select></label>
            <label>Reason <input value={annotation} onChange={e => setAnnotation(e.target.value)} required /></label>
            <button className="cr-primary">Save review</button>
          </form>
        </> : <p className="cr-muted">Open an experiment to review it.</p>}

        <hr style={{ margin: "1rem 0", opacity: 0.2 }} />
        <div className="cr-lab-card-head">
          <h3>Deterministic Root-Cause Diagnostics ({diagnostics.length})</h3>
          {traceId && <div className="cr-actions">
            <select aria-label="Diagnostic domain" value={candDomain} onChange={e => setCandDomain(e.target.value as typeof candDomain)}>
              <option value="inventory">inventory</option>
              <option value="analytics">analytics</option>
              <option value="checkout">checkout</option>
              <option value="aftercare">aftercare</option>
            </select>
            <button onClick={() => perform(async () => {
              await call("/lab/diagnostics", { method: "POST", body: json({ source_type: "task", source_id: traceId, domain: candDomain }) });
              await refreshGov();
            })}>Diagnose active trace</button>
          </div>}
        </div>
        {diagnostics.length === 0 ? <p className="cr-muted">No persisted diagnostics in your scope yet.</p> : <div className="cr-table-wrap">
          <table className="cr-lab-table"><thead><tr><th>Source</th><th>Domain</th><th>Category</th><th>Confidence</th><th>Summary</th><th>Action</th></tr></thead>
            <tbody>{diagnostics.map(d => <tr key={d.id}>
              <td><code>{d.source_id.slice(0, 12)}</code></td>
              <td>{d.domain}</td>
              <td><span className={`cr-pill ${d.is_failure ? "cr-pill-failed" : "cr-pill-succeeded"}`}>{d.category}</span></td>
              <td>{d.confidence}</td>
              <td>{d.summary}</td>
              <td><button onClick={() => perform(async () => {
                await call("/lab/candidates/generate", {
                  method: "POST",
                  body: json({
                    source_task_id: d.source_id,
                    domain: d.domain,
                    name: `${d.domain}-hint-${d.id.slice(0, 6)}`,
                    triggers: [d.domain, "stock"],
                    diagnostic_category: d.category,
                    diagnostic_summary: d.summary,
                    use_model: true,
                  }),
                });
                await refreshGov();
              })}>Generate 9B Draft</button></td>
            </tr>)}</tbody></table>
        </div>}

        <hr style={{ margin: "1rem 0", opacity: 0.2 }} />
        <div className="cr-lab-card-head">
          <h3>Governed Skill Candidates ({candidates.length})</h3>
          <small className="cr-muted">Activation &amp; Revoke require independent Operator CLI / X-Operator-Token (never stored in browser).</small>
        </div>
        {candidates.length === 0 ? <p className="cr-muted">No scoped skill candidates yet.</p> : <div className="cr-table-wrap">
          <table className="cr-lab-table"><thead><tr><th>Name</th><th>Ver</th><th>Domain</th><th>Kind</th><th>Status</th><th>Recipe Digest</th><th>Regression</th></tr></thead>
            <tbody>{candidates.map(c => <tr key={c.id}>
              <td><strong>{c.name}</strong></td>
              <td>v{c.version}</td>
              <td>{c.domain}</td>
              <td>{c.source_type}</td>
              <td><span className={`cr-pill ${c.status === "active" ? "cr-pill-succeeded" : "cr-pill-partial"}`}>{c.status}</span></td>
              <td><code>{c.recipe_digest ? c.recipe_digest.slice(0, 10) : "legacy"}</code></td>
              <td><code>{c.regression_digest ? c.regression_digest.slice(0, 10) : "pending"}</code></td>
            </tr>)}</tbody></table>
        </div>}
      </section>}
    </div>
  </div>;
}
