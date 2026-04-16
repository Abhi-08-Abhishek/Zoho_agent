# -*- coding: utf-8 -*-
"""
benchmark_all.py
Runs Legacy vs MCP on ALL tickets from poller_state.json.
Saves results incrementally to data/benchmark_results.json
Generates report to data/benchmark_report.txt + console.
"""

import sys, os, time, json, logging

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.stdout.reconfigure(encoding="utf-8")

logging.basicConfig(level=logging.WARNING)
for noisy in ["httpx","httpcore","anthropic","mcp","mcp.server","mcp.client",
              "services.shopify_product_service","services.shipstation_service"]:
    logging.getLogger(noisy).setLevel(logging.ERROR)

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

from services.freshdesk_services import FreshdeskService
from services.ai_service import AIService
from services.response_sanitizer import sanitize_reply, draft_quality_score
from config import Config

BASE   = os.path.dirname(os.path.abspath(__file__))
STATE  = os.path.join(BASE, "data", "poller_state.json")
OUT    = os.path.join(BASE, "data", "benchmark_results.json")
REPORT = os.path.join(BASE, "data", "benchmark_report.txt")

# ── Load ticket IDs ───────────────────────────────────────────────────────────
with open(STATE, encoding="utf-8") as f:
    state = json.load(f)
ALL_IDS = [int(x) for x in state.get("processed_ids", [])]
print(f"[START] {len(ALL_IDS)} tickets to benchmark", flush=True)

# ── Tool call tracker ─────────────────────────────────────────────────────────
_tool_log = []

def _patch_mcp():
    try:
        import services.mcp_client_utils as mu
        orig = mu.MCPClient._call_tool
        async def tracked(self, session, tool_use):
            _tool_log.append({"tool": tool_use.name, "input": str(tool_use.input)[:120]})
            return await orig(self, session, tool_use)
        mu.MCPClient._call_tool = tracked
        return True
    except Exception as e:
        print(f"[WARN] MCP patch failed: {e}", flush=True)
        return False

# ── Helpers ───────────────────────────────────────────────────────────────────
def _wc(t): return len(t.split()) if t else 0

def _run_legacy(ai, ticket):
    t0 = time.time()
    try:
        r   = ai._legacy_classify_ticket(ticket)
        ms  = int((time.time() - t0) * 1000)
        draft = r.get("suggested_reply", "")
        cleaned, warns = sanitize_reply(draft, ticket_id=ticket.get("id"))
        qual = draft_quality_score(cleaned, warns, r.get("confidence", "medium"))
        return {
            "time_ms":  ms,
            "intent":   r.get("intent", ""),
            "urgency":  r.get("urgency_score", 1),
            "summary":  r.get("summary", ""),
            "words":    _wc(draft),
            "quality":  qual["score"],
            "quality_reason": qual["reason"],
            "warnings": warns,
            "draft":    draft,
            "error":    None,
        }
    except Exception as e:
        return {"time_ms": int((time.time()-t0)*1000), "error": str(e)}

def _run_mcp(ai, ticket):
    _tool_log.clear()
    orig = Config.MCP_SERVER_ENABLED
    Config.MCP_SERVER_ENABLED = True
    t0 = time.time()
    try:
        r   = ai.classify_ticket(ticket)
        ms  = int((time.time() - t0) * 1000)
        draft = r.get("suggested_reply", "")
        cleaned, warns = sanitize_reply(draft, ticket_id=ticket.get("id"))
        qual = draft_quality_score(cleaned, warns, r.get("confidence", "medium"))
        return {
            "time_ms":    ms,
            "intent":     r.get("intent", ""),
            "urgency":    r.get("urgency_score", 1),
            "summary":    r.get("summary", ""),
            "words":      _wc(draft),
            "quality":    qual["score"],
            "quality_reason": qual["reason"],
            "warnings":   warns,
            "draft":      draft,
            "tool_calls": list(_tool_log),
            "error":      None,
        }
    except Exception as e:
        return {"time_ms": int((time.time()-t0)*1000), "tool_calls": list(_tool_log), "error": str(e)}
    finally:
        Config.MCP_SERVER_ENABLED = orig

# ── Load existing results (resume support) ────────────────────────────────────
if os.path.exists(OUT):
    with open(OUT, encoding="utf-8") as f:
        results = json.load(f)
    done_ids = {r["ticket_id"] for r in results}
    print(f"[RESUME] {len(done_ids)} already done, skipping", flush=True)
else:
    results  = []
    done_ids = set()

def _save():
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)

# ── Init services ─────────────────────────────────────────────────────────────
fd  = FreshdeskService()
ai  = AIService()
mcp_ok = _patch_mcp()
print(f"[MCP] tool tracking: {'ON' if mcp_ok else 'OFF'}", flush=True)

# ── Main loop ─────────────────────────────────────────────────────────────────
remaining = [tid for tid in ALL_IDS if tid not in done_ids]
print(f"[RUN] {len(remaining)} tickets remaining\n", flush=True)

for i, tid in enumerate(remaining, 1):
    print(f"[{i}/{len(remaining)}] Ticket #{tid} ...", end=" ", flush=True)
    row = {"ticket_id": tid}

    # Fetch
    t0 = time.time()
    try:
        ticket = fd.get_full_ticket_thread(tid)
        row["fetch_ms"] = int((time.time()-t0)*1000)
    except Exception as e:
        row["fetch_ms"] = int((time.time()-t0)*1000)
        row["fetch_error"] = str(e)
        ticket = None

    if not ticket:
        row["error"] = "not_found"
        print(f"NOT FOUND", flush=True)
        results.append(row)
        _save()
        continue

    row["subject"]          = ticket.get("subject", "")[:80]
    row["requester_name"]   = ticket.get("requester_name", "")
    row["requester_email"]  = ticket.get("requester_email", "")
    row["status"]           = ticket.get("status", "")
    row["convo_count"]      = len(ticket.get("conversations", []))

    # Legacy
    row["legacy"] = _run_legacy(ai, ticket)

    # MCP
    row["mcp"] = _run_mcp(ai, ticket)

    l_ms = row["legacy"].get("time_ms", 0)
    m_ms = row["mcp"].get("time_ms", 0)
    l_q  = row["legacy"].get("quality", "?")
    m_q  = row["mcp"].get("quality", "?")
    tools = len(row["mcp"].get("tool_calls", []))
    l_err = row["legacy"].get("error")
    m_err = row["mcp"].get("error")

    print(f"L={l_ms}ms/{l_q} M={m_ms}ms/{m_q} tools={tools}"
          + (f" L-ERR:{l_err[:40]}" if l_err else "")
          + (f" M-ERR:{m_err[:40]}" if m_err else ""),
          flush=True)

    results.append(row)
    _save()

print(f"\n[DONE] All {len(results)} results saved to {OUT}", flush=True)

# ════════════════════════════════════════════════════════════════════════════
# REPORT GENERATION
# ════════════════════════════════════════════════════════════════════════════

lines = []
DIV  = "=" * 90
DIV2 = "-" * 90

def w(s=""): lines.append(s)

w(DIV)
w(" LEGACY vs MCP FULL BENCHMARK REPORT")
w(f" Total tickets: {len(results)}")
w(f" Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}")
w(DIV)

# ── Per-ticket table ──────────────────────────────────────────────────────────
w()
w(f"{'#':<8} {'Subject':<40} {'L-ms':>7} {'M-ms':>7} {'L-Wds':>6} {'M-Wds':>6} "
  f"{'L-Q':>6} {'M-Q':>6} {'Tools':>6} {'Winner':>8}")
w(DIV2)

quality_order = {"good": 3, "review": 2, "poor": 1}
legacy_wins = mcp_wins = skipped = 0
l_times, m_times, l_words, m_words = [], [], [], []

for r in results:
    if r.get("error") == "not_found":
        w(f"#{r['ticket_id']:<7} NOT FOUND")
        skipped += 1
        continue

    leg  = r.get("legacy", {})
    mcp  = r.get("mcp", {})
    l_ms = leg.get("time_ms", 0)
    m_ms = mcp.get("time_ms", 0)
    l_w  = leg.get("words", 0)
    m_w  = mcp.get("words", 0)
    l_q  = leg.get("quality", "?")
    m_q  = mcp.get("quality", "?")
    tools= len(mcp.get("tool_calls", []))
    l_err= bool(leg.get("error"))
    m_err= bool(mcp.get("error"))

    if not l_err: l_times.append(l_ms); l_words.append(l_w)
    if not m_err: m_times.append(m_ms); m_words.append(m_w)

    # Winner logic: quality first, then speed
    lq = quality_order.get(l_q, 0)
    mq = quality_order.get(m_q, 0)
    if   l_err and not m_err: winner = "MCP";    mcp_wins    += 1
    elif m_err and not l_err: winner = "Legacy"; legacy_wins += 1
    elif lq > mq:             winner = "Legacy"; legacy_wins += 1
    elif mq > lq:             winner = "MCP";    mcp_wins    += 1
    elif l_ms <= m_ms:        winner = "Legacy"; legacy_wins += 1
    else:                     winner = "MCP";    mcp_wins    += 1

    subj = r.get("subject", "")[:38]
    w(f"#{r['ticket_id']:<7} {subj:<40} {l_ms:>6}ms {m_ms:>6}ms "
      f"{l_w:>6} {m_w:>6} {l_q:>6} {m_q:>6} {tools:>6} {winner:>8}")

w(DIV2)
avg_l_ms = int(sum(l_times)/len(l_times)) if l_times else 0
avg_m_ms = int(sum(m_times)/len(m_times)) if m_times else 0
avg_l_w  = int(sum(l_words)/len(l_words)) if l_words else 0
avg_m_w  = int(sum(m_words)/len(m_words)) if m_words else 0

w(f"{'AVERAGES':<8} {'':<40} {avg_l_ms:>6}ms {avg_m_ms:>6}ms "
  f"{avg_l_w:>6} {avg_m_w:>6}")
w()
w(f" Ticket wins  -> Legacy: {legacy_wins}  |  MCP: {mcp_wins}  |  Skipped: {skipped}")

# ── Quality breakdown ─────────────────────────────────────────────────────────
w()
w(DIV)
w(" QUALITY BREAKDOWN")
w(DIV)

for label, key in [("LEGACY", "legacy"), ("MCP", "mcp")]:
    good = review = poor = errors = 0
    for r in results:
        if r.get("error"): continue
        q = r.get(key, {})
        if q.get("error"):   errors += 1
        elif q.get("quality") == "good":   good   += 1
        elif q.get("quality") == "review": review += 1
        elif q.get("quality") == "poor":   poor   += 1
    total = good + review + poor + errors
    w(f" {label:<8}: good={good}  review={review}  poor={poor}  errors={errors}  total={total}")

# ── Tool call analysis ────────────────────────────────────────────────────────
w()
w(DIV)
w(" MCP TOOL CALL ANALYSIS")
w(DIV)

tool_freq = {}
total_tools = 0
tickets_with_tools = 0
tickets_wrong_tool = 0

for r in results:
    if r.get("error"): continue
    calls = r.get("mcp", {}).get("tool_calls", [])
    if calls:
        tickets_with_tools += 1
        total_tools += len(calls)
        for c in calls:
            t = c.get("tool", "unknown")
            tool_freq[t] = tool_freq.get(t, 0) + 1
        # Wrong tool detection: get_ticket called with non-numeric or order-number-like input
        for c in calls:
            inp = c.get("input", "")
            if c.get("tool") == "get_ticket" and (
                not any(ch.isdigit() for ch in inp) or
                len([ch for ch in inp if ch.isdigit()]) == 6  # 6-digit = order number
            ):
                tickets_wrong_tool += 1
                break

total_mcp = sum(1 for r in results if not r.get("error") and not r.get("mcp",{}).get("error"))
w(f" Tickets with tool calls : {tickets_with_tools}/{total_mcp}")
w(f" Total tool calls        : {total_tools}")
w(f" Avg tools per ticket    : {round(total_tools/total_mcp,1) if total_mcp else 0}")
w(f" Tickets with wrong tool : {tickets_wrong_tool}")
w()
w(" Tool frequency:")
for tool, count in sorted(tool_freq.items(), key=lambda x: -x[1]):
    w(f"   {tool:<35} {count:>4}x")

# ── Speed analysis ────────────────────────────────────────────────────────────
w()
w(DIV)
w(" SPEED ANALYSIS")
w(DIV)
speedup = round(avg_m_ms / avg_l_ms, 1) if avg_l_ms else 0
w(f" Legacy avg : {avg_l_ms}ms")
w(f" MCP avg    : {avg_m_ms}ms")
w(f" MCP is     : {speedup}x slower than Legacy")

# ── Full draft responses ──────────────────────────────────────────────────────
w()
w(DIV)
w(" FULL DRAFT RESPONSES (ALL TICKETS)")
w(DIV)

for r in results:
    if r.get("error") == "not_found":
        continue
    w()
    w("=" * 90)
    w(f" TICKET #{r['ticket_id']} | {r.get('subject','')}")
    w(f" From: {r.get('requester_name','')} <{r.get('requester_email','')}> | Status: {r.get('status','')} | Convos: {r.get('convo_count',0)}")
    w("=" * 90)

    leg = r.get("legacy", {})
    mcp = r.get("mcp", {})

    w()
    w(f" -- LEGACY ({leg.get('time_ms','?')}ms | {leg.get('words','?')} words | {leg.get('quality','?')} | intent={leg.get('intent','')} urgency={leg.get('urgency','')})")
    w(f"    Summary: {leg.get('summary','')}")
    if leg.get("warnings"):
        w(f"    Warnings: {leg['warnings'][:3]}")
    if leg.get("error"):
        w(f"    ERROR: {leg['error']}")
    else:
        w()
        for line in (leg.get("draft","(no draft)")).split("\n"):
            w(f"    {line}")

    w()
    calls = mcp.get("tool_calls", [])
    w(f" -- MCP ({mcp.get('time_ms','?')}ms | {mcp.get('words','?')} words | {mcp.get('quality','?')} | intent={mcp.get('intent','')} urgency={mcp.get('urgency','')} | {len(calls)} tool calls)")
    w(f"    Summary: {mcp.get('summary','')}")
    if calls:
        w(f"    Tool calls:")
        for i, c in enumerate(calls, 1):
            w(f"      {i}. {c.get('tool','')}({c.get('input','')[:80]})")
    if mcp.get("warnings"):
        w(f"    Warnings: {mcp['warnings'][:3]}")
    if mcp.get("error"):
        w(f"    ERROR: {mcp['error']}")
    else:
        w()
        for line in (mcp.get("draft","(no draft)")).split("\n"):
            w(f"    {line}")

# ── Final recommendation ──────────────────────────────────────────────────────
w()
w(DIV)
w(" RECOMMENDATION")
w(DIV)
overall = "Legacy" if legacy_wins >= mcp_wins else "MCP"
w(f" Speed winner  : {'Legacy' if avg_l_ms <= avg_m_ms else 'MCP'} ({avg_l_ms}ms vs {avg_m_ms}ms, {speedup}x difference)")
w(f" Quality winner: {'Legacy' if legacy_wins >= mcp_wins else 'MCP'} ({legacy_wins} vs {mcp_wins} ticket wins)")
w(f" Overall winner: {overall}")
w()
w(f" Verdict: Keep MCP_SERVER_ENABLED=False. Use Legacy as primary path.")
w(f"          Enable MCP only when real-time multi-step tool reasoning is needed.")
w(DIV)

# ── Write report ──────────────────────────────────────────────────────────────
report_text = "\n".join(lines)
with open(REPORT, "w", encoding="utf-8") as f:
    f.write(report_text)

print(report_text, flush=True)
print(f"\n[SAVED] Report -> {REPORT}", flush=True)
print(f"[SAVED] JSON   -> {OUT}", flush=True)
