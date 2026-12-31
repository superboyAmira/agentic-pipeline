"""Self-contained UI served by the installed zip and the development CLI."""

HTML = """<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agentic Pipeline | Аналитика</title>
<link rel="stylesheet" href="/app.css"><script src="/app.js" defer></script>
<header><strong>Agentic Pipeline</strong><span id="live" role="status">Загрузка…</span></header>
<main>
<div id="toolbar"><h1>Аналитика</h1><select aria-label="Проект" id="project"></select></div>
<p id="warning" role="alert"></p>
<div id="metrics"></div>
<section><h2>Модели</h2><div id="models"></div></section>
<section><h2>История задач</h2><div id="tasks"></div></section>
<footer>Токены = вход + выход. Доля замеров учитывает родительские и дочерние запуски.
Знак ≥ означает неполные данные. Стоимость по тарифам показана отдельно от записанной.</footer>
</main></html>"""

CSS = """
:root{color-scheme:light dark;--bg:#f4f6f8;--card:white;--ink:#172939;--muted:#526779;
 --edge:#dbe3eb;--accent:#00735e;--soft:#e3f4ee;--warn:#9b4c05}
@media(prefers-color-scheme:dark){:root{--bg:#10161e;--card:#19232e;--ink:#eef5fb;
 --muted:#a3b6c7;--edge:#30404e;--accent:#60debf;--soft:#173934;--warn:#ffbe71}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
 font:14px/1.5 -apple-system,BlinkMacSystemFont,system-ui,sans-serif;font-variant-numeric:tabular-nums}
header,main{width:min(1140px,94%);margin:auto}
header,#toolbar,summary{display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap}
header{padding:20px 0;border-bottom:1px solid var(--edge)}strong{font-size:16px}
#live{color:var(--accent);font-size:13px}#warning{color:var(--warn)}#warning:empty{display:none}
#toolbar{margin:26px 0 18px}h1,h2{margin:0;letter-spacing:-.03em}h1{font-size:30px}
h2{padding:18px 20px;font-size:18px}select{max-width:100%;font:inherit;color:inherit;padding:9px 12px}
section,article,select{background:var(--card);border:1px solid var(--edge);border-radius:13px}
section{margin:20px 0;overflow:hidden}#metrics{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
article{padding:16px 18px;color:var(--muted);font-size:13px;min-width:0;overflow-wrap:anywhere}
article b{display:block;color:var(--ink);font-size:clamp(18px,2vw,26px);letter-spacing:-.025em;margin:4px 0}
.scroll{overflow:auto}table{width:100%;border-collapse:collapse;white-space:nowrap;text-align:right}
th,td{padding:12px 20px;border-top:1px solid var(--edge)}th{background:var(--bg);font-weight:500}
th:first-child,td:first-child{text-align:left}th,small,footer,.note{font-size:13px;color:var(--muted)}
small{display:block;margin-top:4px;overflow-wrap:anywhere}.note{margin:12px 20px 16px}
summary{cursor:pointer;padding:16px 20px;border-top:1px solid var(--edge);list-style:none}
summary::-webkit-details-marker{display:none}summary:before{content:'›';font-size:20px;color:var(--muted)}
details[open]>summary:before{transform:rotate(90deg)}summary:hover,details[open]{background:var(--bg)}
summary div{flex:1;min-width:160px;overflow-wrap:anywhere}summary b{font-weight:550}
.tag{color:var(--accent);background:var(--soft);padding:4px 10px;border-radius:8px;font-size:12px}
progress{display:block;width:100%;height:5px;accent-color:var(--accent)}footer{padding:0 0 35px}
@media(max-width:760px){#metrics{grid-template-columns:1fr 1fr;gap:8px}article{padding:12px}
 th,td,summary{padding:12px}summary .tag{margin-left:auto}h1{font-size:25px}}
"""

JS = r"""
'use strict';
const byId = id => document.getElementById(id);
const project = byId('project');
const states = {running:'В работе', completed:'Завершено', paused:'На паузе', failed:'Ошибка',
  stopped:'Остановлено', cancelled:'Отменено', abandoned:'Закрыто', pending:'В очереди'};
const state = s => states[s] || s || 'Нет данных';
const fmt = n => n.toLocaleString('ru-RU', {maximumFractionDigits:6});
const tokens = r => r.input == null || r.output == null ? null : r.input + r.output;
const measured = rows => rows.filter(r => tokens(r) != null).length;
function total(rows, get) {
  const values = rows.map(get).filter(Number.isFinite);
  if (!values.length) return 'Нет данных';
  return (values.length < rows.length ? '≥ ' : '') + fmt(values.reduce((a,b) => a+b, 0));
}
function el(tag, ...children) {
  const node = document.createElement(tag);
  node.append(...children);
  return node;
}
function note(text) {
  const p = el('p', text);
  p.className = 'note';
  return p;
}
function table(cols, rows) {
  const line = (tag, cells) => el('tr', ...cells.map(v => el(tag, v)));
  const div = el('div', el('table', el('thead',line('th',cols)), el('tbody',...rows.map(r=>line('td',r)))));
  div.className = 'scroll';
  return div;
}
function models(runs) {
  const groups = new Map();
  for (const r of runs) {
    const name = r.model || 'Не подтверждена';
    if (!groups.has(name)) groups.set(name, []);
    groups.get(name).push(r);
  }
  const rows = [...groups].sort((a,b)=>b[1].length-a[1].length).map(([name, list]) => {
    const bar = el('progress');
    bar.max = runs.length;
    bar.value = list.length;
    return [el('div',name,bar), list.length, measured(list)+' / '+list.length,
      total(list,r=>r.input),total(list,r=>r.output),total(list,tokens),
      total(list,r=>r.cost),total(list,r=>r.estimate)];
  });
  return table(['Модель','Запуски','Замеры','Вход','Выход','Токены','Стоимость','Оценка, USD'], rows);
}
function detail(t, opened) {
  const label = el('span',t.stalled ? 'Истёк срок владения' : state(t.status));
  label.className = 'tag';
  const time = new Date(t.updated*1000).toLocaleString('ru-RU');
  const title = el('div',el('b',t.title || t.id),el('small',[t.project,t.source,t.id,time].join(' · ')));
  const box = el('details',el('summary',title,label));
  box.dataset.key = JSON.stringify([t.source,t.id]);
  box.open = opened.has(box.dataset.key);
  const stages = t.steps.map(([s,status]) => s+' ('+state(status)+')').join(' → ');
  box.append(note('Этапы: '+(stages || 'нет данных')),
    note('Пик исполнителей: '+(t.writers ?? '?')+' · Пик ревьюеров: '+(t.reviewers ?? '?')+
      ' · Открытых замечаний: '+t.blockers+' · Токены: '+total(t.runs,tokens)));
  if (t.runs.length) box.append(table(['Роль','Модель','Статус','Время, с','Токены','Стоимость','Оценка, USD'],
    t.runs.map(r=>[r.role,r.model || (r.requested ? 'Запрошена '+r.requested : '?'),
      r.role==='parent' ? 'Родитель' : state(r.status), r.seconds==null ? '?' : fmt(Math.round(r.seconds)),
      total([r],tokens),total([r],x=>x.cost),total([r],x=>x.estimate)])));
  return box;
}
let data;
function render() {
  const tasks = data.tasks.filter(t=>!project.value || t.project===project.value);
  const runs = tasks.flatMap(t=>t.runs);
  const children = tasks.flatMap(t=>t.runs.filter(r=>r.role!=='parent'));
  const active = tasks.filter(t=>!t.stalled && t.status==='running')
    .flatMap(t=>t.runs.filter(r=>r.status==='running'));
  const card = (name,value,desc) => el('article',name,el('b',value),desc);
  byId('metrics').replaceChildren(
    card('Задачи',tasks.length,'Завершено: '+tasks.filter(t=>t.status==='completed').length),
    card('Агенты в работе',active.length,'Всего запусков агентов: '+children.length),
    card('Токены',total(runs,tokens),'Замеры: '+measured(runs)+' из '+runs.length),
    card('Стоимость',total(runs,r=>r.cost),'Оценка, USD: '+total(runs,r=>r.estimate)));
  byId('models').replaceChildren(runs.length ? models(runs) : note('Пока нет запусков.'));
  const opened = new Set([...document.querySelectorAll('details[open]')].map(n=>n.dataset.key));
  byId('tasks').replaceChildren(...(tasks.length ? tasks.map(t=>detail(t,opened)) : [note('Пока нет задач.')]));
}
project.onchange = render;
let previous;
async function refresh() {
  try {
    const res = await fetch('/api',{headers:{'X-Pipeline':'dashboard'}});
    if (!res.ok) throw Error();
    const body = await res.text();
    if (body !== previous) {
      data = JSON.parse(body);
      const selected = project.value;
      const names = [...new Set(data.tasks.map(t=>t.project).filter(Boolean))].sort();
      project.replaceChildren(new Option('Все проекты',''),...names.map(n=>new Option(n,n)));
      if (names.includes(selected)) project.value = selected;
      render();
      previous = body;
    }
    byId('warning').textContent = data.unavailable.length ? 'Недоступны реестры: '+data.unavailable.join(', ') : '';
    byId('live').textContent = data.profile+' · Обновлено '+new Date().toLocaleTimeString('ru-RU')+' · каждые 5 с';
  } catch {
    byId('warning').textContent = 'Нет свежих данных. Повторная попытка через 5 секунд.';
  } finally {
    setTimeout(refresh,5000);
  }
}
refresh();
"""
ASSETS = {"/": ("text/html", HTML), "/app.js": ("text/javascript", JS), "/app.css": ("text/css", CSS)}
