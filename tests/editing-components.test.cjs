const {test} = require('node:test');
const assert = require('node:assert/strict');
const React = require('react');
const {renderToStaticMarkup} = require('react-dom/server');
const {camera, contains, envelope, fit, intersection, project, regions, wrapCaption} =
  require('../out/p5-components/editing/geometry.js');
const {Annotation, CaptionBand} = require('../out/p5-components/editing/Tutorial.js');

const target = {x: .15, y: .2, w: .2, h: .15};
const zoom = {id: 'focus', type: 'zoom', frames: [10, 31], ease_frames: 10, scale: 1.5, target, layer: 1};

test('zoom enters and exits at the baseline and reaches the signed scale at midpoint', () => {
  const viewport = {x: 0, y: 0, w: 400, h: 300};
  const base = fit([160, 90], viewport);
  assert.deepEqual(camera(base, viewport, zoom, 10), base);
  assert.deepEqual(camera(base, viewport, zoom, 30), base);
  assert.deepEqual(camera(base, viewport, zoom, 31), base);
  assert.equal(camera(base, viewport, zoom, 20).w, 600);
  assert.equal(envelope(zoom, 15), .5);
  assert.equal(envelope(zoom, 25), .5);
  assert.deepEqual(intersection(project(target, camera(base, viewport, zoom, 20)), viewport),
    project(target, camera(base, viewport, zoom, 20)));
});

test('the annotation uses projected letterbox coordinates and half-open timing', () => {
  const viewport = {x: 0, y: 0, w: 400, h: 300};
  const base = fit([160, 90], viewport);
  assert.deepEqual(base, {x: 0, y: 37.5, w: 400, h: 225});
  const box = project(target, base);
  assert.deepEqual(box, {x: 60, y: 82.5, w: 80, h: 33.75});
  const effect = {...zoom, type: 'highlight'};
  assert.equal(contains(effect.frames, 31), false);
  assert.equal(envelope(effect, 10), 0);
  const markup = renderToStaticMarkup(React.createElement(Annotation, {effect, box, viewport, frame: 20, accent: '#00FFFF'}));
  assert.match(markup, /left:60px;top:82.5px;width:80px;height:33.75px/);
  assert.match(markup, /opacity:1/);
});

test('Unicode captions preserve graphemes and reserve a region outside annotations', () => {
  const text = 'A 👩🏽‍💻 សួស្តី ពិភពលោក e\u0301 漢字';
  const lines = wrapCaption(text, 4);
  assert.ok(lines.some(line => line.includes('👩🏽‍💻')));
  assert.ok(lines.some(line => line.includes('e\u0301')));
  assert.equal(lines.join('').replace(/\s/gu, ''), text.replace(/\s/gu, ''));
  const caption = {id: 'sample', frames: [4, 8], text};
  const boxes = regions({width: 320, height: 240, fixture: false, captions: {position: 'top', band: .23, segments: [caption]}});
  assert.equal(intersection(boxes.safety, boxes.caption), null);
  assert.equal(contains(caption.frames, 7), true);
  assert.equal(contains(caption.frames, 8), false);
  const markup = renderToStaticMarkup(React.createElement(CaptionBand, {
    caption, language: 'km', box: boxes.caption, brand: {background: '#121826', foreground: '#FFFFFF'},
  }));
  assert.match(markup, /lang="km"/);
  assert.match(markup, /👩🏽‍💻/u);
});
