// 只验证候补状态的显示判断，不启动页面或访问网络。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const context = vm.createContext({});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../app/static/app.js'), 'utf8'), context);
const app = context.trainApp();
const day = '2026-10-08';
const waiting = {is_candidate: true, is_pending: true, requires_payment: false, status: '候补·待兑现'};
const unpaid = {...waiting, requires_payment: true, status: '候补·待支付'};
const processed = {...waiting, is_pending: false, status: '候补·已兑现（车票状态见普通订单）'};
const canceled = {...processed, status: '候补·已退单'};
for (const [ticket, expected] of [[waiting, '候补中'], [unpaid, '待支付'],
                                  [processed, '候补已处理'], [canceled, '候补已处理']]) {
    app.ordersByDate[day] = [ticket];
    assert.equal(app._cellStatus(day).label, expected);
    assert.equal(app._normalizeTicketCard(ticket).isObsolete, !ticket.is_pending);
}
app.ordersByDate[day] = [processed, {is_pending: false, status: '已退票'}];
assert.equal(app._cellStatus(day).label, '已退票');
app.ordersByDate[day] = [canceled, {is_pending: false, status: '已出票'}];
assert.equal(app._cellStatus(day).label, '已购买');
assert.equal(app._cellStatus(day).extra, undefined);
console.log('候补待支付、待兑现、已处理和普通车票并存显示：全部通过');

// 曾提交成功不代表已付款；日历与尝试详情都必须以对应的 12306 订单为准。
const purchaseApp = context.trainApp();
const travelDay = '2026-11-08';
const submitted = {target_date: travelDay, status: 'success', dry_run: false,
                   order_id: 'ORDER-1', train_no: 'C2594'};
const issued = {date: travelDay, order_no: 'ORDER-1', train_code: 'C2594',
                is_pending: false, is_candidate: false, status: '已出票'};
purchaseApp.grabHistoryByDate[travelDay] = [submitted];
const checkPurchaseDisplay = (tickets, calendarLabel, attemptLabel = calendarLabel) => {
    purchaseApp.ordersByDate[travelDay] = tickets;
    assert.equal(purchaseApp._cellStatus(travelDay)?.label, calendarLabel);
    assert.equal(purchaseApp._normalizeGrabCard(submitted).statusLabel, attemptLabel);
};

checkPurchaseDisplay([], '订单待核实');
assert.equal(purchaseApp._cellStatus(travelDay).cls, 'cal-status-pending');
assert.equal(purchaseApp._normalizeGrabCard(submitted).statusCls, 'cal-status-pending');
for (const status of ['已出票', '已支付', '已使用', '已进站', '已检票', '改签票']) {
    checkPurchaseDisplay([{...issued, status}], '已购买');
}
checkPurchaseDisplay([{...issued, is_pending: true, status: '待支付'}], '待支付');
checkPurchaseDisplay([{...issued, status: '已退票'}], '已退票');
assert.equal(purchaseApp._cellStatus(travelDay).extra, undefined);
checkPurchaseDisplay([{...issued, status: '已改签'}], '已改签');
checkPurchaseDisplay([{...issued, status: ''}], '订单待核实');
checkPurchaseDisplay([{...issued, requires_payment: true}], '订单待核实');
checkPurchaseDisplay([{...issued, status: '已出票（已退票）'}], '已退票', '已出票（已退票）');

// 同一天其他订单、同一订单的其他车次及候补记录都不能替本次提交确认购票。
checkPurchaseDisplay([{...issued, order_no: 'ORDER-2'}], '已购买', '订单待核实');
checkPurchaseDisplay([{...issued, train_code: 'C2596'}], '已购买', '订单待核实');
checkPurchaseDisplay([{...issued, is_candidate: true, status: '候补·已兑现'}],
                     '订单待核实');
purchaseApp.ordersByDate['2026-11-01'] = [{...issued, date: '2026-11-01'}];
checkPurchaseDisplay([], '订单待核实');
purchaseApp.ordersByDate[travelDay] = [issued];
assert.equal(purchaseApp._normalizeGrabCard({...submitted, order_id: null}).statusLabel, '订单待核实');

// 同一订单一人退票、一人仍有有效票时，保留有效票并同时展示退票记录。
checkPurchaseDisplay([{...issued, status: '已退票'}, issued], '已购买');
assert.equal(purchaseApp._cellStatus(travelDay).extra.label, '已退票');
purchaseApp.ordersByDate[travelDay] = [];
purchaseApp.grabHistoryByDate[travelDay] = [{...submitted, dry_run: true}];
assert.equal(purchaseApp._cellStatus(travelDay), null);
console.log('旧提交记录、有效票、待支付、退票、改签及订单对应关系：全部通过');

// 一笔订单可能有几位乘车人，候补还可能包含多趟车。
const normalPayment = {...issued, order_no: 'P1', is_pending: true, status: '待支付'};
const candidatePayment = {...unpaid, order_no: 'H1', train_code: 'C2002'};
for (const other of [issued, waiting]) {
    app.ordersByDate[day] = [other, normalPayment, {...normalPayment, passenger_name: '乙'}];
    const badge = app._cellStatus(day);
    assert.equal(badge.label, '待支付');
    assert.equal(badge.countText, '1 笔');
    app.ordersByDate[day].push(candidatePayment, {...candidatePayment, train_code: 'C2004'});
    assert.equal(app._cellStatus(day).countText, '2 笔');
}
assert.match(app._normalizeTicketCard(normalPayment).paymentHint, /12306.*待支付订单/);
assert.match(app._normalizeTicketCard(candidatePayment).paymentHint, /12306.*候补订单/);
assert.equal(app._normalizeTicketCard(waiting).paymentHint, '');
// 旧候补订单可能只有中文状态，没有付款标记。
for (const [status, expected] of [['候补·待支付', '待支付'], ['候补·待兑现', '候补中']]) {
    const old = {status, is_pending: true, order_no: 'H0'};
    app.ordersByDate[day] = [old];
    assert.equal(app._cellStatus(day).label, expected);
    assert.equal(app._normalizeTicketCard(old).paymentHint.includes('候补订单'), expected === '待支付');
}
app.ordersByDate[day] = [normalPayment, {...normalPayment, order_no: null}];
assert.equal(app._cellStatus(day).countText, '笔数待核实');
app.ordersByDate[day] = [issued, waiting];
assert.equal(app._cellStatus(day).label, '已购买');
const unknown = {status: 'failed', candidate: {status_label: '候补待核实', verification_hint: '请先查看候补订单'}};
app.ordersByDate[day] = [];
app.grabHistoryByDate[day] = [unknown];
assert.equal(app._cellStatus(day).label, '候补待核实');
assert.equal(app._normalizeGrabCard(unknown).statusLabel, '普通票未抢到');
app.ordersByDate[day] = [candidatePayment];
assert.equal(app._cellStatus(day).label, '待支付', '查到待支付候补时优先提示付款');
