// Run with node --test tests/locale.test.js. No browser packages or network.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const root = path.join(__dirname, '..', 'intraday_radar', 'static');
const source = fs.readFileSync(path.join(root, 'locale.js'), 'utf8');
const page = fs.readFileSync(path.join(root, 'index.html'), 'utf8');

function locale(languages, localStorage) {
  return vm.runInNewContext(source + '\nRadarLocale', { navigator: { languages }, localStorage });
}

test('preference overrides browser language and survives a reload', () => {
  const store = new Map();
  const storage = { getItem: k => store.get(k), setItem: (k, v) => store.set(k, v) };
  const first = locale(['fr', 'zh-Hans', 'en'], storage);
  assert.equal(first.language, 'zh');
  assert.equal(first.choose('en', true), true);
  assert.equal(locale(['zh-CN'], storage).language, 'en');
  first.choose('auto', true);
  assert.equal(locale(['zh-TW'], storage).language, 'zh');
  assert.equal(locale(['en-GB'], storage).language, 'en');
});

test('blocked storage and invalid preferences leave the page usable', () => {
  const i18n = locale(['en'], { getItem: () => 'invalid', setItem() { throw Error(); } });
  assert.equal(i18n.preference, 'auto');
  assert.equal(i18n.choose('zh', true), false);
  assert.equal(i18n.tr('仅回澜低吸'), '仅回澜低吸');
  assert.equal(locale(['en']).tr('仅回澜低吸'), 'Pullbacks only');
});

test('all dashboard labels, tooltips and literal translation keys are covered', () => {
  const { tr } = locale(['en']);
  const markup = page.split('<body>')[1].split('<script')[0];
  const keys = [...markup.matchAll(/>([^<>\n]*[一-龥][^<>\n]*)<|(?:title|aria-label)="([^"]+)"/g)]
    .map(m => (m[1] || m[2]).trim()).filter(k => k !== '简体中文');
  keys.push(...[...page.matchAll(/tr\('([^']+)'\)/g)].map(m => m[1]));
  assert.ok(keys.length > 150);
  for (const key of keys) assert.doesNotMatch(tr(key), /[一-龥]/, key);
  new vm.Script(page.split('<script>')[1].split('</script>')[0]);
});

test('legacy analytics templates retain numbers, names and source titles', () => {
  const { analysis } = locale(['en']);
  assert.match(analysis('情绪热(88分)，昨板溢价+3.10%、封板率88.0%，短线接力环境偏暖'), /Hot.*\+3.10%.*88.0%/);
  assert.match(analysis('情绪分19.5<30冰点熔断；跌停16只>15，已熔断追高点火，切入T+0六宝观察'), /19.5.*16.*blocked/);
  assert.match(analysis('体制=结构震荡，情绪=59.0，上证弱于MA10；屏蔽追高脉冲，仅跟踪主线回澜低吸'), /Range-bound.*59.0.*MA10/);
  assert.match(analysis('自选命中主线「热能」打样」，涨幅+1.23%低位企稳'), /Watchlist.*热能」打样.*\+1.23%/);
  assert.equal(analysis('公告：关于回澜共振的说明'), '公告：关于回澜共振的说明');
  assert.equal(analysis('1进2、2进3断档，梯队脱节').includes('1 → 2, 2 → 3'), true);
  assert.equal(analysis('首3·2B1'), '1B×3·2B1');
});
