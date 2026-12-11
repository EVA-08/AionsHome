// Focused VM-harness tests for the settings page secret handling (#21).
//
// The page is not a module, so these tests load the same script slice the
// browser runs, stub `$`/`api`, and assert the observable payload the page
// sends to PUT /api/settings. Expected masks are restated independently from
// the spec (first 4 + stars + last 4, short values -> ****).

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs
  .readFileSync(path.join(__dirname, 'static', 'settings.html'), 'utf8')
  .replace(/\r\n/g, '\n');

const sliceStart = source.indexOf('var customModelRoutes = [];');
const sliceEnd = source.indexOf('function enablePhoneScreenSupervision(');
if (sliceStart < 0 || sliceEnd < 0 || sliceEnd <= sliceStart) {
  throw new Error('settings page script slice markers not found');
}
const pageSource = source.slice(sliceStart, sliceEnd);

function mask(value) {
  if (!value) return '';
  // Backend rule after #20 follow-up: 8 characters or fewer -> fixed mask.
  if (value.length <= 8) return '****';
  return value.slice(0, 4) + '*'.repeat(value.length - 8) + value.slice(-4);
}

const SECRETS = {
  gemini_key: 'GEMINI_SECRET_1234567890',
  gemini_free_key: 'GEMINI_FREE_SECRET_1234567890',
  siliconflow_key: 'SILICONFLOW_SECRET_1234567890',
  minimax_tts_key: 'MINIMAX_SECRET_1234567890',
  elevenlabs_tts_key: 'ELEVEN_SECRET_1234567890',
  tavily_api_key: 'TAVILY_SECRET_1234567890',
  netease_music_u: 'NETEASE_SECRET_1234567890',
  sentinel_api_key: 'SENTINEL_SECRET_1234567890',
  embedding_api_key: 'EMBEDDING_SECRET_1234567890',
  asr_api_key: 'ASR_SECRET_1234567890',
  luckin_mcp_token: 'LUCKIN_SECRET_1234567890',
};

const SECRET_INPUTS = {
  geminiKeyInput: 'gemini_key',
  geminiFreeKeyInput: 'gemini_free_key',
  sfKeyInput: 'siliconflow_key',
  minimaxTtsKeyInput: 'minimax_tts_key',
  elevenKey: 'elevenlabs_tts_key',
  tavilyApiKeyInput: 'tavily_api_key',
  neteaseMusicUInput: 'netease_music_u',
  sentinelApiKeyInput: 'sentinel_api_key',
  embeddingApiKeyInput: 'embedding_api_key',
  asrApiKeyInput: 'asr_api_key',
  luckinMcpTokenInput: 'luckin_mcp_token',
};

const IMAGE_SECRET = 'IMAGE_PRESET_SECRET_1234567890';
const ROUTE_SECRET = 'ROUTE_SECRET_1234567890';
const IMAGE_MASK = mask(IMAGE_SECRET);
const ROUTE_MASK = mask(ROUTE_SECRET);

function maskedSettings() {
  const settings = {
    asr_provider: 'openai',
    asr_base_url: 'https://asr.invalid/v1',
    asr_model: 'whisper-1',
    sentinel_route: 'original',
    sentinel_base_url: '',
    sentinel_model: '',
    embedding_base_url: '',
    embedding_model: '',
    image_gen_provider: 'existing',
    flowai_image_model: 'seedream_5_5',
    minimax_tts_model: 'speech-2.8-hd',
    minimax_aion_voice_id: '',
    minimax_connor_voice_id: '',
    elevenlabs_tts_model: 'eleven_v4',
    elevenlabs_aion_voice_id: '',
    elevenlabs_connor_voice_id: '',
    luckin_mcp_enabled: false,
    luckin_default_longitude: '',
    luckin_default_latitude: '',
    luckin_default_shop_keyword: '',
    image_gen_api_presets: [
      {
        id: 'img1',
        name: 'Img One',
        base_url: 'https://img-one.invalid/v1',
        api_key_masked: IMAGE_MASK,
        model: 'image-one',
      },
    ],
    image_gen_active_preset_id: 'img1',
    custom_model_routes: [
      {
        id: 'route1',
        name: 'Route One',
        base_url: 'https://route-one.invalid/v1',
        api_key_masked: ROUTE_MASK,
        models: [{ key: 'Route Model', model: 'route-model' }],
      },
    ],
    // A legacy raw top-level image key must never be consumed by the page.
    image_gen_api_key: 'LEGACY_RAW_IMAGE_KEY_SHOULD_NOT_LEAK',
  };
  for (const [field, value] of Object.entries(SECRETS)) {
    settings[field + '_masked'] = mask(value);
  }
  return settings;
}

function makePutResponse(payload) {
  const preset = (payload.image_gen_api_presets || [])[0];
  return {
    ok: true,
    image_gen_api_presets: preset
      ? [
          {
            id: preset.id,
            name: preset.name,
            base_url: preset.base_url,
            model: preset.model,
            // Backend hydrates omitted keys and returns the stored mask.
            api_key_masked:
              'api_key' in preset ? mask(preset.api_key) : IMAGE_MASK,
          },
        ]
      : [],
    image_gen_active_preset_id:
      payload.image_gen_active_preset_id || (preset ? preset.id : ''),
  };
}

async function loadUi(options = {}) {
  const fields = new Map();
  function field(id) {
    if (!fields.has(id)) {
      fields.set(id, {
        id,
        value: '',
        placeholder: '',
        checked: false,
        hidden: false,
        selectedIndex: 0,
        textContent: '',
        style: {},
        querySelectorAll: () => [],
        append() {},
        replaceChildren() {},
      });
    }
    return fields.get(id);
  }

  // Rendering needs real container elements; returning null makes the UI
  // render helpers a no-op, which is all these payload tests need.
  const nullIds = new Set([
    'customRoutesList',
    'imageGenPresetsList',
    'imageGenQuickSwitch',
  ]);

  const writes = [];
  const toasts = [];
  const settings = options.settings || maskedSettings();
  const putResponse = options.putResponse || makePutResponse;

  const context = {
    // escHtml() goes through a real element: mirror textContent -> escaped innerHTML.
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
            return text
              .replace(/&/g, '&amp;')
              .replace(/</g, '&lt;')
              .replace(/>/g, '&gt;')
              .replace(/"/g, '&quot;');
          },
          set innerHTML(value) {
            text = value == null ? '' : String(value);
          },
        };
      },
    },
    $: (id) => (nullIds.has(id) ? null : field(id)),
    api: async (method, url, payload) => {
      if (method === 'GET' && url === '/api/settings') return settings;
      if (method === 'PUT' && url === '/api/settings') {
        writes.push(payload);
        return putResponse(payload);
      }
      return {};
    },
    showToast: (message) => toasts.push(message),
    URL,
    refreshPhoneScreenStatus() {},
    refreshFloatingChatStatus() {},
    refreshMediaCacheStatus() {},
  };

  vm.runInNewContext(pageSource, context);
  // init() is an async IIFE; let its GET continuation run.
  await new Promise((resolve) => setImmediate(resolve));

  return { context, field, writes, toasts, settings };
}

async function testInitUsesMasksWithoutRawValues() {
  const ui = await loadUi();

  for (const [id, field] of Object.entries(SECRET_INPUTS)) {
    const input = ui.field(id);
    const raw = SECRETS[field];
    assert.equal(input.value, '', `${id} must start empty`);
    assert.ok(
      input.placeholder.includes(mask(raw)),
      `${id} placeholder must carry the server mask`
    );
    assert.ok(
      !input.placeholder.includes(raw),
      `${id} placeholder must not contain the raw secret`
    );
  }

  const preset = ui.context.imageGenPresets[0];
  assert.equal(preset.api_key, '', 'image preset must not hold a raw key');
  assert.equal(preset.api_key_masked, IMAGE_MASK);
  assert.equal(preset.keyTouched, false);

  const route = ui.context.customModelRoutes[0];
  assert.equal(route.api_key, '', 'custom route must not hold a raw key');
  assert.equal(route.api_key_masked, ROUTE_MASK);
  assert.equal(route.keyTouched, false);

  console.log('init uses masks without raw values: passed');
}

async function testLegacyImageKeyFallbackRemoved() {
  const settings = maskedSettings();
  settings.image_gen_api_presets = [];
  settings.image_gen_api_key = 'LEGACY_RAW_IMAGE_KEY_SHOULD_NOT_LEAK';
  const ui = await loadUi({ settings });

  assert.equal(
    ui.context.imageGenPresets.length,
    0,
    'the removed legacy top-level key must not synthesize a preset'
  );
  assert.ok(
    !JSON.stringify(ui.context.imageGenPresets).includes('LEGACY_RAW'),
    'raw legacy key must never reach page state'
  );

  console.log('legacy image key fallback removed: passed');
}

async function testUntouchedSaveOmitsEverySecret() {
  const ui = await loadUi();
  await ui.context.saveSettings();

  assert.equal(ui.writes.length, 1, 'exactly one PUT expected');
  const payload = ui.writes[0];

  for (const field of Object.values(SECRET_INPUTS)) {
    assert.ok(!(field in payload), `${field} must be omitted when untouched`);
  }
  assert.ok(
    !('api_key' in payload.image_gen_api_presets[0]),
    'untouched image preset must omit api_key'
  );
  assert.ok(
    !('api_key' in payload.custom_model_routes[0]),
    'untouched custom route must omit api_key'
  );

  // Post-save state must keep the mask so a second save does not treat the
  // preset/route as new.
  assert.equal(ui.context.imageGenPresets[0].api_key_masked, IMAGE_MASK);
  assert.equal(ui.context.imageGenPresets[0].keyTouched, false);
  assert.equal(ui.context.customModelRoutes[0].api_key_masked, ROUTE_MASK);
  assert.equal(ui.context.customModelRoutes[0].keyTouched, false);

  console.log('untouched save omits every secret: passed');
}

async function testDirtySaveWritesAndClears() {
  const ui = await loadUi();

  ui.context.secretDirty.geminiKeyInput = true;
  ui.field('geminiKeyInput').value = 'NEW_GEMINI_KEY_9876543210';
  ui.context.secretDirty.tavilyApiKeyInput = true;
  ui.field('tavilyApiKeyInput').value = '';

  // ASR validation requires address + key + model together.
  ui.field('asrBaseUrlInput').value = 'https://asr.invalid/v1';
  ui.field('asrModelInput').value = 'whisper-1';
  ui.context.secretDirty.asrApiKeyInput = true;
  ui.field('asrApiKeyInput').value = 'NEW_ASR_KEY_9876543210';

  await ui.context.saveSettings();
  const payload = ui.writes.at(-1);

  assert.equal(payload.gemini_key, 'NEW_GEMINI_KEY_9876543210');
  assert.equal(payload.tavily_api_key, '', 'dirty empty must clear the secret');
  assert.equal(payload.asr_api_key, 'NEW_ASR_KEY_9876543210');
  assert.ok(
    !('siliconflow_key' in payload),
    'other untouched secrets stay omitted'
  );

  console.log('dirty save writes and clears: passed');
}

async function testElevenSettingsObeysDirtyFlag() {
  const ui = await loadUi();

  let eleven = ui.context.elevenSettings();
  assert.ok(!('elevenlabs_tts_key' in eleven), 'untouched key must be omitted');
  assert.equal(eleven.elevenlabs_tts_model, 'eleven_v4');

  ui.context.secretDirty.elevenKey = true;
  ui.field('elevenKey').value = 'NEW_ELEVEN_KEY_9876543210';
  eleven = ui.context.elevenSettings();
  assert.equal(eleven.elevenlabs_tts_key, 'NEW_ELEVEN_KEY_9876543210');

  console.log('elevenSettings obeys dirty flag: passed');
}

async function testImagePresetKeyPayload() {
  const ui = await loadUi();

  let collected = ui.context.collectImageGenPresets();
  assert.ok(
    !('api_key' in collected.presets[0]),
    'untouched existing preset omits api_key'
  );

  ui.context.imageGenPresets[0].keyTouched = true;
  ui.context.imageGenPresets[0].api_key = '';
  assert.throws(
    () => ui.context.collectImageGenPresets(),
    /不能清空已保存的 API Key/,
    'clearing an existing preset key must be rejected client-side'
  );

  ui.context.imageGenPresets[0].api_key = 'UPDATED_IMAGE_KEY_9876543210';
  collected = ui.context.collectImageGenPresets();
  assert.equal(collected.presets[0].api_key, 'UPDATED_IMAGE_KEY_9876543210');

  const fresh = ui.context.newImageGenPreset();
  fresh.base_url = 'https://fresh.invalid/v1';
  fresh.model = 'fresh-model';
  ui.context.imageGenPresets.push(fresh);
  assert.throws(
    () => ui.context.collectImageGenPresets(),
    /需要填写 API Key/,
    'new preset without a key must be rejected client-side'
  );

  fresh.keyTouched = true;
  fresh.api_key = 'FRESH_IMAGE_KEY_9876543210';
  collected = ui.context.collectImageGenPresets();
  assert.equal(collected.presets[1].api_key, 'FRESH_IMAGE_KEY_9876543210');

  console.log('image preset key payload: passed');
}

async function testSaveRejectsPresetKeyClear() {
  const ui = await loadUi();
  ui.context.imageGenPresets[0].keyTouched = true;
  ui.context.imageGenPresets[0].api_key = '';

  await ui.context.saveSettings();

  assert.equal(ui.writes.length, 0, 'invalid preset clear must not PUT');
  assert.ok(
    ui.toasts.some((message) => message.includes('不能清空')),
    'user must see a clear message'
  );

  console.log('save rejects preset key clear: passed');
}

async function testCustomRouteKeyPayload() {
  const ui = await loadUi();

  let routes = ui.context.collectCustomRoutes();
  assert.ok(!('api_key' in routes[0]), 'untouched route omits api_key');

  ui.context.customModelRoutes[0].keyTouched = true;
  ui.context.customModelRoutes[0].api_key = '';
  routes = ui.context.collectCustomRoutes();
  assert.equal(routes[0].api_key, '', 'explicit clear submits an empty key');

  ui.context.customModelRoutes[0].api_key = 'UPDATED_ROUTE_KEY_9876543210';
  routes = ui.context.collectCustomRoutes();
  assert.equal(routes[0].api_key, 'UPDATED_ROUTE_KEY_9876543210');

  ui.context.customModelRoutes.push({
    id: 'route-new',
    name: 'New',
    base_url: 'https://new.invalid/v1',
    api_key: '',
    api_key_masked: '',
    keyTouched: false,
    models: [
      { key: 'New Model', model: 'new-model', vision: true, use_default_reasoning_effort: true },
    ],
  });
  routes = ui.context.collectCustomRoutes();
  assert.ok(!('api_key' in routes[1]), 'new route without a key is allowed');

  console.log('custom route key payload: passed');
}

async function testShortSecretPreviewNeverLeaks() {
  const ui = await loadUi();
  assert.equal(ui.context.maskSecretPreview('12345678'), '****',
    'an 8-character preview must collapse, not echo first4+last4');
  assert.equal(ui.context.maskSecretPreview('short'), '****');
  assert.equal(ui.context.maskSecretPreview('123456789'), '1234*6789');

  // A touched 8-character route key must not become its own post-save mask.
  ui.context.customModelRoutes[0].keyTouched = true;
  ui.context.customModelRoutes[0].api_key = '8CHARSEC';
  await ui.context.saveSettings();

  const route = ui.context.customModelRoutes[0];
  assert.equal(route.keyTouched, false);
  assert.equal(route.api_key_masked, '****');
  assert.notEqual(route.api_key_masked, '8CHARSEC');

  console.log('short secret preview never leaks: passed');
}

async function testIntegrationStatusAndSecretSourceRendering() {
  const settings = maskedSettings();
  settings.integrations = {
    tavily: { enabled: true, ready: false, reason: '缺少Tavily API Key' },
    location: { enabled: false, ready: false, reason: '未开启' },
    home_assistant_control: {
      enabled: true,
      ready: false,
      reason: '<img src=x onerror="boom()">',
    },
    ipwho_is: { enabled: true, ready: true, reason: '' },
  };
  settings.secret_sources = {
    tavily_api_key: 'env',
    gemini_key: 'file',
    gemini_free_key: 'none',
  };
  settings.secrets_configured = {
    tavily_api_key: true,
    gemini_key: true,
    gemini_free_key: false,
  };
  settings.legacy_import_detected = true;

  const ui = await loadUi({ settings });

  const statusHtml = ui.field('integrationStatusList').innerHTML;
  assert.match(statusHtml, /data-integration-id="tavily"/);
  assert.match(statusHtml, /缺少Tavily API Key/);
  assert.match(statusHtml, /未开启/);
  assert.match(statusHtml, /已开启 · 就绪/);
  assert.ok(
    !statusHtml.includes('<img'),
    'integration reasons must be rendered escaped'
  );
  assert.match(statusHtml, /&lt;img/);
  for (const raw of Object.values(SECRETS)) {
    assert.ok(!statusHtml.includes(raw), 'status rows must never show a raw secret');
  }

  const sourceHtml = ui.field('secretSourceList').innerHTML;
  assert.match(sourceHtml, /data-secret-name="tavily_api_key"/);
  assert.match(sourceHtml, /由环境变量提供/);
  assert.match(sourceHtml, /已配置/);
  assert.match(sourceHtml, /未配置/);
  for (const raw of Object.values(SECRETS)) {
    assert.ok(!sourceHtml.includes(raw), 'source rows must never show a raw secret');
  }

  assert.equal(
    ui.field('legacyImportBanner').hidden,
    false,
    'legacy config must show the import banner'
  );

  console.log('integration status and secret source rendering: passed');
}

async function testLegacyImportBannerHiddenAfterImport() {
  const settings = maskedSettings();
  settings.integrations = {};
  settings.secret_sources = {};
  settings.secrets_configured = {};
  settings.legacy_import_detected = false;

  const ui = await loadUi({ settings });

  assert.equal(
    ui.field('legacyImportBanner').hidden,
    true,
    'banner must disappear once config.json exists'
  );

  console.log('legacy import banner hidden after import: passed');
}

function testStaticLegacyImportBannerCommand() {
  assert.ok(
    source.includes('id="legacyImportBanner"'),
    'settings page must include the legacy import banner'
  );
  assert.ok(
    source.includes('scripts/import_legacy_settings.py --data-dir aion-chat/data'),
    'banner must show the dry-run import command'
  );
  assert.ok(source.includes('--apply'), 'banner must point at the apply step');

  console.log('static legacy import banner command: passed');
}

(async () => {
  await testInitUsesMasksWithoutRawValues();
  await testLegacyImageKeyFallbackRemoved();
  await testUntouchedSaveOmitsEverySecret();
  await testDirtySaveWritesAndClears();
  await testElevenSettingsObeysDirtyFlag();
  await testImagePresetKeyPayload();
  await testSaveRejectsPresetKeyClear();
  await testCustomRouteKeyPayload();
  await testShortSecretPreviewNeverLeaks();
  await testIntegrationStatusAndSecretSourceRendering();
  await testLegacyImportBannerHiddenAfterImport();
  testStaticLegacyImportBannerCommand();
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
