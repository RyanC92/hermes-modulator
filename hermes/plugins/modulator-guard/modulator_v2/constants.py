"""V2 constants, enums, budgets, capabilities (port of upstream
src/contracts/constants.mjs). Pure data; frozen by convention."""

ENGINE_CONTRACT_VERSION = "2.0.0"

SCHEMA_VERSIONS = {
    "EVENT": "pathguided-modulator-event/v2",
    "RULE_PACK": "pathguided-modulator-rule-pack/v2",
    "RECORD": "pathguided-modulator-record/v2",
    "ADAPTER_CAPABILITIES": "pathguided-modulator-adapter-capabilities/v2",
}

ROLES = ("chat", "build", "review")
ROLE_SET = frozenset(ROLES)
CANONICAL_PHASES = ("chat", "build", "review", "repair")
EVENT_TYPES = ("start", "tool_call", "tool_result", "finish")
EVENT_TYPE_SET = frozenset(EVENT_TYPES)
FINISH_STATUSES = ("attempt", "accepted", "cancelled", "timeout")
FINISH_STATUS_SET = frozenset(FINISH_STATUSES)
FINISH_KINDS = ("reply", "completion_tool", "stop", "review_verdict")
FINISH_KIND_SET = frozenset(FINISH_KINDS)
REVIEW_VERDICTS = ("pass", "needs-fix")
REVIEW_VERDICT_SET = frozenset(REVIEW_VERDICTS)
REVIEW_OUTCOME_VERDICTS = ("pass", "needs-fix", "failed", "cancelled", "timeout")
REVIEW_OUTCOME_VERDICT_SET = frozenset(REVIEW_OUTCOME_VERDICTS)
FINDING_SEVERITIES = ("blocking", "minor", "advisory")
FINDING_SEVERITY_SET = frozenset(FINDING_SEVERITIES)
PACK_LAYERS = ("universal", "stack", "team")
PACK_LAYER_SET = frozenset(PACK_LAYERS)
PACK_PRECEDENCE = ("team", "stack", "universal")
ACTION_TYPES = ("tell", "change", "refuse", "review")
ACTION_TYPE_SET = frozenset(ACTION_TYPES)

_LOW_COST_GPT = [c for n in ("gpt-5-mini", "gpt-5-nano", "gpt-6-luna")
                 for c in (n, n + "-20*", n + ":*", n + "-batch", n + "-fast")]
FRONTIER_INCLUDE = (
    "claude-opus-*", "claude-sonnet-*", "claude-fable-*", "claude-mythos-*",
    "gpt-5*", "gpt-6*", "gpt-*-latest", "o3*", "o4*",
    "gemini-2.5-pro*", "gemini-3*-pro*", "gemini-pro-latest",
    "gemini-*argon*", "gemini-*carbon*", "gemini-*neon*",
)
MODEL_GROUPS = {
    "frontier": {"include": FRONTIER_INCLUDE, "exclude": tuple(_LOW_COST_GPT)},
}
ALLOWED_ACTIONS_BY_EVENT = {
    "start": ("tell",),
    "tool_call": ("tell", "change", "refuse"),
    "tool_result": ("tell", "change"),
    "finish": ("refuse", "review"),
}
ACTION_TARGETS = ("start", "input", "output", "call", "finish", "review")
ACTION_TARGET_SET = frozenset(ACTION_TARGETS)
TRANSFORM_TARGETS = ("input", "output")
TRANSFORM_TARGET_SET = frozenset(TRANSFORM_TARGETS)
CAPABILITY_FLAGS = (
    "tell", "change_input", "change_output", "refuse_call",
    "refuse_finish", "isolated_review", "cancel_observation",
)
CAPABILITY_FLAG_SET = frozenset(CAPABILITY_FLAGS)
RUN_MODES = ("active", "silent", "off")
RUN_MODE_SET = frozenset(RUN_MODES)
RECORD_MODES = ("active", "silent", "replay")
RECORD_MODE_SET = frozenset(RECORD_MODES)
DECISION_STATUSES = ("selected", "suppressed")
DECISION_STATUS_SET = frozenset(DECISION_STATUSES)
SUPPRESSION_REASONS = (
    "cooldown", "session_limit", "turn_budget_exhausted",
    "start_budget_exhausted", "retry_limit_exhausted", "cost_budget_exhausted",
    "time_budget_exhausted", "conflict_refusal_precedence",
    "conflict_single_change_per_target", "conflict_combined_finish_refusal",
    "conflict_recursive_review", "facts_unavailable", "rule_disabled",
    "adapter_off", "unapproved_pack",
)
SUPPRESSION_REASON_SET = frozenset(SUPPRESSION_REASONS)
DELIVERY_STATUSES = ("proposed", "delivered", "failed", "not_attempted")
DELIVERY_STATUS_SET = frozenset(DELIVERY_STATUSES)
PROMPT_POSITIONS = ("start_prefix", "turn_tail", "tool_result", "refusal", "subsession")
PROMPT_POSITION_SET = frozenset(PROMPT_POSITIONS)
RESPONSE_STATUSES = ("within_window", "late_pass", "miss", "incomplete", "unknown", "unmeasured", "none")
RESPONSE_STATUS_SET = frozenset(RESPONSE_STATUSES)
INCOMPLETE_TRACE_REASONS = (
    "cancelled", "timeout", "truncated_output", "missing_observations",
    "unclosed_tool_call", "redacted", "adapter_crash", "replay_gap",
)
INCOMPLETE_TRACE_REASON_SET = frozenset(INCOMPLETE_TRACE_REASONS)

CONTRACT_ERROR_CODES = {
    "UNKNOWN_KEY": "UNKNOWN_KEY",
    "MISSING_REQUIRED": "MISSING_REQUIRED",
    "INVALID_TYPE": "INVALID_TYPE",
    "INVALID_ENUM": "INVALID_ENUM",
    "INVALID_FORMAT": "INVALID_FORMAT",
    "INVALID_RANGE": "INVALID_RANGE",
    "INCOMPATIBLE_EVENT_FIELD": "INCOMPATIBLE_EVENT_FIELD",
    "INCOMPATIBLE_EVENT_ACTION": "INCOMPATIBLE_EVENT_ACTION",
    "INCOMPATIBLE_ROLE_ACTION": "INCOMPATIBLE_ROLE_ACTION",
    "MISSING_EXPECT_FOR_IF_IGNORED": "MISSING_EXPECT_FOR_IF_IGNORED",
    "INVALID_EXPECT_CHECK": "INVALID_EXPECT_CHECK",
    "UNKNOWN_DETECTOR": "UNKNOWN_DETECTOR",
    "UNSUPPORTED_EXPECT_DETECTOR": "UNSUPPORTED_EXPECT_DETECTOR",
    "INVALID_DETECTOR_PARAM": "INVALID_DETECTOR_PARAM",
    "UNKNOWN_TRANSFORM": "UNKNOWN_TRANSFORM",
    "INCOMPATIBLE_TRANSFORM_TARGET": "INCOMPATIBLE_TRANSFORM_TARGET",
    "INVALID_TRANSFORM_PARAM": "INVALID_TRANSFORM_PARAM",
    "UNKNOWN_FACT": "UNKNOWN_FACT",
    "MALFORMED_PLACEHOLDER": "MALFORMED_PLACEHOLDER",
    "UNSUPPORTED_CAPABILITY": "UNSUPPORTED_CAPABILITY",
    "DUPLICATE_RULE_ID": "DUPLICATE_RULE_ID",
    "LAYER_MISMATCH": "LAYER_MISMATCH",
    "INVALID_DIGEST": "INVALID_DIGEST",
    "UNAPPROVED_PACK": "UNAPPROVED_PACK",
    "INVALID_RECORD_INVARIANT": "INVALID_RECORD_INVARIANT",
}

MAX_INTERPOLATED_FACT_BYTES = 2048

DEFAULT_CAPABILITIES = {
    "tell": True,
    "change_input": True,
    "change_output": True,
    "refuse_call": True,
    "refuse_finish": True,
    "isolated_review": True,
    "cancel_observation": True,
}

DEFAULT_BUDGETS = {
    "start": {"max_bytes": 8192, "max_tokens": 2000, "max_messages": 8, "stable_prefix": True},
    "mid_session": {
        "max_messages_per_turn": 2, "max_bytes_per_turn": 4096,
        "default_cooldown_turns": 5, "append_at_turn_tail": True,
    },
    "retries": {
        "max_tool_refusals_per_session": 5,
        "max_finish_refusals_per_session": 3,
        "max_refusals_per_unresolved_state": 1,
        "max_review_passes_per_session": 1,
        "max_review_depth": 1,
    },
    "parent_task_limits": {"max_elapsed_ms": None, "max_spend_usd": None, "charge_reviews_and_retries": True},
}

DEFAULT_CONFLICT_RESOLUTION = {
    "action_precedence": ["refuse", "change", "review", "tell"],
    "combine_finish_refusals": True,
    "finish_refusals_before_review": True,
    "max_changes_per_target": 1,
    "pack_precedence": ["team", "stack", "universal"],
    "tie_breaker": "stable_rule_id",
    "message_cap_exempts_refusal": True,
    "message_cap_exempts_obligation_arming": True,
    "fail_closed_on_missing_capability": True,
}
