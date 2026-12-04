"""
ResearchFlow Admin Dashboard

Streamlit interface for administrators to monitor system and review escalations.
"""

# CRITICAL: Set up event loop BEFORE any other imports
# This ensures the database engine (created at import time) uses our loop
import asyncio
import nest_asyncio
import sys
import os

# ALWAYS create a fresh event loop and set it as THE loop for this thread
# This ensures database engine Queue objects bind to our loop
_streamlit_loop = asyncio.new_event_loop()
asyncio.set_event_loop(_streamlit_loop)

# Apply nest_asyncio to allow nested event loops
nest_asyncio.apply(_streamlit_loop)

# NOW safe to import modules that create database connections
import streamlit as st

import html
import pandas as pd
import httpx
from datetime import datetime, timedelta
import time
import logging
from dotenv import load_dotenv
from sqlalchemy import select

# Set up logger for this module
logger = logging.getLogger(__name__)

# Load environment variables
load_dotenv()

# Add parent directory to path for imports
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

# Phase 3b CSO Finding 2: streamlit processes start outside the FastAPI lifespan,
# so the encryption-key gate must run independently here. Without this call, a
# typo'd ENCRYPTION_KEY_PRIMARY in production surfaces only on the first PHI
# access as cryptography.fernet.InvalidToken inside a SQLAlchemy result-processor
# stack frame — burying the misconfiguration. With this call, the dashboard
# refuses to start and emits the same clean RuntimeError as `uvicorn`.
from app.security.encryption_keys import assert_encryption_key_present_if_production
from app.schemas._errors import log_internal_error

assert_encryption_key_present_if_production()

from app.langchain_orchestrator.request_facade import (
    ApprovalRefused,
    LangGraphRequestFacade,
)
from app.langchain_orchestrator.approval_bridge import (
    REJECT_FOR_REVISION,
    REJECT_NOT_FEASIBLE,
    REJECTION_ROUTE_KEY,
)
from app.database import get_db_session, get_engine
from app.database.workflow_states import StateKind, WorkflowState
from app.services.gate_telemetry import gate_telemetry_rows, load_gate_telemetry
from app.database.models import AgentExecution
from app.services.approval_service import ApprovalService

REJECT_FOR_REVISION_LABEL = "Reject for revision"
REJECT_NOT_FEASIBLE_LABEL = "Reject as not feasible"


def run_async(coroutine):
    """
    Run async code in Streamlit's persistent event loop.

    Uses the loop set up at module import time to ensure all
    database operations use the same loop.
    """
    return _streamlit_loop.run_until_complete(coroutine)


def _render_db_unreachable(exc: Exception, what: str) -> None:
    """Render a friendly error for a failed DB call. Use after catching from run_async."""
    # Type + ref only: DB driver messages can carry row values (#183).
    ref = log_internal_error(logger, f"Failed to load {what}", exc)
    st.error(
        f"Could not load {what}: the database isn't reachable. "
        "Check that PostgreSQL is running and DATABASE_URL is correct."
    )
    with st.expander("Error details"):
        st.code(f"{type(exc).__name__} (ref: {ref})")


def dot(tone: str) -> str:
    """A status dot as Streamlit colored-text markdown (no HTML)."""
    return f":{tone}[●]"


def state_kind(state) -> StateKind | None:
    """The registry's kind for a stored state; None for a value that is not a member.

    `current_state` is an unconstrained string, so a stray value must not raise here.
    """
    try:
        return WorkflowState((state or "").lower()).info.kind
    except ValueError:
        return None


def get_status_badge(state: str) -> str:
    """Status dot for a request state: done, moving, waiting on a person, failed.

    The kind comes from the state registry (#432). A request that has not started, a
    legacy value and a value that is not a state all get the gray dot.
    """
    if (state or "").lower() == WorkflowState.NEW_REQUEST.value:
        return dot("gray")
    kind = state_kind(state)
    if kind is StateKind.SUCCEEDED:
        return dot("green")
    if kind is StateKind.FAILED:
        return dot("red")
    if kind is StateKind.AWAITING_REVIEW:
        return dot("orange")
    if kind is StateKind.IN_PROGRESS:
        return dot("blue")
    return dot("gray")


def humanize(value) -> str:
    """'phenotype_review' -> 'Phenotype review'; None -> '—'."""
    if not value:
        return "—"
    text = str(value).replace("_", " ").strip()
    return text[:1].upper() + text[1:]


def timestamp(value) -> str:
    """First 19 characters of the value with the ISO 'T' as a space; '—' when empty.

    Any UTC offset is cut, so callers label the zone themselves.
    """
    if not value:
        return "—"
    return str(value).replace("T", " ")[:19]


def _no_latex(text: str) -> str:
    """Escape $ so two amounts in one markdown body never pair up as LaTeX."""
    return str(text).replace("$", "\\$")


def stamp(text: str) -> None:
    """The mono stamp: a quiet, exact record of when something was read."""
    st.markdown(f'<span class="rf-stamp">{html.escape(text)}</span>', unsafe_allow_html=True)


# Page-scoped styles (#365). The shared .streamlit/config.toml theme also styles
# the two portals, so this page overrides it locally. Tokens match #362.
PAGE_CSS = """
<style>
    :root {
        --rf-ink: #14181f;
        --rf-ink-2: #4a515c;
        --rf-ink-3: #6b727d;
        --rf-line: rgba(20, 24, 31, 0.08);
        --rf-raised: #f6f7f8;
        --rf-accent: #0b4fa8;
        --rf-accent-2: #093f86;
        --rf-mono: "Source Code Pro", ui-monospace, SFMono-Regular, Menlo, monospace;
    }
    [data-testid="stMainBlockContainer"] {
        max-width: 1600px;
        padding-top: 48px;
    }
    [data-testid="stMainBlockContainer"] h1 {
        font-size: 32px;
        font-weight: 500;
        letter-spacing: -0.01em;
        color: var(--rf-ink);
        padding-bottom: 4px;
    }
    [data-testid="stMainBlockContainer"] h2 {
        font-size: 24px;
        font-weight: 500;
        color: var(--rf-ink);
        padding: 8px 0 4px;
    }
    [data-testid="stMainBlockContainer"] h3,
    [data-testid="stDialog"] h3 {
        font-size: 18px;
        font-weight: 500;
        color: var(--rf-ink);
        padding: 16px 0 4px;
    }
    [data-testid="stMainBlockContainer"] h4 {
        font-size: 15px;
        font-weight: 500;
        color: var(--rf-ink-2);
    }
    [data-testid="stTabs"] [data-baseweb="tab-list"] {
        gap: 24px;
        border-bottom: 1px solid var(--rf-line);
    }
    [data-testid="stTabs"] [data-baseweb="tab"] p {
        font-size: 14px;
        color: var(--rf-ink-3);
        transition: color 120ms ease-out;
    }
    [data-testid="stTabs"] [data-baseweb="tab"][aria-selected="true"] p {
        color: var(--rf-ink);
        font-weight: 500;
    }
    [data-testid="stTabs"] [data-baseweb="tab-highlight"] {
        background-color: var(--rf-accent);
        height: 2px;
    }
    [data-testid="stTabs"] [data-baseweb="tab-border"] {
        display: none;
    }
    [data-testid="stMetric"] [data-testid="stMetricLabel"] p {
        font-size: 13px;
        color: var(--rf-ink-3);
    }
    [data-testid="stMetric"] [data-testid="stMetricValue"] {
        font-size: 28px;
        font-weight: 500;
        color: var(--rf-ink);
        font-variant-numeric: tabular-nums;
    }
    [data-testid="stExpander"] details {
        border: 1px solid var(--rf-line);
        border-radius: 8px;
    }
    [data-testid="stExpander"] summary p {
        font-size: 14px;
        color: var(--rf-ink);
    }
    [data-testid="stExpander"] summary code,
    [data-testid="stMarkdownContainer"] p code {
        font-family: var(--rf-mono);
        font-size: 12px;
        color: var(--rf-ink-2);
        background: var(--rf-raised);
        border: 1px solid var(--rf-line);
        border-radius: 4px;
        padding: 1px 4px;
    }
    [data-testid="stCode"] pre {
        background: var(--rf-raised);
        border: 1px solid var(--rf-line);
        border-radius: 8px;
    }
    [data-testid="stBaseButton-primary"] {
        background: var(--rf-accent);
        border-color: var(--rf-accent);
        transition: background-color 120ms ease-out;
    }
    [data-testid="stBaseButton-primary"]:hover {
        background: var(--rf-accent-2);
        border-color: var(--rf-accent-2);
    }
    [data-testid="stBaseButton-secondary"] {
        border: 1px solid var(--rf-line);
        color: var(--rf-ink-2);
        transition: background-color 120ms ease-out, color 120ms ease-out;
    }
    [data-testid="stBaseButton-secondary"]:hover {
        background: var(--rf-raised);
        border-color: var(--rf-line);
        color: var(--rf-ink);
    }
    [data-testid="stBaseButton-primary"]:focus-visible,
    [data-testid="stBaseButton-secondary"]:focus-visible {
        outline: 2px solid var(--rf-accent);
        outline-offset: 2px;
    }
    [data-testid="stDataFrame"] {
        border: 1px solid var(--rf-line);
        border-radius: 8px;
    }
    .rf-stamp {
        display: inline-block;
        padding: 2px 8px;
        font-family: var(--rf-mono);
        font-size: 12px;
        color: var(--rf-ink-3);
        border: 1px solid var(--rf-line);
        border-radius: 4px;
        font-variant-numeric: tabular-nums;
    }
</style>
"""


def check_delivery_status(request_id: str) -> dict:
    """
    Check if data is delivered for a request

    Returns dict with:
        - delivered: bool
        - files: list of file dicts
        - cohort_size: int
        - delivery_location: str
    or, when the check itself failed (an st.error was already shown), a dict whose
    "status" is one of backend_unreachable, timeout, unknown, unauthorized, http_error.
    """
    api_url = os.getenv("API_BASE_URL", "http://localhost:8000")
    try:
        # Call delivery API endpoint
        response = httpx.get(f"{api_url}/research/{request_id}/delivery", timeout=10.0)

        if response.status_code == 200:
            return response.json()
        if response.status_code == 404:
            # The route 404s for "request not visible" and "complete but no delivery
            # record" — both mean there is nothing to deliver.
            return {"delivered": False, "files": []}
        # Anything else is a refused or failed check, not an undelivered request (#405).
        if response.status_code == 401:
            st.error(
                "Couldn't check delivery status: authentication required. The dashboard "
                "does not pass API credentials yet, a known dev-mode limit shared by its "
                "other admin actions."
            )
            return {"status": "unauthorized"}
        # Don't echo response.text: it can carry server-side detail (#183).
        logger.warning("Delivery-status check got HTTP %s from %s", response.status_code, api_url)
        st.error(
            f"Couldn't check delivery status (HTTP {response.status_code}). Please retry; "
            f"if it keeps happening, contact platform support with code DELIV-{request_id}."
        )
        return {"status": "http_error"}
    except httpx.ConnectError as e:
        # Backend on :8000 is down. Lead with the recovery action a researcher can
        # take; demote the errno to a parenthetical for whoever debugs it (#77).
        log_internal_error(logger, "Delivery-status check could not reach the API backend", e)
        st.error(
            f"Can't reach the ResearchFlow API server at {api_url}. "
            "The backend service is likely stopped — ask the platform team to "
            "start it (or run `make run`), then refresh this page. "
            f"(Technical: {type(e).__name__} — connection refused on the API port.)"
        )
        return {"status": "backend_unreachable"}
    except httpx.TimeoutException as e:
        # Reachable but slow — distinct from "down". Retry framing, not "contact us".
        logger.warning("Delivery-status check timed out against %s", api_url)
        st.error(
            f"The API server at {api_url} is reachable but didn't respond within 10s. "
            "It may be under load — wait ~30 seconds and refresh to retry. "
            f"(Technical: {type(e).__name__}.)"
        )
        return {"status": "timeout"}
    except Exception as e:
        # Genuine delivery problem (not a connectivity class). Give an actionable,
        # quotable support code and truncate the raw exception so the leading line
        # stays researcher-readable (#77).
        ref = log_internal_error(logger, "Delivery-status check failed unexpectedly", e)
        st.error(
            "Couldn't check delivery status right now. Please retry; if it "
            f"keeps happening, contact platform support with code DELIV-{request_id} "
            f"(ref: {ref})."
        )
        return {"status": "unknown"}


def download_file(request_id: str, filename: str = None):
    """Download file(s) from delivered request"""
    try:
        api_url = os.getenv("API_BASE_URL", "http://localhost:8000")

        if filename:
            # Download specific file
            url = f"{api_url}/research/{request_id}/download/{filename}"
        else:
            # Download full ZIP package
            url = f"{api_url}/research/{request_id}/download"
            filename = f"{request_id}_data_package.zip"

        response = httpx.get(url, timeout=60.0)

        if response.status_code == 200:
            # Return file content for st.download_button
            return response.content, filename
        else:
            st.error(f"Download failed: {response.status_code} - {response.text}")
            return None, None

    except Exception as e:
        ref = log_internal_error(logger, "Download error", e)
        st.error(f"Download error (ref: {ref})")
        return None, None


def initialize_orchestrator():
    """Initialize orchestrator with all agents"""
    if "orchestrator" not in st.session_state:
        # Ensure database engine is initialized for current event loop
        # This prevents "Queue is bound to a different event loop" errors
        get_engine()

        # Sprint 7.2 Phase 4: A2A's ResearchRequestOrchestrator deleted; the
        # USE_LANGGRAPH_WORKFLOW + LANGGRAPH_ROLLOUT_PCT feature flags are
        # retired with it. LangGraph is now the unconditional default.
        orchestrator = LangGraphRequestFacade(
            use_real_agents=True,  # Use production agents
            use_persistence=True,  # Enable checkpointing
        )
        st.session_state.orchestrator = orchestrator


def show_requests_sidebar():
    """Show all submitted requests in sidebar"""
    st.subheader("Requests")

    # Get all requests (FIXED: include completed requests for search)
    try:
        requests = run_async(
            st.session_state.orchestrator.get_all_active_requests(include_completed=True)
        )
    except Exception as e:
        _render_db_unreachable(e, "requests")
        return

    # Search box
    search_term = st.text_input(
        "Search", key="search_requests", placeholder="Request ID or researcher"
    )

    # Status filter: every state the workflow writes. Legacy values (old rows only) are left out.
    all_statuses = [s.value for s in WorkflowState if s.info.kind is not StateKind.LEGACY]
    status_filter = st.multiselect(
        "Status",
        options=all_statuses,
        default=[],
        key="status_filter",
        format_func=lambda value: WorkflowState(value).info.label,
    )

    # Filter requests
    filtered_requests = requests
    if search_term:
        filtered_requests = [
            r
            for r in filtered_requests
            if search_term.lower() in r.get("request_id", "").lower()
            or search_term.lower() in r.get("researcher_info", {}).get("name", "").lower()
        ]
    if status_filter:
        filtered_requests = [
            r
            for r in filtered_requests
            if r.get("current_state", "").lower() in [s.lower() for s in status_filter]
        ]

    st.caption(f"{len(filtered_requests):,} of {len(requests):,} requests")

    # Display requests
    if filtered_requests:
        for idx, req in enumerate(filtered_requests):
            badge = get_status_badge(req.get("current_state", ""))
            req_id = req.get("request_id", "Unknown")

            with st.expander(f"{badge} `{req_id}`"):
                researcher_name = req.get("researcher_info", {}).get("name", "N/A")
                st.write(f"**Researcher:** {researcher_name}")
                st.write(f"**Status:** {humanize(req.get('current_state'))}")

                started_at = req.get("started_at", "")
                if started_at:
                    st.write(f"**Started:** {timestamp(started_at)}")

                # Check delivery
                delivery = check_delivery_status(req_id)
                if delivery.get("delivered"):
                    st.write(f"**Cohort:** {delivery.get('cohort_size', 0):,} patients")
                    st.write(f"**Files:** {len(delivery.get('files', []))} ready")

                if st.button("View details", key=f"view_{idx}_{req_id}"):
                    st.session_state.selected_request = req_id

        # Check if modal should be shown
        if st.session_state.get("selected_request"):
            show_request_details_modal(st.session_state.selected_request)
    else:
        st.info("No requests match the filters")


@st.dialog("Request details", width="large")
def show_request_details_modal(request_id: str):
    """Show detailed request information in modal"""

    # Get request status
    status = run_async(st.session_state.orchestrator.get_request_status(request_id))

    if not status:
        st.error(f"Request not found: {request_id}")
        return

    # Header
    st.subheader(f"Request `{request_id}`")

    # Metrics
    col1, col2, col3 = st.columns(3)
    with col1:
        st.metric("Status", humanize(status.get("current_state")))
    with col2:
        st.metric("Current agent", humanize(status.get("current_agent")))
    with col3:
        started = status.get("started_at", "")
        if started:
            try:
                started_dt = datetime.fromisoformat(started)
                duration = datetime.now() - started_dt
                st.metric("Duration", f"{duration.seconds // 60} min")
            except:
                st.metric("Duration", "N/A")

    st.markdown("---")

    # Researcher Info
    st.markdown("### Researcher")
    researcher = status.get("researcher_info", {})
    col1, col2 = st.columns(2)
    with col1:
        st.write(f"**Name:** {researcher.get('name', 'N/A')}")
        st.write(f"**Email:** {researcher.get('email', 'N/A')}")
    with col2:
        st.write(f"**Department:** {researcher.get('department', 'N/A')}")
        st.write(f"**IRB number:** {researcher.get('irb_number', 'N/A')}")

    st.markdown("---")

    # Workflow Timeline
    st.markdown("### Workflow timeline")
    if status.get("agents_involved"):
        for activity in reversed(status["agents_involved"][-10:]):  # Show last 10
            agent = humanize(activity.get("agent"))
            task = humanize(activity.get("task"))
            st.markdown(f"`{timestamp(activity.get('timestamp'))}` {agent}: {task}")
    else:
        st.info("No agent activity yet")

    st.markdown("---")

    # Approval History
    st.markdown("### Approval history")
    try:
        approval_history = run_async(st.session_state.orchestrator.get_approval_history(request_id))

        if approval_history:
            for approval in approval_history:
                approval_type = humanize(approval.get("approval_type"))
                tone = {
                    "approved": "green",
                    "rejected": "red",
                    "pending": "orange",
                    "modified": "blue",
                }.get(approval.get("status", ""), "gray")

                with st.expander(
                    f"{dot(tone)} {approval_type} · {humanize(approval.get('status'))}"
                ):
                    col1, col2 = st.columns(2)
                    with col1:
                        st.write(f"**Submitted:** {timestamp(approval.get('submitted_at'))}")
                        st.write(f"**Submitted by:** {approval.get('submitted_by', 'N/A')}")
                    with col2:
                        st.write(f"**Reviewed:** {timestamp(approval.get('reviewed_at'))}")
                        st.write(f"**Reviewed by:** {approval.get('reviewed_by', 'N/A')}")

                    if approval.get("review_notes"):
                        st.write(f"**Notes:** {approval.get('review_notes')}")
        else:
            st.info("No approvals recorded yet")
    except Exception as e:
        ref = log_internal_error(logger, "Could not load approval history", e)
        st.warning(f"Could not load approval history (ref: {ref})")

    st.markdown("---")

    show_preview_data_section(request_id, status)

    st.markdown("---")

    # Delivery is decided in the Pending Approvals tab (#230); FullWorkflow
    # never writes the old "delivery_review" state.
    show_download_section(request_id)

    # Close button
    if st.button("Close", type="secondary", use_container_width=True):
        del st.session_state.selected_request
        st.rerun()


def show_preview_data_section(request_id: str, status: dict):
    """Show preview data (10 rows per element) if available"""
    from app.database.models import DataDelivery
    from sqlalchemy import select

    st.markdown("### Preview data")

    # Check if preview data is available
    try:

        async def get_preview_data():
            async with get_db_session() as session:
                result = await session.execute(
                    select(DataDelivery).where(DataDelivery.request_id == request_id)
                )
                delivery = result.scalar_one_or_none()
                return delivery

        delivery = run_async(get_preview_data())

        if delivery and delivery.preview_data:
            st.success("Preview extraction complete: 10 rows per element")

            # Show preview QA report summary
            if delivery.preview_qa_report:
                qa_report = delivery.preview_qa_report
                passed = qa_report.get("overall_status") == "passed"
                st.info(
                    f"{dot('green' if passed else 'red')} Preview QA: "
                    f"{qa_report.get('overall_status', 'unknown')}"
                )

                # Show QA checks
                with st.expander("Preview QA checks"):
                    for check in qa_report.get("checks", []):
                        tone = "green" if check.get("passed") else "red"
                        st.write(
                            f"{dot(tone)} {check.get('check_name', 'Unknown')}: {check.get('message', 'N/A')}"
                        )

            # Display preview data tables
            st.markdown("#### Preview tables")
            st.caption("First 10 rows per data element")

            preview_data = delivery.preview_data
            for element_name, records in preview_data.items():
                if records:
                    with st.expander(f"{humanize(element_name)} · {len(records)} rows"):
                        # Convert to DataFrame for better display
                        df = pd.DataFrame(records)
                        st.dataframe(df, use_container_width=True, height=300)
                else:
                    st.caption(f"{humanize(element_name)}: no data")

            # Gate decisions go through the Pending Approvals queue, which resumes the
            # workflow; buttons here used to update the DB without it (#230).
            if status.get("current_state") in ("preview_qa", "preview_qa_review"):
                st.info("Approve or reject this preview in the Approvals tab.")

        elif status.get("current_state") in ["preview_extraction"]:
            # Show loading spinner for preview extraction
            with st.spinner("Extracting preview data, 10 rows per element"):
                # Get estimated time from SQL approval if available
                async def get_estimated_time():
                    async with get_db_session() as session:
                        from app.database.models import Approval
                        from sqlalchemy import select

                        result = await session.execute(
                            select(Approval)
                            .where(Approval.request_id == request_id)
                            .where(Approval.approval_type == "phenotype_sql")
                        )
                        approval = result.scalar_one_or_none()
                        if approval and approval.approval_data:
                            return approval.approval_data.get("estimated_extraction_time_hours", 0)
                        return 0

                est_time = run_async(get_estimated_time())
                st.info(preview_time_message(est_time))

                # Auto-refresh every 5 seconds to check for completion
                st.caption("Refreshes every 5 seconds")
                time.sleep(5)
                st.rerun()
        elif status.get("current_state") in [
            "data_extraction",
            "qa_validation",
            "delivery_review",
            "data_delivery",
            "delivered",
            "complete",
        ]:
            st.success("Preview approved; the full extraction has run")
        else:
            st.caption("No preview yet. The request has not reached preview extraction")

    except Exception as e:
        ref = log_internal_error(logger, "Could not load preview data", e)
        st.warning(f"Could not load preview data (ref: {ref})")


def show_download_section(request_id: str):
    """Show download options in modal"""
    st.markdown("### Data delivery")

    delivery_info = check_delivery_status(request_id)

    if delivery_info.get("delivered"):
        st.success("Data ready for download")

        # Metrics
        col1, col2, col3 = st.columns(3)
        with col1:
            st.metric("Cohort size", f"{delivery_info.get('cohort_size', 0):,}")
        with col2:
            st.metric("Data elements", len(delivery_info.get("data_elements", [])))
        with col3:
            st.metric("Files", len(delivery_info.get("files", [])))

        st.markdown("---")

        # Download ZIP
        st.markdown("**Complete package (ZIP)**")
        st.caption("All data files, the data dictionary, the QA report and documentation")

        if st.button(
            "Download ZIP",
            icon=":material/download:",
            type="primary",
            use_container_width=True,
            key=f"dl_zip_{request_id}",
        ):
            with st.spinner("Preparing download"):
                file_content, filename = download_file(request_id)
                if file_content:
                    st.download_button(
                        label="Save ZIP file",
                        data=file_content,
                        file_name=filename,
                        mime="application/zip",
                        type="primary",
                        use_container_width=True,
                        key=f"save_zip_{request_id}",
                    )
                    st.success(f"Ready to download: {filename}")

        st.markdown("---")

        # Individual files
        st.markdown("**Individual files**")
        files = delivery_info.get("files", [])
        if files:
            for idx, file_info in enumerate(files):
                filename = file_info.get("filename", "unknown")
                size_mb = file_info.get("size_mb", 0)

                col1, col2 = st.columns([3, 1])
                with col1:
                    st.markdown(f"`{filename}` · {size_mb:.2f} MB")
                with col2:
                    if st.button(
                        "Download", key=f"dl_admin_{request_id}_{idx}", use_container_width=True
                    ):
                        with st.spinner(f"Downloading {filename}"):
                            file_content, _ = download_file(request_id, filename)
                            if file_content:
                                st.download_button(
                                    label="Save",
                                    data=file_content,
                                    file_name=filename,
                                    mime="text/csv" if filename.endswith(".csv") else "text/plain",
                                    key=f"save_admin_{request_id}_{idx}",
                                    use_container_width=True,
                                )
        else:
            st.info("No files available")

        # QA Summary
        if delivery_info.get("qa_report_summary"):
            st.markdown("---")
            st.markdown("**Quality assurance summary**")
            st.json(delivery_info["qa_report_summary"])

    else:
        # check_delivery_status() already surfaced a researcher-readable st.error
        # for these connectivity/error states (#77); don't stack a misleading
        # "Data not yet delivered. Current status: Unknown" box beneath it.
        if delivery_info.get("status") in {
            "backend_unreachable",
            "timeout",
            "unknown",
            "unauthorized",
            "http_error",
        }:
            return
        current_state = delivery_info.get("current_state", "unknown")
        st.info(f"Data not yet delivered. Current status: {humanize(current_state)}")


def main():
    """Main admin dashboard application"""
    st.set_page_config(
        page_title="ResearchFlow admin",
        page_icon=":material/fact_check:",
        layout="wide",
    )
    st.markdown(PAGE_CSS, unsafe_allow_html=True)

    # Initialize orchestrator
    initialize_orchestrator()

    # Header
    st.title("ResearchFlow admin")
    st.caption("Review gates, pipeline health and LLM cost for research data requests")

    # Auto-refresh controls
    col1, col2, col3, col4 = st.columns([2, 2, 2, 6], vertical_alignment="bottom")

    with col1:
        auto_refresh = st.checkbox("Auto-refresh", value=False, key="auto_refresh")

    with col2:
        refresh_interval = st.selectbox(
            "Interval",
            options=[5, 10, 30, 60],
            format_func=lambda x: f"{x}s",
            key="refresh_interval",
            disabled=not auto_refresh,
        )

    with col3:
        if st.button("Refresh", icon=":material/refresh:", key="manual_refresh"):
            st.rerun()

    st.session_state.last_refresh = datetime.now()
    with col4:
        stamp(f"Read at {st.session_state.last_refresh.strftime('%H:%M:%S')}")

    # Main layout: Sidebar + Main Area
    col_sidebar, col_main = st.columns([1, 3])

    # Sidebar with request list
    with col_sidebar:
        show_requests_sidebar()

    # Main area with tabs
    with col_main:
        # Tabs
        tab1, tab2, tab3, tab4, tab5, tab6, tab7 = st.tabs(
            [
                "Overview",
                "Agent metrics",
                "Approvals",
                "Escalations",
                "Analytics",
                "Materialized views",
                "Cost telemetry",
            ]
        )

        with tab1:
            show_overview()

        with tab2:
            show_agent_metrics()

        with tab3:
            show_pending_approvals()

        with tab4:
            show_escalations()

        with tab5:
            show_analytics()

        with tab6:
            show_materialized_views()

        with tab7:
            show_cost_telemetry()

    # Auto-refresh logic
    if auto_refresh:
        time.sleep(refresh_interval)
        st.rerun()


def show_overview():
    """Display system overview"""
    st.header("Overview")

    # Completed requests too: a request that ended in qa_failed or not_feasible has
    # completed_at set, and the default query drops it, so Failed would stay 0 (#435).
    try:
        requests = run_async(
            st.session_state.orchestrator.get_all_active_requests(include_completed=True)
        )
    except Exception as e:
        _render_db_unreachable(e, "system overview")
        return

    kinds = [state_kind(r["current_state"]) for r in requests]
    in_progress = sum(k in (StateKind.IN_PROGRESS, StateKind.AWAITING_REVIEW) for k in kinds)
    completed = kinds.count(StateKind.SUCCEEDED)
    failed = kinds.count(StateKind.FAILED)

    # Metrics
    col1, col2, col3, col4 = st.columns(4)

    with col1:
        st.metric("Requests", f"{len(requests):,}")

    with col2:
        st.metric("In progress", f"{in_progress:,}")

    with col3:
        st.metric("Completed", f"{completed:,}")

    with col4:
        st.metric("Failed", f"{failed:,}", delta=-failed if failed > 0 else None)

    # Legacy and unrecognised values fit none of the three counts; say so, so they add up.
    other = len(requests) - in_progress - completed - failed
    if other:
        st.caption(f"{other:,} in legacy or unrecognised states, not counted above")

    # Recent requests
    st.subheader("Recent requests")

    if requests:
        df_data = []
        for req in requests[:10]:  # Show last 10
            df_data.append(
                {
                    "Request ID": req["request_id"],
                    "Researcher": req["researcher_info"].get("name", "N/A"),
                    "Status": humanize(req["current_state"]),
                    "Current agent": humanize(req.get("current_agent")),
                    "Started": timestamp(req["started_at"]),
                }
            )

        df = pd.DataFrame(df_data)
        st.dataframe(df, use_container_width=True, hide_index=True)
    else:
        st.info("No requests yet")


def show_agent_metrics():
    """
    Display agent performance metrics from database

    NOTE: Queries AgentExecution table instead of in-memory state
    to support cross-process visibility (Researcher Portal → Admin Dashboard)
    """
    st.header("Agent metrics")

    # Query AgentExecution table from database
    async def fetch_agent_metrics():
        async with get_db_session() as session:
            # Sprint 7.2 migration gap fix (2026-05-17, discovered during
            # Sprint 6.5 portal walkthrough on REQ-20260517-A097C5F6): the
            # old A2A pattern populated orchestrator.agents via explicit
            # register_agent() calls. LangGraphRequestFacade constructs
            # agents internally and leaves self.agents = {} empty, so this
            # panel rendered "No agent metrics available yet" for every
            # request even when agent_executions had rows.
            #
            # Derive registered_agents from the agent_executions table
            # itself — self-maintaining as the agent set evolves and works
            # regardless of which orchestrator implementation is wired.
            distinct_agents_result = await session.execute(
                select(AgentExecution.agent_id)
                .where(AgentExecution.agent_id.isnot(None))
                .distinct()
            )
            registered_agents = [row[0] for row in distinct_agents_result.all()]

            # Initialize metrics for ALL registered agents
            metrics_by_agent = {}
            for agent_id in registered_agents:
                metrics_by_agent[agent_id] = {
                    "total_tasks": 0,
                    "successful_tasks": 0,
                    "failed_tasks": 0,
                    "durations": [],
                    "state": "idle",
                }

            # Get all agent executions
            result = await session.execute(
                select(AgentExecution).order_by(AgentExecution.started_at.desc())
            )
            all_executions = result.scalars().all()

            # Populate metrics from execution records
            for execution in all_executions:
                agent_id = execution.agent_id

                # Only count executions from registered agents
                if agent_id in metrics_by_agent:
                    metrics_by_agent[agent_id]["total_tasks"] += 1

                    if execution.status == "success":
                        metrics_by_agent[agent_id]["successful_tasks"] += 1
                    elif execution.status == "failed":
                        metrics_by_agent[agent_id]["failed_tasks"] += 1

                    if execution.completed_at and execution.started_at:
                        duration = (execution.completed_at - execution.started_at).total_seconds()
                        metrics_by_agent[agent_id]["durations"].append(duration)

            # Calculate success rate and avg duration for all agents
            for agent_id, metrics in metrics_by_agent.items():
                metrics["success_rate"] = (
                    metrics["successful_tasks"] / metrics["total_tasks"]
                    if metrics["total_tasks"] > 0
                    else 0
                )
                metrics["avg_duration_seconds"] = (
                    sum(metrics["durations"]) / len(metrics["durations"])
                    if metrics["durations"]
                    else 0
                )

            return metrics_by_agent

    try:
        all_metrics = run_async(fetch_agent_metrics())
    except Exception as e:
        _render_db_unreachable(e, "agent metrics")
        return

    if not all_metrics:
        st.info("No agent metrics available yet")
        return

    # Create metrics table
    metrics_data = []
    for agent_id, metrics in all_metrics.items():
        agent_name = agent_id.replace("_", " ").title()
        metrics_data.append(
            {
                "Agent": agent_name,
                "State": metrics["state"],
                "Tasks": metrics["total_tasks"],
                "Successful": metrics["successful_tasks"],
                "Failed": metrics["failed_tasks"],
                "Success rate": f"{metrics['success_rate']:.1%}",
                "Avg duration (s)": f"{metrics['avg_duration_seconds']:.1f}",
            }
        )

    df = pd.DataFrame(metrics_data)
    st.dataframe(df, use_container_width=True, hide_index=True)

    # Agent status indicators
    st.subheader("Agent status")

    lines = []
    for agent_id, metrics in all_metrics.items():
        status = metrics["state"]
        tone = "green" if status == "idle" else "blue" if status == "working" else "red"
        lines.append(
            f"- {dot(tone)} {humanize(agent_id)} · {status} · {metrics['total_tasks']:,} tasks"
        )
    st.markdown("\n".join(lines))


def show_pending_approvals():
    """Display pending approvals requiring human review"""
    st.header("Approvals")
    st.caption("Human review gates. A request does not move past a gate until it is decided here")

    # Filter by approval type
    col1, col2, col3 = st.columns([2, 2, 6])

    with col1:
        approval_type_filter = st.selectbox(
            "Type",
            [
                "All",
                "Requirements",
                "Phenotype SQL",
                "Preview QA",
                "Extraction",
                "Delivery",
                "Scope Change",
            ],
            key="approval_type_filter",
        )

    with col2:
        reviewer_email = st.text_input(
            "Your email", placeholder="informatician@hospital.org", key="reviewer_email"
        )

    # Fetch pending approvals from database
    try:
        # Map UI selections to database values
        type_map = {
            "All": None,
            "Requirements": "requirements",
            "Phenotype SQL": "phenotype_sql",
            "Preview QA": "preview_qa",
            "Extraction": "extraction",
            "Delivery": "delivery",
            "Scope Change": "scope_change",
        }

        approval_type_param = type_map[approval_type_filter]

        # Fetch approvals directly from database
        async def fetch_approvals():
            async with get_db_session() as session:
                approval_service = ApprovalService(session)
                approvals = await approval_service.get_pending_approvals(
                    approval_type=approval_type_param
                )
                return approvals

        try:
            approvals_db = run_async(fetch_approvals())
        except Exception as e:
            _render_db_unreachable(e, "pending approvals")
            return

        # Convert to dict format for display
        approvals = [
            {
                "id": approval.id,
                "request_id": approval.request_id,
                "approval_type": approval.approval_type,
                "submitted_at": approval.submitted_at.isoformat(),
                "submitted_by": approval.submitted_by,
                "timeout_at": approval.timeout_at.isoformat() if approval.timeout_at else None,
                "approval_data": approval.approval_data,
            }
            for approval in approvals_db
        ]

        # Metrics
        col1, col2, col3, col4 = st.columns(4)

        with col1:
            st.metric("Pending", f"{len(approvals):,}")

        with col2:
            sql_approvals = len([a for a in approvals if a.get("approval_type") == "phenotype_sql"])
            st.metric(
                "SQL reviews",
                f"{sql_approvals:,}",
                help="SQL must be approved before it runs",
            )

        with col3:
            req_approvals = len([a for a in approvals if a.get("approval_type") == "requirements"])
            st.metric("Requirements", f"{req_approvals:,}")

        with col4:
            scope_approvals = len(
                [a for a in approvals if a.get("approval_type") == "scope_change"]
            )
            st.metric("Scope changes", f"{scope_approvals:,}")

        # Gate telemetry (#144): what the human gates catch, and how fast. Aggregates only.
        with st.expander("Gate telemetry: decisions, reviewer time, what rejections caught"):
            try:
                st.dataframe(gate_telemetry_rows(run_async(load_gate_telemetry())))
            except Exception as e:
                _render_db_unreachable(e, "gate telemetry")

        # Display approvals
        st.subheader("Awaiting review")

        if not approvals:
            st.info("No pending approvals")
        else:
            # One card open at a time keeps a long queue scannable (#365).
            first_sql = next(
                (a["id"] for a in approvals if a["approval_type"] == "phenotype_sql"), None
            )
            for approval in approvals:
                display_approval_card(
                    approval, reviewer_email, expanded=approval["id"] == first_sql
                )

    except Exception as e:
        ref = log_internal_error(logger, "Error fetching approvals", e)
        st.error(f"Error fetching approvals (ref: {ref})")


def display_approval_card(approval, reviewer_email, expanded=False):
    """Display a single approval card with all details and action buttons"""
    approval_id = approval["id"]
    approval_type = approval["approval_type"]
    request_id = approval["request_id"]
    submitted_at = approval["submitted_at"]
    submitted_by = approval.get("submitted_by", "Unknown")
    timeout_at = approval.get("timeout_at")
    approval_data = approval.get("approval_data", {})

    # Determine urgency based on timeout
    tone, urgency = "gray", ""
    if timeout_at:
        timeout_dt = datetime.fromisoformat(timeout_at.replace("Z", "+00:00"))
        time_remaining = timeout_dt - datetime.now()
        hours_remaining = time_remaining.total_seconds() / 3600

        if hours_remaining < 0:
            tone, urgency = "red", "overdue"
        elif hours_remaining < 2:
            tone, urgency = "red", "due within 2 h"
        elif hours_remaining < 6:
            tone, urgency = "orange", "due within 6 h"

    type_label_map = {
        "requirements": "Requirements review",
        "phenotype_sql": "SQL review",
        "preview_qa": "Preview QA failed, review required",
        "extraction": "Extraction approval",
        "delivery": "Delivery approval",
        "scope_change": "Scope change",
    }
    label = type_label_map.get(approval_type, humanize(approval_type))

    with st.expander(
        f"{dot(tone)} {label} · `{request_id}`" + (f" · {urgency}" if urgency else ""),
        expanded=expanded,
    ):
        # Header info
        col1, col2, col3 = st.columns(3)
        with col1:
            st.write(f"**Request ID:** `{request_id}`")
        with col2:
            st.write(f"**Submitted:** {timestamp(submitted_at)}")
        with col3:
            if timeout_at:
                st.write(f"**Timeout:** {timestamp(timeout_at)}")

        st.write(f"**Submitted by:** {submitted_by}")

        st.divider()

        # Display type-specific approval data
        if approval_type == "phenotype_sql":
            display_sql_approval(approval_data)

        elif approval_type == "preview_qa":
            display_preview_qa_approval(approval_data)

        elif approval_type == "requirements":
            display_requirements_approval(approval_data)

        elif approval_type == "scope_change":
            display_scope_change_approval(approval_data)

        elif approval_type == "delivery":
            display_delivery_approval(approval_data)

        elif approval_type == "extraction":
            display_extraction_approval(approval_data)

        st.divider()

        # Action buttons
        st.subheader("Decision")

        col1, col2, col3 = st.columns(3)

        with col1:
            if st.button(
                "Approve",
                icon=":material/check:",
                key=f"approve_{approval_id}",
                type="primary",
                use_container_width=True,
            ):
                # Email optional for MVP (SSO handles authorization)
                reviewer = reviewer_email if reviewer_email else "System Admin"
                handle_approval_response(approval_id, "approve", reviewer, "", {})

        with col2:
            if st.button(
                "Modify and approve",
                icon=":material/edit:",
                key=f"modify_{approval_id}",
                use_container_width=True,
            ):
                st.session_state[f"show_modify_{approval_id}"] = True

        with col3:
            if st.button(
                "Reject",
                icon=":material/close:",
                key=f"reject_{approval_id}",
                use_container_width=True,
            ):
                st.session_state[f"show_reject_{approval_id}"] = True

        # Modification interface
        if st.session_state.get(f"show_modify_{approval_id}", False):
            st.subheader("Approve with modifications")
            notes = st.text_area(
                "Notes",
                placeholder="What you changed and why",
                key=f"modify_notes_{approval_id}",
            )

            if approval_type == "phenotype_sql":
                modified_sql = st.text_area(
                    "Modified SQL",
                    value=approval_data.get("sql_query", ""),
                    height=200,
                    key=f"modified_sql_{approval_id}",
                )
                modifications = {"sql_query": modified_sql}
            else:
                modifications = {}

            if st.button("Submit modifications", key=f"submit_modify_{approval_id}"):
                # Email optional for MVP (SSO handles authorization)
                reviewer = reviewer_email if reviewer_email else "System Admin"
                handle_approval_response(approval_id, "modify", reviewer, notes, modifications)
                st.session_state[f"show_modify_{approval_id}"] = False

        # Rejection interface
        if st.session_state.get(f"show_reject_{approval_id}", False):
            st.subheader("Reject")
            rejection_modifications = {}
            if approval_type == "phenotype_sql":
                # An explicit choice: the router never reads the reason's wording (#434)
                route_label = st.radio(
                    "What happens to the request",
                    [REJECT_FOR_REVISION_LABEL, REJECT_NOT_FEASIBLE_LABEL],
                    captions=[
                        "The SQL is regenerated and comes back for review",
                        "The request ends and the researcher is told it is not feasible",
                    ],
                    key=f"reject_route_{approval_id}",
                )
                rejection_modifications = {
                    REJECTION_ROUTE_KEY: (
                        REJECT_NOT_FEASIBLE
                        if route_label == REJECT_NOT_FEASIBLE_LABEL
                        else REJECT_FOR_REVISION
                    )
                }
            reject_reason = st.text_area(
                "Reason for rejection",
                placeholder="What is wrong and what needs to change",
                key=f"reject_reason_{approval_id}",
            )

            if st.button(
                "Confirm rejection", key=f"confirm_reject_{approval_id}", type="secondary"
            ):
                if not reject_reason:
                    st.error("Give a reason for the rejection")
                else:
                    # Email optional for MVP (SSO handles authorization)
                    reviewer = reviewer_email if reviewer_email else "System Admin"
                    handle_approval_response(
                        approval_id, "reject", reviewer, reject_reason, rejection_modifications
                    )
                    st.session_state[f"show_reject_{approval_id}"] = False


def preview_time_message(est_time) -> str:
    """Spinner text for preview extraction; est_time is None when the cohort
    estimate failed (#245)."""
    if not est_time or est_time <= 0:
        return "Extraction in progress..."
    if est_time < 1:
        return f"Estimated time: ~{int(est_time * 60)} minutes"
    return f"Estimated time: ~{est_time:.1f} hours"


def display_sql_approval(data):
    """Display SQL approval details with syntax highlighting"""

    # Display Research Request Context (NEW - shows what researcher requested)
    st.subheader("Research request")

    # Display original request text
    initial_request = data.get("initial_request", "")
    if initial_request:
        st.info(f"**Original request:** {initial_request}")
    else:
        st.info("**Original request:** not available")

    # Display structured requirements
    requirements = data.get("structured_requirements", {})
    if requirements:
        with st.expander("Structured requirements", expanded=True):
            # Display inclusion criteria
            inclusion = requirements.get("inclusion_criteria", [])
            if inclusion:
                st.markdown("**Inclusion criteria**")
                for criterion in inclusion:
                    # Handle both string and dict formats
                    if isinstance(criterion, dict):
                        criterion_text = criterion.get("description", str(criterion))
                    else:
                        criterion_text = str(criterion)
                    st.markdown(f"- {criterion_text}")

            # Display exclusion criteria
            exclusion = requirements.get("exclusion_criteria", [])
            if exclusion:
                st.markdown("**Exclusion criteria**")
                for criterion in exclusion:
                    if isinstance(criterion, dict):
                        criterion_text = criterion.get("description", str(criterion))
                    else:
                        criterion_text = str(criterion)
                    st.markdown(f"- {criterion_text}")

            # Display data elements
            data_elements = requirements.get("data_elements", [])
            if data_elements:
                st.markdown(f"**Data elements:** {', '.join(str(elem) for elem in data_elements)}")

            # Display time period
            time_period = requirements.get("time_period", {})
            if time_period and isinstance(time_period, dict):
                start = time_period.get("start", "N/A")
                end = time_period.get("end", "N/A")
                st.markdown(f"**Time period:** {start} to {end}")

            # Display PHI level
            phi_level = requirements.get("phi_level", "N/A")
            st.markdown(f"**PHI level:** {humanize(phi_level)}")

    st.divider()

    # SQL Query Review Section
    st.subheader("SQL to review")

    st.warning(
        "If approved, this SQL runs against the production FHIR database. Check that:\n"
        "- the syntax is correct\n"
        "- the date filters fit the request\n"
        "- the cohort size is plausible\n"
        "- no identifying fields are selected\n"
        "- the joins and selections match the criteria"
    )

    # SQL Query
    sql_query = data.get("phenotype_sql", "N/A")
    st.code(sql_query, language="sql")

    # Metrics. A failed estimate arrives as None, never as a count (#245).
    estimate = data.get("cohort_estimate") or {}
    cohort = data.get("estimated_cohort_size")
    estimate_unavailable = cohort is None or estimate.get("status") == "unavailable"
    col1, col2, col3, col4 = st.columns(4)

    with col1:
        st.metric(
            "Estimated Cohort",
            (
                "Unavailable"
                if estimate_unavailable
                else f"{cohort:,}" if isinstance(cohort, int) else cohort
            ),
        )

    with col2:
        feasibility = data.get("feasibility_score")
        st.metric("Feasibility Score", "—" if feasibility is None else f"{feasibility:.2f}")

    with col3:
        availability = data.get("data_availability", {}).get("overall_availability", 0)
        st.metric("Data Availability", f"{availability:.1%}")

    with col4:
        extraction_time = data.get("estimated_extraction_time_hours", 0)
        if extraction_time is None:
            time_display = "—"
        elif extraction_time < 1:
            time_display = f"{int(extraction_time * 60)} min"
        else:
            time_display = f"{extraction_time:.1f} hrs"
        st.metric("Est. Preview Time", time_display)

    # Auto-Feasibility Assessment (informational, not decision gate)
    auto_assessment = data.get("auto_feasibility_assessment", "unknown")
    if estimate_unavailable:
        ref = estimate.get("error_ref")
        st.error(
            "**Cohort estimate unavailable.** The count query failed"
            + (f" (ref: {ref})" if ref else "")
            + ". No cohort size is known; review the SQL on its own."
        )
    elif auto_assessment == "not_feasible":
        st.error(
            "**Auto-Assessment: Low Cohort Size Detected**\n\n"
            "The automated feasibility check found a small cohort. "
            "Read the SQL closely and consider:\n"
            "- Whether broader inclusion criteria would be appropriate\n"
            "- Whether the SQL query accurately represents the research intent\n"
            "- Whether this cohort size is acceptable for the study design"
        )
    elif auto_assessment == "feasible":
        st.success("**Auto-assessment:** adequate cohort size")

    # Warnings
    warnings = data.get("warnings", [])
    if warnings:
        st.warning(
            "**Warnings**\n"
            + "\n".join(
                _no_latex(f"- {w.get('message', w) if isinstance(w, dict) else w}")
                for w in warnings
            )
        )

    # Recommendations
    recommendations = data.get("recommendations", [])
    if recommendations:
        st.info(
            "**Recommendations**\n"
            + "\n".join(
                _no_latex(f"- {rec.get('suggestion', rec) if isinstance(rec, dict) else rec}")
                for rec in recommendations
            )
        )


def display_preview_qa_approval(data):
    """Display preview QA failure details for review"""
    st.subheader("Preview QA failed, review required")

    # Display failure message
    message = data.get(
        "message",
        "Preview QA validation failed. Manual review required before proceeding to full extraction.",
    )
    st.error(message)

    # Display cohort check results
    cohort_check = data.get("cohort_check", {})
    if cohort_check:
        st.subheader("Cohort count mismatch")

        col1, col2, col3 = st.columns(3)
        with col1:
            actual_size = cohort_check.get("details", {}).get("actual_cohort_size", "N/A")
            st.metric("Actual cohort", actual_size)
        details = cohort_check.get("details", {})
        # None means the estimate failed; there is nothing to compare (#245).
        estimated_size = details.get("estimated_cohort_size", "N/A")
        with col2:
            st.metric(
                "Estimated Cohort", "Unavailable" if estimated_size is None else estimated_size
            )
        with col3:
            tolerance = details.get("tolerance", "N/A")
            st.metric("Tolerance (±)", "—" if tolerance is None else tolerance)

        # Show expected range
        if details.get("lower_bound") is not None and details.get("upper_bound") is not None:
            lower = details["lower_bound"]
            upper = details["upper_bound"]
            st.info(f"**Expected Range:** {lower} - {upper} patients")

        # Show check message
        check_message = cohort_check.get("message", "")
        if check_message:
            st.warning(f"**Issue:** {check_message}")

    st.divider()

    # Display QA report if available
    qa_report = data.get("qa_report", {})
    if qa_report:
        st.subheader("QA report")

        overall_status = qa_report.get("overall_status", "unknown")
        if overall_status == "failed":
            st.error(f"**Overall status:** {overall_status}")
        else:
            st.success(f"**Overall status:** {overall_status}")

        # Display issues
        issues = qa_report.get("issues", [])
        if issues:
            st.markdown("**Issues found**")
            for issue in issues:
                check_name = issue.get("check_name", "Unknown")
                severity = issue.get("severity", "info")
                message = issue.get("message", "No message")

                tone = {"critical": "red", "warning": "orange", "info": "blue"}.get(
                    severity, "gray"
                )

                st.markdown(f"{dot(tone)} **{check_name}**: {message}")

    st.divider()

    # Display preview package metadata if available
    preview_package = data.get("preview_package", {})
    if preview_package:
        metadata = preview_package.get("metadata", {})
        if metadata:
            st.subheader("Preview package metadata")
            st.json(metadata)

    # Decision guidance
    st.info(
        "**Approve** runs the full extraction despite the mismatch. Use it when the "
        "difference is acceptable, such as a known data quality gap. The extraction "
        "includes every patient the SQL matches.\n\n"
        "**Reject** sends the request back to the phenotype agent for new SQL. Use it "
        "when the criteria are wrong or incomplete."
    )


def display_requirements_approval(data):
    """Display requirements approval details"""
    st.subheader("Requirements review")

    structured_reqs = data.get("structured_requirements", {})
    completeness = data.get("completeness_score", 0)

    # Completeness score
    st.metric("Completeness", f"{completeness:.1%}")

    # Study details
    if "study_title" in structured_reqs:
        st.write(f"**Study title:** {structured_reqs['study_title']}")

    # Inclusion criteria
    inclusion = structured_reqs.get("inclusion_criteria", [])
    if inclusion:
        st.write("**Inclusion criteria**")
        for criterion in inclusion:
            st.write(f"- {criterion}")

    # Exclusion criteria
    exclusion = structured_reqs.get("exclusion_criteria", [])
    if exclusion:
        st.write("**Exclusion criteria**")
        for criterion in exclusion:
            st.write(f"- {criterion}")

    # Data elements
    elements = structured_reqs.get("data_elements", [])
    if elements:
        st.write(f"**Data elements:** {', '.join(str(e) for e in elements)}")

    # Full requirements (using details/summary instead of nested expander)
    st.markdown("---")
    st.markdown("**Full requirements (JSON)**")
    st.json(structured_reqs)


def display_scope_change_approval(data):
    """Display scope change approval with impact analysis"""
    st.subheader("Scope change request")

    requested_changes = data.get("requested_changes", {})
    reason = data.get("reason", "N/A")
    impact = data.get("impact_analysis", {})

    # Reason
    st.write(f"**Reason:** {reason}")

    # Requested changes
    st.write("**Requested changes**")
    st.json(requested_changes)

    st.divider()

    # Impact analysis
    st.subheader("Impact analysis")

    severity = impact.get("severity", "unknown")

    col1, col2, col3 = st.columns(3)

    with col1:
        st.metric("Severity", humanize(severity))

    with col2:
        requires_rework = impact.get("requires_rework", False)
        st.metric("Requires rework", "Yes" if requires_rework else "No")

    with col3:
        delay = impact.get("estimated_delay_hours", 0)
        st.metric("Estimated delay", f"{delay} h")

    # Restart point
    if impact.get("restart_from_state"):
        st.warning(f"The workflow restarts from `{impact['restart_from_state']}`")

    # Affected components
    affected = impact.get("affected_components", [])
    if affected:
        st.write(f"**Affected components:** {', '.join(affected)}")


def display_delivery_approval(data):
    """Display the full-QA result and what will be delivered (payload: ApprovalBridge "delivery")."""
    st.subheader("Delivery approval")

    message = data.get("message")
    if message:
        st.info(_no_latex(message))

    qa_report = data.get("qa_report") or {}
    overall_status = qa_report.get("overall_status") or data.get("overall_status") or "unknown"
    if overall_status == "passed":
        st.success(f"**QA status:** {overall_status}")
    else:
        st.error(f"**QA status:** {overall_status}")

    # The agent writes a list of check dicts; the workflow's stub path writes {name: result}.
    checks = qa_report.get("checks") or []
    if isinstance(checks, dict):
        checks = [{"check_name": name, **(result or {})} for name, result in checks.items()]
    if checks:
        st.markdown("**QA checks**")
        for check in checks:
            tone = "green" if check.get("passed") else "red"
            detail = check.get("message")
            st.markdown(
                _no_latex(
                    f"{dot(tone)} **{check.get('check_name', 'Unknown')}**"
                    + (f": {detail}" if detail else "")
                )
            )

    issues = qa_report.get("issues") or []
    if issues:
        st.markdown("**Issues found**")
        for issue in issues:
            st.markdown(
                _no_latex(
                    f"{dot('red')} **{issue.get('check_name', 'Unknown')}**: "
                    f"{issue.get('message', 'No message')}"
                )
            )

    recommendations = qa_report.get("recommendations") or []
    if recommendations:
        st.info(
            "**Recommendations**\n" + "\n".join(_no_latex(f"- {rec}") for rec in recommendations)
        )

    st.divider()

    # What will be delivered. Metadata only: the package also holds the cohort rows.
    st.markdown("**What will be delivered**")
    metadata = (data.get("data_package") or {}).get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    st.metric("Cohort size", f"{data.get('cohort_size') or 0:,}")
    elements = data.get("data_elements") or []
    st.write(f"**Data elements:** {', '.join(map(str, elements)) if elements else '—'}")
    empty = metadata.get("data_elements_empty") or []
    if empty:
        st.warning(_no_latex(f"Extracted with no records: {', '.join(map(str, empty))}"))
    st.write(f"**PHI level:** {metadata.get('phi_level') or '—'}")
    st.write(f"**Format:** {metadata.get('delivery_format') or '—'}")


def display_extraction_approval(data):
    """Display extraction approval details"""
    st.subheader("Data extraction approval")

    st.write("**Extraction details**")
    st.json(data)


def handle_approval_response(approval_id, decision, reviewer, notes, modifications):
    """Handle approval response (approve/reject/modify) and trigger workflow continuation"""
    try:
        logger.info(
            f"[Admin Dashboard] Processing approval {approval_id}: {decision} by {reviewer}"
        )

        async def process_approval_with_orchestrator():
            # Call orchestrator's process_approval_response method
            # This handles BOTH database update AND workflow continuation
            logger.info(
                f"[Admin Dashboard] Calling orchestrator.process_approval_response for approval {approval_id}"
            )
            await st.session_state.orchestrator.process_approval_response(
                approval_id=approval_id,
                reviewer=reviewer,
                decision=decision,
                notes=notes,
                modifications=modifications,
            )
            logger.info(
                f"[Admin Dashboard] orchestrator.process_approval_response completed for approval {approval_id}"
            )

        run_async(process_approval_with_orchestrator())

        if decision == "approve":
            st.success(f"Approval {approval_id} approved. The workflow continues to the next agent")
            logger.info(f"[Admin Dashboard] Approval {approval_id} approved successfully")
        elif decision == "reject":
            st.error(
                f"Approval {approval_id} rejected. The request returns to the agent that raised it"
            )
            logger.info(f"[Admin Dashboard] Approval {approval_id} rejected")
        elif decision == "modify":
            st.success(
                f"Approval {approval_id} approved with modifications. The workflow continues with the changes"
            )
            logger.info(f"[Admin Dashboard] Approval {approval_id} modified and approved")

        # Trigger refresh after 2 seconds
        time.sleep(2)
        st.rerun()

    except ApprovalRefused:
        logger.warning(f"[Admin Dashboard] Approval {approval_id} refused")
        st.warning(
            f"Approval {approval_id} was not applied: it is already decided, or its "
            "workflow is not waiting on it yet. Refresh the queue and try again."
        )
    except Exception as e:
        ref = log_internal_error(
            logger, f"[Admin Dashboard] Error processing approval {approval_id}", e
        )
        st.error(f"Error processing approval (ref: {ref})")


def show_escalations():
    """Display escalations requiring human review"""
    st.header("Escalations")
    st.caption(
        "An escalation lands here when an agent fails after its retries, a data quality "
        "check fails critically, a request is not feasible, or a decision needs human judgment"
    )

    st.subheader("Pending reviews")

    escalations = []  # TODO: Retrieve from database

    if escalations:
        for escalation in escalations:
            with st.expander(f"`{escalation['request_id']}` · {escalation['reason']}"):
                st.write(f"**Agent:** {escalation['agent']}")
                st.write(f"**Error:** {escalation['error']}")

                col1, col2, col3 = st.columns(3)
                with col1:
                    if st.button("Approve", key=f"approve_{escalation['id']}"):
                        st.success("Approved")
                with col2:
                    if st.button("Modify", key=f"modify_{escalation['id']}"):
                        st.info("Show modification interface")
                with col3:
                    if st.button("Reject", key=f"reject_{escalation['id']}"):
                        st.error("Rejected")
    else:
        st.info("No pending escalations")


def show_cost_telemetry():
    """Sprint 8.1 #31 — admin tab for prompt-optimization cost verification.

    Renders a panel per portal showing median cost-per-request over the last
    30 requests vs the 1.3× projected band ceiling. Gate badge fires green
    when the sprint's pre-committed verification criterion is met.

    Data source: LangSmith API (see ADR in
    docs/decisions/0018-sprint-8-1-langsmith-cost-source-of-truth.md
    "Sprint 8.1 — LangSmith is source-of-truth for LLM cost"). The service queries runs
    tagged `portal:formal` / `portal:exploratory` (added in #29), groups
    formal-portal runs by `thread_id` metadata for cost-per-request
    aggregation, and computes USD cost from token counts via the local
    pricing table.

    #31 implements the formal portal panel; #32 adds the exploratory portal
    panel + real aggregation method. Until #32 lands, the exploratory
    section is intentionally not rendered.
    """
    from app.services.cost_telemetry_service import (
        CostTelemetryService,
        FORMAL_BAND_CEILING_USD,
    )

    st.header("Cost telemetry")
    st.caption(
        "Median LLM cost over the last 30 requests per portal, against a band of 1.3 × the "
        "measured baseline. Source: LangSmith runs tagged by portal (ADR 0018; ceilings "
        "from ADR 0025 and, for the exploratory portal, ADR 0028)"
    )
    st.info(
        "**Corrected 2026-05-14 (ADR 0023).** Before this fix the figures were about 3 × too "
        "high while caching was active, because `cache_read` tokens were charged twice in "
        "`_run_cost_usd`. The original formal-portal baseline of $0.009026 was unaffected (cache hit rate "
        "was 0% then).\n\n"
        "**Corrected 2026-11-03 (#271).** Cache-write tokens were also charged twice (input "
        "rate plus cache-write rate), inflating cold-cache calls about 1.6 ×. Warm, cache-read "
        "calls were unaffected.",
        icon=":material/info:",
    )

    service = CostTelemetryService()

    col_formal, col_exp = st.columns(2)

    with col_formal:
        st.subheader("Formal Portal")
        st.caption("6-agent workflow · cost per request, grouped by `thread_id`")

        try:
            summary = run_async(service.get_formal_portal_cost_p50(n=30))
        except Exception as exc:
            ref = log_internal_error(logger, "Failed to fetch LangSmith data", exc)
            st.error(f"Failed to fetch LangSmith data (ref: {ref})")
            st.info(
                "If this is offline-dev, the dashboard depends on LangSmith API; "
                "ensure `LANGSMITH_API_KEY` is set and reachable."
            )
            return

        st.metric(
            label="Median cost per request",
            value=f"${summary.median_usd:.5f}",
            delta=f"band ≤ ${summary.band_ceiling_usd:.5f}",
            delta_color=("normal" if summary.gate_status == "green" else "inverse"),
        )
        st.caption(
            f"Sample {summary.n_observed} of 30 · "
            f"cache hit rate {summary.cache_hit_rate * 100:.1f}%"
        )
        if summary.gate_status == "gray":
            st.info(
                f"Not enough data yet: {summary.n_observed} of 30 threads observed. "
                "The gate reads once the rolling window holds 30"
            )
        elif summary.gate_status == "green":
            st.success("Gate pass: the median is within the band")
        elif summary.gate_status == "red":
            st.error(
                f"Gate fail: the median (\\${summary.median_usd:.5f}) is over the "
                f"band (\\${summary.band_ceiling_usd:.5f})"
            )

    with col_exp:
        st.subheader("Exploratory Portal")
        st.caption("Text2SQL · cost per query, per root trace")

        try:
            exp_summary = run_async(service.get_exploratory_portal_cost_p50(n=30))
        except Exception as exc:
            ref = log_internal_error(logger, "Failed to fetch LangSmith data", exc)
            st.error(f"Failed to fetch LangSmith data (ref: {ref})")
            return

        st.metric(
            label="Median cost per query",
            value=f"${exp_summary.median_usd:.5f}",
            delta=f"band ≤ ${exp_summary.band_ceiling_usd:.5f}",
            delta_color=("normal" if exp_summary.gate_status == "green" else "inverse"),
        )
        st.caption(
            f"Sample {exp_summary.n_observed} of 30 · "
            f"cache hit rate {exp_summary.cache_hit_rate * 100:.1f}%"
        )
        if exp_summary.gate_status == "gray":
            st.info(
                f"Not enough data yet: {exp_summary.n_observed} of 30 queries observed. "
                "The gate reads once the rolling window holds 30"
            )
        elif exp_summary.gate_status == "green":
            st.success("Gate pass: the median is within the band")
        elif exp_summary.gate_status == "red":
            st.error(
                f"Gate fail: the median (\\${exp_summary.median_usd:.5f}) is over the "
                f"band (\\${exp_summary.band_ceiling_usd:.5f})"
            )

    # Sprint 6.4 cycle 6 — Materialized View health surface.
    # Reads logs/mv_health.jsonl (written by post_write_health_check after
    # every batch materialize). Shows the last 20 health records + per-view
    # current-alarm state. The reader returns [] cold-start.
    st.divider()
    st.subheader("Materialized view health")
    st.caption(
        "After each batch materialize, each view's row count is checked against a HAPI "
        "oracle from the same run. A delta over 5% marks the view `warn`; the alarm fires "
        "after 3 warns in a row for one view. Source: `logs/mv_health.jsonl`"
    )

    from app.sql_on_fhir.runner.mv_health_check import (
        DEFAULT_ALARM_CONSECUTIVE_RUNS,
        DEFAULT_LOG_PATH,
        check_alarm,
        read_recent_health_records,
    )

    recent = read_recent_health_records(n=20)
    if not recent:
        st.info(
            f"No health-check records yet. Run `python scripts/materialize_views.py` "
            f"to materialize the 3 sqlonfhir views; records land in `{DEFAULT_LOG_PATH}`"
        )
    else:
        views_in_log = sorted({r["view_name"] for r in recent})
        alarm_views = [
            v for v in views_in_log if check_alarm(v, n_runs=DEFAULT_ALARM_CONSECUTIVE_RUNS)
        ]
        if alarm_views:
            st.error(
                f"Alarm: {len(alarm_views)} view(s) at {DEFAULT_ALARM_CONSECUTIVE_RUNS} "
                f"consecutive warns: {', '.join(alarm_views)}. Investigate "
                f"before the next batch materialize"
            )
        else:
            st.success(
                f"No active alarms. {len(views_in_log)} view(s) reporting; "
                f"the last {len(recent)} records are within threshold"
            )
        # The health log writes UTC (mv_health_check), so the stamp says so.
        stamp(f"Data as of {timestamp(max(r.get('ts', '') for r in recent))} UTC")

        # Render last 20 records as a dataframe. Newest LAST per file order
        # so the table reads chronologically.
        rows = []
        for r in recent:
            rows.append(
                {
                    "ts": r.get("ts", ""),
                    "view": r.get("view_name", ""),
                    "actual": f"{r.get('actual_count', 0):,}",
                    "oracle": f"{r.get('oracle_count', 0):,}",
                    "delta_pct": f"{r.get('delta_pct', 0.0):.4f}",
                    "status": r.get("status", ""),
                    "git_commit": r.get("git_commit", ""),
                }
            )
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)


def show_materialized_views():
    """Issue #18: admin tab for managing the Lambda Architecture's batch layer.

    Triggers POST /analytics/materialized-views/refresh-all (CONCURRENTLY +
    parallel via asyncio.gather, per #18). Renders per-view results.

    NOTE on auth: admin endpoint requires admin-role JWT (Sprint 6.1 audit
    middleware enforces auth on this route). The dashboard-from-streamlit
    auth path is a known-incomplete dev-mode pattern shared by the rest of
    this dashboard (e.g., line 119's /research/{id}/delivery call) — fixing
    streamlit→API auth is out of scope for #18 and tracked separately. In
    dev with audit middleware bypass (e.g., REDIS_AUDIT_URL unset), the
    button works; in production, it returns 401/403.
    """
    st.header("Materialized views")
    st.caption(
        "The batch layer: views in the `sqlonfhir` schema. Refresh runs concurrently, "
        "so cohort queries are not blocked while it runs"
    )

    api_url = os.getenv("API_BASE_URL", "http://localhost:8000")

    if st.button("Refresh all materialized views", icon=":material/refresh:", type="primary"):
        with st.spinner("Refreshing 7 views in parallel"):
            try:
                response = httpx.post(
                    f"{api_url}/analytics/materialized-views/refresh-all",
                    timeout=120.0,
                )
                if response.status_code == 401:
                    st.error(
                        "Authentication required. The dashboard does not pass API "
                        "credentials yet, a known dev-mode limit shared by its other "
                        "admin actions"
                    )
                elif response.status_code == 403:
                    st.error("Refreshing materialized views needs the admin role")
                elif response.status_code != 200:
                    st.error(f"Refresh failed (HTTP {response.status_code}): {response.text}")
                else:
                    data = response.json()
                    st.success(
                        f"Refreshed {data['success']} of {data['total_views']} views"
                        + (f" ({data['failed']} failed)" if data["failed"] else "")
                    )
                    # Per-view results table
                    rows = []
                    for r in data["results"]:
                        rows.append(
                            {
                                "View": r["view_name"],
                                "Status": "ok" if r["success"] else "failed",
                                "Duration (ms)": (
                                    f"{r.get('refresh_duration_ms', 0):.0f}"
                                    if r["success"]
                                    else "—"
                                ),
                                "Rows": (f"{r.get('row_count', 0):,}" if r["success"] else "—"),
                                "Error": r.get("error", ""),
                            }
                        )
                    st.dataframe(pd.DataFrame(rows), use_container_width=True)
            except httpx.TimeoutException:
                st.error("Refresh timed out after 120 seconds")
            except Exception as e:
                ref = log_internal_error(logger, "Unexpected error", e)
                st.error(f"Unexpected error (ref: {ref})")


def show_analytics():
    """Display analytics and insights"""
    st.header("Analytics")
    st.info(
        "Illustrative figures, not measured. This tab is not wired to request data yet",
        icon=":material/info:",
    )

    # Request volume over time
    st.subheader("Request volume")

    # Mock data for demonstration
    dates = pd.date_range(start=datetime.now() - timedelta(days=30), end=datetime.now(), freq="D")
    volume_data = pd.DataFrame(
        {
            "Date": dates,
            "Submitted": [i % 5 + 2 for i in range(len(dates))],
            "Completed": [i % 4 + 1 for i in range(len(dates))],
        }
    )

    # One accent: the completed line is the one to track; submitted stays neutral.
    st.line_chart(volume_data.set_index("Date"), color=["#9aa0a8", "#0b4fa8"])

    # ROI Metrics
    st.subheader("Cost per request")

    col1, col2, col3, col4 = st.columns(4)

    with col1:
        st.metric("Manual cost per request", "$1,500")

    with col2:
        st.metric("Automated cost per request", "$150", delta="-$1,350 vs manual")

    with col3:
        st.metric("Hours saved", "1,200", delta="+150 vs last month")

    with col4:
        st.metric("Total savings", "$75,000", delta="+$7,500 vs last month")

    # Most requested data elements
    st.subheader("Most requested data elements")

    element_data = pd.DataFrame(
        {
            "Element": ["Clinical Notes", "Lab Results", "Medications", "Diagnoses", "Procedures"],
            "Requests": [45, 38, 32, 28, 15],
        }
    )

    st.bar_chart(element_data.set_index("Element"), color="#6b727d", horizontal=True)


if __name__ == "__main__":
    main()
