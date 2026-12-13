#!/usr/bin/env node
/* The parts of Asymille's page that hold logic and no DOM, run for a job.
 *
 *     node page.js ASYMILLE_HOME < request.json > answer.json
 *
 * Two requests, both answered on stdout as JSON:
 *
 *   {"do": "read", "text": …, "name": …}
 *       a file of numbers, read by the page's own importer (headings, units,
 *       decimal commas, separators): {"columns": [{title, unit, values}], "rows", "how"}
 *
 *   {"do": "figure", "name", "x": {...}, "y": {...}, "yerr": {...}|null, "fit": {...}|null,
 *    "options": {...}, "preset": {...}|null}
 *       a figure laid out by the page's own plot.js: {"figure": the list of things
 *       to draw (what asymille/figures.py renders), "svg", "drawn": what is on it}
 *
 * Nothing of the page is copied here: importer.js, plot.js and model.js are loaded
 * from ASYMILLE_HOME as they are, the way tools/check_page.js loads them. So a
 * figure made by a job is the figure the page would show for the same graph.
 *
 * ONE COPY, KNOWN: `formatOf` below is the body of `applyJournal`, which lives in
 * page/js/inspect.js (a panel: it needs a browser). It should move to plot.js;
 * until it does, a preset is turned into a format here and handed to
 * plot.applyFormat, which is the page's own.
 */
'use strict';
const fs = require('fs'), path = require('path');

const home = process.argv[2];
if (!home) { process.stderr.write('usage: node page.js ASYMILLE_HOME < request.json\n'); process.exit(2); }
global.window = {};
for (const f of ['util', 'expr', 'importer', 'plot', 'model']) require(path.join(home, 'page/js', f + '.js'));
const A = window.ASY, M = A.model, P = A.plot;

const request = JSON.parse(fs.readFileSync(0, 'utf8'));
const answer = (value) => { process.stdout.write(JSON.stringify(value)); };

/* What a journal's preset sets of a figure (asymille/journals.py → a format of plot.js). */
function formatOf(preset) {
  return {
    width: preset.width, height: preset.height, font: preset.font, journal: preset.id,
    size: { label: preset.label_size, tick: preset.tick_size, legend: preset.tick_size, title: preset.label_size, tag: preset.label_size + 1 },
    stroke: { axis: preset.stroke, line: preset.line, grid: Math.max(0.25, preset.stroke * 0.7), error: preset.stroke },
    tick: { len: Math.max(2, preset.tick_size * 0.4) },
  };
}

const finite = (v) => typeof v === 'number' && isFinite(v);
function span(values) {
  const seen = (values || []).filter(finite);
  return seen.length ? [seen.reduce((a, b) => Math.min(a, b)), seen.reduce((a, b) => Math.max(a, b))] : null;
}

function figure(req) {
  const o = req.options || {};
  A.fnLabel = (c) => (req.labels && req.labels[c.fn]) || c.fn;
  M.blank(req.name || 'job');
  // x, y and the errors of y, in the order the page reads them: an X, its Y on the right, the error after it
  const columns = [Object.assign({}, req.x, { role: 'x' }), Object.assign({}, req.y, { role: 'y' })];
  if (req.yerr) columns.push(Object.assign({}, req.yerr, { role: 'yerr' }));
  const sheet = M.sheetFrom(req.name || 'data', columns, '');
  const xcol = sheet.columns[0], ycol = sheet.columns[1];
  const graph = M.plot(sheet, [ycol], o.style || null), fig = graph.figure, panel = fig.panels[0];
  if (req.fit) {
    const f = M.addFit(sheet, xcol, ycol);
    f.model = req.fit.model; f.limits = req.fit.limits || null; f.result = req.fit.result;
    M.showFit(f, graph, { band: !!o.band, components: !!o.components });
  }
  if (req.preset) {
    P.applyFormat(fig, formatOf(req.preset));
    const size = Math.max(1.5, req.preset.tick_size * 0.4);
    panel.series.forEach((r) => { if (r.type !== 'band') r.size = size; });
  }
  if (finite(o.width)) fig.width = o.width;
  if (finite(o.height)) fig.height = o.height;
  if (typeof o.x_label === 'string') panel.x.label = o.x_label;
  if (typeof o.y_label === 'string') panel.y.label = o.y_label;
  if (typeof o.title === 'string') panel.title = o.title;
  if (o.log_x) panel.x.scale = 'log';
  if (o.log_y) panel.y.scale = 'log';
  if (o.legend === false) panel.legend.show = false;
  ['x', 'y'].forEach((k) => { const r = o[k + '_range']; if (Array.isArray(r)) { if (finite(r[0])) panel[k].min = r[0]; if (finite(r[1])) panel[k].max = r[1]; } });

  const list = P.layout(fig, M.seriesData);
  const drawn = panel.series.map((r) => {
    const d = M.seriesData(r, panel) || {};
    return { kind: r.kind, part: r.part || null, draws: r.type, label: d.label || r.label || '', points: (d.x || []).length, x: span(d.x), y: span(d.y),
      shown: r.show !== false, color: r.color };
  });
  return {
    figure: P.sendable(list), svg: P.svg(list),
    drawn: { width_mm: fig.width, height_mm: fig.height, font: fig.font, journal: fig.journal,
      type_pt: { label: fig.size.label, tick: fig.size.tick }, x: { label: panel.x.label, scale: panel.x.scale }, y: { label: panel.y.label, scale: panel.y.scale },
      title: panel.title, curves: drawn },
  };
}

try {
  if (request.do === 'read') {
    const read = A.importer.read(String(request.text), String(request.name || 'data.txt'));
    answer({ rows: read.rows, how: read.how, columns: read.columns.map((c) => ({ title: c.title || '', unit: c.unit || '', values: c.values })) });
  } else if (request.do === 'figure') answer(figure(request));
  else throw new Error('unknown request: ' + request.do);
} catch (e) {
  answer({ error: String((e && e.message) || e) });
}
