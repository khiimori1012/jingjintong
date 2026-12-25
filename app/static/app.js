function beijingIsoDate(offsetDays = 0, now = new Date()) {
    const date = new Date(now.getTime() + 8 * 3600_000);
    date.setUTCDate(date.getUTCDate() + offsetDays);
    return date.toISOString().slice(0, 10);
}

function addCalendarDays(iso, days) {
    const date = new Date(iso + 'T00:00:00Z');
    date.setUTCDate(date.getUTCDate() + days);
    return date.toISOString().slice(0, 10);
}

function trainApp() {
    const beijingToday = beijingIsoDate();
    const app = {
        routes: [],
        login: { logged_in: false, in_progress: false, result: null, qr_path: null, qr_auth_url: null, user_name: null },
        qrAuthCopied: false,
        qrAuthFallbackVisible: false,
        _qrAuthCopyTimer: null,
        _gateRedirecting: false,
        // webapp 鉴权（邀请码 → session）状态。跟 12306 登录是两层独立。
        me: {
            logged_in: false, user_id: null, invite_code: null,
            bound_user_name: null, is_owner: false,
            owner_claimed: false,
        },
        showForm: false,
        formSaving: false,
        showLogin: false,
        showHelp: false,
        form: emptyForm(),
        saleTimes: {},
        beijingToday,
        presaleLoadedDay: '',
        _presaleLoadingDay: '',
        _presaleReqSeq: 0,
        presaleAdvanceDays: 14,
        presaleLatestDate: '',
        trainQueryDate: '',
        trainQueryDateTouched: false,
        trainsSelectionTouched: false,
        stationsByCity: { beijing: [], tianjin: [], all: [] },
        availableTrains: [],
        trainsLoading: false,
        trainsLoadHint: '',
        _trainsReqSeq: 0,
        _tempTrainsReqSeq: 0,
        _toastTimer: null,
        _visibilityHandler: null,
        contacts: [],
        contactsLoaded: false,
        contactsLoading: false,
        passengersExpanded: false,
        trainsExpanded: false,
        lastPassengers: [],
        lastForm: {},
        lastTrainsByDirection: {},
        calendar: { year: Number(beijingToday.slice(0, 4)), month: Number(beijingToday.slice(5, 7)) },
        holidayMap: {},  // iso → { kind, is_special, holiday_name, is_lieu, is_fallback }
        overrideMap: {}, // iso → { <route_name>: 'skip'|'force' }
        ordersByDate: {}, // iso → [ticket records]
        orders: { fetched_at: null, count: 0, warning: '', night_paused: false },
        ordersLoaded: false,
        orderChecks: {},
        tripChecks: [],
        ordersCheckError: '',
        ordersLoading: false,
        calendarRefreshing: false,
        ordersPoll: null,
        grabHistoryByDate: {}, // iso(target_date) → [grab history entries]
        nowTick: Date.now(), // 每 30 秒推一次，驱动 loginFreshness 等 reactive 计算
        showDayDetail: false,
        dayDetail: { iso: null, dateLabel: '', kindLabel: '', holidayName: '',
                     statusLabel: '', statusCls: '', isPast: true,
                     effectiveHome: false, effectiveWork: false,
                     homeRouteCount: 0, workRouteCount: 0,
                     tickets: [], grabs: [], tripChecks: [] },
        // 日历 +回家/+上班/−回家/−上班 弹窗：把动作绑定到具体路线
        calModal: {
            open: false,
            iso: '',
            direction: 'home',
            intent: 'fire',          // 'fire'(加) | 'skip'(减)；点击意图决定全局动作
            cellLabel: '',
            holidayLabel: '',
            naturalLabel: '',
            directionLabel: '',
            rows: [],                // 匹配任务（同方向 enabled、非 oneshot），默认 included=true
            tempRoutes: [],          // 当天该方向未结束的临时任务（mode=oneshot）
            saving: false,
        },
        endedRoutesExpanded: false,
        cleaningEndedRoutes: false,
        dryRunningRoutes: {},
        dryRunModal: { open: false, entry: null, routeName: '' },
        _destroyed: false,
        // 临时任务（mode=oneshot）的内嵌表单
        tempTask: null,
        calendarHasFallback: false,
        holidayMaxDate: '',  // 已收录的最后一天，用于任务截止日期上限
        downloadedCalendarYears: 0,
        qrUrl: '/api/login/qr.png',
        qrTimestamp: Date.now(),
        toast: '',
        loginPoll: null,
        qrPoll: null,
        routesPoll: null,
        notify: { channels: [], all_channels: [], events: [], allowed: true },
        notifyTesting: false,
        showNotifyConfig: false,
        notifySaving: false,
        notifyForm: {
            serverchan_key: '',
            events: [], persisted: false, allowed: true,
        },
        // SendKey 编辑状态：empty=尚未配置 / kept=已配置保留 / editing=正在输入新值 / clearing=保存后清空
        notifyKeyMode: 'empty',
        notifySecretPlaceholder: '__unchanged__',
        // 用于 modal 里展示的事件清单顺序
        NOTIFY_EVENTS_ALL: [
            { key: 'success',           label: '抢票成功' },
            { key: 'failed',            label: '未抢到票' },
            { key: 'error',             label: '抢票异常' },
            { key: 'login',             label: '登录失效' },
            { key: 'network',           label: '网络持续异常' },
            { key: 'payment_pending',   label: '未支付提醒' },
            { key: 'candidate_success', label: '候补成功' },
            { key: 'candidate_submitted', label: '候补已提交' },
            { key: 'candidate_failed', label: '候补提交失败' },
            { key: 'candidate_ended', label: '候补未兑现或结束' },
            { key: 'train_update', label: '车次或预售期变化' },
            { key: 'route_expiring',   label: '路线即将过期' },
            { key: 'calendar_outdated', label: '节假日数据待更新' },
        ],

        get activeRoutes() {
            return (this.routes || []).filter(r => !this.isTemporaryEnded(r));
        },
        get endedTemporaryRoutes() {
            return (this.routes || []).filter(r => this.isTemporaryEnded(r));
        },
        get fromOptions() {
            if (this.form.direction === 'home') return this.stationsByCity.beijing;
            if (this.form.direction === 'work') return this.stationsByCity.tianjin;
            return this.stationsByCity.all;
        },
        get minTemporaryDate() {
            return addCalendarDays(this.beijingToday, this.presaleAdvanceDays);
        },
        get minQueryDate() {
            return addCalendarDays(this.beijingToday, 1);
        },
        get maxQueryDate() {
            const end = isCalendarDate(this.presaleLatestDate) ? this.presaleLatestDate : this.minTemporaryDate;
            const start = this.minQueryDate;
            return end < start ? start : end;
        },
        resolveDefaultTrainQueryDate(mode, targetDate) {
            if (mode !== 'oneshot' || !isCalendarDate(targetDate)) return this.maxQueryDate;
            return this.limitQueryDate(targetDate);
        },
        clampTrainQueryDate(iso) {
            return isCalendarDate(iso)
                ? this.limitQueryDate(iso)
                : this.resolveDefaultTrainQueryDate(this.form.mode, this.form.target_date);
        },
        limitQueryDate(iso) {
            const start = this.minQueryDate;
            const end = this.maxQueryDate;
            return iso < start ? start : iso > end ? end : iso;
        },
        get toOptions() {
            if (this.form.direction === 'home') return this.stationsByCity.tianjin;
            if (this.form.direction === 'work') return this.stationsByCity.beijing;
            return this.stationsByCity.all;
        },
        get seatMapLayout() {
            const s = this.form.seats[0];
            if (s === '二等座') return ['A', 'B', 'C', 'aisle', 'D', 'F'];
            if (s === '一等座') return ['A', 'C', 'aisle', 'D', 'F'];
            return null;
        },
        get notifyConfiguredCount() {
            return (this.notify.all_channels || []).filter(c => c.enabled).length;
        },
        get hasOpenModal() {
            return !!(
                this.showForm
                || this.showLogin
                || this.showHelp
                || this.showDayDetail
                || this.showNotifyConfig
                || (this.calModal && this.calModal.open)
                || (this.dryRunModal && this.dryRunModal.open)
            );
        },
        syncBodyScrollLock(locked) {
            const isLocked = locked === undefined ? this.hasOpenModal : !!locked;
            if (typeof document !== 'undefined' && document.body && document.body.classList) {
                document.body.classList.toggle('modal-open', isLocked);
            }
            return isLocked;
        },
        mobileStatusLabel(status) {
            const raw = typeof status === 'string' ? status : (status && status.label) || '';
            if (!raw) return '';
            const shortMap = {
                '已购买': '已购',
                '待支付': '待付',
                '候补中': '候补',
                '抢票已暂停': '暂停',
                '无可买余票': '无票',
                '未抢到票': '未中',
                '已改签': '改签',
                '已退票': '退票',
                '登录失效': '失效',
                '执行异常': '异常',
                '订单待核实': '待核',
                '未查到有效订单': '无单',
                '候补已处理': '候毕',
                '候补待核实': '待核',
                '计划已跳过': '跳过',
                '已取消': '取消',
                '已作废': '作废',
                '支付失败': '失付',
                '付款失败': '失付',
            };
            return shortMap[raw] || raw.slice(0, 2);
        },
        mobileStatusCount(status) {
            if (!status || typeof status !== 'object') return '';
            return (typeof status.count === 'number' && status.count > 1) ? ('×' + status.count) : '';
        },
        mobileCellMarks(cell) {
            const marks = (cell && Array.isArray(cell.marks)) ? cell.marks : [];
            const out = [];
            for (const [dirCls, shortText] of [['cal-mark-out', '回'], ['cal-mark-ret', '班']]) {
                const group = marks.filter(m => m && typeof m.cls === 'string' && m.cls.includes(dirCls));
                if (!group.length) continue;
                const active = group.filter(m => !m.cls.includes('cal-mark-skip'));
                if (active.length > 0) {
                    const forced = active.some(m => m.cls.includes('cal-mark-force'));
                    out.push({ text: shortText, cls: dirCls + (forced ? ' cal-mark-force' : '') });
                } else {
                    out.push({ text: shortText, cls: dirCls + ' cal-mark-skip' });
                }
            }
            return out;
        },
        get visibleNotifyEvents() {
            return this.NOTIFY_EVENTS_ALL;
        },
        get notifyButtonTitle() {
            const all = this.notify.all_channels || [];
            if (all.length === 0) return '通知配置（加载中…）';
            const enabled = all.filter(c => c.enabled).map(c => c.label);
            const lines = [];
            lines.push(enabled.length > 0
                ? '已启用渠道：' + enabled.join(' / ')
                : '尚未配置任何渠道');
            const subbed = (this.notify.events || []).filter(e => e.subscribed).map(e => e.label);
            if (subbed.length > 0) lines.push('订阅事件：' + subbed.join(' / '));
            lines.push('点击打开通知配置');
            return lines.join('\n');
        },
        _calendarPlan(iso) {
            const saleDate = new Date(iso + 'T00:00:00');
            const isWeekend = [0, 6].includes(saleDate.getDay());
            const holiday = this.holidayMap[iso];
            const isWorkday = !!holiday?.is_lieu || (!isWeekend && !holiday?.holiday_name);
            saleDate.setDate(saleDate.getDate() - this.presaleAdvanceDays);
            const saleDay = this._isoLocal(saleDate);
            const overrides = this.overrideMap[iso] || {};
            // 常规任务的截止日按起售日比较，临时任务指定的是乘车日。
            const routes = this.routes.filter(r => r.enabled !== false && (!r.expires_at ||
                (r.mode === 'oneshot' ? r.expires_at === iso : r.expires_at >= saleDay)));
            const summarize = (direction, holidayKind, label, cls) => {
                const rows = routes.filter(r => r.direction === direction).map(route => {
                    const natural = route.mode === 'daily' ? isWorkday
                        : route.mode !== 'oneshot' && holiday?.kind === holidayKind;
                    return {route, natural, override: overrides[route.name] || null};
                });
                const planned = rows.some(r => r.natural && r.override !== 'skip');
                const added = rows.some(r => !r.natural && r.override === 'force');
                const skipped = rows.some(r => r.natural && r.override === 'skip');
                const effective = planned || added;
                const marks = [];
                if (planned) marks.push({text: '按计划' + label, cls});
                if (added) marks.push({text: '临时加抢' + label, cls: cls + ' cal-mark-force'});
                if (skipped) marks.push({text: effective ? '部分' + label + '任务已跳过' : label + '已跳过',
                                         cls: cls + ' cal-mark-skip'});
                return {rows, marks, effective};
            };
            return {isWeekend,
                home: summarize('home', 'outbound', '回家', 'cal-mark-out'),
                work: summarize('work', 'return', '上班', 'cal-mark-ret')};
        },

        // 日历 6×7 = 42 个格，从月首所在那一周的周一起
        get calendarCells() {
            const { year, month } = this.calendar;
            const firstOfMonth = new Date(year, month - 1, 1);
            const startDate = new Date(year, month - 1, 1 - ((firstOfMonth.getDay() + 6) % 7));
            const todayIso = this.beijingToday;
            const presaleEndIso = this.maxQueryDate;
            const cells = [];
            for (let i = 0; i < 42; i++) {
                const d = new Date(startDate);
                d.setDate(d.getDate() + i);
                const iso = this._isoLocal(d);
                const m = this.holidayMap[iso];
                const plan = this._calendarPlan(iso);
                cells.push({
                    iso,
                    day: d.getDate(),
                    isCurrentMonth: d.getMonth() + 1 === month,
                    isToday: iso === todayIso,
                    isPast: iso < todayIso,
                    isOutsidePresale: iso > presaleEndIso,
                    isWeekend: plan.isWeekend,
                    kind: m?.kind || null,
                    isSpecial: m?.is_special || false,
                    holidayName: m?.holiday_name || null,
                    isLieu: m?.is_lieu || false,
                    hasOverride: plan.home.rows.some(r => r.override) || plan.work.rows.some(r => r.override),
                    effectiveHome: plan.home.effective,
                    effectiveWork: plan.work.effective,
                    homeRouteCount: plan.home.rows.length,
                    workRouteCount: plan.work.rows.length,
                    marks: [...plan.home.marks, ...plan.work.marks],
                    status: this._cellStatus(iso),
                });
            }
            return cells;
        },

        seatCellClass(cell) {
            if (cell === 'aisle') return 'seat-cell aisle';
            const cls = ['seat-cell'];
            if (this.form.choose_seats.includes(cell)) cls.push('on');
            if (cell === 'A' || cell === 'F') cls.push('window');
            return cls.join(' ');
        },

        async init() {
            // 第一步：webapp 鉴权（邀请码 → session）。未登录直接跳输码页。
            const ok = await this.refreshMe();
            if (!ok) {
                if (!this._gateRedirecting) window.location.replace('/auth.html');
                return;
            }
            // 打开或 F5 仅读本地缓存（0 次请求 12306）；需要实时查单时由用户手动点「刷新订单」。
            await Promise.all([
                this.refreshRoutes(),
                this.refreshLogin(),
                this.loadSaleTimes(),
                this.syncBeijingToday(true),
                this.loadStations(),
                this.loadCalendarMonth(),
                this.loadGrabHistory(),
                this.loadPreferences(),
                this.loadHolidayCoverage(),
                this.loadNotifyStatus(),
            ]);
            await this.loadOrders(false, true);
            const isHidden = () => typeof document !== 'undefined' && document.visibilityState === 'hidden';
            this.routesPoll = setInterval(() => {
                if (isHidden()) return;
                this.syncBeijingToday();
                this.refreshRoutes();
                this.loadHolidayCoverage();
            }, 30000);
            this.ordersPoll = setInterval(() => this.refreshCalendarOrders(), 30000);
            // 30s tick：刷新登录态 + 推进登录新鲜度（绿/橙/红 pill）
            this.loginPoll = setInterval(() => {
                this.nowTick = Date.now();
                if (isHidden()) return;
                this.refreshLogin();
            }, 30000);
            if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
                this._visibilityHandler = () => {
                    if (document.visibilityState === 'visible') {
                        this.nowTick = Date.now();
                        this.syncBeijingToday();
                        this.refreshRoutes();
                        this.refreshLogin();
                        this.refreshCalendarOrders();
                    }
                };
                document.addEventListener('visibilitychange', this._visibilityHandler);
            }
        },

        _redirectToGate() {
            this._gateRedirecting = true;
            const loc = (typeof window !== 'undefined' && window.location) ? window.location : null;
            if (!loc || typeof loc.replace !== 'function') return;
            const cur = (loc.pathname || '/') + (loc.search || '');
            const next = (cur.startsWith('/') && !cur.startsWith('//') && !cur.startsWith('/gate')) ? cur : '/';
            loc.replace('/gate?next=' + encodeURIComponent(next));
        },

        async refreshMe() {
            try {
                const r = await fetch('/api/auth/me', { credentials: 'same-origin' });
                if (r.status === 401 && r.headers && typeof r.headers.get === 'function'
                    && r.headers.get('X-Auth-Required') === 'gate') {
                    this._redirectToGate();
                    return false;
                }
                if (!r.ok) return false;
                const j = await r.json();
                this.me = {
                    logged_in: !!j.logged_in,
                    user_id: j.user_id || null,
                    bound_user_name: j.bound_user_name || null,
                    is_owner: !!j.is_owner,
                    owner_claimed: !!j.owner_claimed,
                };
                return this.me.logged_in;
            } catch (e) {
                return false;
            }
        },

        async webappLogout() {
            let target = '/auth.html';
            try {
                const r = await fetch('/api/auth/logout', { method: 'POST', credentials: 'same-origin' });
                if (r && r.status === 401 && r.headers && typeof r.headers.get === 'function'
                    && r.headers.get('X-Auth-Required') === 'gate') {
                    target = '/gate';
                } else if (r && r.ok && typeof r.json === 'function') {
                    const data = await r.json();
                    if (data && data.gate_enabled === true) {
                        target = '/gate';
                    }
                }
            } catch (e) {}
            window.location.replace(target);
        },

        // 抢票历史按 target_date 索引（与日历 cell 一一对应）
        async loadGrabHistory() {
            const { year, month } = this.calendar;
            const firstOfMonth = new Date(year, month - 1, 1);
            const startDate = new Date(year, month - 1, 1 - ((firstOfMonth.getDay() + 6) % 7));
            const endDate = new Date(startDate); endDate.setDate(endDate.getDate() + 41);
            const start = this._isoLocal(startDate);
            const end = this._isoLocal(endDate);
            try {
                const r = await this.api('GET',
                    `/api/grab-history?start=${start}&end=${end}`);
                if (this.calendar.year !== year || this.calendar.month !== month) return;
                const map = {};
                for (const e of (r.history || [])) {
                    if (!e.target_date) continue;
                    (map[e.target_date] = map[e.target_date] || []).push(e);
                }
                this.grabHistoryByDate = map;
                this._refreshDayDetail();
            } catch (e) {}
        },

        async loadHolidayCoverage() {
            try {
                const r = await this.api('GET', '/api/holiday/coverage');
                const years = r.downloaded_year_count || 0;
                const changed = this.holidayMaxDate && (r.max_date !== this.holidayMaxDate
                    || years !== this.downloadedCalendarYears);
                this.holidayMaxDate = r.max_date || '';
                this.downloadedCalendarYears = years;
                if (changed) await this.loadCalendarMonth();
            } catch (e) {}
        },

        async loadNotifyStatus() {
            try {
                this.notify = await this.api('GET', '/api/notify/status');
            } catch (e) {}
        },
        async testNotify() {
            if (this.notifyTesting) return;
            const typedKey = (this.showNotifyConfig && (this.notifyKeyMode === 'empty' || this.notifyKeyMode === 'editing'))
                ? (this.notifyForm.serverchan_key || '').trim()
                : '';
            const hasSavedChannel = this.notify.channels && this.notify.channels.length > 0;
            if (!hasSavedChannel && !typedKey) {
                return this.toastMsg('请先填写 Server 酱 SendKey');
            }
            this.notifyTesting = true;
            try {
                const r = await this.api('POST', '/api/notify/test', typedKey ? { serverchan_key: typedKey } : undefined);
                if (typedKey) {
                    this.notifyKeyMode = 'kept';
                    this.notifyForm.serverchan_key = '';
                    await this.loadNotifyStatus();
                }
                const parts = Object.entries(r.results || {}).map(
                    ([k, ok]) => `${this._channelLabel(k)} ${ok ? '✓' : '✗'}`
                );
                this.toastMsg('测试通知已发送：' + (parts.join(' · ') || '无渠道'));
            } catch (e) {
                this.toastMsg('测试失败: ' + e);
            } finally {
                this.notifyTesting = false;
            }
        },
        _channelLabel(key) {
            const all = this.notify.all_channels || [];
            const hit = all.find(c => c.key === key);
            return hit ? hit.label : key;
        },

        async openNotifyConfig() {
            try {
                const r = await this.api('GET', '/api/notify/config');
                this.notifySecretPlaceholder = r.secret_placeholder || '__unchanged__';
                const hasKey = r.serverchan_key === this.notifySecretPlaceholder;
                this.notifyKeyMode = hasKey ? 'kept' : 'empty';
                this.notifyForm = {
                    serverchan_key: '',
                    events: Array.isArray(r.events) ? [...r.events] : [],
                    persisted: !!r.persisted,
                    allowed: r.allowed !== false,
                };
                this.showNotifyConfig = true;
            } catch (e) {
                this.toastMsg('加载配置失败: ' + e);
            }
        },
        startEditNotifyKey() {
            this.notifyKeyMode = 'editing';
            this.notifyForm.serverchan_key = '';
            this.$nextTick(() => {
                const el = this.$refs.notifyKeyInput;
                if (el) el.focus();
            });
        },
        cancelEditNotifyKey() {
            this.notifyKeyMode = 'kept';
            this.notifyForm.serverchan_key = '';
        },
        toggleNotifyEvent(key) {
            const i = this.notifyForm.events.indexOf(key);
            if (i >= 0) this.notifyForm.events.splice(i, 1);
            else this.notifyForm.events.push(key);
        },
        async saveNotifyConfig() {
            if (this.notifySaving) return;
            this.notifySaving = true;
            try {
                const body = { events: this.notifyForm.events };
                if (this.notifyKeyMode === 'kept') {
                    body.serverchan_key = this.notifySecretPlaceholder;
                } else if (this.notifyKeyMode === 'clearing') {
                    body.serverchan_key = '';
                } else {
                    const v = (this.notifyForm.serverchan_key || '').trim();
                    body.serverchan_key = v === '' ? this.notifySecretPlaceholder : v;
                }
                await this.api('PUT', '/api/notify/config', body);
                this.toastMsg('已保存');
                this.showNotifyConfig = false;
                await this.loadNotifyStatus();
            } catch (e) {
                this.toastMsg('保存失败: ' + e);
            } finally {
                this.notifySaving = false;
            }
        },

        async refreshRoutes() {
            try { this.routes = await this.api('GET', '/api/routes'); }
            catch (e) { this.toastMsg('加载任务失败: ' + e); }
        },
        async refreshLogin() {
            try { this.login = await this.api('GET', '/api/login/status'); } catch (e) {}
        },
        async loadSaleTimes() {
            try { this.saleTimes = await this.api('GET', '/api/sale-times'); } catch (e) {}
        },
        syncBeijingToday(forcePresale = false) {
            const today = beijingIsoDate();
            const changed = today !== this.beijingToday;
            if (changed) {
                this.beijingToday = today;
                this.presaleLatestDate = '';
                this._refreshDayDetail();
                this.recheckTrainDates();
            }
            if (forcePresale || (this.presaleLoadedDay !== today && this._presaleLoadingDay !== today
                && (changed || this.me.logged_in || this.login.logged_in))) {
                return this.loadPresale();
            }
        },
        async loadPresale() {
            const day = this.beijingToday;
            const seq = ++this._presaleReqSeq;
            this._presaleLoadingDay = day;
            let data;
            try {
                data = await this.api('GET', '/api/presale');
            } catch (e) {
                // 查询失败仍可用预售天数推算，下次刷新再试。
            }
            if (seq !== this._presaleReqSeq || day !== this.beijingToday) return;
            this._presaleLoadingDay = '';
            this.presaleLoadedDay = data ? day : '';
            if (Number.isInteger(data?.advance_days) && data.advance_days > 0 && data.advance_days <= 60) {
                this.presaleAdvanceDays = data.advance_days;
            }
            this.presaleLatestDate = isCalendarDate(data?.latest_date) ? data.latest_date : '';
            return this.recheckTrainDates();
        },
        recheckTrainDates() {
            const requests = [];
            if (this.showForm) {
                const manual = this.trainQueryDateTouched;
                const date = manual ? this.clampTrainQueryDate(this.trainQueryDate)
                    : this.resolveDefaultTrainQueryDate(this.form.mode, this.form.target_date);
                if (date !== this.trainQueryDate) {
                    if (manual) this.toastMsg(`已按最新可售范围调整查询日期至 ${date}`);
                    requests.push(this.refreshTrainQueryDate(date, manual));
                }
            }
            if (this.calModal.open && this.tempTask.open && this.tempTask.queryDate
                && this.tempTask.queryDate !== this.tempQueryDate) {
                requests.push(this.loadTempTrains());
            }
            return Promise.all(requests);
        },
        async loadStations() {
            try { this.stationsByCity = await this.api('GET', '/api/stations'); } catch (e) {}
        },
        async loadPreferences() {
            try {
                const p = await this.api('GET', '/api/preferences');
                this.lastPassengers = p.last_passengers || [];
                this.lastForm = p.last_form || {};
                this.lastTrainsByDirection = p.last_trains_by_direction || {};
            } catch (e) {}
        },
        // 加载当前 calendar.year/month 视图所覆盖的 6×7=42 天范围的去/回程标记
        async loadCalendarMonth() {
            const { year, month } = this.calendar;
            const firstOfMonth = new Date(year, month - 1, 1);
            const startDate = new Date(year, month - 1, 1 - ((firstOfMonth.getDay() + 6) % 7));
            const endDate = new Date(startDate);
            endDate.setDate(endDate.getDate() + 41);
            const start = this._isoLocal(startDate);
            const end = this._isoLocal(endDate);
            try {
                const [data, ov] = await Promise.all([
                    this.api('GET', `/api/holiday/preview?start=${start}&end=${end}`),
                    this.api('GET', `/api/calendar/overrides?start=${start}&end=${end}`),
                ]);
                if (this.calendar.year !== year || this.calendar.month !== month) return;
                const map = {};
                let hasFallback = false;
                for (const d of data) {
                    map[d.date] = {
                        kind: d.kind,
                        is_special: d.is_special,
                        holiday_name: d.holiday_name,
                        is_lieu: d.is_lieu,
                        is_fallback: d.is_fallback,
                    };
                    if (d.is_fallback) hasFallback = true;
                }
                this.holidayMap = map;
                this.overrideMap = ov || {};
                this.calendarHasFallback = hasFallback;
                // 跟随月份切换重新拉抢票历史
                this.loadGrabHistory();
            } catch (e) { this.toastMsg('加载日历失败: ' + e); }
        },

        _orderCheck(g) {
            if (g.dry_run || g.status !== 'success') return null;
            const check = this.orderChecks[g.id];
            const matches = check && check.order_no === g.order_id && check.date === g.target_date
                && (!g.train_no || check.train_code === g.train_no);
            if (this.ordersCheckError) {
                if (matches && check.state === 'found') return {...check, refresh_error: this.ordersCheckError};
                return { state: 'unverified', reason: this.ordersCheckError };
            }
            return matches ? check : null;
        },

        _ticketsForDate(iso) {
            // 刷新失败时，只为已经核实过的订单显示上次结果。
            const uncertain = (this.grabHistoryByDate[iso] || []).filter(g => {
                const check = this._orderCheck(g);
                return check && check.state !== 'found';
            });
            return (this.ordersByDate[iso] || []).filter(t => this._isCandidateTicket(t) || !uncertain.some(g =>
                g.order_id && t.order_no === g.order_id && (!g.train_no || t.train_code === g.train_no)));
        },

        _isCandidateTicket(t) {
            return t.is_candidate ?? (t.status || '').includes('候补');
        },

        _isEndedTicket(t) {
            return !this._isCandidateTicket(t) && /退|已改|取消|作废|支付失败|付款失败/.test(t.status || '');
        },

        _needsPayment(t) {
            if (!t.is_pending || this._isEndedTicket(t)) return false;
            if (!this._isCandidateTicket(t)) return true;
            // 旧候补记录只有中文状态，新记录以明确的付款标记为准。
            return t.requires_payment ?? (t.candidate_stage === 'payment' || /待支付|待付款/.test(t.status || ''));
        },

        _isPurchasedTicket(t) {
            const status = t.status || '';
            return !this._isCandidateTicket(t) && !t.is_pending && !t.requires_payment
                && !this._isEndedTicket(t)
                && (status.includes('已出') || status.includes('已支付')
                    || status.includes('已使用') || status.includes('已进站')
                    || status.includes('已检票') || status.includes('改签'));
        },

        _ticketForGrab(g) {
            if (g.dry_run || !g.target_date || !g.order_id) return null;
            const check = this._orderCheck(g);
            if (check && check.state !== 'found') return null;
            const tickets = this._ticketsForDate(g.target_date).filter(t =>
                !this._isCandidateTicket(t) && t.order_no === g.order_id
                && (!g.train_no || t.train_code === g.train_no));
            return tickets.find(t => this._isPurchasedTicket(t))
                || tickets.find(t => t.is_pending && !this._isEndedTicket(t))
                || tickets.find(t => this._normalizeTicketCard(t).isObsolete)
                || null;
        },

        // 单日聚合状态：12306 订单决定是否已购买，本地提交成功只能说明曾生成订单。
        // 同一天可能有多程，仍要付款的订单优先显示。
        _cellStatus(iso) {
            const tickets = this._ticketsForDate(iso);
            const grabs = (this.grabHistoryByDate[iso] || []).filter(g => !g.dry_run);
            const protections = this._tripChecksForDate(iso);
            if (tickets.length === 0 && grabs.length === 0 && protections.length === 0) return null;

            const okTickets = tickets.filter(t => this._isPurchasedTicket(t));
            const candidateTickets = tickets.filter(t => this._isCandidateTicket(t) && t.is_pending && !this._needsPayment(t));
            const pendingTickets = tickets.filter(t => this._needsPayment(t));
            const candidateHistory = tickets.filter(t => this._isCandidateTicket(t) && !t.is_pending);
            // "已改签" = 原票被改签替代（已作废，等价于退票）；不再把 "改签票" 计入这里
            const changedTickets = tickets.filter(t => t.status && t.status.includes('已改'));
            const cancelTickets = tickets.filter(t => !this._isCandidateTicket(t) && t.status && t.status.includes('退'));
            const unresolvedGrabs = grabs.filter(g => g.status === 'success' && !this._ticketForGrab(g));
            const missingGrabs = unresolvedGrabs.filter(g => this._orderCheck(g)?.state === 'not_found');
            const unverifiedGrabs = unresolvedGrabs.filter(g => this._orderCheck(g)?.state !== 'not_found');
            const endedTickets = tickets.filter(t => !this._isCandidateTicket(t)
                && /取消|作废|支付失败|付款失败/.test(t.status || ''));
            const failedGrabs = grabs.filter(g => g.status === 'failed');
            const uncertainCandidates = failedGrabs.filter(g => g.candidate?.verification_hint);
            const loginFailGrabs = grabs.filter(g => g.status === 'login_required');
            const errorGrabs = grabs.filter(g => g.status === 'error');

            const tip = (label, count) =>
                count > 1 ? `${label} ×${count}（点击查看详情）` : `${label}（点击查看详情）`;

            // 完整 label，count 由 ×N 角标承载，tooltip 留全称（点击查看详情）
            let primary = null;
            if (pendingTickets.length > 0) {
                // 一笔候补可以含多趟车，一笔普通订单也可以含多位乘车人。
                const count = pendingTickets.every(t => t.order_no)
                    ? new Set(pendingTickets.map(t => (this._isCandidateTicket(t) ? '候补' : '普通') + t.order_no)).size
                    : null;
                const countText = count === null ? '笔数待核实' : count + ' 笔';
                primary = {label: '待支付', cls: 'cal-status-pending', count, countText,
                           tooltip: '待支付 ' + countText + '（点击查看车次和付款说明）'};
            } else if (okTickets.length > 0) {
                primary = { label: '已购买', cls: 'cal-status-ok',
                            count: okTickets.length, tooltip: tip('已购买', okTickets.length) };
            } else if (candidateTickets.length > 0) {
                primary = { label: '候补中', cls: 'cal-status-pending',
                            count: candidateTickets.length, tooltip: tip('候补中', candidateTickets.length) };
            } else if (changedTickets.length > 0) {
                // 走到这里：本日只有"已改签"原票，没有同日新有效票 → 票被改到别日去了
                primary = { label: '已改签', cls: 'cal-status-changed',
                            count: changedTickets.length,
                            tooltip: tip('已改签（原票已改到其他车次/日期）', changedTickets.length) };
            } else if (endedTickets.length > 0) {
                const label = endedTickets[0].status;
                primary = { label, cls: 'cal-status-dim', count: endedTickets.length,
                            tooltip: tip(endedTickets.map(t => t.status).join('、'), endedTickets.length) };
            } else if (unverifiedGrabs.length > 0) {
                const reason = this._orderCheck(unverifiedGrabs[0])?.reason
                    || '曾提交订单，尚未确认当前车票状态，请到 12306 核实';
                primary = { label: '订单待核实', cls: 'cal-status-pending',
                            count: unverifiedGrabs.length, tooltip: tip(reason, unverifiedGrabs.length) };
            } else if (missingGrabs.length > 0) {
                const check = this._orderCheck(missingGrabs[0]);
                primary = { label: '未查到有效订单', cls: 'cal-status-dim', count: missingGrabs.length,
                            tooltip: tip(`${check.reason} 核对时间：${check.checked_at.replace('T', ' ')}`,
                                         missingGrabs.length) };
            } else if (!tickets.length && uncertainCandidates.length) {
                const attempt = uncertainCandidates[0].candidate;
                primary = {label: attempt.status_label, cls: 'cal-status-pending', count: uncertainCandidates.length,
                           tooltip: attempt.verification_hint};
            } else if (failedGrabs.length > 0) {
                const label = failedGrabs.every(g => this._noMatchingTicket(g)) ? '无可买余票' : '未抢到票';
                primary = { label, cls: 'cal-status-fail',
                            count: failedGrabs.length, tooltip: tip(label, failedGrabs.length) };
            } else if (loginFailGrabs.length > 0) {
                primary = { label: '登录失效', cls: 'cal-status-changed',
                            count: loginFailGrabs.length, tooltip: tip('登录失效（需重新扫码）', loginFailGrabs.length) };
            } else if (errorGrabs.length > 0) {
                primary = { label: '执行异常', cls: 'cal-status-pending',
                            count: errorGrabs.length, tooltip: tip('执行异常（看日志）', errorGrabs.length) };
            } else if (cancelTickets.length > 0) {
                primary = { label: '已退票', cls: 'cal-status-dim',
                            count: cancelTickets.length, tooltip: tip('已退票', cancelTickets.length) };
            } else if (candidateHistory.length > 0) {
                primary = { label: '候补已处理', cls: 'cal-status-dim',
                            count: candidateHistory.length, tooltip: tip('候补历史记录', candidateHistory.length) };
            }
            const stopped = grabs.filter(g => g.status === 'skipped' || g.status === 'paused');
            if (!primary && stopped.length) {
                const label = stopped.some(g => g.status === 'paused') ? '抢票已暂停' : '计划已跳过';
                primary = {label, cls: 'cal-status-dim', count: stopped.length,
                           tooltip: stopped.map(g => g.reason || label).join('；')};
            }
            if (protections.length) {
                const hasHold = protections.some(c => c.state === 'hold');
                const label = hasHold ? '抢票已暂停' : '计划已跳过';
                const protection = {label, cls: 'cal-status-pending', count: protections.length,
                    tooltip: protections.map(c => `${c.route_name}：${c.reason}`).join('；')};
                if (!primary) primary = protection;
                else { primary.extra = protection; primary.tooltip += '；' + protection.tooltip; }
            }
            // 同日并存的退票：在主 pill 旁挂一个副 pill，避免被高优先级状态遮蔽
            if (primary && !primary.extra && primary.label !== '已退票' && cancelTickets.length > 0) {
                primary.extra = { label: '已退票', cls: 'cal-status-dim',
                                  count: cancelTickets.length,
                                  tooltip: tip('已退票', cancelTickets.length) };
            }
            if (primary && !primary.extra && pendingTickets.length && okTickets.length) {
                primary.extra = {label: '已购买', cls: 'cal-status-ok', count: okTickets.length,
                                 tooltip: tip('已购买', okTickets.length)};
            }
            if (primary && grabs.some(g => this._orderCheck(g)?.refresh_error)) {
                primary.tooltip += ' 有订单显示上次核实结果，请查看详情。';
            }
            return primary;
        },

        _isDeferredScheduleCheck(c) {
            return Boolean(c && c.code === 'schedule_unknown' && !String(c.reason || '').includes('暂停抢票'));
        },

        _tripChecksForDate(iso) {
            return (this.tripChecks || [])
                .filter(c => c.date === iso && c.state !== 'allow' && !this._isDeferredScheduleCheck(c))
                .map(c => this.ordersCheckError
                    ? {...c, state: 'hold', code: 'orders_refresh_failed', reason: '订单刷新未完成，原保护保留，需重新核实。'}
                    : c);
        },

        async refreshCalendarOrders() {
            if (document.visibilityState === 'hidden' || this.calendarRefreshing) return;
            this.calendarRefreshing = true;
            try {
                await Promise.all([this.loadOrders(false, true), this.loadGrabHistory()]);
            } finally {
                this.calendarRefreshing = false;
            }
        },

        async loadOrders(force = false, cachedOnly = false) {
            if (this.ordersLoading || (!cachedOnly && !this.login.logged_in)) return;
            this.ordersLoading = true;
            try {
                const params = cachedOnly ? '?cached_only=true' : (force ? '?force=true' : '');
                const r = await this.api('GET', `/api/orders/history${params}`);
                const map = {};
                for (const t of (r.tickets || [])) {
                    if (!t.date) continue;
                    (map[t.date] = map[t.date] || []).push(t);
                }
                this.ordersByDate = map;
                this.orderChecks = r.order_checks || {};
                this.tripChecks = r.trip_checks || [];
                this.ordersCheckError = '';
                this.orders = {
                    fetched_at: r.fetched_at || null,
                    count: (r.tickets || []).length,
                    warning: (r.warnings || []).join(' '),
                    night_paused: !!r.night_paused,
                };
                this.ordersLoaded = true;
                if (force) {
                    this.toastMsg(r.refresh_deferred
                        ? '正在抢票中，已暂缓刷新，抢票结束后自动更新'
                        : '订单已刷新');
                }
            } catch (e) {
                this.ordersCheckError = '订单刷新失败，已核实的订单显示上次结果。' + e.message;
                this.orders.warning = this.ordersCheckError;
                if (force) {
                    this.toastMsg('加载订单失败：' + (e.message || e));
                    if (String(e.message || '').startsWith('HTTP 401')) {
                        this.refreshLogin().catch(() => {});
                    }
                }
            } finally {
                this.ordersLoading = false;
                this._refreshDayDetail();
            }
        },

        _refreshDayDetail() {
            if (!this.showDayDetail || !this.dayDetail.iso) return;
            const iso = this.dayDetail.iso;
            const plan = this._calendarPlan(iso);
            const status = this._cellStatus(iso);
            const tickets = this._ticketsForDate(iso).map(t => this._normalizeTicketCard(t));
            const grabs = new Map((this.dayDetail.grabs || []).map(g => [g.id, g]));
            for (const g of this.grabHistoryByDate[iso] || []) grabs.set(g.id, g);
            const currentTickets = tickets.filter(t => !t.isObsolete);
            currentTickets.sort((a, b) => Number(Boolean(b.paymentHint)) - Number(Boolean(a.paymentHint)));
            const todayIso = this.beijingToday;
            this.dayDetail = { ...this.dayDetail, statusLabel: status?.label || '', statusCls: status?.cls || '',
                kindLabel: [...plan.home.marks, ...plan.work.marks].map(mark => mark.text).join(' · '),
                isPast: iso < todayIso,
                effectiveHome: plan.home.effective,
                effectiveWork: plan.work.effective,
                homeRouteCount: plan.home.rows.length,
                workRouteCount: plan.work.rows.length,
                tripChecks: this._tripChecksForDate(iso),
                tickets: currentTickets, obsoleteTickets: tickets.filter(t => t.isObsolete),
                grabs: [...grabs.values()].map(g => this._normalizeGrabCard(g)) };
        },

        openCalModalFromDayDetail(direction) {
            const iso = this.dayDetail && this.dayDetail.iso;
            if (!iso) return;
            let cell = (this.calendarCells || []).find(c => c.iso === iso);
            if (!cell) {
                const d = new Date(iso + 'T00:00:00');
                const todayIso = this.beijingToday;
                const m = this.holidayMap[iso] || {};
                const plan = this._calendarPlan(iso);
                cell = {
                    iso,
                    day: d.getDate(),
                    isPast: iso < todayIso,
                    holidayName: m.holiday_name || null,
                    isLieu: !!m.is_lieu,
                    effectiveHome: plan.home.effective,
                    effectiveWork: plan.work.effective,
                    homeRouteCount: plan.home.rows.length,
                    workRouteCount: plan.work.rows.length,
                };
            }
            if (cell.isPast) return;
            this.showDayDetail = false;
            this.openCalModal(cell, direction);
        },

        destroy() {
            this._destroyed = true;
            this.syncBodyScrollLock(false);
            clearInterval(this.ordersPoll);
            clearInterval(this.routesPoll);
            clearInterval(this.loginPoll);
            if (this.qrPoll !== null) clearInterval(this.qrPoll);
            if (this._toastTimer) clearTimeout(this._toastTimer);
            if (this._qrAuthCopyTimer) clearTimeout(this._qrAuthCopyTimer);
            if (this._visibilityHandler && typeof document !== 'undefined' && typeof document.removeEventListener === 'function') {
                document.removeEventListener('visibilitychange', this._visibilityHandler);
            }
        },

        // —— 当日详情 modal ——
        async openDayDetail(iso) {
            this.syncBeijingToday();
            const m = this.holidayMap[iso] || {};
            // 详情区拉一次该日完整 grab 记录（含 dry-run）
            let grabs = (this.grabHistoryByDate[iso] || []).slice();
            try {
                const r = await this.api('GET',
                    `/api/grab-history/by-date/${encodeURIComponent(iso)}`);
                grabs = r.history || grabs;
            } catch (e) {}

            const d = new Date(iso + 'T00:00:00');
            const wkLabels = ['周日','周一','周二','周三','周四','周五','周六'];
            const dateLabel = `${d.getFullYear()}年${d.getMonth() + 1}月${d.getDate()}日 ${wkLabels[d.getDay()]}`;

            this.dayDetail = {
                iso,
                dateLabel,
                holidayName: m.holiday_name ? (m.is_lieu ? '调休·' + m.holiday_name : m.holiday_name) : '',
                grabs,
            };
            this.showDayDetail = true;
            this._refreshDayDetail();
        },

        _normalizeTicketCard(t) {
            const status = t.status || '';
            let cardCls = '';
            let statusTagCls = 'cal-status-ok';
            // 「已改签」是原票（已被新票替代，作废）；「改签票」是改签后的新有效票
            let isObsolete = false;
            if (this._isEndedTicket(t)) {
                cardCls = 'ticket-cancel';
                statusTagCls = 'cal-status-dim';
                isObsolete = true;
            } else if (t.is_pending) {
                cardCls = 'ticket-pending';
                statusTagCls = 'cal-status-pending';
            } else if (this._isCandidateTicket(t) || status.includes('退')) {
                cardCls = 'ticket-cancel';
                statusTagCls = 'cal-status-dim';
                isObsolete = true;
            } else if (status.includes('已改')) {
                cardCls = 'ticket-cancel';
                statusTagCls = 'cal-status-dim';
                isObsolete = true;
            } else if (status.includes('改签')) {
                cardCls = 'ticket-changed';
                statusTagCls = 'cal-status-changed';
            } else if (status.includes('已出') || status.includes('已支付') || status.includes('已使用')) {
                statusTagCls = 'cal-status-ok';
            }
            const paymentHint = this._needsPayment(t)
                ? '请到 12306 查看' + (this._isCandidateTicket(t) ? '候补订单' : '普通待支付订单') + '并付款。'
                : '';
            return { ...t, cardCls, statusTagCls, isObsolete, paymentHint };
        },

        _noMatchingTicket(g) {
            if (g.no_matching_ticket) return true;
            // 旧记录没有单独保存原因，按当时保留的查票摘要补显示。
            const summary = g.summary || '';
            return g.status === 'failed' && /结果\s+[1-9]\d*\s+条/.test(summary)
                && summary.includes('候选 0 个') && !summary.includes('发现票源:');
        },
        _normalizeGrabCard(g) {
            // 每次提交按对应的 12306 订单显示，不能借用同日其他订单的购票结果。
            const map = {
                dry_run_ok:     { label: '试跑通过', cls: 'cal-status-ok',      cardCls: 'grab-success' },
                success:        { label: '订单待核实', cls: 'cal-status-pending', cardCls: 'grab-error' },
                failed:         { label: this._noMatchingTicket(g) ? '无可买余票' : '未抢到票',
                                  cls: 'cal-status-fail', cardCls: 'grab-failed' },
                login_required: { label: '登录失效', cls: 'cal-status-changed', cardCls: 'grab-error'   },
                error:          { label: '执行异常', cls: 'cal-status-pending', cardCls: 'grab-error'   },
                skipped:        { label: '已跳过',   cls: 'cal-status-dim',     cardCls: 'grab-skipped' },
                paused:         { label: '抢票已暂停', cls: 'cal-status-pending', cardCls: 'grab-skipped' },
                candidate:      { label: '候补中',   cls: 'cal-status-pending', cardCls: 'grab-success' },
            };
            let meta = map[g.status] || { label: g.status || '?', cls: 'cal-status-dim', cardCls: '' };
            if (g.status === 'failed' && g.candidate) {
                meta = {...meta, label: '普通票未抢到'};
            }
            const ticket = g.status === 'success' ? this._ticketForGrab(g) : null;
            if (ticket) {
                const purchased = this._isPurchasedTicket(ticket);
                const card = this._normalizeTicketCard(ticket);
                meta = {
                    label: purchased ? '已购买' : (card.isObsolete ? ticket.status : '待支付'),
                    cls: purchased ? 'cal-status-ok' : card.statusTagCls,
                    cardCls: purchased ? 'grab-success' : (card.isObsolete ? 'grab-skipped' : 'grab-error'),
                };
            }
            const check = this._orderCheck(g);
            if (check?.state === 'not_found') {
                meta = { label: '未查到有效订单', cls: 'cal-status-dim', cardCls: 'grab-skipped' };
            }
            const verificationNote = check?.refresh_error || check?.reason || '';
            const checkedAtLabel = check?.checked_at
                ? (check.refresh_error ? '上次核实 ' : '核对时间 ') + check.checked_at.replace('T', ' ')
                : check?.attempted_at ? '查询尝试：' + check.attempted_at.replace('T', ' ') : '';
            const startedShort = (g.started_at || '').replace('T', ' ').slice(0, 16);
            // 计算耗时（秒）—— 用于"用了多久才失败 / 成功"展示
            let elapsedSec = null;
            if (g.started_at && g.finished_at) {
                const t0 = Date.parse(g.started_at);
                const t1 = Date.parse(g.finished_at);
                if (!isNaN(t0) && !isNaN(t1) && t1 >= t0) elapsedSec = Math.round((t1 - t0) / 1000);
            }
            return { ...g, statusLabel: meta.label, statusCls: meta.cls,
                     cardCls: meta.cardCls, startedShort, elapsedSec, verificationNote, checkedAtLabel };
        },

        // 点 +回家/+上班/−回家/−上班 → 弹窗显示对应方向的常规任务（mode=holiday/daily 且 enabled）
        // intent 由点击决定：已生效 → 'skip'（"减"）；否则 → 'fire'（"加"）。
        // mode=oneshot 的临时任务不进列表（走自己的 force override 自管），但允许通过下方"新建临时任务"创建新的。
        openCalModal(cell, direction) {
            if (cell.isPast) return;
            this.closeTempTaskForm();
            this.syncBeijingToday();
            const dirLabel = direction === 'home' ? '回家' : '上班';
            const plan = this._calendarPlan(cell.iso)[direction];
            const enabled = plan.rows.filter(row => row.route.mode !== 'oneshot');
            const intent = plan.effective ? 'skip' : 'fire';
            const dateObj = new Date(cell.iso + 'T00:00:00');
            const weekDayCN = ['周日','周一','周二','周三','周四','周五','周六'][dateObj.getDay()];

            const buildRow = ({route: r, natural: natR, override: ovR}) => {
                const mode = r.mode || 'holiday';
                const eff = ovR === 'force' || (natR && ovR !== 'skip');
                let modeLabel, naturalLabel;
                if (mode === 'daily') {
                    modeLabel = '通勤日';
                    naturalLabel = natR ? '工作日（默认抢）' : '休息日（默认不抢）';
                } else {
                    modeLabel = '节假日';
                    naturalLabel = natR ? `自然${dirLabel}日（默认抢）` : `非${dirLabel}日（默认不抢）`;
                }
                let currentLabel, currentCls;
                if (eff) {
                    if (natR) { currentLabel = '按计划' + dirLabel; currentCls = 'pill-ok'; }
                    else { currentLabel = '临时加抢' + dirLabel; currentCls = 'pill-info'; }
                } else {
                    if (ovR === 'skip') { currentLabel = '已设跳过'; currentCls = 'pill-warn'; }
                    else { currentLabel = '默认不抢'; currentCls = 'pill-dim'; }
                }
                return {
                    name: r.name,
                    from: r.from,
                    to: r.to,
                    trains: [...(r.trains || [])],
                    passengers: [...(r.passengers || [])],
                    seats: [...(r.seats || [])],
                    enabled: r.enabled !== false,
                    mode,
                    modeLabel,
                    natural: natR,
                    naturalLabel,
                    override: ovR,
                    currentlyEffective: eff,
                    currentLabel,
                    currentCls,
                    included: true,
                };
            };

            const dayTempRoutes = (this.routes || []).filter(
                r => r.direction === direction
                    && r.mode === 'oneshot'
                    && r.expires_at === cell.iso
                    && !this.isTemporaryEnded(r));
            const holidayLabel = cell.holidayName
                ? (cell.isLieu ? `${cell.holidayName}（调休补班）` : cell.holidayName)
                : '';
            this.calModal = {
                open: true,
                iso: cell.iso,
                direction,
                intent,
                cellLabel: `${dateObj.getMonth() + 1}月${dateObj.getDate()}日 ${weekDayCN}`,
                holidayLabel,
                naturalLabel: plan.marks.map(mark => mark.text).join(' · ') || '当天没有' + dirLabel + '计划',
                directionLabel: dirLabel,
                rows: enabled.map(buildRow),
                tempRoutes: dayTempRoutes,
                saving: false,
            };
            // 重置临时任务表单，默认收起
            const fromDefault = direction === 'home' ? '北京南' : '滨海';
            const toDefault = direction === 'home' ? '滨海' : '北京南';
            const refRoute = enabled[0]?.route || {};
            this.tempTask = createTempTask(this, refRoute.from || fromDefault, refRoute.to || toDefault, refRoute);
        },

        closeCalModal() {
            this.closeTempTaskForm();
            this.calModal.open = false;
        },
        closeTempTaskForm() {
            this.tempTask.open = false;
            this.clearTempTrains();
        },
        clearTempTrains() {
            ++this._tempTrainsReqSeq;
            const t = this.tempTask;
            t.trainsLoading = false;
            t.queryDate = '';
            t.availableTrains = null;
            t.selectedTrains = [];
            t.trainsHint = '';
        },

        async deleteTempRouteInCalModal(name) {
            if (typeof confirm === 'function' && !confirm(`确定删除当天临时任务 ${name}？`)) return;
            try {
                await this.api('DELETE', `/api/routes/${encodeURIComponent(name)}`);
                this.calModal.tempRoutes = (this.calModal.tempRoutes || []).filter(r => r.name !== name);
                await Promise.all([this.refreshRoutes(), this.loadCalendarMonth()]);
                if (this.calModal.rows.length === 0 && this.calModal.tempRoutes.length === 0) {
                    this.closeCalModal();
                }
                this.toastMsg('已删除临时任务');
            } catch (e) {
                this.toastMsg('删除临时任务失败：' + e);
            }
        },

        // 展开"新建临时任务"表单：确保 contacts 已加载，并按 from/to/date 拉车次
        async openTempTaskForm() {
            this.clearTempTrains();
            this.syncBeijingToday();
            if (!this.calModal.open) return;
            this.tempTask.open = true;
            const seq = this._tempTrainsReqSeq;
            if (!this.stationsByCity.beijing.length || !this.stationsByCity.tianjin.length) {
                await this.loadStations();
                if (seq !== this._tempTrainsReqSeq) return;
            }
            if (!this.contactsLoaded && !this.contactsLoading) this.loadContacts(false);
            await this.loadTempTrains();
        },

        onTempODChange() {
            this.clearTempTrains();
            return this.loadTempTrains();
        },
        get tempQueryDate() {
            return this.calModal.iso > this.maxQueryDate ? this.maxQueryDate : this.calModal.iso;
        },
        async loadTempTrains() {
            const t = this.tempTask;
            const { fromStation, toStation } = t;
            const { iso } = this.calModal;
            const queryDate = this.tempQueryDate;
            const seq = ++this._tempTrainsReqSeq;
            const current = () => seq === this._tempTrainsReqSeq && this.calModal.open && t.open
                && this.tempTask === t && this.calModal.iso === iso && this.tempQueryDate === queryDate
                && t.fromStation === fromStation && t.toStation === toStation;
            if (!current() || !fromStation || !toStation || !iso) return;
            t.queryDate = queryDate;
            t.trainsLoading = true;
            t.availableTrains = null;
            t.trainsHint = '';
            try {
                const res = await this.api('GET',
                    `/api/trains?from_station=${encodeURIComponent(fromStation)}&to_station=${encodeURIComponent(toStation)}&date=${queryDate}`);
                if (!current()) return;
                const list = res.trains || [];
                const valid = new Set(list.map(train => train.train_no));
                t.selectedTrains = t.selectedTrains.filter(no => valid.has(no));
                t.availableTrains = list;
                t.trainsHint = queryDate === iso
                    ? `${iso} 共 ${list.length} 趟`
                    : `${iso} 尚未放票，暂按最新可售日 ${queryDate} 加载，共 ${list.length} 趟`;
            } catch (e) {
                if (!current()) return;
                t.availableTrains = null;
                t.selectedTrains = [];
                t.trainsHint = '加载失败：' + (e?.message || e);
            } finally {
                if (current()) t.trainsLoading = false;
            }
        },

        get canSubmitTempTask() {
            const t = this.tempTask;
            const loaded = t.trainsLoadedFor;
            return !t.submitting && !t.trainsLoading && !!loaded && !!t.fromStation && !!t.toStation
                && loaded.iso === this.calModal.iso
                && loaded.from === t.fromStation && loaded.to === t.toStation && loaded.queryDate === this.tempQueryDate
                && t.passengers.length > 0 && t.selectedTrains.length > 0
                && t.selectedTrains.every(no => t.availableTrains.some(train =>
                    train.train_no === no && (train.from_time || train.start_time)));
        },

        // 创建临时任务；保存任务时服务端会同时绑定目标日
        async submitTempTask() {
            if (this.tempTask.submitting) return;
            const t = this.tempTask;
            if (t.trainsLoading || !t.trainsLoadedFor) return this.toastMsg('请等待当前日期和车站的车次加载成功');
            if (t.selectedTrains.length === 0) { this.toastMsg('请至少选择一个车次'); return; }
            if (t.passengers.length === 0) { this.toastMsg('请至少选择一个乘车人'); return; }
            if (!this.canSubmitTempTask) return this.toastMsg('请先加载当前日期和车站的车次，再重新选择');
            const date = this.calModal.iso;
            if (date < this.minTemporaryDate) {
                this.toastMsg(`这一天的自动抢票时间已过，请选择至少 ${this.presaleAdvanceDays} 天后的日期`);
                return;
            }
            const direction = this.calModal.direction;
            // 组装 schedule（从 availableTrains 取发车时间快照，兼容 from_time）
            const schedule = {};
            for (const no of t.selectedTrains) {
                const found = t.availableTrains.find(x => x.train_no === no);
                const depTime = found && (found.from_time || found.start_time);
                if (depTime) schedule[no] = depTime;
            }
            const payload = {
                mode: 'oneshot',
                direction,
                from: t.fromStation,
                to: t.toStation,
                start_at: t.start_at || null,
                trains: [...t.selectedTrains],
                passengers: [...t.passengers],
                seats: [t.seat],
                use_candidate: !!t.useCandidate,
                expires_at: date,
                schedule,
            };
            this.tempTask.submitting = true;
            try {
                const created = await this.api('POST', '/api/routes', payload);
                const name = (created && created.route && created.route.name) || created.name;
                if (!name) throw new Error('后端未返回 route name');
                await this.refreshRoutes();
                await this.loadCalendarMonth();
                this.closeCalModal();
                this.toastMsg(`已创建临时任务 ${name}（${date} 抢 ${payload.trains.join('/')}）`);
            } catch (e) {
                this.toastMsg('创建临时任务失败：' + e);
            } finally {
                this.tempTask.submitting = false;
            }
        },

        // 勾选的行统一应用 calModal.intent，翻译成 (force/skip/clear) 写入后端
        async saveCalModal() {
            if (this.calModal.saving) return;
            const ops = [];
            const desired = this.calModal.intent;
            for (const row of this.calModal.rows) {
                if (!row.included) continue;
                const natural = row.natural;
                const cur = row.override;
                let target;
                if (desired === 'fire') target = natural ? null : 'force';
                else                    target = natural ? 'skip' : null;
                if (target === cur) continue;
                ops.push({ name: row.name, target });
            }
            if (ops.length === 0) {
                this.closeCalModal();
                this.toastMsg('未做修改');
                return;
            }
            this.calModal.saving = true;
            try {
                for (const op of ops) {
                    if (op.target === null) {
                        await this.api('DELETE',
                            `/api/calendar/overrides/${this.calModal.iso}/${encodeURIComponent(op.name)}`);
                    } else {
                        await this.api('POST', '/api/calendar/overrides',
                            { date: this.calModal.iso, route_name: op.name, action: op.target });
                    }
                }
                this.closeCalModal();
                await this.loadCalendarMonth();
                this.toastMsg(`已保存 ${ops.length} 项变更`);
            } catch (e) {
                await this.loadCalendarMonth();
                this.toastMsg('保存失败：' + e);
            } finally {
                this.calModal.saving = false;
            }
        },
        _isoLocal(d) {
            const y = d.getFullYear();
            const m = String(d.getMonth() + 1).padStart(2, '0');
            const day = String(d.getDate()).padStart(2, '0');
            return `${y}-${m}-${day}`;
        },
        prevMonth() {
            let { year, month } = this.calendar;
            month--; if (month < 1) { month = 12; year--; }
            this.calendar = { year, month };
            this.loadCalendarMonth();
        },
        nextMonth() {
            let { year, month } = this.calendar;
            month++; if (month > 12) { month = 1; year++; }
            this.calendar = { year, month };
            this.loadCalendarMonth();
        },
        gotoToday() {
            this.syncBeijingToday();
            const t = new Date(this.beijingToday + 'T00:00:00');
            this.calendar = { year: t.getFullYear(), month: t.getMonth() + 1 };
            this.loadCalendarMonth();
        },
        calCellClass(cell) {
            const cls = ['cal-cell'];
            if (!cell.isCurrentMonth) cls.push('cal-other-month');
            if (cell.isToday) cls.push('cal-today');
            if (cell.isPast) cls.push('cal-past');
            if (cell.isOutsidePresale) cls.push('cal-outside-presale');
            // 周末（含 cal-lieu 调休工作日，CSS 会盖掉红色）
            if (cell.isWeekend) cls.push('cal-weekend');
            // 背景按生效状态决定（被 skip 的回家/上班日不再染色）
            if (cell.effectiveHome) cls.push('cal-out');
            if (cell.effectiveWork) cls.push('cal-ret');
            if (cell.isSpecial) cls.push('cal-special');
            if (cell.holidayName && !cell.isLieu) cls.push('cal-holiday');
            if (cell.isLieu) cls.push('cal-lieu');
            if (cell.hasOverride) cls.push('cal-overridden');
            return cls.join(' ');
        },
        async loadContacts(force) {
            if (!this.login.logged_in) return this.toastMsg('请先扫码登录');
            if (this.contactsLoaded && !force) return;
            this.contactsLoading = true;
            try {
                const params = force ? '?force=true' : '';
                const r = await this.api('GET', `/api/passengers${params}`);
                this.contacts = r.passengers || [];
                this.contactsLoaded = true;
                if (force) this.toastMsg(`已加载 ${this.contacts.length} 位联系人`);
            } catch (e) {
                // 后台静默加载失败不打扰用户（手动刷新才弹 toast）
                if (force) this.toastMsg('加载联系人失败: ' + e);
            } finally {
                this.contactsLoading = false;
            }
        },
        setDuration(preset) {
            // 旧版残留的预设值（forever / 1y）回退到 3m
            if (!['1m', '3m', '6m', 'year_end'].includes(preset)) preset = '3m';
            this.form.durationPreset = preset;
            let iso = '';
            if (preset === 'year_end') {
                iso = this.holidayMaxDate || '';
            } else {
                const days = preset === '1m' ? 30 : (preset === '6m' ? 180 : 90);
                iso = addCalendarDays(this.beijingToday, days);
            }
            // 任何预设都不允许超出节假日数据范围（跨年节假日识别会失效）
            if (this.holidayMaxDate && iso > this.holidayMaxDate) {
                iso = this.holidayMaxDate;
            }
            this.form.expires_at = iso;
        },

        setMode(mode) {
            const wasTemporary = this.form.mode === 'oneshot';
            this.form.mode = mode;
            if (wasTemporary && mode !== 'oneshot') this.setDuration('3m');
            if (wasTemporary !== (mode === 'oneshot')) return this.refreshTrainQueryDate();
        },

        formatExpires(iso) {
            if (!iso) return '永久';
            const d = new Date(iso + 'T00:00:00');
            const today = new Date(this.beijingToday + 'T00:00:00');
            const days = Math.round((d - today) / 86400000);
            if (days < 0) return `已过期 (${iso})`;
            if (days === 0) return '今日到期';
            return `${iso} (剩 ${days}天)`;
        },

        setDirection(dir) {
            const previousFrom = this.form.from;
            const previousTo = this.form.to;
            this.form.direction = dir;
            if (dir === 'home') {
                this.form.from = this.stationsByCity.beijing.includes(this.form.from) ? this.form.from : '北京南';
                this.form.to = this.stationsByCity.tianjin.includes(this.form.to) ? this.form.to : '天津';
            } else {
                this.form.from = this.stationsByCity.tianjin.includes(this.form.from) ? this.form.from : '天津';
                this.form.to = this.stationsByCity.beijing.includes(this.form.to) ? this.form.to : '北京南';
            }
            if (this.form.from !== previousFrom) this.form.start_at = '';
            if (this.form.from !== previousFrom || this.form.to !== previousTo) this.onODChange();
        },

        async toggleEnabled(name, newEnabled) {
            try {
                await this.api('PATCH', `/api/routes/${encodeURIComponent(name)}/enabled`, { enabled: newEnabled });
                await this.refreshRoutes();
            } catch (e) {
                this.toastMsg('切换失败: ' + e);
                await this.refreshRoutes();
            }
        },

        toggleTrain(no) {
            this.trainsSelectionTouched = true;
            const idx = this.form.trains.indexOf(no);
            if (idx >= 0) {
                this.form.trains.splice(idx, 1);
                delete this.form.schedule[no];
            } else {
                this.form.trains.push(no);
                const train = this.availableTrains.find(t => t.train_no === no);
                if (train?.from_time) this.form.schedule[no] = train.from_time;
            }
        },
        trainScheduleHint(no) {
            const t = this.availableTrains.find(x => x.train_no === no);
            if (!t) return this.form.schedule?.[no] || '';
            return `${t.from_time}→${t.to_time}`;
        },
        toggleSeat(s) {
            const idx = this.form.seats.indexOf(s);
            if (idx >= 0) this.form.seats.splice(idx, 1);
            else this.form.seats.push(s);
            if (!this.seatMapLayout) this.form.choose_seats = '';
            else {
                const valid = new Set(this.seatMapLayout.filter(c => c !== 'aisle'));
                this.form.choose_seats = (this.form.choose_seats || '')
                    .split('').filter(c => valid.has(c)).join('');
            }
        },
        toggleChooseSeat(letter) {
            const cur = (this.form.choose_seats || '').split('');
            const idx = cur.indexOf(letter);
            if (idx >= 0) cur.splice(idx, 1);
            else {
                const limit = Math.max(this.form.passengers.length, 1);
                if (cur.length >= limit) cur.splice(limit - 1);
                cur.push(letter);
            }
            this.form.choose_seats = [...new Set(cur)].sort().join('');
        },
        togglePassenger(name) {
            const idx = this.form.passengers.indexOf(name);
            if (idx >= 0) this.form.passengers.splice(idx, 1);
            else if (this.form.passengers.length < 5) this.form.passengers.push(name);
            else this.toastMsg('最多 5 人/笔订单');
            this.form.choose_seats = (this.form.choose_seats || '')
                .slice(0, Math.max(this.form.passengers.length, 1));
        },

        onTargetDateChange() {
            if (this.form.mode === 'oneshot' && isCalendarDate(this.form.target_date)) {
                return this.refreshTrainQueryDate();
            }
        },

        refreshTrainQueryDate(date, manual = false) {
            // 预售范围变化时也重查收起前已加载的列表。手动切模式时保留已选时刻。
            const refreshLoaded = date && (this.trainsLoading || this.trainsLoadHint);
            this.trainQueryDateTouched = manual;
            this.trainQueryDate = date || this.resolveDefaultTrainQueryDate(this.form.mode, this.form.target_date);
            if (this.form.from && this.form.to && (this.trainsExpanded || refreshLoaded
                || (this.form.editing && this.login.logged_in))) {
                return this.loadAvailableTrains();
            }
            this.form.schedule = this.selectedSchedule();
            this.clearTrainResults();
        },

        changeTrainQueryDate(date = this.trainQueryDate) {
            this.trainQueryDateTouched = true;
            this.trainQueryDate = this.clampTrainQueryDate(date);
            if (this.form.from && this.form.to) return this.loadAvailableTrains();
        },

        selectedSchedule() {
            const schedule = {};
            for (const no of this.form.trains) {
                const train = this.availableTrains.find(t => t.train_no === no);
                const time = train?.from_time || this.form.schedule?.[no];
                if (time) schedule[no] = time;
            }
            return schedule;
        },

        onODChange() {
            this.form.schedule = {};
            this.clearTrainResults();
        },
        clearTrainResults() {
            ++this._trainsReqSeq;
            this.trainsLoading = false;
            this.availableTrains = [];
            this.trainsLoadHint = '';
        },

        async loadAvailableTrains() {
            // 切换时刻表前留住已选车次的发车时间，旧请求也不能再更新列表。
            this.form.schedule = this.selectedSchedule();
            this.clearTrainResults();
            if (!this.form.from || !this.form.to) return this.toastMsg('先选出发地和目的地');
            if (this.form.from === this.form.to) return this.toastMsg('出发地和目的地不能相同');
            if (!this.login.logged_in) {
                this.trainsLoadHint = '需要先扫码登录才能查询车次';
                return this.toastMsg(this.trainsLoadHint);
            }
            const seq = this._trainsReqSeq;
            const dateStr = this.clampTrainQueryDate(this.trainQueryDate);
            this.trainQueryDate = dateStr;
            this.trainsLoading = true;
            try {
                const res = await this.api('GET',
                    `/api/trains?from_station=${encodeURIComponent(this.form.from)}&to_station=${encodeURIComponent(this.form.to)}&date=${dateStr}`);
                if (seq !== this._trainsReqSeq) return;
                this.availableTrains = res.trains || [];
                const skipped = res.skipped > 0 ? `，过滤无效 ${res.skipped} 条` : '';
                this.trainsLoadHint = this.availableTrains.length
                    ? `${dateStr} 共 ${this.availableTrains.length} 趟${skipped}`
                    : `${dateStr} 共 0 趟（可切换查询日期或核对出发/到达站）`;
                if (!this.form.editing && !this.trainsSelectionTouched && this.form.trains.length === 0) {
                    const last = this.lastTrainsByDirection[this.form.direction] || [];
                    const available = new Set(this.availableTrains.map(t => t.train_no));
                    this.form.trains = last.filter(no => available.has(no));
                    this.trainsSelectionTouched = true;
                    this.form.schedule = this.selectedSchedule();
                }
            } catch (e) {
                if (seq !== this._trainsReqSeq) return;
                this.trainsLoadHint = '加载失败：' + (e?.message || e);
                this.toastMsg(this.trainsLoadHint);
            } finally {
                if (seq === this._trainsReqSeq) this.trainsLoading = false;
            }
        },

        async openForm(route) {
            this.syncBeijingToday();
            if (!this.stationsByCity.beijing.length || !this.stationsByCity.tianjin.length) {
                await this.loadStations();
            }
            if (route) {
                this.form = {
                    editing: true,
                    name: route.name,
                    mode: route.mode || 'holiday',
                    direction: route.direction || 'home',
                    from: route.from,
                    to: route.to,
                    start_at: route.start_at || '',
                    trains: [...(route.trains || [])],
                    lead_minutes: route.lead_minutes || 5,
                    seats: [...(route.seats || ['二等座'])],
                    choose_seats: route.choose_seats || '',
                    passengers: [...(route.passengers || [])],
                    use_candidate: !!route.use_candidate,
                    expires_at: route.expires_at || '',
                    target_date: route.mode === 'oneshot' ? (route.expires_at || '') : '',
                    original_target_date: route.mode === 'oneshot' ? (route.expires_at || '') : '',
                    original_mode: route.mode || 'holiday',
                    durationPreset: 'custom',
                    enabled: route.enabled !== false,
                    schedule: { ...(route.schedule || {}) },
                };
            } else {
                this.form = emptyForm();
                const last = this.lastForm || {};
                if (last.mode && last.mode !== 'oneshot') this.form.mode = last.mode;
                if (last.direction) this.form.direction = last.direction;
                if (last.from) this.form.from = last.from;
                if (last.to) this.form.to = last.to;
                if (last.lead_minutes != null) this.form.lead_minutes = last.lead_minutes;
                if (last.seats?.length) this.form.seats = [...last.seats];
                if (last.choose_seats != null) this.form.choose_seats = last.choose_seats;
                if (last.use_candidate != null) this.form.use_candidate = !!last.use_candidate;
                if (last.duration_preset) this.form.durationPreset = last.duration_preset;
                if (last.enabled != null) this.form.enabled = !!last.enabled;
                this.setDirection(this.form.direction);
                this.setDuration(this.form.durationPreset);
                this.form.passengers = [...this.lastPassengers];
            }
            this.trainQueryDateTouched = false;
            this.trainQueryDate = this.resolveDefaultTrainQueryDate(this.form.mode, this.form.target_date);
            this.trainsSelectionTouched = this.form.editing;
            this.clearTrainResults();
            this.passengersExpanded = false;
            this.trainsExpanded = this.form.trains.length === 0;
            if (this.login.logged_in && !this.contactsLoaded) this.loadContacts(false);
            this.showForm = true;
            if (route && this.login.logged_in) this.loadAvailableTrains();
        },

        async saveForm() {
            if (this.formSaving) return;
            if (!this.form.from || !this.form.to) return this.toastMsg('出发/到达不能为空');
            if (this.form.trains.length === 0) return this.toastMsg('至少选 1 个车次');
            if (this.form.seats.length === 0) return this.toastMsg('至少选 1 个席别');
            if (this.form.mode === 'oneshot') {
                if (!this.form.target_date) return this.toastMsg('请选择临时任务的乘车日期');
                const sameTarget = this.form.editing && this.form.original_mode === 'oneshot'
                    && this.form.original_target_date === this.form.target_date;
                if (!sameTarget && this.form.target_date < this.minTemporaryDate) {
                    return this.toastMsg(`乘车日期已过自动抢票时间，请选择至少 ${this.presaleAdvanceDays} 天后的日期`);
                }
            }

            const keptPreset = this.form.durationPreset === 'custom'
                ? ((this.lastForm && this.lastForm.duration_preset) || null)
                : (this.form.durationPreset || null);
            const body = {
                name: this.form.name || null,
                mode: this.form.mode || 'holiday',
                direction: this.form.direction,
                from: this.form.from,
                to: this.form.to,
                start_at: this.form.start_at || null,
                trains: this.form.trains,
                lead_minutes: this.form.lead_minutes || 5,
                seats: this.form.seats,
                choose_seats: (this.form.choose_seats || '').toUpperCase(),
                passengers: this.form.passengers,
                use_candidate: !!this.form.use_candidate,
                expires_at: this.form.mode === 'oneshot'
                    ? this.form.target_date : (this.form.expires_at || null),
                enabled: this.form.enabled !== false,
                schedule: this.selectedSchedule(),
                duration_preset: this.form.mode === 'oneshot' ? null : keptPreset,
            };
            this.formSaving = true;
            try {
                await this.api('POST', '/api/routes', body);
                this.toastMsg('保存成功');
                this.showForm = false;
                await Promise.all([this.refreshRoutes(), this.loadPreferences(), this.loadCalendarMonth()]);
            } catch (e) {
                this.toastMsg('保存失败: ' + e);
            } finally {
                this.formSaving = false;
            }
        },

        async del(name) {
            if (typeof confirm === 'function' && !confirm(`确定删除任务 ${name}？`)) return;
            try {
                await this.api('DELETE', `/api/routes/${encodeURIComponent(name)}`);
                this.toastMsg('已删除');
                await Promise.all([this.refreshRoutes(), this.loadCalendarMonth()]);
            } catch (e) { this.toastMsg('删除失败: ' + e); }
        },

        async clearEndedTemporaryRoutes() {
            const ended = this.endedTemporaryRoutes;
            if (!ended.length || this.cleaningEndedRoutes) return;
            if (typeof confirm === 'function' && !confirm(`确定清理全部 ${ended.length} 条已结束的临时任务？`)) return;
            this.cleaningEndedRoutes = true;
            try {
                let removed = 0;
                for (const r of ended) {
                    await this.api('DELETE', `/api/routes/${encodeURIComponent(r.name)}`);
                    removed++;
                }
                this.endedRoutesExpanded = false;
                await Promise.all([this.refreshRoutes(), this.loadCalendarMonth()]);
                this.toastMsg(`已清理 ${removed} 条已结束临时任务`);
            } catch (e) {
                await Promise.all([this.refreshRoutes(), this.loadCalendarMonth()]);
                this.toastMsg('清理失败: ' + e);
            } finally {
                this.cleaningEndedRoutes = false;
            }
        },

        _sleep(ms) {
            return new Promise(resolve => setTimeout(resolve, ms));
        },

        async runNow(name, dryRun) {
            if (!dryRun) {
                if (typeof confirm === 'function' && !confirm(`立即抢票 ${name}？(生产模式)`)) return;
                try {
                    await this.api('POST', `/api/routes/${encodeURIComponent(name)}/run?dry_run=false&start_now=true`);
                    this.toastMsg('已触发 抢票，稍后可点击日历对应日期查看记录');
                } catch (e) { this.toastMsg('触发失败: ' + e); }
                return;
            }
            if (this.dryRunningRoutes[name]) return;
            this.dryRunningRoutes = { ...this.dryRunningRoutes, [name]: true };
            try {
                const today = new Date();
                const startDt = new Date(today);
                startDt.setDate(startDt.getDate() - 1);
                const endDt = new Date(today);
                endDt.setDate(endDt.getDate() + 60);
                const route = (this.routes || []).find(r => r.name === name);
                if (route && route.expires_at) {
                    const expDt = new Date(route.expires_at + 'T00:00:00');
                    const maxDt = new Date(today);
                    maxDt.setDate(maxDt.getDate() + 380);
                    if (!isNaN(expDt.getTime()) && expDt > endDt && expDt <= maxDt) {
                        endDt.setTime(expDt.getTime());
                    }
                }
                const start = this._isoLocal(startDt);
                const end = this._isoLocal(endDt);
                const historyUrl = `/api/grab-history?start=${start}&end=${end}&include_dry_run=true`;
                const knownIds = new Set();
                try {
                    const before = await this.api('GET', historyUrl);
                    for (const e of (before.history || [])) {
                        if (e && e.id) knownIds.add(e.id);
                    }
                } catch (e) {}

                await this.api('POST', `/api/routes/${encodeURIComponent(name)}/run?dry_run=true&start_now=true`);

                let found = null;
                for (let attempt = 0; attempt < 25; attempt++) {
                    await this._sleep(1500);
                    if (this._destroyed) return;
                    try {
                        const res = await this.api('GET', historyUrl);
                        const match = (res.history || []).find(
                            e => e && e.route_name === name && e.dry_run && (!e.id || !knownIds.has(e.id))
                        );
                        if (match) {
                            found = match;
                            break;
                        }
                    } catch (e) {}
                }
                if (found) {
                    this.loadGrabHistory();
                    this.dryRunModal = {
                        open: true,
                        routeName: name,
                        entry: this._normalizeGrabCard(found),
                    };
                } else {
                    this.toastMsg('试跑仍在后台执行，稍后可在日历对应日期查看记录');
                }
            } catch (e) {
                this.toastMsg('触发试跑失败: ' + e);
            } finally {
                const next = { ...this.dryRunningRoutes };
                delete next[name];
                this.dryRunningRoutes = next;
            }
        },

        onEscapeKey() {
            if (this.dryRunModal && this.dryRunModal.open) {
                this.dryRunModal.open = false;
                return;
            }
            if (this.showLogin) {
                this.closeLogin();
                return;
            }
            if (this.showForm && !this.formSaving) {
                this.showForm = false;
                return;
            }
            if (this.calModal && this.calModal.open && !this.calModal.saving && !this.tempTask.submitting) {
                this.closeCalModal();
                return;
            }
            if (this.showDayDetail) {
                this.showDayDetail = false;
                return;
            }
            if (this.showNotifyConfig && !this.notifySaving) {
                this.showNotifyConfig = false;
                return;
            }
            if (this.showHelp) {
                this.showHelp = false;
            }
        },

        routePassengerSeatSummary(route) {
            const pax = (route.passengers && route.passengers.length > 0)
                ? route.passengers.join('、')
                : '默认乘车人';
            const seats = (route.seats && route.seats.length > 0)
                ? route.seats.join('/')
                : '二等座';
            const choose = route.choose_seats ? `(${route.choose_seats})` : '';
            return `${pax} · ${seats}${choose}`;
        },

        routeTriggerSummary(route) {
            if (route.enabled === false) {
                return { text: '已停用', highlight: false };
            }
            const targetIso = route.mode === 'oneshot' ? route.expires_at : route.next_target_date;
            const clock = (route.start_at || (this.saleTimes && this.saleTimes[route.from]) || '').slice(0, 5);
            if (!targetIso) {
                return {
                    text: clock ? `近30天无触发 · ${clock} 起售` : '近30天无触发',
                    highlight: false,
                };
            }
            const saleDate = new Date(targetIso + 'T00:00:00');
            if (isNaN(saleDate.getTime())) {
                return { text: clock ? `${clock} 起售` : '—', highlight: false };
            }
            saleDate.setDate(saleDate.getDate() - this.presaleAdvanceDays);
            const today = new Date(this.beijingToday + 'T00:00:00');
            const diffDays = Math.round((saleDate - today) / 86400000);
            const timePart = clock ? ` ${clock}` : '';
            if (diffDays === 0) return { text: `今日${timePart} 开抢`, highlight: true };
            if (diffDays === 1) return { text: `明日${timePart} 开抢`, highlight: false };
            if (diffDays < 0) return { text: '起售时间已过', highlight: false };
            return { text: `${saleDate.getMonth() + 1}月${saleDate.getDate()}日${timePart} 开抢`, highlight: false };
        },

        routeExpirySummary(route) {
            if (route.mode === 'oneshot') return null;
            if (!route.expires_at) return { text: '未设截止日', warn: true };
            const d = new Date(route.expires_at + 'T00:00:00');
            if (isNaN(d.getTime())) return null;
            const today = new Date(this.beijingToday + 'T00:00:00');
            const days = Math.round((d - today) / 86400000);
            if (days < 0) return { text: `已过期 (${route.expires_at})`, warn: true };
            if (days === 0) return { text: '今日到期', warn: true };
            if (days <= 14) return { text: `剩 ${days} 天到期`, warn: true };
            return { text: `至 ${route.expires_at}（剩 ${days} 天）`, warn: false };
        },

        openHelp() {
            this.showHelp = true;
        },

        loginStatusText() {
            const result = this.login.result || '';
            if (result.startsWith('error:')) return result.slice(6).trim();
            if (result === 'expired') return '二维码已过期，请刷新二维码';
            if (result === 'timeout') return '扫码超时，请刷新二维码';
            if (result === 'success' || result === 'already-logged-in') return '登录成功';
            return result || (this.login.in_progress ? '等待扫码' : '未启动');
        },

        _resetQrAuthCopy() {
            this.qrAuthCopied = false;
            this.qrAuthFallbackVisible = false;
            if (this._qrAuthCopyTimer) {
                clearTimeout(this._qrAuthCopyTimer);
                this._qrAuthCopyTimer = null;
            }
        },

        async copyQrAuthUrl() {
            const url = this.login && this.login.qr_auth_url;
            if (!url) return;
            try {
                if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
                    await navigator.clipboard.writeText(url);
                    this.qrAuthFallbackVisible = false;
                    this.qrAuthCopied = true;
                    if (this._qrAuthCopyTimer) clearTimeout(this._qrAuthCopyTimer);
                    this._qrAuthCopyTimer = setTimeout(() => {
                        this.qrAuthCopied = false;
                        this._qrAuthCopyTimer = null;
                    }, 2000);
                    return;
                }
            } catch (e) {}
            this.qrAuthCopied = false;
            this.qrAuthFallbackVisible = true;
            if (typeof this.$nextTick === 'function') {
                this.$nextTick(() => {
                    const el = this.$refs && this.$refs.qrAuthFallbackInput;
                    if (el && typeof el.select === 'function') {
                        el.focus();
                        el.select();
                    }
                });
            }
        },

        closeLogin() {
            this.showLogin = false;
            this._resetQrAuthCopy();
            if (this.qrPoll !== null) {
                clearInterval(this.qrPoll);
                this.qrPoll = null;
            }
            if (this.login.in_progress) {
                this.login.in_progress = false;
                this.login.qr_path = null;
                this.login.qr_auth_url = null;
                this.api('POST', '/api/login/cancel').catch(() => {});
            }
        },

        async openLogin() {
            const forceRestart = !!this.showLogin || !!this.login.logged_in;
            this.showLogin = true;
            this.login.qr_path = null;
            this.login.qr_auth_url = null;
            this.login.result = null;
            this.login.in_progress = true;
            this._resetQrAuthCopy();
            clearInterval(this.qrPoll);
            this.qrPoll = null;
            try {
                const resp = await this.api('POST', '/api/login/start', forceRestart ? { force: true } : undefined);
                if (resp.qr_path) this.login.qr_path = resp.qr_path;
                this.login.qr_auth_url = resp.qr_auth_url || null;
                this.qrTimestamp = Date.now();
                clearInterval(this.qrPoll);
                const poll = setInterval(async () => {
                    await this.refreshLogin();
                    if (!this.login.in_progress || !this.login.qr_auth_url) {
                        this._resetQrAuthCopy();
                    }
                    if (this.qrPoll !== poll || this.login.in_progress || !this.login.result) return;
                    clearInterval(poll);
                    this.qrPoll = null;
                    if (this.login.result === 'success' || this.login.result === 'already-logged-in') {
                        this.showLogin = false;
                        // 联系人按"主动按按钮"原则不预拉，用户开表单时 lazy load。
                        this.contactsLoaded = false;
                        if (this.orders.night_paused) {
                            this.toastMsg('登录成功（夜间维护时段暂不自动查单，05:15 后自动刷新）');
                            this.loadOrders(false, true);
                        } else {
                            this.toastMsg('登录成功');
                            this.loadOrders(true);
                        }
                        return;
                    }
                    this.toastMsg(this.loginStatusText());
                }, 2000);
                this.qrPoll = poll;
            } catch (e) {
                this.login.in_progress = false;
                this.login.qr_path = null;
                this.login.qr_auth_url = null;
                this._resetQrAuthCopy();
                this.login.result = 'error: 未能启动扫码，请刷新二维码再试';
                this.toastMsg(this.loginStatusText());
            }
        },
        async logout() {
            if (!confirm('确定退出登录？')) return;
            try {
                await this.api('POST', '/api/login/logout');
                this.contacts = [];
                this.contactsLoaded = false;
                this.ordersByDate = {};
                this.orderChecks = {};
                this.tripChecks = [];
                this.ordersCheckError = '';
                this.orders = { fetched_at: null, count: 0, warning: '', night_paused: false };
                this.ordersLoaded = false;
                await this.refreshLogin();
                this.toastMsg('已退出');
            } catch (e) {
                this.toastMsg('退出失败: ' + e);
            }
        },

        formatNext(iso) {
            if (!iso) return '—';
            const d = new Date(iso);
            const diffMin = Math.round((d - new Date()) / 60000);
            if (diffMin < 60) return `${diffMin} 分钟后`;
            if (diffMin < 24 * 60) return `${Math.round(diffMin / 60)} 小时后`;
            return d.toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
        },
        // 路线表里展示"C2595 13:24"；schedule 缺该车次时只显示车次号
        trainWithTime(route, no) {
            const t = (route.schedule || {})[no];
            return t ? `${no} ${t}` : no;
        },
        // 把目标日期（YYYY-MM-DD）渲染成"5月23日 周五（若干天后）"
        formatTargetDate(iso) {
            if (!iso) return '—';
            const d = new Date(iso + 'T00:00:00');
            const wk = ['周日','周一','周二','周三','周四','周五','周六'][d.getDay()];
            const today = new Date(this.beijingToday + 'T00:00:00');
            const days = Math.round((d - today) / 86400000);
            const tail = days < 0 ? `${-days}天前` : (days === 0 ? '今天' : (days === 1 ? '明天' : `${days}天后`));
            return `${d.getMonth() + 1}月${d.getDate()}日 ${wk}（${tail}）`;
        },
        isTemporaryEnded(route) {
            if (route.mode !== 'oneshot' || !route.expires_at) return false;
            return isCalendarDate(route.expires_at) && route.expires_at < this.minTemporaryDate;
        },
        formatHeartbeat(iso) {
            if (!iso) return '';
            // 引用 nowTick 让这个方法在 30s tick 时被重新求值（Alpine 的 reactive 依赖）
            const now = this.nowTick;
            const diffSec = Math.round((now - new Date(iso)) / 1000);
            if (diffSec < 60) return `${diffSec}秒前`;
            if (diffSec < 3600) return `${Math.round(diffSec / 60)}分钟前`;
            return `${Math.round(diffSec / 3600)}小时前`;
        },
        // 后端 LOGIN_FRESH_SECONDS = 25 * 60，pill 颜色阶梯比这个阈值留 5 分钟手动续命缓冲。
        loginFreshness() {
            if (!this.login.logged_in) return 'unknown';
            const iso = this.login.last_keepalive_at;
            if (!iso) return 'fresh'; // 刚扫码登录尚无业务调用记录
            const diffMin = (this.nowTick - new Date(iso)) / 60000;
            if (diffMin < 10) return 'fresh';   // 绿
            if (diffMin < 20) return 'stale';   // 橙：建议刷新
            return 'expiring';                  // 红：接近 25 分钟阈值
        },
        loginFreshnessHint() {
            switch (this.loginFreshness()) {
                case 'stale':    return '登录态接近过期，建议重新扫码';
                case 'expiring': return '登录态即将过期（>20 分钟未活跃），尽快重新扫码';
                default:         return '最近活跃：' + (this.login.last_keepalive_at || '未知');
            }
        },

        async api(method, url, body) {
            const opts = {
                method,
                headers: { 'Content-Type': 'application/json' },
                credentials: 'same-origin',
            };
            if (body) opts.body = JSON.stringify(body);
            const r = await fetch(url, opts);
            if (!r.ok) {
                const raw = await r.text();
                let detail = raw;
                try { const j = JSON.parse(raw); detail = j.detail || JSON.stringify(j); } catch {}
                // 401 分两层：webapp 会话失效（"未登录" / "会话已失效"）→ 跳输码页；
                // 12306 cookies 失效（"登录已失效，请先扫码" / 其它 12306 错误） → 抛错让 caller 处理。
                // 误把 12306 失效当 webapp 会话失效会和 /auth.html 的 logged_in:true→/ 形成循环跳页，
                // 表现为画面闪变（symptom：浏览器在 / 和 /auth.html 间反复跳，loadOrders 持续 401）。
                if (r.status === 401) {
                    const authHeader = r.headers && typeof r.headers.get === 'function'
                        ? r.headers.get('X-Auth-Required')
                        : null;
                    if (authHeader === 'gate') {
                        this._redirectToGate();
                        throw new Error('需要访问口令验证');
                    }
                    const isWebappAuthFail = authHeader === 'webapp'
                        || (!authHeader && (detail === '未登录' || detail.startsWith('会话已失效')));
                    if (isWebappAuthFail) {
                        window.location.replace('/auth.html');
                        throw new Error('session 已失效');
                    }
                }
                throw new Error(`HTTP ${r.status}: ${detail}`);
            }
            return r.json();
        },
        toastMsg(msg) {
            this.toast = msg;
            if (this._toastTimer) clearTimeout(this._toastTimer);
            this._toastTimer = setTimeout(() => {
                this.toast = '';
                this._toastTimer = null;
            }, 3000);
        },
    };
    app.tempTask = createTempTask(app);
    return app;
}

// 列表和查询条件一起写入。切换站点后不能把原列表当成新站查出的结果。
function createTempTask(app, fromStation = '', toStation = '', route = {}) {
    return {
        open: false, submitting: false, fromStation, toStation, start_at: '',
        passengers: [...(route.passengers || [])],
        seat: route.seats?.[0] || '二等座',
        useCandidate: !!route.use_candidate,
        trainsLoading: false, trainsHint: '', selectedTrains: [],
        queryDate: '', trainsLoadedFor: null, _availableTrains: [],
        get availableTrains() { return this._availableTrains; },
        set availableTrains(list) {
            // null 表示尚未查到结果，空数组表示已成功查询但没有车次。
            this._availableTrains = list ?? [];
            this.trainsLoadedFor = list ? {
                iso: app.calModal.iso, from: this.fromStation, to: this.toStation,
                queryDate: this.queryDate || app.tempQueryDate,
            } : null;
        },
    };
}

function isCalendarDate(iso) {
    if (typeof iso !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(iso)) return false;
    const [year, month, day] = iso.split('-').map(Number);
    const d = new Date(iso + 'T12:00:00');
    return year > 0 && d.getFullYear() === year && d.getMonth() + 1 === month && d.getDate() === day;
}

function emptyForm() {
    return {
        editing: false,
        name: '',
        mode: 'holiday',
        direction: 'home',
        from: '',
        to: '',
        start_at: '',
        trains: [],
        schedule: {},
        lead_minutes: 5,
        seats: ['二等座'],
        choose_seats: '',
        passengers: [],
        use_candidate: false,
        expires_at: '',
        target_date: '',
        original_target_date: '',
        original_mode: '',
        durationPreset: '3m',
        enabled: true,
    };
}
