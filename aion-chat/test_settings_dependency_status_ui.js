// VM-harness test for the settings-page dependency-group list (#93).
//
// The page is not a module, so this loads the same rendering slice the browser
// runs, stubs `$`/`document`, and asserts the HTML the page writes into
// #dependencyStatusList for installed and missing groups.

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs
  .readFileSync(path.join(__dirname, 'static', 'settings.html'), 'utf8')
  .replace(/\r\n/g, '\n');

const sliceStart = source.indexOf('function escHtml(value) {');
const sliceEnd = source.indexOf('/* #40 integration status + secret source rendering: end */');
if (sliceStart < 0 || sliceEnd < 0 || sliceEnd <= sliceStart) {
  throw new Error('settings page rendering slice markers not found');
}
const pageSource = source.slice(sliceStart, sliceEnd);

function escapeHtml(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

const dependencyList = { innerHTML: '' };

const context = {
  document: {
    createElement: () => {
      let text = '';
      return {
        set textContent(value) {
          text = value == null ? '' : String(value);
        },
        get textContent() {
          return text;
        },
        get innerHTML() {
          return escapeHtml(text);
        },
      };
    },
  },
  $: (id) => (id === 'dependencyStatusList' ? dependencyList : null),
};

vm.runInNewContext(pageSource, context);

function render(dependencies) {
  dependencyList.innerHTML = '';
  context.renderDependencyStatuses(dependencies);
  return dependencyList.innerHTML;
}

function testRendersInstalledAndMissingGroups() {
  const html = render({
    core: {
      display_name: '核心',
      installed: true,
      missing_modules: [],
      requirement_file: 'requirements.txt',
      install: 'python -m pip install -r aion-chat/requirements.txt',
      reason: '',
    },
    music: {
      display_name: '音乐',
      installed: false,
      missing_modules: ['pyncm'],
      requirement_file: 'requirements-optional/music.txt',
      install: 'python -m pip install -r aion-chat/requirements-optional/music.txt',
      reason: '缺少依赖组：音乐（pyncm）',
    },
  });

  assert.ok(
    html.includes('data-dependency-group="core"'),
    'core group row must render'
  );
  assert.ok(html.includes('核心'), 'installed group must show its display name');
  assert.ok(html.includes('已安装'), 'installed group must show the installed state');
  assert.ok(
    !html.includes('安装：python -m pip install -r aion-chat/requirements.txt'),
    'installed group must not ask for an install'
  );

  assert.ok(
    html.includes('data-dependency-group="music"'),
    'missing group row must render'
  );
  assert.ok(html.includes('音乐'), 'missing group must show its display name');
  assert.ok(html.includes('未安装'), 'missing group must show the missing state');
  assert.ok(
    html.includes('缺少依赖组：音乐（pyncm）'),
    'missing group must show the shared reason text'
  );
  assert.ok(
    html.includes(
      '安装：python -m pip install -r aion-chat/requirements-optional/music.txt'
    ),
    'missing group must show the install command'
  );
  assert.ok(!html.includes('[object Object]'), 'rows must not stringify objects');

  console.log('dependency status rendering: passed');
}

function testEmptyPayloadShowsHint() {
  const html = render({});
  assert.ok(html.includes('暂无依赖组状态'), 'empty payload must show a hint');

  console.log('dependency status empty hint: passed');
}

function testMarkupAndInitCallExist() {
  assert.ok(
    source.includes('id="dependencyStatusList"'),
    'settings page must contain the dependency-group list container'
  );
  assert.ok(
    source.includes('renderDependencyStatuses(s.dependencies || {})'),
    'settings init must render the dependencies field'
  );

  console.log('dependency status markup wiring: passed');
}

testRendersInstalledAndMissingGroups();
testEmptyPayloadShowsHint();
testMarkupAndInitCallExist();
