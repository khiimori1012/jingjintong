// 验证控制台三项体验优化：任务副信息与折叠清理、试跑直出结果弹窗、日历临时任务删除、顶部去重与 Esc 关弹窗。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

let confirmCalls = [];
const context = vm.createContext({
    confirm(msg) {
        confirmCalls.push(msg);
        return true;
    },
    clearInterval() {},
    clearTimeout() {},
});
const staticDir = path.join(__dirname, '../app/static');
vm.runInContext(fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8'), context);

function isoOffset(days) {
    return new Date(Date.now() + (days * 24 + 8) * 3600_000).toISOString().slice(0, 10);
}

async function testTrainQueryDates() {
    // 固定在北京零点附近，不受浏览器所在时区影响。
    class LocalDate extends Date {
        constructor(...args) { super(...(args.length ? args : ['2026-12-15T00:15:00+08:00'])); }
    }
    const sandbox = vm.createContext({ Date: LocalDate });
    vm.runInContext(fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8'), sandbox);
    const app = sandbox.trainApp();
    const latest = '2026-12-29';
    const route = { mode: 'daily', from: '天津', to: '北京南', direction: 'work',
        trains: ['C2004', 'C2206'], schedule: { C2004: '07:50', C2206: '08:01' } };
    app.stationsByCity = { beijing: ['北京南'], tianjin: ['天津'] };
    app.login.logged_in = app.contactsLoaded = true;
    app.refreshRoutes = app.loadPreferences = app.loadCalendarMonth = async () => {};
    const dates = [];
    let toast, saved;
    app.toastMsg = msg => { toast = msg; };
    let presale = { advance_days: 12, latest_date: latest };
    const trains = [{ train_no: 'G6504', from_time: '07:50' }, { train_no: 'T5206', from_time: '08:01' }];
    let reply = () => ({ trains });
    app.api = async (method, url, body) => {
        if (url === '/api/presale') return presale;
        if (method === 'POST' && url === '/api/routes') {
            saved = body;
            return { name: 'test' };
        }
        assert.match(url, /^\/api\/trains\?/);
        dates.push(new URL(url, 'http://localhost').searchParams.get('date'));
        return reply();
    };
    await app.loadPresale();
    assert.equal(app.presaleLatestDate, latest);
    assert.equal(app.minQueryDate, '2026-12-16');
    assert.equal(app.maxQueryDate, latest);
    for (const invalid of [undefined, '2026-02-31', '2026-02-29', '2026-2-01', '2026-12-25T12:00', 123]) {
        presale.latest_date = invalid;
        await app.loadPresale();
        assert.equal(app.presaleLatestDate, '');
        assert.equal(app.maxQueryDate, app.minTemporaryDate);
        assert.equal(app.maxQueryDate, '2026-12-27');
    }
    presale.latest_date = '2026-12-14';
    await app.loadPresale();
    assert.equal(app.maxQueryDate, app.minQueryDate);
    await app.openForm();
    assert.equal(app.trainQueryDate, app.minQueryDate);
    // 预售日迟到时，未操作的表单跟随更新，用户已选的日期不被覆盖。
    presale.latest_date = latest;
    await app.loadPresale();
    assert.equal(app.trainQueryDate, latest);
    assert.equal(dates.at(-1), latest);
    await app.openForm();
    assert.equal(app.trainQueryDate, latest);
    let finishPresale;
    presale = new Promise(resolve => { finishPresale = resolve; });
    const pending = app.loadPresale();
    await app.changeTrainQueryDate('2026-12-20');
    finishPresale({ latest_date: '2026-12-28' });
    await pending;
    assert.equal(app.maxQueryDate, '2026-12-28');
    assert.equal(dates.at(-1), '2026-12-20');
    assert.equal(app.trainQueryDate, '2026-12-20');
    assert.equal(app.trainQueryDateTouched, true);
    presale = { latest_date: latest };
    await app.loadPresale();
    for (const mode of ['holiday', 'daily']) {
        const before = dates.length;
        await app.openForm({ ...route, mode });
        assert.equal(app.trainQueryDateTouched, false);
        assert.equal(app.trainQueryDate, latest);
        assert.deepEqual(dates.slice(before), [latest]);
    }

    app.trainsExpanded = true;
    app.toggleTrain('C2004');
    app.toggleTrain('G6504');
    reply = () => ({ trains: [] });
    for (const [input, expected] of [['2026-12-18', '2026-12-18'], ['2026-12-01', '2026-12-16'],
        ['2027-01-02', latest], ['2026-02-31', latest]]) {
        const before = dates.length;
        await app.changeTrainQueryDate(input);
        assert.deepEqual(dates.slice(before), [expected]);
        assert.equal(app.trainQueryDate, expected);
        assert.ok(app.trainsLoadHint.includes(expected + ' 共 0 趟'));
        assert.match(app.trainsLoadHint, /切换查询日期.*出发.*到达/);
        assert.deepEqual([...app.form.trains], ['C2206', 'G6504']);
    }
    let finishOld;
    reply = () => new Promise(resolve => { finishOld = resolve; });
    const old = app.changeTrainQueryDate('2026-12-23');
    reply = () => ({ trains: [trains[1]] });
    await app.changeTrainQueryDate('2026-12-24');
    finishOld({ trains: [] });
    await old;
    assert.equal(app.trainsLoadHint, '2026-12-24 共 1 趟');
    assert.equal(app.availableTrains[0].train_no, 'T5206');
    assert.equal(app.trainsLoading, false);
    app.toggleTrain('T5206');
    app.login.logged_in = false;
    await app.loadAvailableTrains();
    assert.equal(toast, '需要先扫码登录才能查询车次');
    app.login.logged_in = true;
    reply = () => { throw new Error('模拟失败'); };
    await app.loadAvailableTrains();
    assert.equal(app.trainsLoadHint, '加载失败：模拟失败');
    assert.deepEqual([...app.form.trains], ['C2206', 'G6504', 'T5206']);
    await app.saveForm();
    assert.deepEqual({ ...saved.schedule }, { C2206: '08:01', G6504: '07:50', T5206: '08:01' });

    reply = () => ({ trains });
    for (const [target, expected] of [['2026-12-20', '2026-12-20'], ['2027-01-05', latest],
        ['2026-12-12', '2026-12-16'], ['2026-02-31', latest]]) {
        await app.openForm({ ...route, mode: 'oneshot', expires_at: target });
        assert.equal(app.trainQueryDate, expected);
        assert.equal(dates.at(-1), expected);
    }
    app.trainsExpanded = true;
    app.form.target_date = '2026-12-25';
    await app.onTargetDateChange();
    assert.equal(app.trainQueryDate, '2026-12-25');
    assert.equal(dates.at(-1), '2026-12-25');
    await app.setMode('daily');
    assert.equal(dates.at(-1), latest);
    await app.setMode('oneshot');
    assert.equal(dates.at(-1), '2026-12-25');
    app.form.target_date = '2027-01-05';
    await app.onTargetDateChange();
    assert.equal(dates.at(-1), latest);

    for (const day of ['2026-12-21', latest, '2027-01-05']) {
        app.openCalModal({ iso: day }, 'work');
        Object.assign(app.tempTask, { fromStation: '天津', toStation: '北京南', passengers: ['甲'] });
        await app.openTempTaskForm();
        assert.equal(dates.at(-1), day > latest ? latest : day);
        assert.equal(app.tempTask.trainsHint, day > latest
            ? '2027-01-05 尚未放票，暂按最新可售日 2026-12-29 加载，共 2 趟' : day + ' 共 2 趟');
    }
    app.tempTask.selectedTrains = ['G6504'];
    await app.submitTempTask();
    assert.equal(saved.expires_at, '2027-01-05');
    assert.deepEqual({ ...saved.schedule }, { G6504: '07:50' });
}

async function testTrainQueryRegressions() {
    const source = fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8');
    const trains = [{ train_no: 'G101', from_time: '07:01', to_time: '07:35' },
        { train_no: 'G202', from_time: '08:02', to_time: '08:40' }];
    const future = '2027-01-05';
    function fixture(instant = '2026-12-15T09:30:00+08:00') {
        const state = { instant, dates: [], saved: [], latest: '2026-12-29', reply: () => ({ trains }) };
        class Clock extends Date {
            constructor(...args) { super(...(args.length ? args : [state.instant])); }
            static now() { return Date.parse(state.instant); }
        }
        const sandbox = vm.createContext({ Date: Clock });
        vm.runInContext(source, sandbox);
        const app = state.app = sandbox.trainApp();
        app.stationsByCity = { beijing: ['北京南'], tianjin: ['天津', '滨海'] };
        app.login.logged_in = app.contactsLoaded = true;
        app.refreshRoutes = app.loadPreferences = app.loadCalendarMonth = async () => {};
        app.toastMsg = msg => { state.toast = msg; };
        app.api = async (method, url, body) => {
            if (url === '/api/presale') return state.presale || {
                latest_date: state.latest, advance_days: 14,
            };
            if (url.startsWith('/api/trains?')) {
                state.dates.push(new URL(url, 'http://localhost').searchParams.get('date'));
                return state.reply();
            }
            if (method === 'POST' && url === '/api/routes') {
                state.saved.push(JSON.parse(JSON.stringify(body)));
                return { name: 'test' };
            }
            throw new Error(url);
        };
        return state;
    }
    const checks = {
        async 'P1-1 取消后切日不重新勾选'() {
            const { app, saved } = fixture();
            app.lastTrainsByDirection = { home: ['G101'] };
            await app.openForm();
            await app.loadAvailableTrains();
            assert.deepEqual([...app.form.trains], ['G101']);
            app.toggleTrain('G101');
            await app.changeTrainQueryDate('2026-12-20');
            app.toggleTrain('G202');
            await app.saveForm();
            assert.deepEqual(saved[0].trains, ['G202']);
            assert.deepEqual(saved[0].schedule, { G202: '08:02' });
            await app.openForm();
            await app.loadAvailableTrains();
            assert.deepEqual([...app.form.trains], ['G101']);
            assert.equal(app.trainsSelectionTouched, true);
        },
        async 'P1-2 收起改模式保留发车时刻，换站清除'() {
            const s = fixture();
            const { app, saved } = s;
            await app.openForm();
            await app.changeTrainQueryDate('2026-12-19');
            app.toggleTrain('G101');
            app.trainsExpanded = false;
            s.reply = () => ({ trains: [{ ...trains[0], from_time: '13:11' }, trains[1]] });
            await app.setMode('oneshot');
            app.form.target_date = future;
            await app.onTargetDateChange();
            await app.saveForm();
            assert.deepEqual(saved[0].schedule, { G101: '07:01' });
            assert.equal(saved[0].expires_at, future);
            app.setDirection('home');
            assert.equal(app.form.schedule.G101, '07:01');
            app.setDirection('work');
            assert.deepEqual({ ...app.form.schedule }, {});
            await app.loadAvailableTrains();
            app.toggleTrain('G202');
            assert.equal(app.form.schedule.G202, '08:02');
            app.toggleTrain('G202');
            assert.equal(app.form.schedule.G202, undefined);
            app.form.from = '滨海';
            app.onODChange();
            assert.deepEqual({ ...app.selectedSchedule() }, {});
        },
        async 'P1-3 北京午夜刷新上下限、默认日和日历'() {
            const s = fixture('2026-12-15T23:59:00+08:00');
            const { app } = s;
            await app.loadPresale();
            await app.openForm();
            await app.loadAvailableTrains();
            assert.equal(app.maxQueryDate, '2026-12-29');
            s.latest = '2026-12-30';
            s.instant = '2026-12-16T00:01:00+08:00';
            await app.syncBeijingToday();
            assert.deepEqual([app.minQueryDate, app.maxQueryDate, app.trainQueryDate, s.dates.at(-1)],
                ['2026-12-17', s.latest, s.latest, s.latest]);
            assert.equal(app.calendarCells.find(c => c.iso === s.latest).isOutsidePresale, false);
            await app.changeTrainQueryDate('2026-12-20');
            s.instant = '2026-12-17T00:01:00+08:00';
            s.latest = '2026-12-31';
            await app.syncBeijingToday();
            assert.equal(app.trainQueryDate, '2026-12-20');
            assert.equal(app.maxQueryDate, s.latest);
            assert.equal(app.presaleLoadedDay, '2026-12-17');
        },
        async 'P1-4 换站等待及失败不能提交，重新加载成功才能提交'() {
            const s = fixture();
            const { app } = s;
            app.openCalModal({ iso: future }, 'work');
            await app.openTempTaskForm();
            const t = app.tempTask;
            t.passengers = ['甲'];
            t.selectedTrains = ['G101'];
            t.fromStation = '天津';
            let fail;
            s.reply = () => new Promise((_, reject) => { fail = reject; });
            const pending = app.onTempODChange();
            assert.equal(t.selectedTrains.length, 0);
            assert.equal(t.availableTrains.length, 0);
            assert.equal(t.trainsLoadedFor, null);
            assert.equal(app.canSubmitTempTask, false);
            t.selectedTrains = ['G101'];
            await app.submitTempTask();
            fail(new Error('换站查询失败'));
            await pending;
            assert.equal(t.selectedTrains.length, 0);
            assert.equal(t.trainsLoadedFor, null);
            t.selectedTrains = ['G101'];
            await app.submitTempTask();
            assert.equal(s.saved.length, 0);
            s.reply = () => ({ trains: [] });
            await app.loadTempTrains();
            assert.deepEqual({ ...t.trainsLoadedFor }, { iso: future, from: '天津', to: '北京南', queryDate: s.latest });
            assert.equal(app.canSubmitTempTask, false);
            s.reply = () => ({ trains: [trains[1]] });
            await app.loadTempTrains();
            t.selectedTrains = ['G202'];
            assert.equal(app.canSubmitTempTask, true);
            t.toStation = '北京';
            await app.submitTempTask();
            assert.equal(s.saved.length, 0);
            t.toStation = '北京南';
            await app.submitTempTask();
            assert.equal(s.saved[0].from, '天津');
            assert.deepEqual(s.saved[0].schedule, { G202: '08:02' });
        },
        async 'P2-1 四地同一时刻按北京日期'() {
            const original = process.env.TZ;
            try {
                for (const zone of ['UTC', 'America/Los_Angeles', 'Asia/Shanghai', 'Pacific/Auckland']) {
                    process.env.TZ = zone;
                    for (const instant of ['2026-12-14T16:15:00Z', '2026-12-15T15:45:00Z']) {
                        const { app } = fixture(instant);
                        assert.deepEqual([app.minQueryDate, app.minTemporaryDate, app.maxQueryDate],
                            ['2026-12-16', '2026-12-29', '2026-12-29'], zone + ' ' + instant);
                        assert.equal(app.clampTrainQueryDate('2026-12-16'), '2026-12-16');
                    }
                }
            } finally {
                if (original === undefined) delete process.env.TZ;
                else process.env.TZ = original;
            }
        },
        async 'P2-2 预售期缩短，两个弹窗都重查且旧结果失效'() {
            for (const calendar of [false, true]) {
                const s = fixture();
                const { app } = s;
                let finish, release;
                s.presale = new Promise(resolve => { finish = resolve; });
                const pending = app.loadPresale();
                if (calendar) app.openCalModal({ iso: future }, 'work');
                else await app.openForm();
                s.reply = () => new Promise(resolve => { release = resolve; });
                const old = calendar ? app.openTempTaskForm() : app.changeTrainQueryDate('2026-12-29');
                s.reply = () => ({ trains: [trains[1]] });
                finish({ latest_date: '2026-12-27', advance_days: 12 });
                await pending;
                release({ trains: [trains[0]] });
                await old;
                assert.deepEqual(s.dates, ['2026-12-29', '2026-12-27']);
                if (calendar) {
                    assert.equal(app.tempTask.trainsLoadedFor.queryDate, '2026-12-27');
                    assert.match(app.tempTask.trainsHint, /最新可售日 2026-12-27/);
                    assert.equal(app.tempTask.availableTrains[0].train_no, 'G202');
                } else {
                    assert.equal(app.trainQueryDate, '2026-12-27');
                    assert.equal(app.trainQueryDateTouched, true);
                    assert.match(s.toast, /调整/);
                    assert.equal(app.availableTrains[0].train_no, 'G202');
                }
            }
        },
        async 'P2-3 关窗、重开及收起后丢弃旧回包'() {
            const s = fixture();
            const { app } = s;
            app.openCalModal({ iso: '2026-12-29' }, 'work');
            let release;
            s.reply = () => new Promise(resolve => { release = resolve; });
            const old = app.openTempTaskForm();
            app.closeCalModal();
            app.openCalModal({ iso: future }, 'home');
            release({ trains });
            await old;
            const t = app.tempTask;
            assert.equal(t.availableTrains.length, 0);
            assert.equal(t.trainsHint, '');
            assert.equal(t.trainsLoading, false);
            assert.equal(t.trainsLoadedFor, null);
            let fail;
            s.reply = () => new Promise((_, reject) => { fail = reject; });
            const late = app.openTempTaskForm();
            app.closeTempTaskForm();
            s.reply = () => ({ trains: [trains[1]] });
            await app.openTempTaskForm();
            fail(new Error('旧请求失败'));
            await late;
            assert.equal(t.availableTrains[0].train_no, 'G202');
            assert.match(t.trainsHint, /共 1 趟/);
            app.closeTempTaskForm();
            assert.equal(t.trainsLoadedFor, null);
            assert.equal(t.availableTrains.length, 0);
        },
    };
    const failures = [];
    for (const [name, check] of Object.entries(checks)) {
        try { await check(); }
        catch (error) { failures.push(name + '\n' + error.stack); }
    }
    assert.equal(failures.length, 0, failures.join('\n'));
}

async function main() {
    await testTrainQueryRegressions();
    await testTrainQueryDates();
    const app = context.trainApp();
    app.presaleAdvanceDays = 14;
    app.saleTimes = { 北京南: '12:45:00', 天津: '16:00:00' };
    app._sleep = async () => {};
    app.toastMsg = () => {};
    app.loadGrabHistory = () => {};
    app.loadCalendarMonth = async () => {};

    const todayTarget = isoOffset(14);      // 今日开抢
    const tomorrowTarget = isoOffset(15);   // 明日开抢
    const endedTempDate = isoOffset(10);    // 起售日已过
    const activeTempDate = isoOffset(18);   // 未结束的临时任务

    app.routes = [
        {
            name: 'home-holiday',
            mode: 'holiday',
            direction: 'home',
            from: '北京南',
            to: '天津',
            trains: ['C2001'],
            seats: ['二等座', '一等座'],
            choose_seats: 'F',
            passengers: ['张三'],
            start_at: '12:45:00',
            next_target_date: todayTarget,
            expires_at: isoOffset(5),
            enabled: true,
        },
        {
            name: 'temp-ended',
            mode: 'oneshot',
            direction: 'home',
            from: '北京南',
            to: '滨海',
            trains: ['C2595'],
            seats: ['二等座'],
            passengers: ['张三'],
            expires_at: endedTempDate,
            enabled: false,
        },
        {
            name: 'temp-active',
            mode: 'oneshot',
            direction: 'home',
            from: '北京南',
            to: '天津',
            trains: ['C2003'],
            seats: ['二等座'],
            choose_seats: 'A',
            passengers: ['张三', '李四'],
            start_at: '12:45:00',
            expires_at: activeTempDate,
            enabled: true,
        },
        {
            name: 'work-daily',
            mode: 'daily',
            direction: 'work',
            from: '天津',
            to: '北京南',
            trains: ['C2002'],
            seats: ['二等座'],
            passengers: ['张三'],
            next_target_date: tomorrowTarget,
            expires_at: isoOffset(45),
            enabled: true,
        },
    ];

    // 1. 生效任务与已结束临时任务自动拆分
    assert.deepEqual(app.activeRoutes.map(r => r.name), ['home-holiday', 'temp-active', 'work-daily']);
    assert.deepEqual(app.endedTemporaryRoutes.map(r => r.name), ['temp-ended']);

    // 2. 乘车人/席别、下次开抢时刻、到期剩余天数
    assert.equal(app.routePassengerSeatSummary(app.routes[0]), '张三 · 二等座/一等座(F)');
    assert.equal(app.routePassengerSeatSummary(app.routes[2]), '张三、李四 · 二等座(A)');
    const trigToday = app.routeTriggerSummary(app.routes[0]);
    assert.equal(trigToday.text, '今日 12:45 开抢');
    assert.equal(trigToday.highlight, true);
    const trigTomorrow = app.routeTriggerSummary(app.routes[3]);
    assert.equal(trigTomorrow.text, '明日 16:00 开抢');
    assert.equal(trigTomorrow.highlight, false);
    const expSoon = app.routeExpirySummary(app.routes[0]);
    assert.equal(expSoon.text, '剩 5 天到期');
    assert.equal(expSoon.warn, true);
    assert.equal(app.routeExpirySummary(app.routes[2]), null);

    // 3. 一键清理已结束临时任务
    const deleted = [];
    app.api = async (method, url) => {
        if (method === 'DELETE') {
            deleted.push(url);
            return { ok: true };
        }
        return {};
    };
    app.refreshRoutes = async () => {
        app.routes = app.routes.filter(r => r.name !== 'temp-ended');
    };
    confirmCalls = [];
    await app.clearEndedTemporaryRoutes();
    assert.equal(confirmCalls.length, 1);
    assert.deepEqual(deleted, ['/api/routes/temp-ended']);
    assert.equal(app.endedTemporaryRoutes.length, 0);

    // 4. 点试跑不弹 confirm，轮询拿到新记录后直接弹出结果框
    confirmCalls = [];
    let historyReads = 0;
    const apiCalls = [];
    app.api = async (method, url) => {
        apiCalls.push(`${method} ${url}`);
        if (method === 'GET' && url.startsWith('/api/grab-history')) {
            historyReads++;
            if (historyReads === 1) {
                return { history: [{ id: 'old-1', route_name: 'home-holiday', dry_run: true, status: 'dry_run_ok' }] };
            }
            if (historyReads === 2) {
                return { history: [{ id: 'old-1', route_name: 'home-holiday', dry_run: true, status: 'dry_run_ok' }] };
            }
            return {
                history: [
                    { id: 'old-1', route_name: 'home-holiday', dry_run: true, status: 'dry_run_ok' },
                    {
                        id: 'new-2',
                        route_name: 'home-holiday',
                        dry_run: true,
                        status: 'dry_run_ok',
                        target_date: todayTarget,
                        from: '北京南',
                        to: '天津',
                        summary: '试跑通过：查到 12 趟车，符合条件的票源 2 个',
                    },
                ],
            };
        }
        if (method === 'POST' && url.includes('/run?dry_run=true')) {
            return { ok: true };
        }
        if (method === 'DELETE') {
            return { ok: true };
        }
        return {};
    };
    await app.runNow('home-holiday', true);
    assert.equal(confirmCalls.length, 0, '试跑不应弹 confirm 确认框');
    assert.equal(app.dryRunningRoutes['home-holiday'], undefined, '试跑结束后应解除加载状态');
    assert.equal(app.dryRunModal.open, true);
    assert.equal(app.dryRunModal.entry.statusLabel, '试跑通过');
    assert.match(app.dryRunModal.entry.summary, /试跑通过/);

    // 5. 日历弹窗列出当日临时任务并支持直接删除
    app.openCalModal({
        iso: activeTempDate,
        isPast: false,
        isWorkdayCell: true,
        naturalHome: false,
        naturalWork: false,
        effectiveHome: true,
        effectiveWork: false,
        holidayName: null,
        isLieu: false,
    }, 'home');
    assert.equal(app.calModal.tempRoutes.length, 1);
    assert.equal(app.calModal.tempRoutes[0].name, 'temp-active');
    app.refreshRoutes = async () => {
        app.routes = app.routes.filter(r => r.name !== 'temp-active');
    };
    await app.deleteTempRouteInCalModal('temp-active');
    assert.equal(app.calModal.tempRoutes.length, 0);

    // 6. 按 Esc 键按层级关闭弹窗（扫码框关闭时应调用 closeLogin）
    let loginClosed = 0;
    app.closeLogin = () => { loginClosed++; app.showLogin = false; };
    app.showHelp = true;
    app.showLogin = true;
    app.dryRunModal.open = true;
    assert.equal(app.calModal.open, true);
    app.onEscapeKey();
    assert.equal(app.dryRunModal.open, false);
    assert.equal(app.showLogin, true);
    app.onEscapeKey();
    assert.equal(loginClosed, 1);
    assert.equal(app.showLogin, false);
    assert.equal(app.calModal.open, true);
    app.onEscapeKey();
    assert.equal(app.calModal.open, false);
    assert.equal(app.showHelp, true);
    app.onEscapeKey();
    assert.equal(app.showHelp, false);

    const calendar = context.trainApp();
    calendar.calendar = {year: 2026, month: 12};
    calendar.routes = [{name: 'morning', direction: 'work', mode: 'daily'}];
    calendar.api = async () => ({history: []});
    async function checkPlan(iso, expected) {
        const cell = calendar.calendarCells.find(c => c.iso === iso);
        assert.deepEqual(Array.from(cell.marks, mark => mark.text), expected);
        await calendar.openDayDetail(iso);
        assert.equal(calendar.dayDetail.kindLabel, expected.join(' · '));
        return cell;
    }
    const tuesday = '2026-12-15', saturday = '2026-12-19';
    await checkPlan(tuesday, ['按计划上班']);
    await checkPlan(saturday, []);
    calendar.overrideMap[saturday] = {morning: 'force'};
    await checkPlan(saturday, ['临时加抢上班']);
    calendar.overrideMap[tuesday] = {morning: 'skip'};
    const skipped = await checkPlan(tuesday, ['上班已跳过']);
    assert.match(skipped.marks[0].cls, /cal-mark-skip/);
    calendar.openCalModal({...skipped, isPast: false}, 'work');
    assert.equal(calendar.calModal.naturalLabel, '上班已跳过');
    calendar.routes.push({name: 'later', direction: 'work', mode: 'daily'});
    await checkPlan(tuesday, ['按计划上班', '部分上班任务已跳过']);
    calendar.overrideMap = {};
    calendar.holidayMap[saturday] = {is_lieu: true, holiday_name: '调休'};
    await checkPlan(saturday, ['按计划上班']);
    calendar.holidayMap[tuesday] = {kind: 'return', holiday_name: '假期'};
    calendar.routes.push({name: 'return', direction: 'work', mode: 'holiday'});
    await checkPlan(tuesday, ['按计划上班']);
    calendar.routes.push({name: 'extra', direction: 'work', mode: 'oneshot', expires_at: tuesday});
    calendar.overrideMap[tuesday] = {extra: 'force'};
    await checkPlan(tuesday, ['按计划上班', '临时加抢上班']);
    calendar.holidayMap = {};
    calendar.overrideMap = {};
    calendar.presaleAdvanceDays = 14;
    calendar.routes = [
        {name: 'last-day', mode: 'daily', direction: 'work', expires_at: '2026-12-01'},
        {name: 'off', mode: 'daily', direction: 'home', enabled: false},
    ];
    await checkPlan(tuesday, ['按计划上班']); // 起售日刚好是任务的截止日。
    await checkPlan('2026-12-16', []);

    for (const [response, expected] of [
        [{ ok: true, status: 200, json: async () => ({ gate_enabled: true }) }, '/gate'],
        [{ ok: true, status: 200, json: async () => ({ gate_enabled: false }) }, '/auth.html'],
        [{ ok: true, status: 200, json: async () => ({ gate_enabled: 'true' }) }, '/auth.html'],
        [{ ok: false, status: 401, headers: { get: name => name === 'X-Auth-Required' ? 'gate' : null } }, '/gate'],
        [{ ok: false, status: 500 }, '/auth.html'],
        [{ ok: true, status: 200, json: async () => { throw Error(); } }, '/auth.html'],
        [null, '/auth.html'],
    ]) {
        let destination;
        context.window = { location: { replace: url => { destination = url; } } };
        context.fetch = async () => { if (!response) throw Error(); return response; };
        await app.webappLogout();
        assert.equal(destination, expected);
    }

    // 7. 移动端辅助契约：精简状态标签、日期短方向标、当日详情快捷改计划、弹窗滚动锁
    assert.equal(app.mobileStatusLabel({ label: '已购买', count: 2 }), '已购');
    assert.equal(app.mobileStatusCount({ label: '已购买', count: 2 }), '×2');
    assert.equal(app.mobileStatusLabel({ label: '待支付', count: 1, countText: '1 笔' }), '待付');
    assert.equal(app.mobileStatusCount({ label: '待支付', count: 1, countText: '1 笔' }), '');
    assert.equal(app.mobileStatusCount({ label: '待支付', count: 3, countText: '3 笔' }), '×3');
    assert.equal(app.mobileStatusCount({ label: '待支付', count: null, countText: '笔数待核实' }), '');
    for (const [full, short] of [
        ['候补中', '候补'], ['抢票已暂停', '暂停'],
        ['无可买余票', '无票'], ['未抢到票', '未中'], ['已改签', '改签'],
        ['已退票', '退票'], ['登录失效', '失效'], ['执行异常', '异常'],
        ['订单待核实', '待核'], ['未查到有效订单', '无单'], ['计划已跳过', '跳过'],
        ['候补已处理', '候毕'], ['未知新状态', '未知'],
    ]) {
        assert.equal(app.mobileStatusLabel({ label: full }), short);
    }
    assert.equal(app.mobileStatusLabel(null), '');

    assert.deepEqual(
        Array.from(app.mobileCellMarks({ marks: [{ text: '按计划回家', cls: 'cal-mark-out' }] }), m => ({ text: m.text, cls: m.cls })),
        [{ text: '回', cls: 'cal-mark-out' }],
    );
    assert.deepEqual(
        Array.from(app.mobileCellMarks({ marks: [
            { text: '按计划上班', cls: 'cal-mark-ret' },
            { text: '临时加抢上班', cls: 'cal-mark-ret cal-mark-force' },
            { text: '部分上班任务已跳过', cls: 'cal-mark-ret cal-mark-skip' },
        ] }), m => ({ text: m.text, cls: m.cls })),
        [{ text: '班', cls: 'cal-mark-ret cal-mark-force' }],
    );
    assert.deepEqual(
        Array.from(app.mobileCellMarks({ marks: [{ text: '上班已跳过', cls: 'cal-mark-ret cal-mark-skip' }] }), m => ({ text: m.text, cls: m.cls })),
        [{ text: '班', cls: 'cal-mark-ret cal-mark-skip' }],
    );

    const modalClasses = new Set();
    context.document = {
        body: {
            classList: {
                toggle(name, force) {
                    if (force) modalClasses.add(name);
                    else modalClasses.delete(name);
                },
            },
        },
    };
    const lockApp = context.trainApp();
    assert.equal(lockApp.hasOpenModal, false);
    assert.equal(lockApp.syncBodyScrollLock(), false);
    assert.equal(modalClasses.has('modal-open'), false);
    lockApp.showForm = true;
    assert.equal(lockApp.hasOpenModal, true);
    assert.equal(lockApp.syncBodyScrollLock(), true);
    assert.equal(modalClasses.has('modal-open'), true);
    lockApp.onEscapeKey();
    assert.equal(lockApp.hasOpenModal, false);
    assert.equal(lockApp.syncBodyScrollLock(), false);
    assert.equal(modalClasses.has('modal-open'), false);
    lockApp.dryRunModal.open = true;
    lockApp.syncBodyScrollLock();
    assert.equal(modalClasses.has('modal-open'), true);
    lockApp.destroy();
    assert.equal(modalClasses.has('modal-open'), false);

    // 当日详情快捷改计划桥接：未来日期切入日历操作弹窗，过去日期自动忽略
    const bridgeApp = context.trainApp();
    bridgeApp.api = async () => ({ history: [] });
    bridgeApp.routes = [
        { name: 'home-h', mode: 'holiday', direction: 'home', from: '北京南', to: '天津', trains: ['C2001'], seats: ['二等座'], passengers: ['张三'], enabled: true },
        { name: 'work-d', mode: 'daily', direction: 'work', from: '天津', to: '北京南', trains: ['C2002'], seats: ['二等座'], passengers: ['张三'], enabled: true },
    ];
    const futureIso = isoOffset(16);
    const pastIso = isoOffset(-3);
    await bridgeApp.openDayDetail(futureIso);
    assert.equal(bridgeApp.showDayDetail, true);
    assert.equal(bridgeApp.dayDetail.isPast, false);
    bridgeApp.openCalModalFromDayDetail('home');
    assert.equal(bridgeApp.showDayDetail, false);
    assert.equal(bridgeApp.calModal.open, true);
    assert.equal(bridgeApp.calModal.iso, futureIso);
    assert.equal(bridgeApp.calModal.direction, 'home');
    bridgeApp.closeCalModal();
    await bridgeApp.openDayDetail(pastIso);
    assert.equal(bridgeApp.dayDetail.isPast, true);
    bridgeApp.openCalModalFromDayDetail('work');
    assert.equal(bridgeApp.showDayDetail, true, '过去日期不得切入日历修改弹窗');
    assert.equal(bridgeApp.calModal.open, false);

    // 页面模板和静态脚本同时更新，避免旧浏览器继续使用原来的显示规则。
    const html = fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8');
    assert.match(html, /v0\.8\.35/);
    assert.match(html, /\/app\.js\?v=24/);
    assert.match(html, /查询日期\s*<input type="date" x-model="trainQueryDate"\s+:min="minQueryDate" :max="maxQueryDate"\s+@change="changeTrainQueryDate\(\$event.target.value\)"/);
    assert.match(html, /x-model="form.target_date"[^>]*@change="onTargetDateChange\(\)"/);
    assert.match(html, /\.train-query-tools\s*\{[^}]*flex-wrap:\s*wrap/);
    assert.match(html, /@media \(max-width: 768px\)[\s\S]*?input\[type=date\][^{]*\{[^}]*font-size:\s*16px/);
    assert.match(html, /x-text="tempTask.trainsHint"/);
    assert.equal((html.match(/@change="[^"]*onTempODChange\(\)"/g) || []).length, 2);
    assert.match(html, /:disabled="tempTask.trainsLoading \|\| !canSubmitTempTask"/);
    assert.match(html, /@click="closeTempTaskForm\(\)"/);
    assert.match(html, /viewport-fit=cover/);
    assert.match(html, /x-effect="syncBodyScrollLock\(hasOpenModal\)"/);
    assert.match(html, /class="route-cards-mobile"/);
    assert.match(html, /class="cal-mobile-legend"/);
    assert.match(html, /class="day-quick-plan" x-show="!dayDetail\.isPast"/);
    assert.match(html, /openCalModalFromDayDetail\('home'\)/);
    assert.match(html, /openCalModalFromDayDetail\('work'\)/);
    assert.match(html, /mobileStatusLabel\(cell\.status\)/);
    assert.match(html, /mobileCellMarks\(cell\)/);
    assert.equal((html.match(/class="sheet-handle"/g) || []).length, 7, '全部 7 类弹窗均须含底部抽屉拖拽条');
    assert.equal((html.match(/class="modal-head"/g) || []).length, 7, '全部 7 类弹窗均须含吸顶标题区');
    assert.equal((html.match(/class="modal-body"/g) || []).length, 7, '全部 7 类弹窗均须含独立滚动正文区');
    assert.equal((html.match(/class="modal-foot/g) || []).length, 7, '全部 7 类弹窗均须含吸底操作栏');
    assert.equal((html.match(/class="modal-close-x"/g) || []).length, 7, '全部 7 类弹窗均须含右上角关闭按钮');
    assert.match(html, /font-size:\s*16px\s*!important/);
    assert.match(html, /env\(safe-area-inset-bottom\)/);
    assert.match(html, /class="route-table-scroll"/, '电脑端 8 列表格必须完整保留');
    assert.match(html, /x-if="showLogin && login\.qr_path"/);
    assert.doesNotMatch(html, /x-if="login\.qr_path"/);
    assert.doesNotMatch(html, /x-init="init\(\)"/); // Alpine 会自动调用 init，避免并发补发两份会话。
    assert.match(html, />打开 12306 授权<\/a>/);
    assert.doesNotMatch(html, /打开 12306 授权（实验）/);
    assert.match(html, /复制授权链接/);
    assert.match(html, /copyQrAuthUrl\(\)/);
    assert.match(html, /cal-refresh-btn/);
    assert.match(html, /@click="loadOrders\(true\)"/);
    assert.match(html, /:disabled="ordersLoading"/);
    assert.match(html, /ordersLoading \? '刷新中…' : '刷新订单'/);
    assert.match(html, /当前账号仍在线；扫码成功后将换用新会话，直接关闭不影响现有登录。/);
    assert.match(html, /\.cal-status-info\s*\{\s*background:\s*#e8f0fe;\s*color:\s*#1967d2;\s*\}/);
    assert.match(html, /check\.state === 'skip' \? '当天计划已跳过' : '抢票已暂停，需核实'/);
    assert.doesNotMatch(html, /开抢前核对时刻/);
    assert.match(html, /cal-status-pending[^>]*>抢票已暂停<\/span>/);
    assert.match(html, /x-text="g\.candidate\.status_label"/);
    assert.match(html, /x-text="g\.candidate\.verification_hint"/);
    assert.match(html, /x-text="t\.paymentHint"/);
    assert.match(html, /@keydown\.escape\.window="onEscapeKey\(\)"/);
    assert.match(html, /me\.logged_in && me\.bound_user_name && !login\.logged_in/);

    const authHtml = fs.readFileSync(path.join(staticDir, 'auth.html'), 'utf8');
    assert.match(authHtml, /viewport-fit=cover/);
    assert.match(authHtml, /width:\s*188px;\s*height:\s*188px;/);
    assert.match(authHtml, /font-size:\s*16px/);
    assert.match(authHtml, /env\(safe-area-inset-bottom\)/);

    const gatePy = fs.readFileSync(path.join(__dirname, '../app/access_gate.py'), 'utf8');
    assert.match(gatePy, /viewport-fit=cover/);
    assert.match(gatePy, /\.input-group input\s*\{\s*font-size:\s*16px;\s*\}/);
    assert.match(gatePy, /env\(safe-area-inset-bottom\)/);

    console.log('控制台信息展示、移动端竖屏契约、试跑弹窗、日历临时任务管理及 Esc 关闭：全部通过');
}

main().catch(error => { console.error(error); process.exitCode = 1; });
