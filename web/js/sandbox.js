// Test chat: a free conversation for trying the agent workflow, memory and harness.
// Left: settings and the conversation. Right: what the agent remembers now, and what it did last turn.

import { apiGet, apiPost, h, table, details, banner, spinner, select, field, richText, fill } from './core.js';
import { traceView } from './trace.js';

const view = {
  options: null, conversationId: null, turns: [], busy: false, draft: '', error: null, memory: null,
  harness: 'native', toolset: 'test', tools: null, prompt: null, memoryOn: true, memoryTurns: 6,
  setupOpen: null, // null: open until the conversation starts, then collapsed; true/false once the user has toggled it
};
const IDEAS = {
  none: ['My name is Sam and my order number is 4417.', 'What is my order number?', 'Summarise what I have told you so far.'],
  test: ['What time is it right now?', 'What is 1234.5 plus 987.25?', 'Add 2 and 3, then add 10 to the result.', 'Please test the failing tool.'],
  troubleshooting: ['My computer screen is dead. Which problems could that be?', 'How do you confirm a laptop is not charging?', 'What symptoms do you know about?'],
  generic: ['What kinds of objects and relationships does this ontology have?', 'Find the symptom about a laptop that will not charge and show what it links to.'],
  domain: ['What should the agent do after a power reset fails?', 'Which checklist applies to a laptop that will not power on?'],
};

export function renderSandbox(root) {
  const rerender = () => { if (location.hash.startsWith('#sandbox')) { fill(root); renderSandbox(root); } };
  if (!view.options) {
    root.append(spinner('Loading…'));
    apiGet('/sandbox/options').then((options) => { view.options = options; view.prompt = options.default_prompt; rerender(); })
      .catch((err) => fill(root, banner('bad', err.message)));
    return;
  }
  const { options } = view;
  const started = view.turns.length > 0;
  const toolset = options.toolsets.find((t) => t.value === view.toolset);
  const chosenTools = view.tools || toolset.tools.map((t) => t.name);
  const harness = options.harnesses.find((x) => x.value === view.harness);

  async function send(text) {
    text = text.trim();
    if (!text || view.busy) return;
    view.busy = true; view.error = null; view.draft = '';
    const turn = { question: text, trace: null };
    view.turns.push(turn);
    rerender();
    try {
      const body = view.conversationId ? { message: text, conversation_id: view.conversationId }
        : { message: text, harness: view.harness, toolset: view.toolset, tools: chosenTools, system_prompt: view.prompt,
          memory: view.memoryOn, memory_turns: view.memoryTurns };
      const data = await apiPost('/sandbox/chat', body);
      view.conversationId = data.conversation_id; view.memory = data.memory;
      turn.trace = data.trace; turn.seconds = data.seconds;
    } catch (err) {
      view.turns.pop(); view.error = err.message; view.draft = text;
    }
    view.busy = false;
    rerender();
  }
  const newChat = () => { Object.assign(view, { conversationId: null, turns: [], draft: '', error: null, memory: null }); rerender(); };
  const forget = async () => {
    try { view.memory = (await apiPost(`/sandbox/conversations/${view.conversationId}/forget`)).memory; } catch (err) { view.error = err.message; }
    rerender();
  };

  // Settings are fixed once the conversation starts, so a result can always be traced to one setup.
  const lock = { disabled: started };
  const setupOpen = view.setupOpen ?? !started;
  const setupSummary = `${harness.label} · ${toolset.label}${toolset.tools.length ? ` (${chosenTools.length} of ${toolset.tools.length} tools)` : ''} · memory ${view.memoryOn ? 'on' : 'off'}`;
  const setupHeader = h('button', { class: 'collapse-head', 'aria-expanded': String(setupOpen), title: setupOpen ? 'Collapse setup' : 'Expand setup',
    onclick: () => { view.setupOpen = !setupOpen; rerender(); } },
  h('span', { class: 'collapse-arrow' }, setupOpen ? '▾' : '▸'), h('h2', {}, 'Setup'),
  h('span', { class: 'small muted' }, setupOpen ? (started ? 'fixed for this conversation; "New chat" to change' : '') : setupSummary));
  const settings = !setupOpen ? h('div', { class: 'card collapsed' }, setupHeader) : h('div', { class: 'card' },
    setupHeader,
    h('div', { class: 'controls' },
      field('Agent loop run by (harness)', select(options.harnesses, view.harness, (v) => { view.harness = v; rerender(); }, lock)),
      field('Tools', select(options.toolsets, view.toolset, (v) => { view.toolset = v; view.tools = null; rerender(); }, lock)),
      field('Memory', select([{ value: 'on', label: 'On' }, { value: 'off', label: 'Off' }], view.memoryOn ? 'on' : 'off', (v) => { view.memoryOn = v === 'on'; rerender(); }, lock)),
      view.memoryOn && view.harness === 'native' ? field('Turns remembered', select(['1', '2', '3', '6', '12', '40'], String(view.memoryTurns), (v) => { view.memoryTurns = Number(v); }, lock)) : null),
    h('p', { class: 'small muted' }, `${harness.about} ${toolset.about}`
      + (view.memoryOn && view.harness === 'agents_sdk' ? ' The SDK session keeps everything, so there is no window to set.' : '')),
    toolset.tools.length ? h('div', { class: 'chips', style: { marginBottom: '10px' } }, toolset.tools.map((t) =>
      h('button', { class: 'chip', title: t.description, 'aria-pressed': String(chosenTools.includes(t.name)), disabled: started,
        onclick: () => { view.tools = chosenTools.includes(t.name) ? chosenTools.filter((n) => n !== t.name) : [...chosenTools, t.name]; rerender(); } }, t.name))) : null,
    details('Instructions to the agent (system prompt)', () => h('textarea', { rows: 5, disabled: started, style: { width: '100%' },
      oninput: (e) => { view.prompt = e.target.value; } }, view.prompt)));

  const input = h('textarea', { rows: 2, disabled: view.busy, placeholder: 'Say anything…',
    oninput: (e) => { view.draft = e.target.value; sendButton.disabled = view.busy || !view.draft.trim(); },
    onkeydown: (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(view.draft); } } }, view.draft);
  const sendButton = h('button', { class: 'btn primary', disabled: view.busy || !view.draft.trim(), onclick: () => send(view.draft) }, view.busy ? 'Working…' : 'Send');

  const chat = h('div', { class: 'chat' }, view.turns.flatMap((turn) => [
    h('div', { class: 'bubble customer' }, turn.question),
    turn.trace ? h('div', { class: 'bubble agent' }, richText(turn.trace.final_answer || `(${turn.trace.stop_reason}${turn.trace.error ? `: ${turn.trace.error}` : ''})`))
      : h('div', { class: 'bubble agent' }, spinner('Thinking…')),
    turn.trace ? h('div', { class: 'small muted turn-note' }, `${turn.trace.tool_calls.map((c) => c.tool + (c.ok ? '' : ' ✗')).join(' › ') || 'no tool calls'}`
      + ` · ${turn.seconds}s · ${turn.trace.metrics.input_tokens.toLocaleString()} tokens in`) : null,
  ].filter(Boolean)));
  queueMicrotask(() => { chat.scrollTop = chat.scrollHeight; });

  const conversation = h('div', { class: 'card' },
    h('h2', {}, started ? `Conversation · turn ${view.turns.filter((t) => t.trace).length}` : 'Conversation'),
    started ? chat : h('div', {}, h('h3', {}, 'Things to try with these tools'),
      h('div', { class: 'chips', style: { marginBottom: '10px' } }, (IDEAS[view.toolset] || []).map((text) => h('button', { class: 'chip', onclick: () => send(text) }, text)))),
    view.error ? banner('bad', view.error) : null,
    input,
    h('div', { class: 'controls', style: { marginTop: '8px', marginBottom: 0 } }, sendButton,
      started ? h('button', { class: 'btn', disabled: view.busy, onclick: newChat }, 'New chat') : null,
      started && view.memoryOn ? h('button', { class: 'btn', disabled: view.busy, title: 'Wipe what the agent remembers; keep the same setup', onclick: forget }, 'Clear memory') : null,
      h('span', { class: 'small muted' }, 'Enter sends, Shift+Enter adds a line.')));

  const m = view.memory;
  const memoryCard = h('div', { class: 'card' }, h('h2', {}, 'What the agent remembers now'),
    !m ? h('p', { class: 'muted' }, 'Nothing yet. After each reply this shows exactly what will be replayed to the model with your next message.')
      : h('div', {},
        h('p', { class: 'small muted' }, `Kept by: ${m.kept_by}. ${m.note}`
          + (m.dropped_turns ? ` ${m.dropped_turns} older turn(s) already dropped.` : '')),
        m.items.length ? table([{ label: '#', render: (x) => String(m.items.indexOf(x) + 1) }, { key: 'who', label: 'From' }, { key: 'kind', label: 'Kind' }, { key: 'text', label: 'Content' }],
          m.items, { maxHeight: 320 }) : h('p', { class: 'muted' }, 'Empty.')));

  const last = [...view.turns].reverse().find((t) => t.trace);
  const traceCard = h('div', { class: 'card' }, h('h2', {}, 'What the agent did last turn'),
    last ? traceView(last.trace) : h('p', { class: 'muted' }, 'The tool calls, their arguments and results, and the timing appear here after each reply.'));

  fill(root, h('h1', {}, 'Test Chat'),
    h('p', { class: 'muted' }, `A free conversation for testing the agent workflow, memory and harness. No case is opened and nothing is written to an ontology. Model: ${options.server_model.model}.`),
    options.server_model.is_mock ? banner('warn', 'The server is on the mock model. The built-in runtime will give mock answers; set an OpenAI model in .env.') : null,
    h('div', { class: 'grid two' }, h('div', { class: 'stack' }, settings, conversation), h('div', { class: 'stack' }, memoryCard, traceCard)));
}
