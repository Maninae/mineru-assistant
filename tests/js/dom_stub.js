// A minimal DOM for running the chat scripts under node: elements, classList, '.class' selectors,
// event listeners, and isConnected relative to document.body. Only what the chat media scripts use.
'use strict';

class StubElement {
  constructor(tagName, root) {
    this.tagName = String(tagName).toUpperCase();
    this.root = root;
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.handlers = {};
    this.dataset = {};
    this.style = { setProperty() {}, removeProperty() {} };
    this.classes = new Set();
    this.hidden = false;
    this.disabled = false;
    this.textContent = '';
    this.paused = true;
    this.currentTime = 0;
    this.duration = NaN;
    const self = this;
    this.classList = {
      add(...names) { names.forEach((name) => self.classes.add(name)); },
      remove(...names) { names.forEach((name) => self.classes.delete(name)); },
      contains(name) { return self.classes.has(name); },
      toggle(name, force) {
        const on = force === undefined ? !self.classes.has(name) : !!force;
        if (on) self.classes.add(name); else self.classes.delete(name);
        return on;
      },
    };
  }
  get className() { return Array.from(this.classes).join(' '); }
  set className(value) { this.classes = new Set(String(value).split(/\s+/).filter(Boolean)); }
  get firstChild() { return this.children[0] || null; }
  get isConnected() {
    for (let node = this; node; node = node.parentNode) if (node === this.root.body) return true;
    return false;
  }
  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  removeChild(child) {
    const index = this.children.indexOf(child);
    if (index !== -1) this.children.splice(index, 1);
    child.parentNode = null;
    this.root.notifyRemoved(child);
    return child;
  }
  replaceChild(next, old) {
    const index = this.children.indexOf(old);
    this.appendChild(next);
    this.children.pop();
    this.children.splice(index, 1, next);
    old.parentNode = null;
    return old;
  }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  insertBefore(child, before) {
    if (!before) return this.appendChild(child);
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.children.splice(this.children.indexOf(before), 0, child);
    return child;
  }
  replaceChildren(...nodes) {
    this.children.slice().forEach((child) => this.removeChild(child));
    nodes.forEach((node) => this.appendChild(node));
  }
  setAttribute(name, value) {
    if (name === 'class') this.className = value; else this.attributes[name] = String(value);
  }
  getAttribute(name) {
    if (name in this.attributes) return this.attributes[name];
    return name === 'src' ? this.src || null : null;
  }
  addEventListener(name, handler) { (this.handlers[name] = this.handlers[name] || []).push(handler); }
  removeEventListener(name, handler) { this.handlers[name] = (this.handlers[name] || []).filter((h) => h !== handler); }
  dispatch(name, event) {
    const payload = Object.assign({ type: name, target: this, preventDefault() {} }, event || {});
    (this.handlers[name] || []).slice().forEach((handler) => handler(payload));
  }
  click() { this.dispatch('click'); }
  focus() {}
  load() {}
  pause() { this.paused = true; }
  play() { this.paused = false; return Promise.resolve(); }
  closest() { return null; }
  contains(other) {
    for (let node = other; node; node = node.parentNode) if (node === this) return true;
    return false;
  }
  descendants() { return this.children.flatMap((child) => [child].concat(child.descendants())); }
  querySelectorAll(selector) {
    const name = selector.replace(/^\./, '');
    return this.descendants().filter((node) => node.classes.has(name));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
}

// Installs window/document globals; returns {document, dispatchDocument(name, event)}.
function installDom() {
  const listeners = {};
  const mutationCallbacks = [];
  const documentStub = {
    hidden: false,
    visibilityState: 'visible',
    addEventListener(name, fn) { (listeners[name] = listeners[name] || []).push(fn); },
    removeEventListener(name, fn) { listeners[name] = (listeners[name] || []).filter((h) => h !== fn); },
    getElementById() { return null; },
    createElement(tag) { return new StubElement(tag, documentStub); },
    createElementNS(_, tag) { return new StubElement(tag, documentStub); },
    createTextNode(text) { const node = new StubElement('#text', documentStub); node.textContent = text; return node; },
    notifyRemoved(node) {
      mutationCallbacks.forEach((callback) => callback([{ removedNodes: [node] }]));
    },
  };
  documentStub.body = new StubElement('body', documentStub);
  documentStub.documentElement = documentStub.body;
  global.window = global;
  global.document = documentStub;
  global.addEventListener = function () {};
  global.MutationObserver = class {
    constructor(callback) { mutationCallbacks.push(callback); }
    observe() {}
  };
  return {
    document: documentStub,
    dispatchDocument(name, event) {
      (listeners[name] || []).slice().forEach((fn) => fn(Object.assign({ type: name, preventDefault() {} }, event || {})));
    },
  };
}

module.exports = { installDom, StubElement };
