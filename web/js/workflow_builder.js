// Workflow builder: draw a workflow as a graph. Add step nodes and outcome nodes, drag them, connect them
// with arrows, delete them, and click a step to attach the ontology it works with. A run ends at an outcome:
// resolved, escalate, open a work order, or dispatch a technician. The workflow is saved in the
// workflow store, not in the ontology; the generic engine runs it.

import { apiGet, apiPost, h, s, banner, spinner, select, field, fill } from './core.js';

const W = 190, H = 78;                 // node size on the canvas
const b = { workflows: null, catalog: null, draft: null, selected: null, problems: [], dirty: false, note: null, busy: false, nextTemp: 1 };

const blankWorkflow = () => ({ workflow_id: null, name: 'New workflow', definition: '', opening: '', closing: '', from_file: false, steps: [], outcomes: [], arrows: [] });
const stepOf = (id) => b.draft.steps.find((x) => x.step_id === id);
const outcomeOf = (id) => b.draft.outcomes.find((x) => x.outcome_id === id);
const nodeOf = (id) => stepOf(id) || outcomeOf(id);
const labelOf = (node) => node.name || (node.outcome_id ? 'Unnamed outcome' : 'Unnamed step');
const kindLabel = (kind) => (b.catalog.outcome_kinds[kind] || kind).split(':')[0];
const KIND_ICON = { resolved: '✓', escalate: '↑', work_order: '▤', dispatch_technician: '⚑' };

// Facts a step produces: its own answer, whether it matched, and what it reads from the matched object.
function factsOf(step) {
  const facts = step.collects ? [step.collects] : [];
  if (step.value_type === 'troubleshoot') facts.push('fixed', 'symptom', 'solution');
  if (step.binding && step.collects) facts.push(`${step.collects}_found`, ...(step.binding.exposes || []), ...Object.keys(step.binding.defaults || {}));
  return [...new Set(facts)];
}
// Facts known once a step is done: its own plus those of every step that leads to it.
function factsUpTo(stepId, seen = new Set()) {
  if (seen.has(stepId)) return [];
  seen.add(stepId);
  const step = stepOf(stepId);
  const before = b.draft.arrows.filter((a) => a.target === stepId).flatMap((a) => factsUpTo(a.source, seen));
  return [...new Set([...before, ...(step ? factsOf(step) : [])])];
}

export function renderBuilder(root, { openWorkflow, onChanged, onRun }) {
  if (!b.workflows) {
    fill(root, spinner('Loading the builder…'));
    Promise.all([apiGet('/workflow/workflows'), apiGet('/workflow/builder/catalog')]).then(async ([workflows, catalog]) => {
      b.workflows = workflows.workflows; b.catalog = catalog;
      if (!b.draft) await load(openWorkflow || b.workflows[0]?.workflow_id);
      renderBuilder(root, { openWorkflow, onChanged, onRun });
    }).catch((err) => fill(root, banner('bad', err.message)));
    return;
  }

  async function load(workflowId) {
    b.draft = workflowId ? await apiGet(`/workflow/definitions/${workflowId}`) : blankWorkflow();
    b.draft.steps.forEach((step) => { step.choices = step.choices || []; });
    b.draft.outcomes = b.draft.outcomes || [];
    Object.assign(b, { selected: null, problems: [], dirty: false, note: null });
  }
  const touch = () => { b.dirty = true; b.note = null; drawToolbar(); };

  // ------------------------------------------------------------------ canvas
  const canvas = h('div', { class: 'wf-canvas', tabindex: '0' });
  const panel = h('div', { class: 'card wf-panel' });
  const toolbar = h('div', { class: 'controls' });
  const issues = h('div', {});
  let wires;

  const out = (step) => [step.x + W, step.y + H / 2];
  const curve = ([x1, y1], [x2, y2]) => { const d = Math.max(40, Math.abs(x2 - x1) / 2); return `M${x1},${y1} C${x1 + d},${y1} ${x2 - d},${y2} ${x2},${y2}`; };
  // An arrow leaves the side of a step that faces the step it points to: right, bottom, top or left.
  function route(from, to) {
    const side = (a, z, vertical) => {
      const d = Math.max(30, (vertical ? Math.abs(z[1] - a[1]) : Math.abs(z[0] - a[0])) / 2), sign = (vertical ? z[1] - a[1] : z[0] - a[0]) >= 0 ? 1 : -1;
      return { a, z, path: vertical ? `M${a[0]},${a[1]} C${a[0]},${a[1] + sign * d} ${z[0]},${z[1] - sign * d} ${z[0]},${z[1]}`
        : `M${a[0]},${a[1]} C${a[0] + sign * d},${a[1]} ${z[0] - sign * d},${z[1]} ${z[0]},${z[1]}` };
    };
    if (to.x >= from.x + W * 0.6) return side([from.x + W, from.y + H / 2], [to.x, to.y + H / 2], false);
    if (to.y >= from.y + H * 0.6) return side([from.x + W / 2, from.y + H], [to.x + W / 2, to.y], true);
    if (to.y + H * 0.6 <= from.y) return side([from.x + W / 2, from.y], [to.x + W / 2, to.y + H], true);
    return side([from.x, from.y + H / 2], [to.x + W, to.y + H / 2], false);
  }

  function drawWires() {
    const badArrows = new Set(b.problems.filter((p) => p.where === 'arrow').map((p) => p.id));
    fill(wires, s('defs', {}, s('marker', { id: 'wf-head', viewBox: '0 0 10 10', refX: '9', refY: '5', markerWidth: '7', markerHeight: '7', orient: 'auto-start-reverse' },
      s('path', { d: 'M0,0 L10,5 L0,10 z', class: 'wf-head' }))),
    b.draft.arrows.map((arrow, index) => {
      const from = stepOf(arrow.source), to = nodeOf(arrow.target);
      if (!from || !to) return null;
      const { a, z, path } = route(from, to);
      const chosen = b.selected?.kind === 'arrow' && b.selected.id === index;
      const siblingsConditional = b.draft.arrows.some((x) => x.source === arrow.source && x.condition);
      const text = arrow.condition ? `if ${arrow.condition}` : (siblingsConditional ? 'otherwise' : '');
      return s('g', { class: `wf-wire${chosen ? ' chosen' : ''}${badArrows.has(index) ? ' bad' : ''}`, onmousedown: (e) => { e.stopPropagation(); pick({ kind: 'arrow', id: index }); } },
        s('path', { d: path, class: 'hit' }), s('path', { d: path, class: 'line', 'marker-end': 'url(#wf-head)' }),
        // Arrows into an outcome: the label sits just above the outcome, so the labels of a row of outcomes do not collide.
        text ? s('text', Math.abs(z[0] - a[0]) < 10 ? { x: z[0] + 8, y: a[1] + (z[1] - a[1]) * 0.6, 'text-anchor': 'start' }
          : outcomeOf(arrow.target) && z[1] > a[1] ? { x: z[0] + 6, y: z[1] - 8, 'text-anchor': 'start' }
            : { x: a[0] + (z[0] - a[0]) * 0.7, y: a[1] + (z[1] - a[1]) * 0.55 - 6, 'text-anchor': 'middle' },
        s('title', {}, text), outcomeOf(arrow.target) && text.length > 30 ? `${text.slice(0, 28)}…` : text.length > 44 ? `${text.slice(0, 42)}…` : text) : null);
    }));
  }

  function drawCanvas() {
    const starts = new Set(b.draft.steps.map((x) => x.step_id));
    b.draft.arrows.forEach((a) => starts.delete(a.target));
    const bad = new Set(b.problems.filter((p) => p.where === 'step' || p.where === 'outcome').map((p) => p.id));
    const all = [...b.draft.steps, ...b.draft.outcomes];
    const width = Math.max(1200, ...all.map((x) => x.x + W + 200)), height = Math.max(440, ...all.map((x) => x.y + H + 120));
    wires = s('svg', { class: 'wf-wires', width, height });
    const surface = h('div', { class: 'wf-surface', style: { width: `${width}px`, height: `${height}px` } }, wires,
      b.draft.steps.map((step) => {
        const node = h('div', { class: `wf-node${b.selected?.kind === 'step' && b.selected.id === step.step_id ? ' chosen' : ''}${bad.has(step.step_id) ? ' bad' : ''}`,
          'data-step': step.step_id, style: { left: `${step.x}px`, top: `${step.y}px`, width: `${W}px`, height: `${H}px` },
          onmousedown: (e) => startDrag(e, step, { kind: 'step', id: step.step_id }) },
        h('div', { class: 'title' }, labelOf(step), starts.has(step.step_id) ? h('span', { class: 'tag' }, 'start') : null),
        h('div', { class: 'sub' }, step.collects ? `collects ${step.collects}` : 'not set up yet'),
        h('div', { class: `onto${step.binding || step.value_type === 'troubleshoot' ? ' on' : ''}` },
          step.value_type === 'troubleshoot' ? '◆ troubleshooting ontology' : step.binding ? `◆ ${step.binding.object_type}` : '◇ no ontology attached'),
        h('div', { class: 'wf-handle', title: 'Drag to another step to connect', onmousedown: (e) => startConnect(e, step) }));
        return node;
      }),
      // Outcome nodes: where a run ends. They ask nothing and have no arrows out.
      b.draft.outcomes.map((end) => h('div', {
        class: `wf-node wf-outcome kind-${end.kind}${b.selected?.kind === 'outcome' && b.selected.id === end.outcome_id ? ' chosen' : ''}${bad.has(end.outcome_id) ? ' bad' : ''}`,
        'data-step': end.outcome_id, style: { left: `${end.x}px`, top: `${end.y}px`, width: `${W}px`, height: `${H}px` },
        onmousedown: (e) => startDrag(e, end, { kind: 'outcome', id: end.outcome_id }) },
      h('div', { class: 'title' }, h('span', { class: 'wf-kind-icon', 'aria-hidden': 'true' }, KIND_ICON[end.kind] || '■'), labelOf(end)),
      h('div', { class: 'sub' }, `outcome · ${kindLabel(end.kind)}`),
      h('div', { class: 'sub' }, end.closing ? 'ends the run; closing line set' : 'ends the run'))),
      all.length ? null : h('div', { class: 'wf-empty muted' }, 'Empty canvas. Click "Add step" to place the first step, and "Add outcome" for where a run ends.'));
    fill(canvas, surface);
    drawWires();
  }

  const point = (e) => { const box = canvas.firstChild.getBoundingClientRect(); return [e.clientX - box.left, e.clientY - box.top]; };

  function startDrag(e, step, selection) {
    if (e.target.classList.contains('wf-handle')) return;
    e.preventDefault();
    canvas.focus();
    const node = e.currentTarget, [px, py] = point(e), dx = px - step.x, dy = py - step.y;
    let moved = false;
    const move = (ev) => {
      const [x, y] = point(ev);
      step.x = Math.max(0, Math.round(x - dx)); step.y = Math.max(0, Math.round(y - dy));
      node.style.left = `${step.x}px`; node.style.top = `${step.y}px`;
      moved = true;
      drawWires();
    };
    const up = () => { window.removeEventListener('mousemove', move); window.removeEventListener('mouseup', up); if (moved) touch(); pick(selection); };
    window.addEventListener('mousemove', move); window.addEventListener('mouseup', up);
  }

  function startConnect(e, step) {
    e.preventDefault(); e.stopPropagation();
    const ghost = s('path', { class: 'wf-ghost' });
    wires.append(ghost);
    const move = (ev) => ghost.setAttribute('d', curve(out(step), point(ev)));
    const up = (ev) => {
      window.removeEventListener('mousemove', move); window.removeEventListener('mouseup', up);
      ghost.remove();
      const target = document.elementFromPoint(ev.clientX, ev.clientY)?.closest('.wf-node')?.dataset.step;
      if (!target || target === step.step_id || !nodeOf(target)) return;
      if (b.draft.arrows.some((a) => a.source === step.step_id && a.target === target)) { pick({ kind: 'arrow', id: b.draft.arrows.findIndex((a) => a.source === step.step_id && a.target === target) }); return; }
      b.draft.arrows.push({ source: step.step_id, target, condition: null });
      touch();
      pick({ kind: 'arrow', id: b.draft.arrows.length - 1 });
    };
    window.addEventListener('mousemove', move); window.addEventListener('mouseup', up);
  }

  canvas.addEventListener('mousedown', (e) => { if (!e.target.closest('.wf-node')) pick(null); });
  canvas.addEventListener('keydown', (e) => { if ((e.key === 'Delete' || e.key === 'Backspace') && b.selected) { e.preventDefault(); removeSelected(); } });

  function pick(selection) { b.selected = selection; drawCanvas(); drawPanel(); }

  function addStep() {
    const n = b.draft.steps.length;
    const last = b.draft.steps[n - 1];
    const step = { step_id: `new_${b.nextTemp++}`, name: `Step ${n + 1}`, definition: '', ask: '', collects: '', value_type: 'text', pattern: null, choices: [], hint: null,
      required_value: null, binding: null, x: last ? last.x + W + 50 : 40, y: last ? last.y : 60 };
    b.draft.steps.push(step);
    touch();
    pick({ kind: 'step', id: step.step_id });
  }

  function addOutcome() {
    const all = [...b.draft.steps, ...b.draft.outcomes];
    const right = all.length ? Math.max(...all.map((x) => x.x)) : -W;
    const column = b.draft.outcomes.filter((x) => x.x === right);
    const end = { outcome_id: `new_end_${b.nextTemp++}`, name: 'Resolved', kind: 'resolved', closing: '',
      x: column.length ? right : right + W + 50, y: column.length ? Math.max(...column.map((x) => x.y)) + H + 40 : 60 };
    b.draft.outcomes.push(end);
    touch();
    pick({ kind: 'outcome', id: end.outcome_id });
  }

  function removeSelected() {
    if (!b.selected) return;
    if (b.selected.kind === 'outcome') {
      const id = b.selected.id;
      b.draft.outcomes = b.draft.outcomes.filter((x) => x.outcome_id !== id);
      b.draft.arrows = b.draft.arrows.filter((a) => a.target !== id);
    } else if (b.selected.kind === 'step') {
      const id = b.selected.id;
      b.draft.steps = b.draft.steps.filter((x) => x.step_id !== id);
      b.draft.arrows = b.draft.arrows.filter((a) => a.source !== id && a.target !== id);
    } else {
      b.draft.arrows.splice(b.selected.id, 1);
    }
    b.problems = [];
    touch();
    pick(null);
  }

  function tidy() {
    // Rows by how far each step is from a starting step, top to bottom; steps on the same row side by side.
    const depth = {};
    const all = [...b.draft.steps, ...b.draft.outcomes];
    const visit = (id, d) => { if ((depth[id] ?? -1) >= d || d > all.length) return; depth[id] = d; b.draft.arrows.filter((a) => a.source === id).forEach((a) => visit(a.target, d + 1)); };
    b.draft.steps.filter((x) => !b.draft.arrows.some((a) => a.target === x.step_id)).forEach((x) => visit(x.step_id, 0));
    const rows = {};
    all.forEach((step) => { const d = depth[step.step_id ?? step.outcome_id] ?? 0; rows[d] = (rows[d] ?? 0) + 1; step.x = 40 + (rows[d] - 1) * (W + 40); step.y = 40 + d * (H + 56); });
    touch(); drawCanvas();
  }

  // ------------------------------------------------------------- side panel
  const text = (label, object, key, { area, placeholder, after } = {}) => field(label, h(area ? 'textarea' : 'input', {
    type: area ? null : 'text', rows: area ? 3 : null, placeholder: placeholder || null, value: area ? null : (object[key] ?? ''),
    oninput: (e) => { object[key] = e.target.value || (key === 'name' ? '' : null); touch(); drawCanvas(); if (after) after(); } }, area ? (object[key] ?? '') : null));

  function ontologyBox(step) {
    if (step.value_type === 'troubleshoot') {
      return h('div', { class: 'wf-onto-box' }, h('h3', {}, 'Ontology attached to this step'),
        h('p', { class: 'small' }, 'The troubleshooting ontology: symptoms, checks and solutions. At this step the agent opens a troubleshooting case from the customer\'s description and leads them through the checks one step at a time.'),
        h('p', { class: 'small muted' }, 'The step is done when the case is closed: fixed, escalated, or with a solution such as a repair chosen. It adds the facts fixed (true or false), symptom and solution, for the arrows after it.'));
    }
    const types = b.catalog.object_types;
    const type = step.binding && types.find((t) => t.object_type === step.binding.object_type);
    const setType = (value) => {
      step.binding = value ? { object_type: value, match: 'exact', property: types.find((t) => t.object_type === value).properties[0]?.name || null, on_missing: 'continue', exposes: [], defaults: {} } : null;
      touch(); drawCanvas(); drawPanel();
    };
    const box = h('div', { class: 'wf-onto-box' },
      h('h3', {}, 'Ontology attached to this step'),
      field('Look the answer up in', select([{ value: '', label: 'Nothing: only record the answer' }, ...types.map((t) => ({ value: t.object_type, label: `${t.object_type} (${t.objects} on file)` }))],
        step.binding?.object_type || '', setType)));
    if (!type) {
      box.append(h('p', { class: 'small muted' }, 'This step records the answer and does not touch any object in the ontology. Choose an object type to have the answer matched against it.'));
      return box;
    }
    const bind = step.binding;
    const change = () => { touch(); drawCanvas(); drawPanel(); };
    box.append(
      h('p', { class: 'small muted' }, `${type.description} For example: ${type.examples.join(', ')}.`),
      h('div', { class: 'controls' },
        field('Match by', select(Object.entries(b.catalog.match_modes).map(([value, label]) => ({ value, label: `${value}: ${label}` })), bind.match, (v) => { bind.match = v; change(); })),
        bind.match === 'exact' ? field('Property to compare', select(type.properties.map((p) => p.name), bind.property || type.properties[0]?.name, (v) => { bind.property = v; change(); })) : null),
      field('If nothing matches', select(Object.entries(b.catalog.on_missing).map(([value, label]) => ({ value, label: `${value}: ${label}` })), bind.on_missing, (v) => { bind.on_missing = v; change(); })),
      h('div', { class: 'field' }, h('span', {}, 'Read these properties of the match into facts'),
        h('div', { class: 'chips' }, type.properties.map((p) => h('button', { class: 'chip', title: p.description, 'aria-pressed': String(bind.exposes.includes(p.name)),
          onclick: () => { bind.exposes = bind.exposes.includes(p.name) ? bind.exposes.filter((x) => x !== p.name) : [...bind.exposes, p.name]; change(); } }, p.name)))),
      field('Facts to use when nothing matches (name=value, comma separated)', h('input', { type: 'text', placeholder: 'warranty_status=unverified',
        value: Object.entries(bind.defaults || {}).map(([k, v]) => `${k}=${v}`).join(', '),
        oninput: (e) => { bind.defaults = Object.fromEntries(e.target.value.split(',').map((x) => x.split('=').map((y) => y.trim())).filter((x) => x[0] && x[1] !== undefined)); touch(); } })));
    return box;
  }

  function drawPanel() {
    const sel = b.selected;
    if (sel?.kind === 'outcome' && outcomeOf(sel.id)) {
      const end = outcomeOf(sel.id);
      const into = b.draft.arrows.filter((a) => a.target === end.outcome_id);
      fill(panel, h('h2', {}, 'Outcome'),
        h('p', { class: 'small muted' }, 'Where a run ends. When every step is done, the run ends at the outcome an arrow led to. The arrows decide it, from the facts collected; the agent does not choose.'),
        text('Name', end, 'name'),
        field('Kind', select(Object.entries(b.catalog.outcome_kinds).map(([value, label]) => ({ value, label })), end.kind, (v) => { end.kind = v; touch(); drawCanvas(); drawPanel(); })),
        text('What the agent tells the customer when the run ends here', end, 'closing', { area: true }),
        h('p', { class: 'small muted' }, into.length ? ['Reached from: ', ...into.map((a, i) => h('span', {}, i ? '; ' : '', h('b', {}, labelOf(stepOf(a.source) || {})), a.condition ? ` if ${a.condition}` : ' (otherwise)'))]
          : 'No arrow leads here yet. Drag from the dot on a step onto this outcome.'),
        h('button', { class: 'btn danger', onclick: removeSelected }, 'Delete this outcome'));
      return;
    }
    if (sel?.kind === 'step' && stepOf(sel.id)) {
      const step = stepOf(sel.id);
      const produced = h('p', { class: 'small muted' });
      const showFacts = () => fill(produced, 'Facts this step produces: ', factsOf(step).length ? factsOf(step).map((f) => h('code', {}, f, ' ')) : 'none until a fact name is set');
      showFacts();
      fill(panel, h('h2', {}, 'Step'),
        text('Name', step, 'name'),
        text('Question to ask the customer', step, 'ask', { area: true }),
        h('div', { class: 'controls' },
          text('Fact name (collects)', step, 'collects', { placeholder: 'serial_number', after: showFacts }),
          field('Answer type', select(b.catalog.value_types, step.value_type, (v) => { step.value_type = v; touch(); drawPanel(); }))),
        step.value_type === 'choice' ? field('Choices (comma separated)', h('input', { type: 'text', placeholder: 'morning, afternoon', value: step.choices.join(', '),
          oninput: (e) => { step.choices = e.target.value.split(',').map((x) => x.trim().toLowerCase().replaceAll(' ', '_')).filter(Boolean); touch(); } })) : null,
        h('details', {}, h('summary', {}, 'Checks on the answer'),
          text('Pattern the answer must match (regular expression)', step, 'pattern', { placeholder: '^[A-Z0-9]{8}$' }),
          text('What to say when the answer is not accepted', step, 'hint'),
          text('Only done when the answer is exactly', step, 'required_value', { placeholder: 'yes' })),
        ontologyBox(step), produced,
        h('button', { class: 'btn danger', onclick: removeSelected }, 'Delete this step'));
      return;
    }
    if (sel?.kind === 'arrow' && b.draft.arrows[sel.id]) {
      const arrow = b.draft.arrows[sel.id];
      const known = factsUpTo(arrow.source);
      fill(panel, h('h2', {}, 'Arrow'),
        h('p', {}, h('b', {}, labelOf(stepOf(arrow.source))), ' → ', h('b', {}, labelOf(nodeOf(arrow.target))), outcomeOf(arrow.target) ? ' (outcome)' : ''),
        field('Follow this arrow only if (leave empty for always / otherwise)', h('input', { type: 'text', placeholder: "warranty_status == 'in_warranty'", value: arrow.condition ?? '',
          oninput: (e) => { arrow.condition = e.target.value.trim() || null; touch(); drawWires(); } })),
        h('p', { class: 'small muted' }, 'Facts known at this point: ', known.length ? known.map((f) => h('code', {}, f, ' ')) : 'none yet; give the steps before it a fact name.'),
        h('p', { class: 'small muted' }, 'Write a condition with ==, !=, and, or, not, in. Text values go in quotes. A plain arrow is followed when none of the step\'s conditional arrows is true.'),
        h('button', { class: 'btn danger', onclick: removeSelected }, 'Delete this arrow'));
      return;
    }
    fill(panel, h('h2', {}, 'Workflow'),
      text('Name', b.draft, 'name', { after: drawToolbar }),
      text('What it is for', b.draft, 'definition', { area: true }),
      text('What the agent says first', b.draft, 'opening', { area: true }),
      text('How the agent closes when the run reaches no outcome', b.draft, 'closing', { area: true }),
      h('p', { class: 'small muted' }, 'Click a step to edit it and attach ontology to it. Drag a step to move it. Drag from the dot on a step\'s right edge onto another step, or onto an outcome, to connect them. Click an arrow to give it a condition. Select a step, outcome or arrow and press Delete to remove it.'),
      h('p', { class: 'small muted' }, 'Add an outcome for each way a run can end: resolved, escalate, open a work order, or dispatch a technician. Each outcome has its own closing line.'),
      h('p', { class: 'small muted' }, 'A step with no arrow into it is a starting step. Several starting steps can be asked in any order.'));
  }

  // ---------------------------------------------------------------- toolbar
  function drawIssues() {
    fill(issues, b.note ? banner(b.note.kind, b.note.text) : null,
      b.problems.length ? h('div', { class: 'banner bad' }, h('b', {}, `${b.problems.length} thing${b.problems.length === 1 ? '' : 's'} to fix before this can be saved:`),
        h('ul', {}, b.problems.map((p) => h('li', { class: p.where === 'workflow' ? null : 'clickable', onclick: () => { if (p.where !== 'workflow') pick({ kind: p.where, id: p.id }); } }, p.message)))) : null);
  }

  async function save() {
    b.busy = true; drawToolbar();
    try {
      const body = { ...b.draft };
      b.problems = (await apiPost('/workflow/definitions/check', body)).problems;
      if (!b.problems.length) {
        const saved = (await apiPost('/workflow/definitions', body)).saved;
        b.draft = saved; b.dirty = false; b.selected = null;
        b.workflows = (await apiGet('/workflow/workflows')).workflows;
        b.note = { kind: 'good', text: `Saved "${saved.name}". It can be run now.` };
        onChanged();
      } else b.note = null;
    } catch (err) { b.note = { kind: 'bad', text: err.message }; }
    b.busy = false;
    drawToolbar(); drawIssues(); drawCanvas(); drawPanel();
  }

  async function removeWorkflow() {
    try {
      const response = await fetch(`/workflow/definitions/${b.draft.workflow_id}`, { method: 'DELETE' });
      if (!response.ok) throw new Error((await response.json()).detail);
      b.workflows = (await apiGet('/workflow/workflows')).workflows;
      await load(b.workflows[0]?.workflow_id);
      b.note = { kind: 'good', text: 'Workflow deleted.' };
      onChanged();
    } catch (err) { b.note = { kind: 'bad', text: err.message }; }
    drawAll();
  }

  function drawToolbar() {
    const options = [...b.workflows.map((w) => ({ value: w.workflow_id, label: w.name })), { value: '', label: '＋ New workflow' }];
    fill(toolbar,
      field('Workflow', select(options, b.draft.workflow_id || '', async (v) => { await load(v || null); drawAll(); })),
      h('button', { class: 'btn', onclick: addStep }, 'Add step'),
      h('button', { class: 'btn', onclick: addOutcome }, 'Add outcome'),
      h('button', { class: 'btn', disabled: !b.draft.steps.length && !b.draft.outcomes.length, onclick: tidy }, 'Tidy up'),
      h('button', { class: 'btn primary', disabled: b.busy, onclick: save }, b.busy ? 'Saving…' : 'Save'),
      b.draft.workflow_id && !b.dirty ? h('button', { class: 'btn', onclick: () => onRun(b.draft.workflow_id) }, 'Run it') : null,
      b.draft.workflow_id && !b.draft.from_file ? h('button', { class: 'btn danger', onclick: removeWorkflow }, 'Delete workflow') : null,
      h('span', { class: 'small muted' }, b.dirty ? 'Unsaved changes' : (b.draft.workflow_id ? 'Saved' : 'Not saved yet'),
        b.draft.from_file ? ' · ships with the lab; your edits are saved on top of it' : ''));
  }

  function drawAll() { drawToolbar(); drawIssues(); drawCanvas(); drawPanel(); }
  drawAll();
  fill(root, toolbar, issues, h('div', { class: 'wf-builder' }, canvas, panel),
    b.catalog.load_problems.length ? banner('warn', `Some saved workflows could not be re-applied: ${b.catalog.load_problems.join(' · ')}`) : null);
}

export function resetBuilder() { Object.assign(b, { workflows: null, catalog: null, draft: null, selected: null, problems: [], dirty: false, note: null }); }
