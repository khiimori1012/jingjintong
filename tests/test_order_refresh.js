// 验证自动读取后台结果、日历/弹窗同步，以及查询失败时不冒充最终结果。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const timers = [];
const cleared = [];
const document = {visibilityState: 'visible'};
const context = vm.createContext({document, setInterval: (fn, ms) => {
    timers.push({fn, ms}); return timers.length;
}, clearInterval: id => cleared.push(id)});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../app/static/app.js'), 'utf8'), context);
const day = '2026-11-08';
const attempt = {id: 'a1', target_date: day, status: 'success', order_id: 'ORDER1', train_no: 'C2594'};
const issued = {date: day, order_no: 'ORDER1', train_code: 'C2594', status: '已出票'};
const check = {order_no: 'ORDER1', date: day, train_code: 'C2594', state: 'not_found',
    checked_at: '2026-10-27T20:00:00', reason: '本次完整查询未查到对应订单或车票，具体原因未知。'};
const app = context.trainApp();
app.calendar = {year: 2026, month: 11};
app.grabHistoryByDate[day] = [attempt];
app.ordersByDate[day] = [issued];
app.orderChecks = {a1: check};
assert.equal(app._cellStatus(day).label, '未查到有效订单');
assert.ok(app._cellStatus(day).tooltip.includes('2026-10-27 20:00:00'));
assert.equal(app._normalizeGrabCard(attempt).statusLabel, '未查到有效订单');
assert.equal(app._ticketsForDate(day).length, 0, '旧车票不能覆盖本次已查无订单的结果');
app.orderChecks.a1 = {...check, state: 'unverified', checked_at: null, reason: '登录失效'};
assert.equal(app._cellStatus(day).label, '订单待核实');
assert.ok(app._cellStatus(day).tooltip.includes('登录失效'));
assert.equal(app._normalizeGrabCard(attempt).verificationNote, '登录失效');
app.orderChecks.a1 = {...check, order_no: 'OTHER'};
assert.equal(app._cellStatus(day).label, '已购买', '其他订单的核对记录不能套用');
app.orderChecks.a1 = {...check, state: 'found'};
for (const status of ['已取消', '支付失败', '付款失败', '已作废']) {
    app.ordersByDate[day] = [{...issued, is_pending: true, status}];
    assert.equal(app._cellStatus(day).label, status);
    assert.equal(app._normalizeGrabCard(attempt).statusLabel, status);
}

async function main() {
    const calls = [];
    let reply = {tickets: [], order_checks: {a1: check}};
    app.api = async (method, url) => {
        calls.push(url);
        return url.includes('/api/orders/history') ? reply : {history: [attempt]};
    };
    app.showDayDetail = true;
    app.dayDetail = {iso: day, grabs: [attempt, {...attempt, id: 'trial', status: 'dry_run_ok', dry_run: true}]};
    await app.refreshCalendarOrders();
    assert.ok(calls.includes('/api/orders/history?cached_only=true'));
    assert.equal(calls.filter(url => url.includes('force=true')).length, 0);
    assert.equal(app._cellStatus(day).label, '未查到有效订单');
    assert.equal(app.dayDetail.statusLabel, '未查到有效订单');
    assert.equal(app.dayDetail.grabs[0].statusLabel, '未查到有效订单');
    assert.equal(app.dayDetail.grabs.length, 2, '刷新弹窗时保留试跑记录');
    reply = {tickets: [issued], order_checks: {a1: {...check, state: 'found'}}};
    await app.refreshCalendarOrders();
    assert.equal(app.dayDetail.statusLabel, '已购买');
    assert.equal(app.dayDetail.tickets.length, 1);
    app.api = async () => {throw new Error('无法连接服务');};
    await app.refreshCalendarOrders();
    assert.equal(app._cellStatus(day).label, '已购买');
    assert.ok(app._cellStatus(day).tooltip.includes('上次核实'));
    assert.equal(app.dayDetail.statusLabel, '已购买');
    assert.ok(app.dayDetail.grabs[0].checkedAtLabel.includes('2026-10-27 20:00:00'));
    assert.ok(app.dayDetail.grabs[0].verificationNote.includes('无法连接服务'));

    let release;
    let count = 0;
    app.api = async (method, url) => {
        count++;
        if (url.includes('/api/orders/history')) return await new Promise(resolve => release = resolve);
        return {history: [attempt]};
    };
    const first = app.refreshCalendarOrders();
    await app.refreshCalendarOrders();
    assert.equal(count, 2, '前一次刷新没有结束时不重复请求');
    release(reply);
    await first;
    document.visibilityState = 'hidden';
    await app.refreshCalendarOrders();
    assert.equal(count, 2, '后台标签页暂停轮询');
    document.visibilityState = 'visible';

    const initialized = context.trainApp();
    const initUrls = [];
    initialized.refreshMe = async () => true;
    for (const name of ['refreshRoutes', 'loadSaleTimes', 'loadPresale', 'loadStations',
        'loadCalendarMonth', 'loadGrabHistory', 'loadPreferences', 'loadHolidayCoverage', 'loadNotifyStatus']) {
        initialized[name] = async () => {};
    }
    initialized.refreshLogin = async () => { initialized.login = {logged_in: true}; };
    initialized.api = async (method, url) => {
        initUrls.push(url);
        return {tickets: [issued], order_checks: {}, trip_checks: [], night_paused: true, warnings: ['夜间维护提示']};
    };
    initialized.refreshCalendarOrders = async () => {count++;};
    await initialized.init();
    assert.deepEqual(initUrls, ['/api/orders/history?cached_only=true'], '已登录 F5 仅读缓存，0 次打 12306');
    assert.equal(initialized.orders.night_paused, true);
    assert.equal(initialized.orders.warning, '夜间维护提示');
    assert.equal(timers.length, 3);
    assert.equal(timers[1].ms, 30000);
    await timers[1].fn();
    assert.equal(count, 3);
    initialized.destroy();
    assert.equal(cleared.length, 3);

    // 未登录时 init() 同样仅读缓存，0 次 force=true
    const loggedOutInit = context.trainApp();
    const loggedOutUrls = [];
    loggedOutInit.refreshMe = async () => true;
    for (const name of ['refreshRoutes', 'refreshLogin', 'loadSaleTimes', 'loadPresale', 'loadStations',
        'loadCalendarMonth', 'loadGrabHistory', 'loadPreferences', 'loadHolidayCoverage', 'loadNotifyStatus']) {
        loggedOutInit[name] = async () => {};
    }
    loggedOutInit.api = async (method, url) => {
        loggedOutUrls.push(url);
        return {tickets: [], warnings: []};
    };
    await loggedOutInit.init();
    assert.deepEqual(loggedOutUrls, ['/api/orders/history?cached_only=true']);
    loggedOutInit.destroy();

    // 手动点「刷新订单」发送 ?force=true，按返回状态弹出正确 toast，401 同步刷新登录态
    const manual = context.trainApp();
    const toasts = [];
    const manualUrls = [];
    let refreshLoginCalled = 0;
    manual.login.logged_in = true;
    manual.toastMsg = msg => toasts.push(msg);
    manual.refreshLogin = async () => { refreshLoginCalled++; manual.login.logged_in = false; };
    manual.api = async (method, url) => {
        manualUrls.push(url);
        return {tickets: [issued], warnings: [], night_paused: false};
    };
    await manual.loadOrders(true);
    assert.deepEqual(manualUrls, ['/api/orders/history?force=true']);
    assert.equal(toasts.at(-1), '订单已刷新');
    assert.equal(manual.ordersLoading, false);

    manual.api = async () => ({tickets: [issued], warnings: ['正在抢票'], refresh_deferred: true});
    await manual.loadOrders(true);
    assert.equal(toasts.at(-1), '正在抢票中，已暂缓刷新，抢票结束后自动更新');

    manual.api = async () => { throw new Error('HTTP 401: 登录已失效，请先扫码'); };
    await manual.loadOrders(true);
    assert.match(toasts.at(-1), /加载订单失败：HTTP 401/);
    assert.equal(refreshLoginCalled, 1);
    assert.equal(manual.ordersLoading, false);
    console.log('订单核对结果、失败原因、日历/详情自动同步及只读轮询：全部通过');
}
main().catch(err => {console.error(err); process.exitCode = 1;});
