'use strict';
// One icon set for the web UI: 18x18, stroke 1.5, round caps, currentColor (follows text
// colour, so it works in light and dark themes). Agents, scheduled work and rules are the
// user's own drawings; the others are drawn in the same style. Built as DOM nodes.
(() => {
  const NS = 'http://www.w3.org/2000/svg';
  const P = d => ['path', {d}], C = (cx, cy, r, fill) => ['circle', fill ? {cx, cy, r, fill: 'currentColor', stroke: 'none'} : {cx, cy, r}];
  const R = (x, y, width, height, rx) => ['rect', {x, y, width, height, rx}];
  const SET = {
    agents: [R(3.5, 5.5, 11, 10, 2), P('M9 5.5V3M2 9v3m14-3v3m-8.5 0.5q1.5 1.5 3 0'), C(9, 2, 1), C(6.75, 9.5, .8, true), C(11.25, 9.5, .8, true)],
    inbox: [P('M2.75 10V5a2 2 0 0 1 2-2h8.5a2 2 0 0 1 2 2v5M6 1.75v2.5m6-2.5v2.5M3 6.5h12'), P('M2 10h3.5l1.25 2h4.5l1.25-2H16v4a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2z')],
    rules: [P('M10.5 2H5a1.5 1.5 0 0 0-1.5 1.5v11A1.5 1.5 0 0 0 5 16h8a1.5 1.5 0 0 0 1.5-1.5V6z'), P('M10.5 2v3a1 1 0 0 0 1 1h3M6.25 9.5 8 11.25l3-3M6.25 13.5h5.5')],
    memory: [P('M9 3.5c-1.2-1.3-3.6-1-4.3.7-1.6.2-2.4 2-1.6 3.3-1 1-.8 2.9.6 3.5 0 1.7 1.8 2.8 3.3 2.1.6.9 1.3 1.4 2 1.4'), P('M9 3.5c1.2-1.3 3.6-1 4.3.7 1.6.2 2.4 2 1.6 3.3 1 1 .8 2.9-.6 3.5 0 1.7-1.8 2.8-3.3 2.1-.6.9-1.3 1.4-2 1.4V3.5')],
    chat: [P('M3 4.5A1.5 1.5 0 0 1 4.5 3h9A1.5 1.5 0 0 1 15 4.5v6a1.5 1.5 0 0 1-1.5 1.5H8l-3.5 3v-3A1.5 1.5 0 0 1 3 10.5z'), P('M9 5.25v4.5M6.75 7.5h4.5')],
    refresh: [P('M15 9a6 6 0 1 1-1.76-4.24'), P('M15 2.5v3h-3')],
    signout: [P('M7 3H4.5A1.5 1.5 0 0 0 3 4.5v9A1.5 1.5 0 0 0 4.5 15H7'), P('M11.5 12l3-3-3-3M14.5 9H7')],
    send: [P('M15.5 2.5 7.75 10.25'), P('M15.5 2.5l-5 13-2.75-5.25L2.5 7.5z')],
    stop: [R(4.5, 4.5, 9, 9, 1.5)],
    play: [P('M5.5 3.5v11l9-5.5z')],
    clock: [C(9, 9, 6.5), P('M9 5.5V9l2.5 1.5')],
    folder: [P('M2.5 5A1.5 1.5 0 0 1 4 3.5h3l1.5 2H14A1.5 1.5 0 0 1 15.5 7v6a1.5 1.5 0 0 1-1.5 1.5H4A1.5 1.5 0 0 1 2.5 13z')],
    evidence: [P('M9 2 3.5 4v4.5c0 3.4 2.3 6 5.5 7.5 3.2-1.5 5.5-4.1 5.5-7.5V4z'), P('M6.5 9l1.75 1.75L11.5 7.5')],
    key: [C(6, 12, 3), P('M8.1 9.9 14.5 3.5M12.25 5.75l1.75 1.75')],
    model: [R(5, 5, 8, 8, 1.5), P('M7 2.5V5m4-2.5V5M7 13v2.5m4-2.5v2.5M2.5 7H5m-2.5 4H5m8-4h2.5M13 11h2.5')],
    code: [P('M6 6 3 9l3 3M12 6l3 3-3 3M10.25 4l-2.5 10')],
    menu: [P('M3 5h12M3 9h12M3 13h12')],
    plus: [P('M9 3.5v11M3.5 9h11')],
    settings: [P('M2.5 5h7m3 0h3M2.5 9h2m3 0h8M2.5 13h8m3 0h2'), C(11, 5, 1.5), C(6, 9, 1.5), C(12, 13, 1.5)],
    details: [C(9, 9, 6.5), P('M9 8.25v4'), C(9, 5.75, .8, true)],
    pencil: [P('M11.75 3.25 14.75 6.25 6.5 14.5H3.5v-3z'), P('M10.25 4.75l3 3')],
    trash: [P('M3 5h12M7.25 5V3.5h3.5V5M4.5 5l.75 9.5a1 1 0 0 0 1 .9h5.5a1 1 0 0 0 1-.9L13.5 5'), P('M7.5 8v4.5M10.5 8v4.5')]};
  function icon(name) {
    const svg = document.createElementNS(NS, 'svg');
    for (const [k, v] of Object.entries({viewBox: '0 0 18 18', width: 16, height: 16, fill: 'none', stroke: 'currentColor',
      'stroke-width': 1.5, 'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'aria-hidden': 'true', focusable: 'false', class: 'fx-icon'}))
      svg.setAttribute(k, v);
    for (const [tag, attrs] of SET[name] || []) {
      const el = document.createElementNS(NS, tag);
      for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
      svg.append(el);
    }
    return svg;
  }
  function add(el, name) {
    if (el && SET[name] && !el.querySelector(':scope > .fx-icon')) el.prepend(icon(name));
    return el;
  }
  window.FxIcons = {icon, add};
  const decorate = () => { for (const el of document.querySelectorAll('[data-icon]')) add(el, el.dataset.icon); };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', decorate); else decorate();
})();
