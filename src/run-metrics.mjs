// Parses `pi --mode json` JSONL event streams (or in-memory Pi session event arrays)
// into structured run metrics: turns, tool calls, tokens, cost, modulator rule counts,
// and build/review task-contract completion status.

function textBlocks(content) {
  if (typeof content === 'string') return [content];
  if (!Array.isArray(content)) return [String(content ?? '')];
  return content
    .filter(b => b && b.type === 'text')
    .map(b => String(b.text ?? ''));
}

function isShadowAction(action) {
  return action === 'would_have_fired' || action === 'would have fired';
}

function inferBlockedRuleId(firstText) {
  if (!firstText) return null;
  if (firstText.startsWith('[safety] Refused broad recursive traversal')) {
    return 'broad_traversal_guard';
  }
  if (
    firstText.startsWith('[junior-protocol pre-edit matrix]')
    || firstText.startsWith('[junior-protocol pre-edit gate]')
  ) {
    return 'structured_junior_protocol';
  }
  return null;
}

/**
 * Aggregate metrics from an iterable of parsed Pi JSONL event objects.
 *
 * @param {Iterable<object>} events
 */
export function metricsFromEvents(events) {
  const m = {
    turns: 0,
    singleCallTurns: 0,
    toolCalls: 0,
    errors: 0,
    lastStopReason: null,
    lastErrorMessage: null,
    inputTokens: 0,
    outputTokens: 0,
    cacheReadTokens: 0,
    cacheWriteTokens: 0,
    costUsd: 0,
    acted: {},
    wouldHaveFired: {},
    reviewVerdict: null,
    reviewFindingsCount: 0,
    buildCompleted: false,
  };

  const add = (map, id) => {
    if (!id) return;
    map[id] = (map[id] ?? 0) + 1;
  };

  for (const event of events) {
    if (!event || typeof event !== 'object') continue;
    if (event.type === 'turn_end') {
      m.turns += 1;
      continue;
    }
    if (event.type === 'entry_appended') {
      const entry = event.entry ?? {};
      if (entry.type === 'custom_message' && entry.customType === 'modulator-settle') {
        add(m.acted, 'before_settle_contract');
      }
      continue;
    }
    if (event.type !== 'message_end') continue;

    const msg = event.message ?? {};
    if (msg.role === 'assistant') {
      const content = Array.isArray(msg.content) ? msg.content : [];
      const calls = content.filter(b => b?.type === 'toolCall').length;
      m.toolCalls += calls;
      if (calls === 1) m.singleCallTurns += 1;
      if (typeof msg.stopReason === 'string' && msg.stopReason) {
        m.lastStopReason = msg.stopReason;
      }
      if (msg.stopReason === 'error') {
        m.errors += 1;
        if (typeof msg.errorMessage === 'string' && msg.errorMessage) {
          m.lastErrorMessage = msg.errorMessage;
        }
      }
      const u = msg.usage ?? {};
      m.inputTokens += Number(u.input ?? 0);
      m.outputTokens += Number(u.output ?? 0);
      m.cacheReadTokens += Number(u.cacheRead ?? 0);
      m.cacheWriteTokens += Number(u.cacheWrite ?? 0);
      m.costUsd += Number(u.cost?.total ?? 0);
      continue;
    }

    if (msg.role === 'custom') {
      if (msg.customType === 'modulator-env-facts') {
        add(m.acted, 'env_fact_sheet');
      } else if (msg.customType === 'modulator-settle') {
        add(m.acted, 'before_settle_contract');
      }
      continue;
    }

    if (msg.role === 'toolResult') {
      const details = msg.details ?? {};
      const modEvents = details.modulator;
      if (Array.isArray(modEvents) && modEvents.length > 0) {
        for (const e of modEvents) {
          const id = e?.ruleId ?? e?.id;
          if (!id) continue;
          add(isShadowAction(e.action) ? m.wouldHaveFired : m.acted, id);
        }
      } else if (msg.isError) {
        // Blocked `tool_call` hooks short-circuit before `tool_result` hooks run,
        // so classify known modulator block prefixes from the error text.
        const first = textBlocks(msg.content)[0] ?? '';
        const blockedId = inferBlockedRuleId(first);
        if (blockedId) add(m.acted, blockedId);
      }

      if (msg.toolName === 'modulator_complete_build' && !msg.isError && details.ok === true) {
        m.buildCompleted = true;
      }
      if (msg.toolName === 'modulator_complete_review' && !msg.isError && details.ok === true) {
        if (typeof details.verdict === 'string' && details.verdict) {
          m.reviewVerdict = details.verdict;
        }
        if (Array.isArray(details.findings)) {
          m.reviewFindingsCount = details.findings.length;
        }
      }
    }
  }

  m.costUsd = Math.round(m.costUsd * 1e6) / 1e6;
  return m;
}

/**
 * Parse the full stdout JSONL produced by `pi --mode json` and return run metrics.
 *
 * @param {string} jsonl
 */
export function metricsFromJsonl(jsonl) {
  const events = [];
  for (const line of String(jsonl ?? '').split('\n')) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    try {
      events.push(JSON.parse(trimmed));
    } catch {
      // Ignore partial or non-JSON diagnostic lines.
    }
  }
  return metricsFromEvents(events);
}
