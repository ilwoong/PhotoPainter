#!/usr/bin/env node
// backlog.json을 읽고 쓰는 유일한 통로. 파일을 직접 열거나 고치지 말고 이 도구를 쓴다.
//
//   node tools/backlog.mjs count
//   node tools/backlog.mjs [list] [--status s1,s2|all] [--priority P1] [--category c] [--parent T-001]
//                                 [--limit 20] [--offset 0]
//   node tools/backlog.mjs get <id>
//   node tools/backlog.mjs add --title "..." --category c [--priority P1] [--parent T-001]
//                              [--deps T-001.1,T-002] [--summary "완료: ..."]
//   node tools/backlog.mjs set <id> <status> [--note "..."]
//   node tools/backlog.mjs edit <id> [--title "..."] [--summary "완료: ..."] [--where "..."] [--doc "..."]
//                                    [--deps T-001.1,T-002 | --deps ""] [--priority P1] [--category c] [--note "..."]
//   node tools/backlog.mjs check

import { readFileSync, writeFileSync, renameSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

const FILE = process.env.BACKLOG_FILE
  ?? join(dirname(fileURLToPath(import.meta.url)), '..', 'backlog.json');

const DEFAULT_STATUS = ['in_progress', 'todo'];
const DEFAULT_LIMIT = 20;
const MAX_LIMIT = 50;
const SUMMARY_PREFIX = '완료:';
const SUMMARY_WIDTH = 60;
const CLOSED = new Set(['done', 'cancelled']);
const ID_RE = /^T-\d{3,}(\.\d+)?$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const TASK_FIELDS = ['id', 'status', 'priority', 'category', 'title', 'summary',
  'where', 'parent', 'deps', 'doc', 'done_at', 'note'];

class UsageError extends Error {}

function fail(msg) {
  throw new UsageError(msg);
}

function today() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function load() {
  let text;
  try {
    text = readFileSync(FILE, 'utf8');
  } catch (e) {
    fail(`backlog 파일을 읽을 수 없습니다: ${FILE} (${e.code ?? e.message})`);
  }
  try {
    return JSON.parse(text);
  } catch (e) {
    fail(`backlog 파일이 올바른 JSON이 아닙니다: ${e.message}`);
  }
}

function save(data) {
  data.meta.updated = today();
  const tmp = `${FILE}.tmp-${process.pid}`;
  writeFileSync(tmp, JSON.stringify(data, null, 2) + '\n');
  renameSync(tmp, FILE);
}

function csv(value) {
  return value.split(',').map((s) => s.trim()).filter(Boolean);
}

function requireEnum(data, kind, value) {
  if (!data.enums[kind].includes(value)) {
    fail(`알 수 없는 ${kind}: ${value} (허용: ${data.enums[kind].map(String).join(', ')})`);
  }
}

function findTask(data, id) {
  const task = data.tasks.find((t) => t.id === id);
  if (!task) fail(`없는 id: ${id}`);
  return task;
}

function intOption(name, raw, fallback, min) {
  if (raw === undefined) return fallback;
  if (!/^\d+$/.test(raw) || Number(raw) < min) fail(`--${name}은(는) ${min} 이상의 정수여야 합니다: ${raw}`);
  return Number(raw);
}

// ---------------------------------------------------------------- 검증

function collectProblems(data) {
  const errors = [];
  const warnings = [];
  const enums = data.enums ?? {};
  for (const kind of ['status', 'priority', 'category']) {
    if (!Array.isArray(enums[kind])) errors.push(`enums.${kind}가 배열이 아닙니다`);
  }
  if (!Array.isArray(data.tasks)) errors.push('tasks가 배열이 아닙니다');
  if (errors.length) return { errors, warnings };

  const byId = new Map();
  for (const t of data.tasks) {
    if (byId.has(t.id)) errors.push(`${t.id}: 중복 id`);
    else byId.set(t.id, t);
  }

  for (const t of data.tasks) {
    const at = t.id ?? '(id 없음)';
    if (typeof t.id !== 'string' || !ID_RE.test(t.id)) errors.push(`${at}: id 형식 오류 (T-001 또는 T-001.1)`);
    for (const f of TASK_FIELDS) {
      if (!(f in t)) errors.push(`${at}: 필드 누락 ${f}`);
    }
    if (!enums.status.includes(t.status)) errors.push(`${at}: status enum 위반 "${t.status}"`);
    if (!enums.priority.includes(t.priority)) errors.push(`${at}: priority enum 위반 "${t.priority}"`);
    if (!enums.category.includes(t.category)) errors.push(`${at}: category enum 위반 "${t.category}"`);
    if (typeof t.title !== 'string' || !t.title.trim()) errors.push(`${at}: title이 비어 있음`);

    if (typeof t.summary !== 'string') errors.push(`${at}: summary가 문자열이 아님`);
    else if (!t.summary) warnings.push(`${at}: summary(완료 조건)가 비어 있음`);
    else if (!t.summary.startsWith(SUMMARY_PREFIX)) errors.push(`${at}: summary가 "${SUMMARY_PREFIX}"로 시작하지 않음`);

    const idParent = typeof t.id === 'string' && t.id.includes('.') ? t.id.split('.')[0] : null;
    if (t.parent != null && !byId.has(t.parent)) errors.push(`${at}: 없는 parent ${t.parent}`);
    if ((t.parent ?? null) !== idParent) errors.push(`${at}: id와 parent 불일치 (parent=${t.parent ?? 'null'})`);

    if (!Array.isArray(t.deps)) errors.push(`${at}: deps가 배열이 아님`);
    else {
      for (const d of t.deps) {
        if (!byId.has(d)) errors.push(`${at}: 없는 deps ${d}`);
        if (d === t.id) errors.push(`${at}: 자기 자신을 deps로 가짐`);
      }
    }

    if (CLOSED.has(t.status)) {
      if (typeof t.done_at !== 'string' || !DATE_RE.test(t.done_at)) {
        errors.push(`${at}: ${t.status}인데 done_at(YYYY-MM-DD)이 없음`);
      }
    } else if (t.done_at != null) {
      errors.push(`${at}: ${t.status}인데 done_at이 남아 있음`);
    }
  }

  // 순환 deps (DFS, 0=미방문 1=진행 중 2=완료)
  const state = new Map();
  const reported = new Set();
  const visit = (id, path) => {
    state.set(id, 1);
    const deps = byId.get(id)?.deps;
    for (const d of Array.isArray(deps) ? deps : []) {
      if (!byId.has(d) || d === id) continue;
      if (state.get(d) === 1) {
        const cycle = [...path.slice(path.indexOf(d)), d];
        const key = [...new Set(cycle)].sort().join(',');
        if (!reported.has(key)) {
          reported.add(key);
          errors.push(`순환 deps: ${cycle.join(' -> ')}`);
        }
      } else if (!state.get(d)) {
        visit(d, [...path, d]);
      }
    }
    state.set(id, 2);
  };
  for (const id of byId.keys()) if (!state.get(id)) visit(id, [id]);

  return { errors, warnings };
}

// ---------------------------------------------------------------- 명령

function cmdCount(data) {
  const counts = new Map(data.enums.status.map((s) => [s, 0]));
  for (const t of data.tasks) counts.set(t.status, (counts.get(t.status) ?? 0) + 1);
  for (const [status, n] of counts) console.log(`${status.padEnd(12)} ${n}`);
  console.log(`${'합계'.padEnd(10)} ${data.tasks.length}`);
}

function cmdList(data, opts) {
  let statuses = DEFAULT_STATUS;
  if (opts.status !== undefined) {
    if (opts.status === 'all') statuses = null;
    else {
      statuses = csv(opts.status);
      for (const s of statuses) requireEnum(data, 'status', s);
    }
  }
  let priority;
  if (opts.priority !== undefined) {
    priority = opts.priority === 'null' ? null : opts.priority;
    requireEnum(data, 'priority', priority);
  }
  if (opts.category !== undefined) requireEnum(data, 'category', opts.category);
  if (opts.parent !== undefined) findTask(data, opts.parent);

  const limit = Math.min(intOption('limit', opts.limit, DEFAULT_LIMIT, 1), MAX_LIMIT);
  const offset = intOption('offset', opts.offset, 0, 0);

  const rows = data.tasks.filter((t) =>
    (!statuses || statuses.includes(t.status))
    && (priority === undefined || t.priority === priority)
    && (opts.category === undefined || t.category === opts.category)
    && (opts.parent === undefined || t.parent === opts.parent));

  const page = rows.slice(offset, offset + limit);
  for (const t of page) {
    const cond = [...(t.summary ?? '')].slice(0, SUMMARY_WIDTH).join('');
    console.log([t.id.padEnd(8), t.status.padEnd(11), String(t.priority ?? '-').padEnd(2), t.title, cond].join(' | '));
  }
  if (page.length === 0) {
    console.log(`총 ${rows.length}건 중 0건`);
  } else {
    const end = offset + page.length;
    const more = end < rows.length ? ` (다음: --offset ${end})` : '';
    console.log(`총 ${rows.length}건 중 ${offset + 1}~${end}${more}`);
  }
}

function cmdGet(data, id) {
  const t = findTask(data, id);
  const line = (k, v) => console.log(`${k.padEnd(9)} ${v}`);
  line('id', t.id);
  line('status', t.status);
  line('priority', t.priority ?? '-');
  line('category', t.category);
  line('title', t.title);
  line('summary', t.summary || '-');
  line('where', t.where || '-');
  line('parent', t.parent ?? '-');
  line('deps', t.deps.length
    ? t.deps.map((d) => `${d}(${data.tasks.find((x) => x.id === d)?.status ?? '없음'})`).join(', ')
    : '-');
  line('doc', t.doc || '-');
  line('context', data.meta.context_doc ?? '-');
  line('done_at', t.done_at ?? '-');
  line('note', t.note || '-');
  const children = data.tasks.filter((c) => c.parent === t.id);
  if (children.length) {
    console.log(`하위 작업 ${children.length}건:`);
    for (const c of children) console.log(`  ${c.id.padEnd(8)} | ${c.status.padEnd(11)} | ${c.title}`);
  }
}

function nextId(data, parent) {
  if (parent) {
    const nums = data.tasks.filter((t) => t.parent === parent).map((t) => Number(t.id.split('.')[1]));
    return `${parent}.${Math.max(0, ...nums) + 1}`;
  }
  const nums = data.tasks.filter((t) => !t.id.includes('.')).map((t) => Number(t.id.slice(2)));
  return `T-${String(Math.max(0, ...nums) + 1).padStart(3, '0')}`;
}

function cmdAdd(data, opts) {
  const title = opts.title?.trim();
  if (!title) fail('add에는 --title이 필요합니다');

  let parent = null;
  if (opts.parent !== undefined) {
    parent = findTask(data, opts.parent);
    if (parent.parent != null) fail(`하위 작업 아래에는 추가할 수 없습니다: ${parent.id}`);
  }

  const category = opts.category ?? parent?.category;
  if (category === undefined) fail('상위 작업에는 --category가 필요합니다');
  requireEnum(data, 'category', category);

  let priority = parent ? parent.priority : null;
  if (opts.priority !== undefined) priority = opts.priority === 'null' ? null : opts.priority;
  requireEnum(data, 'priority', priority);

  const deps = opts.deps !== undefined ? csv(opts.deps) : [];
  for (const d of deps) findTask(data, d);

  let summary = opts.summary?.trim() ?? '';
  if (summary && !summary.startsWith(SUMMARY_PREFIX)) summary = `${SUMMARY_PREFIX} ${summary}`;

  const task = {
    id: nextId(data, parent?.id),
    status: 'todo',
    priority,
    category,
    title,
    summary,
    where: '',
    parent: parent?.id ?? null,
    deps,
    doc: parent?.doc ?? data.meta.context_doc ?? '',
    done_at: null,
    note: '',
  };

  // 하위 작업은 부모 묶음 바로 뒤에 넣어 파일 순서를 유지한다.
  let at = data.tasks.length;
  if (parent) {
    at = data.tasks.findLastIndex((t) => t.id === parent.id || t.parent === parent.id) + 1;
  }
  data.tasks.splice(at, 0, task);
  save(data);
  console.log(`추가: ${task.id} | ${task.status} | ${task.priority ?? '-'} | ${task.category} | ${task.title}`);
}

function cmdSet(data, id, status, opts) {
  if (!id || !status) fail('사용법: set <id> <status> [--note "..."]');
  const t = findTask(data, id);
  requireEnum(data, 'status', status);
  const before = t.status;
  t.status = status;
  t.done_at = CLOSED.has(status) ? today() : null;
  if (opts.note !== undefined) t.note = opts.note;
  save(data);
  console.log(`${t.id}: ${before} -> ${status}${t.done_at ? ` (done_at ${t.done_at})` : ''}`);
}

// 기존 작업의 내용 필드를 고친다. id·parent·status·done_at은 바꾸지 않는다(status는 set).
function cmdEdit(data, id, opts) {
  const t = findTask(data, id);
  const changed = [];
  const put = (field, value) => {
    if (JSON.stringify(t[field]) === JSON.stringify(value)) return;
    t[field] = value;
    changed.push(field);
  };

  if (opts.title !== undefined) {
    if (!opts.title.trim()) fail('--title은 비울 수 없습니다');
    put('title', opts.title.trim());
  }
  if (opts.summary !== undefined) {
    let summary = opts.summary.trim();
    if (summary && !summary.startsWith(SUMMARY_PREFIX)) summary = `${SUMMARY_PREFIX} ${summary}`;
    put('summary', summary);
  }
  if (opts.where !== undefined) put('where', opts.where.trim());
  if (opts.doc !== undefined) put('doc', opts.doc.trim());
  if (opts.note !== undefined) put('note', opts.note);
  if (opts.category !== undefined) {
    requireEnum(data, 'category', opts.category);
    put('category', opts.category);
  }
  if (opts.priority !== undefined) {
    const priority = opts.priority === 'null' ? null : opts.priority;
    requireEnum(data, 'priority', priority);
    put('priority', priority);
  }
  if (opts.deps !== undefined) {
    const deps = csv(opts.deps);
    for (const d of deps) findTask(data, d);
    put('deps', deps);
  }

  if (Object.keys(opts).length === 0) fail('edit에는 바꿀 필드가 하나 이상 필요합니다');
  if (changed.length === 0) {
    console.log(`${t.id}: 변경 없음`);
    return;
  }
  const { errors } = collectProblems(data);
  if (errors.length) fail(`저장하지 않았습니다: ${errors.join('; ')}`);
  save(data);
  console.log(`${t.id}: 수정 ${changed.join(', ')}`);
}

function cmdCheck(data) {
  const { errors, warnings } = collectProblems(data);
  for (const w of warnings) console.log(`경고: ${w}`);
  for (const e of errors) console.log(`오류: ${e}`);
  if (errors.length) {
    console.log(`check 실패: 오류 ${errors.length}건`);
    process.exitCode = 1;
  } else {
    console.log(`check 통과: 작업 ${data.tasks.length}건${warnings.length ? `, 경고 ${warnings.length}건` : ''}`);
  }
}

// ---------------------------------------------------------------- 진입점

const COMMANDS = ['count', 'list', 'get', 'add', 'set', 'edit', 'check'];
const ALLOWED = {
  count: [],
  list: ['status', 'priority', 'category', 'parent', 'limit', 'offset'],
  get: [],
  add: ['title', 'category', 'priority', 'parent', 'deps', 'summary'],
  set: ['note'],
  edit: ['title', 'summary', 'where', 'doc', 'deps', 'priority', 'category', 'note'],
  check: [],
};
const POSITIONALS = { count: 0, list: 0, get: 1, add: 0, set: 2, edit: 1, check: 0 };

function main() {
  let parsed;
  try {
    parsed = parseArgs({
      allowPositionals: true,
      options: Object.fromEntries(
        ['status', 'priority', 'category', 'parent', 'limit', 'offset', 'title', 'deps', 'summary', 'note', 'where', 'doc']
          .map((k) => [k, { type: 'string' }])),
    });
  } catch (e) {
    fail(e.message);
  }
  const { values, positionals } = parsed;
  const cmd = COMMANDS.includes(positionals[0]) ? positionals.shift() : 'list';

  if (positionals.length !== POSITIONALS[cmd]) {
    fail(cmd === 'list' && positionals.length
      ? `알 수 없는 명령: ${positionals[0]} (명령: ${COMMANDS.join(', ')})`
      : `${cmd}의 인자 개수가 맞지 않습니다`);
  }
  for (const k of Object.keys(values)) {
    if (!ALLOWED[cmd].includes(k)) fail(`${cmd}에서는 --${k}을(를) 쓸 수 없습니다`);
  }

  const data = load();
  if (cmd === 'check') return cmdCheck(data);

  // check 외의 명령은 구조가 최소한 읽을 수 있는 상태여야 한다.
  if (!data.meta || !data.enums || !Array.isArray(data.tasks)) fail('backlog 구조가 깨져 있습니다. check를 실행하세요');

  switch (cmd) {
    case 'count': return cmdCount(data);
    case 'list': return cmdList(data, values);
    case 'get': return cmdGet(data, positionals[0]);
    case 'add': return cmdAdd(data, values);
    case 'set': return cmdSet(data, positionals[0], positionals[1], values);
    case 'edit': return cmdEdit(data, positionals[0], values);
  }
}

try {
  main();
} catch (e) {
  if (!(e instanceof UsageError)) throw e;
  console.error(`오류: ${e.message}`);
  process.exitCode = 2;
}
