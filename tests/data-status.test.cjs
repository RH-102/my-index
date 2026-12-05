const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const day = '2026-12-04';
const current = {state:'success', freshness:'current', data_date:day};
function render(top125) {
  const area = {};
  const ctx = {window:{}, document:{getElementById:() => area}, AbortController,
    fetch:() => new Promise(() => {}), setTimeout:() => 0};
  vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../data-status.js'),'utf8'), ctx);
  const generated_at = day + 'T23:00:00Z';
  ctx.window.DataStatus.render({
    generated_at, expected_market_date:day, next_update_due_at:'2026-12-08T00:00:00Z',
    modules:{top125}
  }, new Date(generated_at));
  return area.innerHTML;
}

test('daily success is separate from unverified historical snapshots', () => {
  const html = render({...current, pending_official_dates:['2026-12-02']});
  assert.match(html, /日榜更新正常/);
  assert.match(html, /历史快照 2026-12-02 待官方股数核验/);
  assert.doesNotMatch(render({...current, data_date:'2026-12-03'}), /日榜更新正常/);
});

test('failed status shows escaped cause, retained date, expected date and log', () => {
  const html = render({state:'failed', freshness:'stale', data_date:'2026-12-03',
    error:'NASDAQ <test>'});
  assert.match(html, /更新失败/);
  assert.match(html, /NASDAQ &lt;test&gt;/);
  assert.match(html, /数据截至 2026-12-03.*应更新至 2026-12-04/);
  assert.match(html, /data\/top125_update.log/);
});
