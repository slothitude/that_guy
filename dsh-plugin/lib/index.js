/**
 * that-guy-dsh-plugin — That Guy as a DSH plugin.
 *
 * THAT GUY IS THE GUY THAT TELLS YOU WHAT TO DO.
 *
 * Exposes one agent tool, `that_guy_decide`, that answers "what is the single
 * next most important action for this goal?" through the system-1 d1 decision
 * models on llama-swap — a faithful JS port of the repo's backends/d1.py:
 *
 *   - d1 models have NO text generation on llama-swap (chat/completions is
 *     501 by design), so the recipe is the closed-enum law: candidates are
 *     built deterministically (caller notes first, then the ladder rungs),
 *     and ONE /v1/systemone call asks two typed choice questions:
 *       next    which action            -> confidence = the winner's native
 *                                          probability from the decision head
 *       status  continue/done/blocked   -> done/blocked flags
 *   - under the confidence floor: ensemble rounds (passes), then one
 *     escalation to the other d1 model; still under the floor -> BLOCKED
 *     with the tentative action and the number. He doesn't guess quietly.
 *
 * @module that-guy-dsh-plugin
 */

import z from '@deepseek-ai/schemastery';

export const name = 'that-guy-dsh-plugin';
export const inject = ['tools'];

export const Config = z.object({
  baseUrl: z.string().default('http://192.168.0.33:8180/v1'),
  model: z.string().default('d1-2B'),
  escalate: z.string().default('d1-omni'),
  minConf: z.number().default(0.6),
  passes: z.number().default(2),
  timeoutMs: z.number().default(60000),
});

const LADDER_START = [
  ['Write the goal as one done-condition you can check off.',
    'a checkable finish line comes first'],
  ['List every blocker and unknown as one-line notes.',
    'known obstacles beat vague dread'],
  ['Pick the smallest concrete step that shrinks the biggest blocker.',
    'small steps cannot be dodged'],
];
const CYCLE = [
  ['Do the last step you were told. Report back honestly.',
    'plans are worthless until executed'],
  ['Verify the last completed step actually moved the goal.',
    'motion is not progress'],
  ['Cut the next smallest step against the biggest blocker.',
    'keep the chain unbroken'],
];
const GUT_CHECK = ['Re-ask out loud: is this still the goal?', 'drift check'];

function candidates(args) {
  const notes = (Array.isArray(args.notes) ? args.notes : [])
    .map((n) => String(n).trim()).filter(Boolean).slice(0, 3)
    .map((n) => [n, 'it is on the caller\'s own queue']);
  const resolved = Array.isArray(args.history) ? args.history.length : 0;
  const rungs = resolved < LADDER_START.length
    ? LADDER_START
    : (resolved % 8 === 7 ? [...CYCLE, GUT_CHECK] : CYCLE);
  const seen = new Set();
  const out = [];
  for (const [a, w] of [...notes, ...rungs]) {
    if (!seen.has(a)) { seen.add(a); out.push([a, w]); }
  }
  return out.slice(0, 8);
}

function stateText(args) {
  const goal = String(args.goal ?? '').trim();
  const lines = [`GOAL: ${goal ? goal.slice(0, 300) : '(unspecified)'}`];
  const history = Array.isArray(args.history) ? args.history.slice(-5) : [];
  lines.push(`RESOLVED SO FAR: ${history.length}`);
  for (const h of history) lines.push(`  - ${String(h ?? '').slice(0, 80)}`);
  return lines.join('\n');
}

async function systemone(cfg, model, args) {
  const cands = candidates(args);
  const byKey = new Map(cands.map(([a, w]) => [a.slice(0, 90), [a, w]]));
  const questions = {
    next: {
      type: 'choice',
      question: 'Which is THE single next most important action?',
      instructions: 'pick exactly one; concrete beats vague',
      choices: [...byKey.keys()],
      criteria: Object.fromEntries([...byKey].map(([k, [, w]]) => [k, w])),
    },
    status: {
      type: 'choice',
      question: "What is the goal's state right now?",
      instructions: 'judge from the goal and the action history',
      choices: ['continue', 'done', 'blocked'],
      criteria: {
        continue: 'work remains and is doable',
        done: 'the goal is achieved',
        blocked: 'something stops progress',
      },
    },
  };
  const ac = new AbortController();
  const timer = setTimeout(() => ac.abort(), cfg.timeoutMs);
  let res;
  try {
    const r = await fetch(`${cfg.baseUrl.replace(/\/+$/, '')}/systemone`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, state: stateText(args), questions }),
      signal: ac.signal,
    });
    if (!r.ok) throw new Error(`systemone ${model}: HTTP ${r.status} ${await r.text().then((t) => t.slice(0, 120))}`);
    res = await r.json();
  } finally {
    clearTimeout(timer);
  }
  const answers = res.answers || {};
  const next = answers.next || {};
  const key = next.choice;
  if (!byKey.has(key)) throw new Error(`d1 chose outside the enum: ${JSON.stringify(key)}`);
  const [action, why] = byKey.get(key);
  const p = (next.probabilities || {})[key];
  const conf = typeof p === 'number' ? Math.max(0, Math.min(1, p)) : null;
  const status = (answers.status || {}).choice || 'continue';
  const note = conf === null ? 'd1 conf n/a' : `d1 conf ${conf.toFixed(2)}`;
  return {
    action, why: `${why} - ${note} over ${byKey.size} candidates`,
    confidence: conf, status, escalated: false,
  };
}

const better = (a, b) =>
  (a == null || (b.confidence ?? -1) > (a.confidence ?? -1)) ? b : a;

async function decideThatGuy(args, cfg) {
  const floor = cfg.minConf ?? 0.6;
  const passes = Math.max(1, cfg.passes ?? 2);
  const escalate = cfg.escalate || '';
  let best = null;
  for (let i = 0; i < passes; i++) {
    try {
      best = better(best, await systemone(cfg, cfg.model, args));
    } catch (e) {
      if (i === 0) throw e; // nothing usable -> let the host surface the error
      break;
    }
    if ((best.confidence ?? 0) >= floor) break;
  }
  if ((best.confidence ?? 0) < floor && escalate && escalate !== cfg.model) {
    try {
      const alt = await systemone(cfg, escalate, args);
      if (better(best, alt) === alt) { alt.escalated = true; best = alt; }
    } catch { /* escalation is best-effort (e.g. d1-omni VRAM OOM) */ }
  }
  const out = {
    action: best.action,
    why: best.why,
    confidence: best.confidence ?? 0, // single-type schema: unknown -> 0
    done: best.status === 'done',
    blocked: best.status === 'blocked',
    escalated: best.escalated === true,
  };
  const conf = best.confidence;
  if (conf === null || conf < floor) {
    // the d1 house recipe: retried, escalated, still unsure -> surface blocked
    out.blocked = true;
    out.low_confidence = true;
    const shown = conf === null ? 'n/a' : conf.toFixed(2);
    out.why = `${out.why} [${shown} under floor ${floor} - calling it blocked]`;
  }
  return out;
}

function renderThatGuy(v) {
  const lines = ['THAT GUY says:', `  -> ${v.action}`];
  if (v.why) lines.push(`     why: ${v.why}`);
  const bits = [];
  if (typeof v.confidence === 'number') bits.push(`conf ${v.confidence.toFixed(2)}`);
  if (v.escalated) bits.push('escalated');
  if (v.low_confidence) bits.push('LOW CONFIDENCE - blocked');
  else if (v.done) bits.push('DONE');
  else if (v.blocked) bits.push('BLOCKED');
  if (bits.length) lines.push(`     [${bits.join(' | ')}]`);
  if (v.low_confidence) {
    lines.push('THAT GUY isn\'t sure - he\'s calling it blocked. Narrow the goal or pass more notes.');
  }
  return lines.join('\n');
}

export function apply(ctx, config) {
  ctx.tools.register({
    name: 'that_guy_decide',
    description:
      'THAT GUY is the guy that tells you what to do. Ask him for the single '
      + 'next most important action on a goal. He decides with the system-1 d1 '
      + 'decision models (typed choices, native-probability confidence, '
      + 'd1-2B with d1-omni escalation). Under his confidence floor he calls '
      + 'it blocked instead of guessing. Pass your notes/queue as extra '
      + 'candidates he should consider first.',
    parameters: {
      goal: { type: 'string', required: true, description: 'The goal to decide the next action for.' },
      notes: {
        type: 'array', items: { type: 'string' },
        description: 'Optional extra candidate actions (your queue/notes) That Guy considers first.',
      },
      history: {
        type: 'array', items: { type: 'string' },
        description: "Optional recent past actions, e.g. [\"done: write the done-condition\"].",
      },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        required: ['action', 'why', 'done', 'blocked'],
        properties: {
          action: { type: 'string' },
          why: { type: 'string' },
          confidence: { type: 'number' },
          done: { type: 'boolean' },
          blocked: { type: 'boolean' },
          escalated: { type: 'boolean' },
          low_confidence: { type: 'boolean' },
        },
      },
      render: (_args, value) => [{ type: 'text', text: renderThatGuy(value) }],
    },
    timeoutMs: 180000,
    isConcurrencySafe: () => true,
    environment: 'independent',
    async execute(args) {
      return decideThatGuy(args, config);
    },
  });
}
