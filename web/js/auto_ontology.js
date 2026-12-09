// Auto Ontology: upload customer-service transcripts, generate an ontology from them (the lab's imitation of
// NVIDIA auto-ontology), then look at the result in the Ontology Explorer under "Auto-generated".

import { apiGet, apiPost, h, table, banner, spinner, details, num, fill } from './core.js';

const view = { status: null, sources: null, rules: null, selected: null, transcript: null, message: null, busy: false };
const STATE_TONE = { done: 'good', running: 'accent', failed: 'bad', idle: 'neutral' };
const BASIS_TONE = { observed: 'good', inferred: 'warn' };
const RULE_TONE = { consistent: 'good', single_observation: 'neutral', conflicting: 'warn' };
let timer = null;

async function refresh() {
  const [status, sources, rules] = await Promise.all([apiGet('/auto-ontology/status'), apiGet('/auto-ontology/sources'), apiGet('/auto-ontology/rules')]);
  Object.assign(view, { status, sources: sources.sources, rules: rules.rules });
}

export function renderAutoOntology(root, ctx) {
  const rerender = () => { fill(root); renderAutoOntology(root, ctx); };
  if (!view.status) {
    root.append(spinner('Loading…'));
    refresh().then(rerender).catch((err) => fill(root, banner('bad', err.message)));
    return;
  }
  clearTimeout(timer);
  const job = view.status.job;
  const running = job.state === 'running';
  if (running) {  // follow the generation while this tab is open
    timer = setTimeout(() => { if (location.hash.startsWith('#auto')) refresh().then(rerender); }, 1500);
  }
  const act = async (fn, okText) => {
    view.busy = true; view.message = null; rerender();
    try {
      const out = await fn();
      view.message = { kind: 'good', text: typeof okText === 'function' ? okText(out) : okText };
    } catch (err) {
      view.message = { kind: 'bad', text: err.message };
    }
    view.busy = false;
    await refresh();
    rerender();
  };

  const fileInput = h('input', { type: 'file', multiple: true, accept: '.jsonl,.json,.csv,.txt,.md', hidden: true,
    onchange: (e) => act(async () => {
      const results = [];
      for (const file of e.target.files) results.push(await apiPost('/auto-ontology/upload', { filename: file.name, content: await file.text() }));
      return results;
    }, (results) => `Added ${results.reduce((n, r) => n + r.transcripts, 0)} transcripts from ${results.length} file(s).`) });
  const locked = view.busy || running;

  const sourcesCard = h('div', { class: 'card' },
    h('h2', {}, '1. Transcripts'),
    h('p', { class: 'muted small' }, 'Upload .jsonl, .json, .csv (transcript_id, speaker, text) or .txt ("Agent: …" / "Customer: …" lines; "### id" starts a new call). A transcript with the same id replaces the old one.'),
    h('div', { class: 'controls' },
      h('button', { class: 'btn', disabled: locked, onclick: () => fileInput.click() }, 'Upload files…'), fileInput,
      h('button', { class: 'btn', disabled: locked, onclick: () => act(() => apiPost('/auto-ontology/sample'), (r) => `Loaded ${r.transcripts} sample transcripts.`) },
        'Load sample (16 keyboard calls)'),
      h('button', { class: 'btn danger', disabled: locked || !view.sources.length,
        onclick: () => act(() => apiPost('/auto-ontology/sources/remove', {}), 'Removed every transcript. The generated ontology stays until the next generation.') }, 'Remove all')),
    h('p', { class: 'small muted' }, `${view.sources.length} transcripts. Click one to see what was extracted from it.`),
    table([{ key: 'transcript_id', label: 'Transcript' }, { key: 'turn_count', label: 'Turns', num: true },
      { key: 'source_file', label: 'From' }], view.sources, {
      maxHeight: 300, selected: (r) => r.transcript_id === view.selected,
      onRow: (r) => { view.selected = r.transcript_id; view.transcript = null; rerender();
        apiGet(`/auto-ontology/sources/${encodeURIComponent(r.transcript_id)}`).then((t) => { view.transcript = t; rerender(); }); } }));

  const summary = job.summary;
  const generateCard = h('div', { class: 'card' },
    h('h2', {}, '2. Generate the ontology'),
    h('p', { class: 'muted small' }, 'Extracts knowledge from every transcript (with verbatim evidence), then names concepts, merges wordings, finds relationships and counts candidate rules. Uses the OpenAI model in .env; one call per transcript plus about eight more.'),
    h('div', { class: 'controls' },
      h('button', { class: 'btn primary', disabled: locked || !view.sources.length,
        onclick: () => act(() => apiPost('/auto-ontology/generate'), 'Generation started.') }, running ? 'Generating…' : 'Generate ontology'),
      h('a', { class: 'btn', href: '#explorer?ontology=generated&level=model' }, 'Open in Ontology Explorer'),
      h('a', { class: 'btn', href: '#explorer?ontology=generated&level=tables' }, 'Browse extracted tables')),
    job.run_id ? h('p', {}, h('span', { class: `badge ${STATE_TONE[job.state] || 'neutral'}` }, job.state), ' ',
      h('code', {}, job.run_id), ` · ${job.model} · ${job.transcripts} transcripts`,
      job.usage ? ` · ${job.usage.calls} model calls, ${num(job.usage.input_tokens, 0)} in / ${num(job.usage.output_tokens, 0)} out tokens` : '',
      job.from_history ? h('span', { class: 'muted small' }, ' (last run)') : null) : h('p', { class: 'muted' }, 'Not generated yet.'),
    job.error ? banner('bad', job.error) : null,
    summary ? h('dl', { class: 'kv' },
      h('dt', {}, 'Extracted'), h('dd', {}, `${summary.steps} steps from ${summary.cases} calls; ${summary.rejected} items dropped for lack of evidence`),
      h('dt', {}, 'Generated'), h('dd', {}, `${summary.object_types} object types, ${summary.relationship_types} relationship types, ${summary.concepts} concepts, ${summary.links} links`),
      h('dt', {}, 'Candidate rules'), h('dd', {}, `${summary.rule_candidates} (${Object.entries(summary.rule_status || {}).map(([k, v]) => `${v} ${k.replace('_', ' ')}`).join(', ')})`),
      h('dt', {}, 'Fallbacks'), h('dd', {}, String(summary.fallbacks))) : null,
    job.log?.length ? details(`Log (${job.log.length} lines)`, () => h('div', { class: 'ao-log' },
      job.log.map((l) => h('div', {}, h('span', { class: 'badge neutral' }, l.stage), ' ', l.message))), running) : null);

  root.append(h('h1', {}, 'Auto Ontology'),
    h('p', { class: 'muted' }, 'Generates an ontology from customer-service transcripts, following NVIDIA auto-ontology’s method: knowledge is extracted into tables first, then concepts, synonyms and relationships are generated from those tables. Nothing generated here is approved business policy.'),
    h('div', {}, view.message ? banner(view.message.kind, view.message.text) : null),  // DOM append would print a bare null
    h('div', { class: 'grid two' }, sourcesCard, generateCard));

  if (view.selected) root.append(transcriptCard());

  root.append(h('div', { class: 'card' },
    h('h2', {}, 'Candidate rules (historical behaviour, not policy)'),
    h('p', { class: 'muted small' }, 'Symptom + condition + action → what happened, counted across calls. "Conflicting" means the same situation and action led to different outcomes in different calls.'),
    table([{ key: 'symptom', label: 'Symptom' }, { key: 'condition', label: 'Condition' }, { key: 'action', label: 'Action' },
      { label: 'Outcomes', render: (r) => Object.entries(r.outcomes).map(([k, v]) => `${k} (${v})`).join(', ') },
      { key: 'support', label: 'Calls', num: true },
      { label: 'Status', render: (r) => h('span', { class: `badge ${RULE_TONE[r.status] || 'neutral'}` }, r.status.replace('_', ' ')) }],
    view.rules, { maxHeight: 360 })));

  root.append(h('div', { class: 'card' },
    h('h2', {}, 'What was predefined, and what was generated'),
    h('div', { class: 'grid two' },
      h('div', {}, h('h3', {}, 'Predefined (by the extraction schema)'), h('ul', {}, view.status.provenance.predefined.map((p) => h('li', {}, p)))),
      h('div', {}, h('h3', {}, 'Generated (from the data)'), h('ul', {}, view.status.provenance.generated.map((p) => h('li', {}, p)))))));
}

function transcriptCard() {
  const t = view.transcript;
  if (!t) return h('div', { class: 'card' }, spinner('Loading transcript…'));
  const cited = new Set([...(t.case?.evidence || []), ...t.steps.flatMap((s) => s.evidence)].map((e) => e.turn));
  return h('div', { class: 'card' },
    h('h2', {}, `Transcript ${t.transcript_id}`),
    h('div', { class: 'grid two' },
      h('div', {}, h('h3', {}, 'What was said'), h('div', { class: 'ao-turns' }, t.turns.map((turn) =>
        h('div', { class: `ao-turn ${cited.has(turn.turn_index) ? 'cited' : ''}` },
          h('span', { class: 'muted small' }, `${turn.turn_index} · ${turn.speaker}`), h('div', {}, turn.text))))),
      h('div', {}, h('h3', {}, 'What was extracted'),
        !t.case ? h('p', { class: 'muted' }, 'Not extracted yet: generate the ontology.') : h('div', {},
          h('dl', { class: 'kv' },
            h('dt', {}, 'Product'), h('dd', {}, t.case.product || h('span', { class: 'muted' }, 'unknown')),
            h('dt', {}, 'Request'), h('dd', {}, t.case.customer_request),
            h('dt', {}, 'Ended'), h('dd', {}, `${t.case.resolution || '—'} (${(t.case.resolution_kind || '').replaceAll('_', ' ')})`),
            h('dt', {}, 'Never established'), h('dd', {}, t.case.missing_information.join('; ') || '—')),
          t.steps.map((s) => h('div', { class: 'ao-step' },
            h('div', {}, h('b', {}, `${s.step_no}. ${s.action || '—'}`), ' ', h('span', { class: `badge ${BASIS_TONE[s.basis] || 'neutral'}` }, s.basis)),
            h('div', { class: 'small' }, `symptom: ${s.symptom || '—'} · condition: ${s.condition || 'none established'} · outcome: ${s.outcome || 'not stated'}`),
            s.evidence.map((e) => h('div', { class: 'small muted' }, `turn ${e.turn}: “${e.quote}”`))))))));
}
