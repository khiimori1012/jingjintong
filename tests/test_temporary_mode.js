const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const context = vm.createContext({});
vm.runInContext(fs.readFileSync(path.join(__dirname, '../app/static/app.js'), 'utf8'), context);

async function main() {
    const app = context.trainApp();
    const calls = [];
    app.api = async (method, url, body) => {
        calls.push({ method, url, body });
        return { route: { name: body?.name || 'home-1' } };
    };
    app.refreshRoutes = async () => {};
    app.loadStations = async () => {};
    app.loadPreferences = async () => {};
    app.loadCalendarMonth = async () => {};
    app.toastMsg = () => {};

    const target = new Date();
    target.setDate(target.getDate() + 16);
    const targetDate = app._isoLocal(target);
    const pastSaleTarget = new Date();
    pastSaleTarget.setDate(pastSaleTarget.getDate() + 13);
    assert.equal(app.isTemporaryEnded({ mode: 'oneshot', expires_at: app._isoLocal(pastSaleTarget) }), true);
    assert.equal(app.isTemporaryEnded({ mode: 'oneshot', expires_at: app.minTemporaryDate }), false);
    await app.openForm({ name: 'home-1', mode: 'oneshot', direction: 'home',
        from: '北京南', to: '天津', trains: ['C2001'], seats: ['二等座'],
        passengers: ['甲'], expires_at: targetDate });
    assert.equal(app.form.mode, 'oneshot');
    assert.equal(app.form.target_date, targetDate);
    await app.saveForm();
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, '/api/routes');
    assert.equal(calls[0].body.mode, 'oneshot');
    assert.equal(calls[0].body.expires_at, targetDate);
    assert.equal(calls[0].body.duration_preset, null);

    app.setMode('daily');
    assert.equal(app.form.mode, 'daily');
    assert.notEqual(app.form.expires_at, targetDate);
    await app.saveForm();
    assert.equal(calls[1].body.mode, 'daily');
    assert.notEqual(calls[1].body.expires_at, targetDate);

    app.lastForm = { mode: 'oneshot' };
    app.setDirection = () => {};
    await app.openForm();
    assert.equal(app.form.mode, 'holiday');
    app.setMode('oneshot');
    await app.saveForm();
    assert.equal(calls.length, 2, '没有乘车日期时不能提交临时任务');
    app.form.target_date = targetDate;
    app.form.from = '北京南';
    app.form.to = '天津';
    app.form.trains = ['C2001'];
    await app.saveForm();
    assert.equal(calls[2].body.mode, 'oneshot');
    assert.equal(calls[2].body.expires_at, targetDate);

    app.calModal.iso = targetDate;
    app.calModal.direction = 'home';
    app.tempTask.fromStation = '北京南';
    app.tempTask.toStation = '天津';
    app.tempTask.selectedTrains = ['C2001'];
    app.tempTask.availableTrains = [{ train_no: 'C2001', from_time: '13:00', to_time: '13:35' }];
    app.tempTask.passengers = ['甲'];
    await app.submitTempTask();
    assert.equal(calls.length, 4, '日历新建临时任务只需保存一次');
    assert.equal(calls[3].url, '/api/routes');
    assert.equal(calls[3].body.expires_at, targetDate);
    assert.deepEqual(JSON.parse(JSON.stringify(calls[3].body.schedule)), { C2001: '13:00' });
    console.log('临时任务表单保存和模式切换：全部通过');
}

main().catch(error => { console.error(error); process.exitCode = 1; });
