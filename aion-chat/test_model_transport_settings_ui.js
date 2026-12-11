const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, 'static', 'settings.html'), 'utf8').replace(/\r\n/g, '\n');
const renderSource = source.match(/function renderModelTransportModes\(\) \{[\s\S]*?\n\}\n\nfunction collectModelTransportModes/)[0]
  .replace(/\n\nfunction collectModelTransportModes$/, '');

const list = { innerHTML: '' };
const context = {
  modelTransportRows: [
    { key: 'Codex-Sol', transport_mode: 'safe_live', supports_safe_live: true },
    { key: '普通中转模型', transport_mode: 'legacy', supports_safe_live: false },
  ],
  $: id => id === 'modelTransportModeList' ? list : null,
  escHtml: value => String(value),
  escAttr: value => String(value),
};

vm.runInNewContext(`${renderSource}\nrenderModelTransportModes();`, context);

assert.match(list.innerHTML, /已统一启用/);
assert.doesNotMatch(list.innerHTML, /<button|<select|旧版保守模式/);
console.log('unified model transport UI passed');

const SECRET_BLOCK_START = '/* #21 secret inputs: start */';
const SECRET_BLOCK_END = '/* #21 secret inputs: end */';
const secretStart = source.indexOf(SECRET_BLOCK_START);
const secretEnd = source.indexOf(SECRET_BLOCK_END);
if (secretStart < 0 || secretEnd < 0) throw new Error('secret input block not found');
const secretSource = source.slice(secretStart, secretEnd + SECRET_BLOCK_END.length);
const normalizePresetsSource = source.match(/function normalizeImagePresetsForUi\(presets, uiState\) \{[\s\S]*?\n\}/)[0];

async function testSettingsLoadWithoutWaitingForModels() {
  const initSource = source.match(/\(async function init\(\) \{[\s\S]*?\n\}\)\(\);/)[0];
  const fields = new Map();
  const field = id => {
    if (!fields.has(id)) fields.set(id, { value: '', placeholder: '' });
    return fields.get(id);
  };
  const saved = { gemini_key_masked: 'save********-key', custom_model_routes: [{ id: 'saved-route' }],
    image_gen_api_presets: [], image_gen_provider: 'flowai', flowai_image_model: 'seedream_5_5' };
  const initContext = {
    $: field,
    api: (method, url) => url === '/api/settings'
      ? Promise.resolve(saved)
      : new Promise(() => {}), // Model discovery can remain pending indefinitely.
    normalizeRoutesForUi: routes => routes,
    normalizeImagePresetsForUi: () => [],
    updateSentinelRouteUi() {},
    updateAsrProviderUi() {},
    renderCustomRoutes() {},
    renderImageGenPresets() {},
    renderModelTransportModes() {},
    refreshPhoneScreenStatus() {},
    refreshFloatingChatStatus() {},
    refreshMediaCacheStatus() {},
  };
  const imageUi = source.match(/function updateImageGenProviderUi\(\) \{[\s\S]*?\n\}/)[0];
  vm.runInNewContext(secretSource + '\n' + normalizePresetsSource + '\n' + imageUi + '\n' + initSource, initContext);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(field('geminiKeyInput').value, '',
    'Saved keys must not be shown as input values');
  assert.ok(field('geminiKeyInput').placeholder.includes('save********-key'),
    'The saved mask should be shown as a placeholder hint');
  assert.deepEqual(initContext.customModelRoutes, saved.custom_model_routes);
  assert.equal(field('flowaiModelInput').value, 'seedream_5_5');
  assert.equal(field('flowaiCustomModelField').hidden, true);
  assert.equal(field('imageGenFlowConfig').hidden, false);
  assert.equal(field('imageGenApiConfig').hidden, true);
  saved.image_gen_provider = 'codex';
  vm.runInNewContext(secretSource + '\n' + normalizePresetsSource + '\n' + imageUi + '\n' + initSource, initContext);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(field('imageGenProviderInput').value, 'codex');
  assert.equal(field('imageGenCodexHint').hidden, false);
  assert.equal(field('imageGenFlowConfig').hidden, true);
  assert.equal(field('imageGenApiConfig').hidden, true);
  console.log('settings load independently of model discovery passed');
}

testSettingsLoadWithoutWaitingForModels().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
