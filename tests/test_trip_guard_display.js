const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const context = vm.createContext({document: {visibilityState: 'visible'}});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../app/static/app.js'), 'utf8'), context);
const app = context.trainApp();
const day = '2026-11-20';
const check = {date: day, route_name: 'home', state: 'skip', code: 'outside_city',
    reason: '当天已有北京南→杭州东车票，已跳过固定往返。', checked_at: '2026-11-06T12:00:00'};
app.tripChecks = [check];
assert.equal(app._cellStatus(day).label, '计划已跳过');
assert.ok(app._cellStatus(day).tooltip.includes('杭州东'));
app.ordersByDate[day] = [{date: day, train_code: 'G2', status: '已出票'}];
assert.equal(app._cellStatus(day).label, '已购买');
assert.equal(app._cellStatus(day).extra.label, '计划已跳过', '已有车票不应掩盖抢票是否已停止');
app.showDayDetail = true;
app.dayDetail = {iso: day, grabs: []};
app._refreshDayDetail();
assert.equal(app.dayDetail.tripChecks[0].reason, check.reason);
app.ordersCheckError = '网络失败';
app._refreshDayDetail();
assert.equal(app.dayDetail.tripChecks[0].state, 'hold');
assert.equal(app._cellStatus(day).extra.label, '抢票已暂停');
app.ordersCheckError = '';
app.tripChecks = [{...check, state: 'allow'}];
app._refreshDayDetail();
assert.equal(app.dayDetail.tripChecks.length, 0);
assert.equal(app._cellStatus(day).extra, undefined);
assert.equal(app._normalizeGrabCard({status: 'paused', reason: '订单查不清'}).statusLabel, '抢票已暂停');
app.ordersByDate[day] = [];
app.tripChecks = [];
app.grabHistoryByDate[day] = [{status: 'skipped', reason: '发车不足60分钟'}];
assert.equal(app._cellStatus(day).label, '计划已跳过');

// 场景 8：历史实际暂停记录保持「抢票已暂停」（.cal-status-dim）
app.grabHistoryByDate[day] = [{status: 'paused', reason: '订单查询未完整完成'}];
assert.equal(app._cellStatus(day).label, '抢票已暂停');
assert.equal(app._cellStatus(day).cls, 'cal-status-dim');
app.grabHistoryByDate[day] = [];

// 场景 1：日常全局预检 schedule_unknown（含历史已落盘的多条记录）在日历与详情中均不展示
const schedCheck = {
    date: day, route_name: 'morning-test', state: 'hold', code: 'schedule_unknown',
    reason: '已有其他行程，时刻将在抢票前核对；确认无冲突才会下单。', checked_at: '2026-12-08T19:31:03',
};
const schedCheck2 = {
    date: day, route_name: 'evening-home', state: 'hold', code: 'schedule_unknown',
    reason: '已有其他行程，时刻将在抢票前核对；确认无冲突才会下单。', checked_at: '2026-12-08T19:31:03',
};
app.tripChecks = [schedCheck, schedCheck2];
app.ordersCheckError = '';
let status = app._cellStatus(day);
assert.equal(status, null, '仅含开抢前核对时刻预检时日历格必须保持干净不显示标签');
app._refreshDayDetail();
assert.equal(app.dayDetail.statusLabel, '');
assert.equal(app.dayDetail.statusCls, '');
assert.equal(app.dayDetail.tripChecks.length, 0);

// 场景 2：真实暂停（pending_payment / check_failed / query_incomplete / submission_unknown 及开抢前真实查时刻失败）保持琥珀黄「抢票已暂停」
for (const realCode of ['pending_payment', 'query_incomplete', 'check_failed', 'submission_unknown']) {
    app.tripChecks = [{
        date: day, route_name: 'evening-home', state: 'hold', code: realCode,
        reason: '存在真实暂停原因：' + realCode, checked_at: '2026-12-08T19:31:03',
    }];
    status = app._cellStatus(day);
    assert.equal(status.label, '抢票已暂停', realCode + ' 必须显示抢票已暂停');
    assert.equal(status.cls, 'cal-status-pending', realCode + ' 必须保持琥珀黄');
}
app.tripChecks = [{
    date: day, route_name: 'evening-home', state: 'hold', code: 'schedule_unknown',
    reason: '尚未查全乘车当天所有备选车次的时刻，暂停抢票。', checked_at: '2026-12-08T19:31:03',
}];
status = app._cellStatus(day);
assert.equal(status.label, '抢票已暂停');
assert.equal(status.cls, 'cal-status-pending');
app._refreshDayDetail();
assert.equal(app.dayDetail.tripChecks.length, 1);

// 场景 3：混合态（check_failed + 日常 schedule_unknown）隐藏延迟预检后准确计数为 1，不虚增为 ×2；两条真实保护计数仍为 2
app.tripChecks = [
    {date: day, route_name: 'evening-home', state: 'hold', code: 'check_failed',
        reason: '行程核对未完成', checked_at: '2026-12-08T19:31:03'},
    schedCheck,
];
status = app._cellStatus(day);
assert.equal(status.label, '抢票已暂停');
assert.equal(status.cls, 'cal-status-pending');
assert.equal(status.count, 1);
assert.ok(status.tooltip.includes('evening-home：行程核对未完成'));
assert.ok(!status.tooltip.includes('morning-test'));
app._refreshDayDetail();
assert.deepEqual(app.dayDetail.tripChecks.map(c => c.code), ['check_failed']);

app.tripChecks = [
    {date: day, route_name: 'evening-home', state: 'hold', code: 'check_failed',
        reason: '行程核对未完成', checked_at: '2026-12-08T19:31:03'},
    check,
];
status = app._cellStatus(day);
assert.equal(status.label, '抢票已暂停');
assert.equal(status.count, 2);

// 场景 4：ordersCheckError 非空时，纯日常延迟预检不会误报为抢票已暂停；真实保护记录仍强制回退为琥珀黄「抢票已暂停」
app.tripChecks = [schedCheck];
app.ordersCheckError = '订单刷新失败：502';
assert.equal(app._cellStatus(day), null);
app._refreshDayDetail();
assert.equal(app.dayDetail.statusLabel, '');
assert.equal(app.dayDetail.tripChecks.length, 0);

app.tripChecks = [check];
status = app._cellStatus(day);
assert.equal(status.label, '抢票已暂停');
assert.equal(status.cls, 'cal-status-pending');
assert.ok(status.tooltip.includes('订单刷新未完成，原保护保留，需重新核实。'));
app._refreshDayDetail();
assert.equal(app.dayDetail.statusLabel, '抢票已暂停');
assert.equal(app.dayDetail.statusCls, 'cal-status-pending');
assert.equal(app.dayDetail.tripChecks[0].state, 'hold');
assert.equal(app.dayDetail.tripChecks[0].code, 'orders_refresh_failed');
assert.equal(app.dayDetail.tripChecks[0].reason, '订单刷新未完成，原保护保留，需重新核实。');

// 场景 6：已有有效车票时，日常延迟预检不叠加副徽标；真实保护或报错下的真实保护仍叠加琥珀黄副徽标
app.ordersByDate[day] = [{date: day, train_code: 'C2001', status: '已出票'}];
app.ordersCheckError = '';
app.tripChecks = [schedCheck];
status = app._cellStatus(day);
assert.equal(status.label, '已购买');
assert.equal(status.extra, undefined);
app.ordersCheckError = '网络超时';
status = app._cellStatus(day);
assert.equal(status.label, '已购买');
assert.equal(status.extra, undefined);
app.tripChecks = [check];
status = app._cellStatus(day);
assert.equal(status.label, '已购买');
assert.equal(status.extra.label, '抢票已暂停');
assert.equal(status.extra.cls, 'cal-status-pending');
app.ordersCheckError = '';

console.log('已有行程保护、日历提示、详情原因和查询失败显示：通过');
