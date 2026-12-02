// Workflow: a business workflow, which is separate from the ontology. The left side is the conversation;
// the right side is the run: every step, its status, the answer, and what it matched in the ontology
// attached to that step.

import { apiGet, apiPost, h, table, block, details, banner, spinner, select, field, richText, fill } from './core.js';
import { traceView } from './trace.js';
import { renderBuilder, resetBuilder } from './workflow_builder.js';

const view = { mode: 'run', buildOpen: null, meta: null, workflow: '', harness: '', conversationId: null, runId: null, harnessUsed: null, turns: [], busy: false, draft: '', error: null, browsing: null };
const HARNESS_LABEL = { native: 'built-in runtime', agents_sdk: 'OpenAI Agents SDK' };
const STATUS_TONE = { done: 'good', pending: 'neutral', not_applicable: 'neutral', later: 'neutral', in_progress: 'accent', completed: 'good', abandoned: 'warn' };
const STATUS_LABEL = { done: 'done', pending: 'to do', not_applicable: 'skipped', later: 'not reached yet' };
const pretty = (text) => String(text).replaceAll('_', ' ');

function runPanel(run, live) {
  if (!run) {
    return h('div', { class: 'card' }, h('h2', {}, 'Workflow run'),
      h('p', { class: 'muted' }, 'Nothing yet. Once the conversation starts, this shows each step of the workflow, the answer recorded for it, and what that answer matched in the ontology.'));
  }
  const asking = new Set(run.ask_now.map((s) => s.step_id));
  const facts = Object.entries(run.facts);
  return h('div', { class: 'card' },
    h('h2', {}, `${run.run_id} · ${run.workflow} `, h('span', { class: `badge ${STATUS_TONE[run.status]}` }, pretty(run.status)),
      live ? null : h('span', { class: 'small muted' }, '  viewing a stored run')),
    run.outcome ? h('div', { class: `wf-run-outcome kind-${run.outcome.kind}` }, h('b', {}, 'Ended in: ', run.outcome.name), ` · ${pretty(run.outcome.kind)}`) : null,
    h('h3', {}, 'Steps'),
    table([
      { label: '#', render: (s) => String(s.position) },
      { label: 'Step', render: (s) => h('div', {}, s.name, s.reached_when.some((r) => r.condition) ? h('div', { class: 'small muted' }, s.reached_when.filter((r) => r.condition).map((r) => `after ${r.after} if ${r.condition}`).join('; ')) : null) },
      { label: 'Status', render: (s) => h('span', { class: `badge ${asking.has(s.step_id) ? 'accent' : STATUS_TONE[s.status]}` }, asking.has(s.step_id) ? 'asking now' : STATUS_LABEL[s.status]) },
      { label: 'Answer', render: (s) => (s.value === null ? '' : h('code', {}, s.value)) },
      { label: 'Matched in the ontology', render: (s) => (!s.resolved_to ? '' : s.resolved_to.in_ontology === false
        ? h('span', { class: 'small', title: 'This object is no longer in the ontology' }, `${s.resolved_to.type}: ${s.resolved_to.name} (missing)`)
        : `${s.resolved_to.type}: ${s.resolved_to.name}`) },
    ], run.steps),
    h('h3', { style: { marginTop: '12px' } }, `Facts (${facts.length})`),
    facts.length ? table([{ label: 'Fact', render: (f) => h('code', {}, f[0]) }, { label: 'Value', render: (f) => String(f[1]) }], facts, { maxHeight: 220 })
      : h('p', { class: 'muted' }, 'None yet. Facts come from the answers and from the objects they match; later steps depend on them.'),
    run.outcomes?.length ? h('div', {}, h('h3', { style: { marginTop: '12px' } }, 'Outcomes'),
      table([{ key: 'name', label: 'Outcome' }, { label: 'Kind', render: (o) => pretty(o.kind) },
        { label: 'Status', render: (o) => h('span', { class: `badge ${o.status === 'reached' ? 'good' : 'neutral'}` }, { reached: 'reached', later: 'still possible', not_reached: 'not reached' }[o.status]) },
        { label: 'Reached when', render: (o) => o.reached_when.map((r) => `after ${r.after}${r.condition ? ` if ${r.condition}` : ' (otherwise)'}`).join('; ') }], run.outcomes)) : null,
    run.records.some((r) => r.status === 'superseded') ? details(`Corrected answers (${run.records.filter((r) => r.status === 'superseded').length})`, () =>
      table([{ key: 'record_id', label: 'Record' }, { key: 'value', label: 'Earlier value' }, { key: 'said', label: 'Customer said' }], run.records.filter((r) => r.status === 'superseded'))) : null,
    run.closing_guidance ? details(run.outcome ? `Closing guidance for "${run.outcome.name}"` : 'Closing guidance from the workflow', () => h('p', {}, run.closing_guidance)) : null);
}

export function renderWorkflow(root) {
  const rerender = () => { if (location.hash.startsWith('#workflow')) { fill(root); renderWorkflow(root); } };
  if (!view.meta) {
    root.append(spinner('Loading the workflows…'));
    Promise.all([apiGet('/workflow/status'), apiGet('/workflow/workflows'), apiGet('/workflow/runs'), apiGet('/workflow/tools')])
      .then(([status, workflows, runs, tools]) => {
        view.meta = { status, workflows: workflows.workflows, runs: runs.runs, tools };
        view.workflow = view.workflow || workflows.workflows[0].workflow_id;
        rerender();
      }).catch((err) => fill(root, banner('bad', err.message)));
    return;
  }
  const { meta } = view;
  const modeSwitch = h('div', { class: 'segmented wf-mode', role: 'tablist' }, [['run', 'Run a workflow'], ['build', 'Build a workflow']].map(([mode, label]) =>
    h('button', { role: 'tab', 'aria-selected': String(view.mode === mode), onclick: () => { view.mode = mode; rerender(); } }, label)));
  if (view.mode === 'build') {
    const box = h('div', {});
    fill(root, h('h1', {}, 'Workflow'),
      h('p', { class: 'muted' }, 'Draw a workflow: add steps, drag them, connect them with arrows, and click a step to attach the ontology it works with. The workflow is the business process; the ontology is the knowledge a step looks its answer up in. A saved workflow can be run straight away.'),
      modeSwitch, box);
    renderBuilder(box, {
      openWorkflow: view.buildOpen,
      onChanged: async () => { view.meta.workflows = (await apiGet('/workflow/workflows')).workflows; },
      onRun: (workflowId) => { Object.assign(view, { mode: 'run', workflow: workflowId, conversationId: null, runId: null, harnessUsed: null, turns: [], draft: '', error: null, browsing: null }); rerender(); },
    });
    return;
  }
  if (!meta.workflows.some((w) => w.workflow_id === view.workflow)) view.workflow = meta.workflows[0].workflow_id;
  const started = view.turns.length > 0;
  const chosen = meta.workflows.find((w) => w.workflow_id === view.workflow);
  const liveRun = started ? [...view.turns].reverse().find((t) => t.run)?.run : null;

  async function send(text) {
    text = text.trim();
    if (!text || view.busy) return;
    view.busy = true; view.error = null; view.draft = ''; view.browsing = null;
    const turn = { question: text, trace: null, run: null };
    view.turns.push(turn);
    rerender();
    try {
      const body = view.conversationId ? { message: text, conversation_id: view.conversationId }
        : { message: text, workflow_id: view.workflow, harness: view.harness || meta.status.harness.default };
      const data = await apiPost('/workflow/chat', body);
      Object.assign(view, { conversationId: data.conversation_id, runId: data.run_id, harnessUsed: data.harness });
      turn.trace = data.trace; turn.run = data.run;
      view.meta.runs = (await apiGet('/workflow/runs')).runs;
    } catch (err) {
      view.turns.pop(); view.error = err.message; view.draft = text;
    }
    view.busy = false;
    rerender();
  }
  const newRun = () => { Object.assign(view, { conversationId: null, runId: null, harnessUsed: null, turns: [], draft: '', error: null, browsing: null }); rerender(); };

  const input = h('textarea', { rows: 2, disabled: view.busy, placeholder: started ? 'Reply as the customer…' : 'Say hello, or why you are calling…',
    oninput: (e) => { view.draft = e.target.value; sendButton.disabled = view.busy || !view.draft.trim(); },
    onkeydown: (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(view.draft); } } }, view.draft);
  const sendButton = h('button', { class: 'btn primary', disabled: view.busy || !view.draft.trim(), onclick: () => send(view.draft) }, view.busy ? 'Working…' : 'Send');

  const chat = h('div', { class: 'chat' }, view.turns.flatMap((turn) => [
    h('div', { class: 'bubble customer' }, turn.question),
    turn.trace ? h('div', { class: 'bubble agent' }, richText(turn.trace.final_answer || `(${turn.trace.stop_reason}${turn.trace.error ? `: ${turn.trace.error}` : ''})`)) : h('div', { class: 'bubble agent' }, spinner('Working…')),
    turn.trace ? details(`What the agent did: ${turn.trace.tool_calls.map((c) => c.tool + (c.ok ? '' : ' ✗')).join(' › ') || 'no tool calls'}`, () => traceView(turn.trace)) : null,
  ].filter(Boolean)));
  chat.querySelectorAll('details').forEach((d) => d.classList.add('turn-meta'));
  queueMicrotask(() => { chat.scrollTop = chat.scrollHeight; });

  const conversation = h('div', { class: 'card' },
    h('h2', {}, started ? `Conversation · ${view.runId || 'starting…'}` : 'New run',
      started && view.harnessUsed ? h('span', { class: 'small muted' }, `  run by ${HARNESS_LABEL[view.harnessUsed]}`) : null),
    !started ? h('div', {},
      h('div', { class: 'controls' },
        field('Workflow', select(meta.workflows.map((w) => ({ value: w.workflow_id, label: w.name })), view.workflow, (v) => { view.workflow = v; rerender(); })),
        field('Agent loop run by', select(meta.status.harness.available.map((x) => ({ value: x, label: HARNESS_LABEL[x] + (x === meta.status.harness.default ? ' (default)' : '') })),
          view.harness || meta.status.harness.default, (v) => { view.harness = v; }))),
      h('p', { class: 'small muted' }, `${chosen.definition} Steps: ${chosen.steps.map((s) => s.name).join(', ')}. `
        + (chosen.arrows.length ? `${chosen.arrows.length} arrows, ${chosen.arrows.filter((a) => a.condition).length} with a condition.` : 'No arrows: the steps can be taken in any order.')
        + (chosen.outcomes?.length ? ` Ends in one of: ${chosen.outcomes.map((o) => o.name).join(', ')}.` : ''),
      ' ', h('a', { href: '#', onclick: (e) => { e.preventDefault(); view.mode = 'build'; view.buildOpen = chosen.workflow_id; resetBuilder(); rerender(); } }, 'Open it in the builder')),
      h('div', { class: 'chips', style: { marginBottom: '10px' } }, ['Hi, I need to get my laptop repaired.', 'Hello', 'I want to extend my warranty.'].map((text) => h('button', { class: 'chip', onclick: () => send(text) }, text)))) : chat,
    view.error ? banner('bad', view.error) : null,
    input,
    h('div', { class: 'controls', style: { marginTop: '8px', marginBottom: 0 } }, sendButton,
      started ? h('button', { class: 'btn', disabled: view.busy, onclick: newRun }, 'New run') : null,
      h('span', { class: 'small muted' }, 'You play the customer. Enter sends.')));

  const stored = h('div', { class: 'card' }, h('h2', {}, 'Recorded runs'),
    table([{ key: 'run_id', label: 'Run' }, { key: 'workflow', label: 'Workflow' },
      { label: 'Status', render: (r) => h('span', { class: `badge ${STATUS_TONE[r.status]}` }, pretty(r.status)) },
      { label: 'Outcome', render: (r) => (r.outcome ? r.outcome.name : '') },
      { key: 'opened_with', label: 'Customer opened with' }, { label: 'Started', render: (r) => (r.started_at || '').replace('T', ' ') }],
    meta.runs, { maxHeight: 220, selected: (r) => view.browsing && r.run_id === view.browsing.run_id,
      onRow: async (r) => { try { view.browsing = await apiGet(`/workflow/runs/${r.run_id}`); } catch (err) { view.error = err.message; } rerender(); } }),
    h('div', { class: 'controls', style: { marginTop: '10px', marginBottom: 0 } },
      view.browsing ? h('button', { class: 'btn', onclick: () => { view.browsing = null; rerender(); } }, 'Back to the live run') : null,
      h('button', { class: 'btn', disabled: view.busy, title: 'Removes the runs started here, and the customers those runs added to the ontology',
        onclick: async () => { await apiPost('/workflow/reset'); view.meta = null; resetBuilder(); newRun(); } }, 'Reset runs')));

  fill(root, h('h1', {}, 'Workflow'),
    h('p', { class: 'muted' }, `The agent leads a customer through a business workflow. The workflow is the process; the ontology is the knowledge (${meta.status.ontology.name} v${meta.status.ontology.version}; synthetic). `
      + 'Each step checks the answer, looks it up in the ontology attached to that step, and records it in the run. The agent has the same three tools whatever the workflow is; code decides which step may be taken, whether an answer is valid, and when the run is complete.'),
    modeSwitch,
    h('div', { class: 'grid two' }, conversation, view.browsing ? runPanel(view.browsing, false) : runPanel(liveRun, true)), stored,
    h('div', { class: 'card' }, h('h2', {}, 'How this agent is set up'),
      details(`Tools (${meta.tools.tools.length})`, () => table([{ label: 'Tool', render: (t) => h('code', {}, t.name) }, { key: 'description', label: 'What it does' }], meta.tools.tools)),
      details('System prompt', () => block(meta.tools.system_prompt, 360)),
      details('Where the workflow and the ontology are kept', () => h('p', {}, 'Separately. Workflows are not ontology: two ship in data/workflows/shipped_workflows.yaml, and the ones you draw under "Build a workflow" are saved in data/workflows/saved_workflows.json. Runs are kept in runs/workflow_runs.json. The ontology is the knowledge the steps attach to (customers, registered devices, service regions), in data/ontology/support_reference.yaml; open the Ontology Explorer and choose "Support reference (used by workflows)" to see it.'))));
}
