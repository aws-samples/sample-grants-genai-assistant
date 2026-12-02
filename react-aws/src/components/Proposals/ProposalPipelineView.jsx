import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { generateClient } from 'aws-amplify/api';
import { getCurrentUser } from 'aws-amplify/auth';
import './ProposalPipelineView.css';

const client = generateClient();

// THE TRANSPORT IS POLLING, NOT AN APPSYNC SUBSCRIPTION
//
// This view re-reads the existing owner-scoped listProposalsByUser query every
// POLL_INTERVAL_MS while the watched run is non-terminal. That is a deliberate
// choice, not an oversight: there is no AppSync event stream for proposal
// generation to subscribe to.
//
// bc/proposal-generation-agent/agent.py:626 calls
// appsync_client.publish_proposal_update(...), but that method does not exist
// in bc/proposal-generation-agent/appsync_client.py, so the AttributeError is
// swallowed by the except at agent.py:627-628 and nothing is ever published.
// There is also no DynamoDB stream or pipe on the Proposal table, and
// Amplify's generated onUpdateProposal never fires because the agent writes to
// DynamoDB directly rather than through AppSync. Implementing the publish path
// is a backend + agent-container change tracked separately; this demo branch
// does not make it.
//
// So every value on screen is pulled from the same genuine DynamoDB writes the
// agent makes — just pulled instead of pushed.
const POLL_INTERVAL_MS = 3000;

const SECTION_STEP_PREFIX = 'Generating ';
const SECTION_STAGE_INDEX = 4;

// One box per status write the pipeline genuinely makes. Each `match` tests
// the `currentStep` string the agent (or the initiator Lambda) writes to
// DynamoDB. `progress` is displayed but never used for matching: it is 30 for
// both "Preparing generation prompts" and the first section, so it cannot
// disambiguate stages 3 and 4.
const STAGES = [
  {
    title: 'Request accepted',
    detail: 'AppSync generateProposal mutation -> initiator Lambda wrote the run record',
    match: (step) => step === 'Initializing'
  },
  {
    title: 'AgentCore runtime',
    detail: 'proposal-generation-agent is executing inside the AgentCore runtime',
    match: (step) => step === 'Initializing proposal generation'
  },
  {
    title: 'Knowledge base retrieval',
    detail: 'Bedrock knowledge base retrieve over OpenSearch Serverless',
    match: (step) => step === 'Retrieving grant requirements and documents'
  },
  {
    title: 'Prompt assembly',
    detail: 'Bedrock Prompt Management fetch',
    match: (step) => step === 'Preparing generation prompts'
  },
  {
    title: 'Section generation',
    detail: 'per section: knowledge base retrieve, Bedrock model streaming, guardrail grounding',
    match: (step) => step.startsWith(SECTION_STEP_PREFIX)
  },
  {
    title: 'Assemble and upload',
    detail: 'HTML assembly, then S3 put',
    match: (step) => step === 'Assembling and uploading proposal'
  },
  {
    title: 'PDF converter agent',
    detail: 'agent-to-agent invoke_agent_runtime -> pdf-converter-agent',
    match: (step) => step === 'Converting proposal to PDF'
  },
  {
    title: 'Evaluator agent',
    detail: 'agent-to-agent invoke_agent_runtime -> proposal-evaluator-agent',
    match: (step) => step === 'Evaluating proposal quality'
  },
  {
    title: 'Complete',
    detail: 'completion metadata written',
    match: (step) => step === 'Proposal generation complete'
  }
];

const LAST_STAGE_INDEX = STAGES.length - 1;

const listProposalsQuery = `
  query ListProposalsByUser($userId: String!) {
    listProposalsByUser(userId: $userId)
  }
`;

const isCompleted = (item) => (item?.status || '').toUpperCase() === 'COMPLETED';

// The agent writes FAILED (agent.py:556); the initiator writes lowercase
// failed (proposal-generation-agentcore/handler.py:184, :343).
const isFailed = (item) =>
  (item?.status || '').toUpperCase() === 'FAILED' ||
  (item?.currentStep || '').startsWith('Error:');

const isTerminal = (item) => isCompleted(item) || isFailed(item);

// The proposals-query Lambda returns the DynamoDB item as JSON, so `metadata`
// arrives as an object. The initiator writes it as a JSON string
// (handler.py:366) before the agent overwrites it with a map
// (agent.py:600-611), so handle both.
const parseMetadata = (raw) => {
  if (!raw) return null;
  if (typeof raw === 'string') {
    try {
      return JSON.parse(raw);
    } catch (err) {
      return null;
    }
  }
  return typeof raw === 'object' ? raw : null;
};

const formatDuration = (ms) => {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms < 0) return null;
  const totalSeconds = Math.round(ms / 1000);
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return minutes > 0 ? `${minutes}m ${seconds}s` : `${seconds}s`;
};

// Three significant figures, not fixed decimals, so scores that differ only
// below the second decimal stay distinguishable.
//
// This was .toFixed(2), which rendered the live run's three real guardrail
// grounding scores — 0.07542225837061137, 0.08138706654170572 and
// 0.08153265629367372 — as three identical "0.08"s. Distinct measurements
// displayed as one repeated number read as a hardcoded constant, which is
// exactly what this view must never do. Significant figures hold at either
// magnitude: 0.0754 stays separable and 0.840 still reads 0.84.
//
// Number(...) drops the trailing zeros toPrecision pads with, so 1 renders as
// "1" rather than "1.00" and 0.77 as "0.77" rather than "0.770".
const formatScore = (value) =>
  typeof value === 'number' && Number.isFinite(value)
    ? String(Number(value.toPrecision(3)))
    : String(value);

const formatBytes = (bytes) => {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes)) return String(bytes);
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
};

const formatTimestamp = (value) => {
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? new Date(parsed).toLocaleString() : String(value);
};

const Metric = ({ label, value }) => (
  <div className="pipeline-metric">
    <span className="pipeline-metric-label">{label}</span>
    <span className="pipeline-metric-value">{value}</span>
  </div>
);

const ProposalPipelineView = () => {
  const [proposals, setProposals] = useState([]);
  const [selectedId, setSelectedId] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  // stage index -> the `updatedAt` first observed for that stage. Only stages
  // actually observed get an entry, so durations are never guessed.
  const [firstSeen, setFirstSeen] = useState({});
  const [sectionsSeen, setSectionsSeen] = useState([]);

  const loadProposals = useCallback(async () => {
    try {
      const user = await getCurrentUser();
      const currentUserId = user.userId || user.username;

      const response = await client.graphql({
        query: listProposalsQuery,
        variables: { userId: currentUserId },
        authMode: 'userPool'
      });

      const jsonString = response.data.listProposalsByUser;
      const parsed = jsonString ? JSON.parse(jsonString) : {};
      const items = Array.isArray(parsed.items) ? parsed.items : [];

      const sorted = [...items].sort(
        (a, b) => new Date(b.createdAt) - new Date(a.createdAt)
      );

      setProposals(sorted);
      setError(null);
    } catch (err) {
      console.error('❌ Pipeline view: error loading proposals:', err);
      setError(err.message || 'Failed to load proposals');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadProposals();
  }, [loadProposals]);

  const watched = useMemo(
    () => proposals.find((item) => item.id === selectedId) || null,
    [proposals, selectedId]
  );

  // Default to the newest still-running run, otherwise the newest proposal.
  useEffect(() => {
    if (selectedId || proposals.length === 0) return;
    const running = proposals.find((item) => !isTerminal(item));
    setSelectedId((running || proposals[0]).id);
  }, [proposals, selectedId]);

  const watchedId = watched?.id || null;
  const watchedIsTerminal = watched ? isTerminal(watched) : false;

  // Polling: one interval, alive only while the watched run is non-terminal.
  // Cleared on unmount, on switching runs, and on reaching COMPLETED/FAILED.
  useEffect(() => {
    if (!watchedId || watchedIsTerminal) return undefined;
    const intervalId = setInterval(loadProposals, POLL_INTERVAL_MS);
    return () => clearInterval(intervalId);
  }, [watchedId, watchedIsTerminal, loadProposals]);

  // Observations belong to one run.
  useEffect(() => {
    setFirstSeen({});
    setSectionsSeen([]);
  }, [selectedId]);

  const currentStep = watched?.currentStep || '';
  const matchedIndex = useMemo(() => {
    if (!currentStep) return -1;
    return STAGES.findIndex((stage) => stage.match(currentStep));
  }, [currentStep]);

  // Record the first `updatedAt` seen for each stage, and the section names
  // observed in flight.
  const watchedUpdatedAt = watched?.updatedAt || null;
  useEffect(() => {
    if (matchedIndex < 0) return;
    setFirstSeen((prev) =>
      Object.prototype.hasOwnProperty.call(prev, matchedIndex)
        ? prev
        : { ...prev, [matchedIndex]: watchedUpdatedAt }
    );
    if (matchedIndex === SECTION_STAGE_INDEX) {
      const sectionName = currentStep.slice(SECTION_STEP_PREFIX.length).trim();
      if (sectionName) {
        setSectionsSeen((prev) =>
          prev.includes(sectionName) ? prev : [...prev, sectionName]
        );
      }
    }
  }, [matchedIndex, watchedUpdatedAt, currentStep]);

  const completed = isCompleted(watched);
  const failed = isFailed(watched);

  // The code path is strictly sequential (agent.py:310-548), so a stage index
  // of i means every earlier stage already ran. The highest stage a poll
  // caught is the fallback when the current text matches nothing (an
  // "Error: ..." step, for instance).
  const highestSeenIndex = useMemo(() => {
    const keys = Object.keys(firstSeen).map(Number);
    return keys.length > 0 ? Math.max(...keys) : -1;
  }, [firstSeen]);

  const activeIndex = completed
    ? LAST_STAGE_INDEX
    : Math.max(matchedIndex, highestSeenIndex);

  const boxState = (index) => {
    if (completed) return 'is-done';
    if (failed) {
      if (index < activeIndex) return 'is-done';
      if (index === activeIndex) return 'is-failed';
      return 'is-pending';
    }
    if (index < activeIndex) return 'is-done';
    if (index === activeIndex) return 'is-active';
    return 'is-pending';
  };

  // Arrow leading into box `index`.
  const arrowState = (index) => boxState(index);

  const stageDuration = (index) => {
    const start = firstSeen[index];
    const end = firstSeen[index + 1];
    if (!start || !end) return null;
    return formatDuration(Date.parse(end) - Date.parse(start));
  };

  const metadata = parseMetadata(watched?.metadata);
  const runMetadata = metadata?.metadata;
  const contentQuality = metadata?.contentQuality;
  const sectionGrounding = metadata?.sectionGrounding;
  const evaluation = metadata?.evaluation;

  const createdAtMs = Date.parse(watched?.createdAt);
  const updatedAtMs = Date.parse(watched?.updatedAt);
  const elapsed = Number.isFinite(createdAtMs)
    ? formatDuration(
      (watchedIsTerminal && Number.isFinite(updatedAtMs) ? updatedAtMs : Date.now()) -
      createdAtMs
    )
    : null;

  const runLabel = (item) => {
    const itemMetadata = parseMetadata(item.metadata);
    const name =
      itemMetadata?.grantInfo?.title || item.title || item.grantId || item.id;
    return `${name} — ${item.status} — ${formatTimestamp(item.createdAt)}`;
  };

  if (loading) {
    return (
      <div className="pipeline-view">
        <div className="pipeline-message">Loading proposals…</div>
      </div>
    );
  }

  if (error) {
    return (
      <div className="pipeline-view">
        <div className="pipeline-message is-error">{error}</div>
      </div>
    );
  }

  if (proposals.length === 0) {
    return (
      <div className="pipeline-view">
        <div className="pipeline-message">
          No proposals yet. Generate a proposal from a grant and the run will appear here.
        </div>
      </div>
    );
  }

  return (
    <div className="pipeline-view">
      <div className="pipeline-controls">
        <div>
          <label className="pipeline-run-label" htmlFor="pipeline-run-select">
            Run
          </label>
          <select
            id="pipeline-run-select"
            className="pipeline-run-select"
            value={selectedId || ''}
            onChange={(e) => setSelectedId(e.target.value)}
          >
            {proposals.map((item) => (
              <option key={item.id} value={item.id}>
                {runLabel(item)}
              </option>
            ))}
          </select>
        </div>
        <div className="pipeline-poll-note">
          {watchedIsTerminal
            ? 'polling stopped (run is terminal)'
            : `polling listProposalsByUser every ${POLL_INTERVAL_MS / 1000}s`}
        </div>
      </div>

      <div className="pipeline-body">
        <div className="pipeline-flow">
          {STAGES.map((stage, index) => (
            <React.Fragment key={stage.title}>
              {index > 0 && <div className={`pipeline-arrow ${arrowState(index)}`} />}
              <div className={`pipeline-box ${boxState(index)}`}>
                <div className="pipeline-box-head">
                  <span className="pipeline-box-title">{stage.title}</span>
                  <span className="pipeline-box-index">{index}</span>
                </div>
                <div className="pipeline-box-detail">{stage.detail}</div>
                {index === 2 && contentQuality?.chunkCount !== undefined && (
                  <div className="pipeline-box-detail">
                    {contentQuality.chunkCount} chunks retrieved, avg score{' '}
                    {formatScore(contentQuality.avgScore)}
                  </div>
                )}
                {index === SECTION_STAGE_INDEX && sectionsSeen.length > 0 && (
                  <div className="pipeline-box-detail">
                    {sectionsSeen.length} section
                    {sectionsSeen.length === 1 ? '' : 's'} seen
                    {boxState(index) === 'is-active' && matchedIndex === SECTION_STAGE_INDEX
                      ? `, now: ${currentStep.slice(SECTION_STEP_PREFIX.length).trim()}`
                      : ''}
                  </div>
                )}
                {stageDuration(index) && (
                  <div className="pipeline-box-duration">{stageDuration(index)}</div>
                )}
              </div>
            </React.Fragment>
          ))}
          <div
            className={`pipeline-return-arrow ${!completed && !failed && activeIndex === SECTION_STAGE_INDEX ? 'is-active' : ''
              }`}
          >
            <span className="pipeline-return-label">per-section retrieve</span>
          </div>
        </div>

        <div className="pipeline-panels">
          <div className="pipeline-panel">
            <div className="pipeline-panel-title">Run</div>
            <div className="pipeline-progress-bar">
              <div
                className={`pipeline-progress-fill ${completed ? 'is-done' : failed ? 'is-failed' : ''
                  }`}
                style={{ width: `${Math.max(0, Math.min(100, watched?.progress || 0))}%` }}
              />
            </div>
            <Metric label="status" value={watched?.status} />
            {watched?.progress !== undefined && watched?.progress !== null && (
              <Metric label="progress" value={`${watched.progress}%`} />
            )}
            {currentStep && <Metric label="current step" value={currentStep} />}
            {elapsed && <Metric label="elapsed" value={elapsed} />}
            {sectionsSeen.length > 0 && (
              <>
                <div className="pipeline-panel-subtitle">
                  Sections seen ({sectionsSeen.length})
                </div>
                <div className="pipeline-section-chips">
                  {sectionsSeen.map((name) => (
                    <span className="pipeline-section-chip" key={name}>
                      {name}
                    </span>
                  ))}
                </div>
              </>
            )}
            {failed && currentStep && <div className="pipeline-error-text">{currentStep}</div>}
          </div>

          {completed && runMetadata && (
            <div className="pipeline-panel">
              <div className="pipeline-panel-title">Proposal</div>
              {runMetadata.wordCount !== undefined && (
                <Metric label="word count" value={runMetadata.wordCount} />
              )}
              {runMetadata.sectionCount !== undefined && (
                <Metric label="section count" value={runMetadata.sectionCount} />
              )}
              {runMetadata.agency !== undefined && (
                <Metric label="agency" value={runMetadata.agency} />
              )}
              {runMetadata.generatedAt !== undefined && (
                <Metric label="generated at" value={formatTimestamp(runMetadata.generatedAt)} />
              )}
            </div>
          )}

          {completed && contentQuality && (
            <div className="pipeline-panel">
              <div className="pipeline-panel-title">Knowledge base retrieval</div>
              {contentQuality.chunkCount !== undefined && (
                <Metric label="chunks" value={contentQuality.chunkCount} />
              )}
              {contentQuality.avgScore !== undefined && (
                <Metric label="avg score" value={formatScore(contentQuality.avgScore)} />
              )}
              {contentQuality.minScore !== undefined && (
                <Metric label="min score" value={formatScore(contentQuality.minScore)} />
              )}
              {contentQuality.maxScore !== undefined && (
                <Metric label="max score" value={formatScore(contentQuality.maxScore)} />
              )}
              {contentQuality.level !== undefined && (
                <Metric label="quality" value={contentQuality.level} />
              )}
            </div>
          )}

          {completed && sectionGrounding && (
            <div className="pipeline-panel">
              <div className="pipeline-panel-title">Guardrail grounding</div>
              {Object.entries(sectionGrounding).map(([section, scores]) => (
                <React.Fragment key={section}>
                  <div className="pipeline-panel-subtitle">{section}</div>
                  {scores?.groundingScore !== undefined && (
                    <Metric label="grounding" value={formatScore(scores.groundingScore)} />
                  )}
                  {scores?.relevanceScore !== undefined && (
                    <Metric label="relevance" value={formatScore(scores.relevanceScore)} />
                  )}
                </React.Fragment>
              ))}
            </div>
          )}

          {completed && evaluation && (
            <div className="pipeline-panel">
              <div className="pipeline-panel-title">Evaluator agent</div>
              {evaluation.overallGrade !== undefined && (
                <Metric label="grade" value={evaluation.overallGrade} />
              )}
              {evaluation.overallScore !== undefined && (
                <Metric label="score" value={formatScore(evaluation.overallScore)} />
              )}
              {evaluation.confidence !== undefined && (
                <Metric label="confidence" value={formatScore(evaluation.confidence)} />
              )}
              {Array.isArray(evaluation.redFlags) && (
                <Metric label="red flags" value={evaluation.redFlags.length} />
              )}
            </div>
          )}

          {completed && metadata?.pdfSize !== undefined && (
            <div className="pipeline-panel">
              <div className="pipeline-panel-title">PDF converter agent</div>
              <Metric label="pdf size" value={formatBytes(metadata.pdfSize)} />
              {metadata.pdfGeneratedAt !== undefined && (
                <Metric label="generated at" value={formatTimestamp(metadata.pdfGeneratedAt)} />
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};

export default ProposalPipelineView;
