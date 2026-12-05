"""The record-mcp MCP server: tools, resources, and a prompt over the violation catalog."""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from record_mcp import __version__
from record_mcp.catalog import Catalog, CatalogError, default_catalog
from record_mcp.checks.builtin import SCHEMA_PATH
from record_mcp.engine import Engine, GroupBy
from record_mcp.inputs import InputError, InputFormat, load_traces
from record_mcp.models import (
    ChainReport,
    FrameworkList,
    Rule,
    RuleList,
    RuleSummary,
    Scope,
    Severity,
    TraceReport,
)

INSTRUCTIONS = """\
record-mcp checks RECORD audit traces (https://github.com/vigilai-tech/record-spec) for
regulatory and policy violations. Use `check_trace` for one decision and `check_trace_chain` for
several traces from the same case or investigation thread; chain rules (duplicate IDs, closed
escalations without review, SAR deadlines, ...) only run in `check_trace_chain`. Every violation
cites the regulation that motivates it.

To check against one jurisdiction's rules only (e.g. US: SEC, FINRA, CFTC, FinCEN, DOJ; or EU:
AI Act, MiFID II, MAR), pass `jurisdictions` (see `list_frameworks`); citations in the report are
then limited to that jurisdiction. Pass `agent_type` (trade_surveillance, comms_surveillance,
order_execution) to run the required-control rules for that kind of agent, i.e. the controls the
agent should have evaluated and recorded in `policy_evaluation`. Otherwise the type is inferred
from `agent_id`. If the agent's own rule ids are not recognised, map them with
`control_mappings`.

Use `list_rules` / `get_rule` to explain a rule, and report violations exactly as returned; do not
invent additional findings. Results are automated checks of the trace against the catalog, not
legal advice or a determination of compliance.
"""

READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
)

TraceInput = Annotated[
    dict[str, Any] | str | None,
    Field(description="A RECORD trace as a JSON object (or JSON string). Omit when using `path`."),
]
TracesInput = Annotated[
    list[dict[str, Any]] | str | None,
    Field(description="RECORD traces as a JSON array (or a JSON/JSONL string). Omit when using "
          "`path`."),
]
PathInput = Annotated[
    str | None,
    Field(description="Path to a .json (object or array) or .jsonl file. Only available when the "
          "server runs over stdio."),
]
FormatInput = Annotated[
    InputFormat,
    Field(description="'record' for RECORD documents, 'openinference' for OpenInference span "
          "dicts (converted with record-py's adapt_span)."),
]
FrameworksInput = Annotated[
    list[str] | None,
    Field(description="Only evaluate rules citing these framework ids (see list_frameworks), and "
          "run their field-gap analyses. Default: all rules; gap analyses chosen from each "
          "trace's authority_basis."),
]
JurisdictionsInput = Annotated[
    list[str] | None,
    Field(description="Only evaluate rules citing frameworks of these jurisdictions: 'us', 'eu', "
          "'uk', 'intl' (see list_frameworks). Combined with `frameworks` as a union. Citations "
          "in the report are limited to the selected frameworks."),
]
AgentTypeInput = Annotated[
    str | None,
    Field(description="Kind of agent that produced the trace: 'trade_surveillance', "
          "'comms_surveillance' or 'order_execution' (see list_frameworks). Selects the "
          "required-control rules. Default: inferred from agent_id; none run if not inferred."),
]
ControlMappingsInput = Annotated[
    dict[str, list[str]] | None,
    Field(description="Map a required-control rule id to your own policy_evaluation rule_ids "
          "that satisfy it, e.g. {\"REC-TS-002\": [\"SURV-WASH-01\"]}. Use when your rule ids "
          "and names do not match the rule's patterns."),
]
MinSeverityInput = Annotated[
    Severity, Field(description="Drop violations below this severity.")
]
GapsInput = Annotated[
    bool, Field(description="Include per-regulation missing-field (GAP.*) violations.")
]


def build_server(
    *, allow_file_input: bool, catalog: Catalog | None = None, max_traces: int | None = None
) -> MCPServer:
    """Build the server. *allow_file_input* must be False for network transports.

    *max_traces* caps how many traces one call may submit (bounds CPU per request on a public
    deployment); None means no cap.
    """
    catalog = catalog or default_catalog()
    engine = Engine(catalog)
    mcp = MCPServer(
        "record-mcp",
        title="RECORD Violation Checker",
        description="Find regulatory and policy violations in RECORD audit traces.",
        instructions=INSTRUCTIONS,
        website_url="https://github.com/vigilai-tech/record-mcp",
        version=__version__,
    )

    def traces_from(inline: Any, path: str | None, input_format: InputFormat) -> list[dict]:
        try:
            docs = load_traces(inline, path, input_format=input_format,
                               allow_files=allow_file_input)
        except InputError as exc:
            raise ToolError(str(exc)) from exc
        if max_traces is not None and len(docs) > max_traces:
            raise ToolError(f"Input contains {len(docs)} traces; this server accepts at most "
                            f"{max_traces} per call.")
        return docs

    # ── tools ─────────────────────────────────────────────────────────────────

    @mcp.tool(annotations=READ_ONLY)
    def check_trace(
        trace: TraceInput = None,
        path: PathInput = None,
        input_format: FormatInput = "record",
        frameworks: FrameworksInput = None,
        jurisdictions: JurisdictionsInput = None,
        agent_type: AgentTypeInput = None,
        control_mappings: ControlMappingsInput = None,
        min_severity: MinSeverityInput = "info",
        include_gaps: GapsInput = True,
    ) -> TraceReport:
        """Check one RECORD trace for violations.

        Runs schema conformance, behavioral rules (human oversight, escalation, temporal,
        provenance, integrity), required-control rules for the agent type (controls the agent
        should have evaluated, e.g. spoofing or wash trading for trade surveillance) and
        per-regulation field-gap analysis. Returns status
        (pass / warn / fail), counts by severity, and every violation with its JSON-pointer path,
        evidence, regulatory citations, and remediation. Use check_trace_chain for several traces.
        """
        docs = traces_from(trace, path, input_format)
        if len(docs) != 1:
            raise ToolError(f"Input contains {len(docs)} traces; use check_trace_chain.")
        try:
            return engine.check_trace(docs[0], frameworks=frameworks, jurisdictions=jurisdictions,
                                      agent_type=agent_type, control_mappings=control_mappings,
                                      min_severity=min_severity, include_gaps=include_gaps)
        except InputError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(annotations=READ_ONLY)
    def check_trace_chain(
        traces: TracesInput = None,
        path: PathInput = None,
        group_by: Annotated[
            GroupBy,
            Field(description="How to split traces into chains. 'auto' groups by "
                  "decision_lineage.case_id, falling back to investigation_thread_id; 'none' "
                  "treats the whole input as one chain."),
        ] = "auto",
        input_format: FormatInput = "record",
        frameworks: FrameworksInput = None,
        jurisdictions: JurisdictionsInput = None,
        agent_type: AgentTypeInput = None,
        control_mappings: ControlMappingsInput = None,
        min_severity: MinSeverityInput = "info",
        include_gaps: GapsInput = True,
    ) -> ChainReport:
        """Check a chain of RECORD traces: every per-trace rule plus cross-trace rules.

        Cross-trace rules include duplicate record_ids, agent version drift within a case,
        escalations closed without human review, human overrides the agent reasserted, outcome
        status regressions, and SAR filing deadlines. Returns the chains found, per-trace
        reports, chain violations, and overall status.
        """
        docs = traces_from(traces, path, input_format)
        try:
            return engine.check_chain(docs, group_by=group_by, frameworks=frameworks,
                                      jurisdictions=jurisdictions, agent_type=agent_type,
                                      control_mappings=control_mappings,
                                      min_severity=min_severity, include_gaps=include_gaps)
        except InputError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(annotations=READ_ONLY)
    def list_rules(
        framework: Annotated[str | None, Field(description="Only rules citing this framework.")]
        = None,
        jurisdiction: Annotated[
            str | None, Field(description="Only rules citing a framework of this jurisdiction "
                              "('us', 'eu', 'uk', 'intl').")
        ] = None,
        agent_type: Annotated[
            str | None, Field(description="Only required-control rules for this agent type.")
        ] = None,
        scope: Annotated[Scope | None, Field(description="'trace' or 'chain'.")] = None,
        category: Annotated[str | None, Field(description="e.g. human_oversight, escalation, "
                                              "temporal, provenance, integrity, "
                                              "required_control, field_gap.")]
        = None,
        include_generated: Annotated[
            bool, Field(description="Include GAP.* rules generated from record-py.")
        ] = True,
    ) -> RuleList:
        """List violation rules in the catalog, optionally filtered."""
        in_jurisdiction = catalog.frameworks_in([jurisdiction]) if jurisdiction else None
        rules = [
            RuleSummary(
                id=r.id, title=r.title, scope=r.scope, severity=r.severity, category=r.category,
                frameworks=sorted({c.framework for c in r.citations}), source=r.source,
            )
            for r in catalog.rules.values()
            if (framework is None or any(c.framework == framework for c in r.citations))
            and (in_jurisdiction is None
                 or any(c.framework in in_jurisdiction for c in r.citations))
            and (agent_type is None or agent_type in r.applies_to.agent_types)
            and (scope is None or r.scope == scope)
            and (category is None or r.category == category)
            and (include_generated or r.source == "catalog")
        ]
        return RuleList(count=len(rules), rules=rules)

    @mcp.tool(annotations=READ_ONLY)
    def get_rule(rule_id: Annotated[str, Field(description="e.g. REC-HO-001")]) -> Rule:
        """Full definition of one rule: description, citations, params, remediation."""
        try:
            return catalog.rule(rule_id)
        except CatalogError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(annotations=READ_ONLY)
    def list_frameworks(
        jurisdiction: Annotated[
            str | None, Field(description="Only frameworks of this jurisdiction ('us', 'eu', "
                              "'uk', 'intl').")
        ] = None,
    ) -> FrameworkList:
        """Regulatory frameworks known to the catalog (jurisdiction, authorities such as SEC,
        CFTC, DOJ or ESMA, authority_basis prefixes), the record-py gap analyses each triggers,
        and the agent types that select required-control rules."""
        return FrameworkList(
            frameworks=[f for f in catalog.frameworks.values()
                        if jurisdiction is None or f.jurisdiction == jurisdiction.lower()],
            gap_analyses=catalog.gap_analyses,
            agent_types=list(catalog.agent_types.values()),
        )

    # ── resources ─────────────────────────────────────────────────────────────

    @mcp.resource("record://schema", name="record-schema", mime_type="application/json",
                  description="The RECORD JSON Schema (draft-07) traces are validated against.")
    def schema() -> str:
        return SCHEMA_PATH.read_text(encoding="utf-8")

    @mcp.resource("record://rules", name="rule-catalog", mime_type="application/json",
                  description="Index of every violation rule.")
    def rule_index() -> str:
        return json.dumps(
            [{"id": r.id, "title": r.title, "scope": r.scope, "severity": r.severity,
              "uri": f"record://rules/{r.id}"} for r in catalog.rules.values()],
            indent=2,
        )

    @mcp.resource("record://rules/{rule_id}", name="rule", mime_type="application/yaml",
                  description="One rule's YAML definition.")
    def rule_yaml(rule_id: str) -> str:
        return catalog.rule_yaml(rule_id)

    # ── prompts ───────────────────────────────────────────────────────────────

    @mcp.prompt(title="Audit RECORD trace(s)")
    def audit_trace(
        source: str = "",
        chain: Literal["yes", "no"] = "no",
        jurisdiction: str = "",
    ) -> str:
        """Audit RECORD trace(s) and write an examiner-ready violation summary."""
        tool = "check_trace_chain" if chain == "yes" else "check_trace"
        where = f" for {source}" if source else ""
        scope = f" with jurisdictions=[\"{jurisdiction}\"]" if jurisdiction else ""
        return (
            f"Run the record-mcp `{tool}` tool{where}{scope}. Then write an examiner-ready "
            "summary:\n"
            "1. Overall status and counts by severity.\n"
            "2. Violations grouped by severity (critical → info). For each, give the rule id, "
            "what is wrong (with the JSON path and evidence), and the cited regulations.\n"
            "3. Separate schema problems, behavioral violations, chain violations, required "
            "controls the agent did not evaluate (category required_control), and "
            "missing-field gaps (GAP.*).\n"
            "4. A prioritised remediation list using each rule's remediation text.\n"
            "Report only violations the tool returned. If the tool reports errors, list them "
            "separately as tooling issues, not violations. State that the findings are "
            "automated checks against the record-mcp catalog, not legal advice."
        )

    return mcp
