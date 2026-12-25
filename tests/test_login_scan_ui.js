// 手机已确认后跟随同一次扫码的核对结果，失败后仍可用“刷新二维码”重新开始。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const timers = new Map();
let timerId = 0;
const context = vm.createContext({
    setInterval(fn) { timers.set(++timerId, fn); return timerId; },
    clearInterval(id) { timers.delete(id); },
});
const staticDir = path.join(__dirname, '../app/static');
vm.runInContext(fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8'), context);
const app = context.trainApp();
const hints = [];
const startBodies = [];
const orderCalls = [];
let cancelCalls = 0;
let starts = 0;
let loadedOrders = 0;
let state = {};
app.api = async (method, url, body) => {
    if (url === '/api/login/status') return state;
    if (url === '/api/login/cancel') {
        assert.equal(method, 'POST');
        cancelCalls++;
        return {ok: true};
    }
    assert.equal(url, '/api/login/start');
    assert.equal(method, 'POST');
    starts++;
    startBodies.push(body);
    return {
        qr_path: 'test-qr',
        qr_auth_url: 'https://mobile.12306.cn/otsmobile/h5/otsbussiness/downloadapp/downloadapp.html?loginUUID=test-uuid',
    };
};
app.toastMsg = msg => hints.push(msg);
app.loadOrders = (force = false, cachedOnly = false) => {
    loadedOrders++;
    orderCalls.push({force, cachedOnly});
};

async function main() {
    app.loginPoll = context.setInterval(() => {});
    // 未登录首次点击：不传 force，保留原有免重扫体验
    await app.openLogin();
    assert.equal(startBodies[0], undefined);
    state = {logged_in: true, in_progress: true, result: '正在核对账号资料（第 2/3 次）'};
    await timers.get(app.qrPoll)();
    assert.equal(app.showLogin, true);
    assert.match(app.loginStatusText(), /第 2\/3 次/);
    state = {logged_in: true, in_progress: false, result: 'error: 等待 12306 返回账号资料超时'};
    await timers.get(app.qrPoll)();
    assert.equal(app.showLogin, true);
    assert.equal(app.loginStatusText(), '等待 12306 返回账号资料超时');
    assert.equal(hints.at(-1), app.loginStatusText());
    assert.equal(loadedOrders, 0);
    assert.ok(timers.has(app.loginPoll));

    const html = fs.readFileSync(path.join(staticDir, 'index.html'), 'utf8');
    assert.match(html, /@click="openLogin\(\)"[^>]*>刷新二维码/);
    assert.doesNotMatch(html, /\/owner\.html|用户管理|12306 退出/);
    assert.match(html, />退出页面<\/button>/);
    assert.doesNotMatch(html, /\.cal-outside-presale::after|\.cal-other-month::before/);
    // 弹窗已开时点击刷新二维码：传 { force: true }
    await app.openLogin();
    assert.equal(starts, 2);
    assert.deepEqual({...startBodies[1]}, {force: true});
    state = {logged_in: true, in_progress: false, result: 'success'};
    await timers.get(app.qrPoll)();
    assert.equal(app.showLogin, false);
    assert.equal(loadedOrders, 1);
    assert.deepEqual(orderCalls.at(-1), {force: true, cachedOnly: false});
    assert.equal(hints.at(-1), '登录成功');
    assert.ok(timers.has(app.loginPoll));

    // 已登录且弹窗关闭时点击「重新登录 12306」：也必须传 { force: true }；关闭取消立即清 in_progress 与 qr_auth_url
    assert.equal(app.login.logged_in, true);
    assert.equal(app.showLogin, false);
    await app.openLogin();
    assert.equal(starts, 3);
    assert.deepEqual({...startBodies[2]}, {force: true});
    assert.match(app.login.qr_auth_url, /loginUUID=test-uuid/);

    // 复制授权链接：无 navigator.clipboard 时降级展示只读输入框；有 clipboard 时短暂显示已复制
    await app.copyQrAuthUrl();
    assert.equal(app.qrAuthFallbackVisible, true);
    assert.equal(app.qrAuthCopied, false);

    let copiedText = '';
    context.navigator = { clipboard: { writeText: async text => { copiedText = text; } } };
    context.setTimeout = fn => { fn._scheduled = true; return 99; };
    context.clearTimeout = () => {};
    await app.copyQrAuthUrl();
    assert.equal(copiedText, app.login.qr_auth_url);
    assert.equal(app.qrAuthCopied, true);
    assert.equal(app.qrAuthFallbackVisible, false);

    app.closeLogin();
    assert.equal(app.showLogin, false);
    assert.equal(app.login.in_progress, false);
    assert.equal(app.login.qr_path, null);
    assert.equal(app.login.qr_auth_url, null);
    assert.equal(app.qrAuthFallbackVisible, false);
    assert.equal(cancelCalls, 1);

    // 401 且 X-Auth-Required: gate 自动跳转 /gate?next=...
    const redirects = [];
    const gateCtx = vm.createContext({
        window: { location: { pathname: '/', search: '?tab=1', replace: url => redirects.push(url) } },
        fetch: async () => ({
            ok: false,
            status: 401,
            headers: { get: name => name === 'X-Auth-Required' ? 'gate' : null },
            text: async () => JSON.stringify({ detail: '需要访问口令验证' }),
        }),
    });
    vm.runInContext(fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8'), gateCtx);
    const gateApp = gateCtx.trainApp();
    await assert.rejects(() => gateApp.api('GET', '/api/routes'), /访问口令/);
    assert.equal(redirects.at(-1), '/gate?next=%2F%3Ftab%3D1');
    const meOk = await gateApp.refreshMe();
    assert.equal(meOk, false);
    assert.equal(gateApp._gateRedirecting, true);
    assert.equal(redirects.length, 2);

    // webappLogout() 按 gate_enabled 分流跳转 /gate 或 /auth.html，异常安全回落，绝不触发 12306 退出
    async function runWebappLogout(fetchImpl) {
        const urls = [];
        const navs = [];
        const logoutCtx = vm.createContext({
            window: { location: { replace: u => navs.push(u) } },
            fetch: async (url, opts) => {
                urls.push({ url, method: opts && opts.method });
                return fetchImpl(url, opts);
            },
        });
        vm.runInContext(fs.readFileSync(path.join(staticDir, 'app.js'), 'utf8'), logoutCtx);
        await logoutCtx.trainApp().webappLogout();
        assert.deepEqual(urls, [{ url: '/api/auth/logout', method: 'POST' }]);
        return navs;
    }
    assert.deepEqual(
        await runWebappLogout(async () => ({ ok: true, status: 200, json: async () => ({ ok: true, gate_enabled: true }) })),
        ['/gate'],
    );
    assert.deepEqual(
        await runWebappLogout(async () => ({ ok: true, status: 200, json: async () => ({ ok: true, gate_enabled: false }) })),
        ['/auth.html'],
    );
    assert.deepEqual(
        await runWebappLogout(async () => ({ ok: true, status: 200, json: async () => ({ ok: true, gate_enabled: 'true' }) })),
        ['/auth.html'],
    );
    assert.deepEqual(
        await runWebappLogout(async () => ({
            ok: false,
            status: 401,
            headers: { get: name => name === 'X-Auth-Required' ? 'gate' : null },
        })),
        ['/gate'],
    );
    assert.deepEqual(
        await runWebappLogout(async () => { throw new Error('network down'); }),
        ['/auth.html'],
    );
    assert.deepEqual(
        await runWebappLogout(async () => ({ ok: true, status: 200, json: async () => { throw new Error('bad json'); } })),
        ['/auth.html'],
    );
    assert.deepEqual(
        await runWebappLogout(async () => ({ ok: false, status: 500, json: async () => ({ detail: 'err' }) })),
        ['/auth.html'],
    );

    // 夜间维护期扫码成功：仅读缓存不强查 12306，并提示 05:15 后自动刷新
    app.orders.night_paused = true;
    await app.openLogin();
    state = {logged_in: true, in_progress: false, result: 'success'};
    await timers.get(app.qrPoll)();
    assert.equal(app.showLogin, false);
    assert.deepEqual(orderCalls.at(-1), {force: false, cachedOnly: true});
    assert.match(hints.at(-1), /夜间维护时段暂不自动查单/);

    app.destroy();
    assert.equal(timers.size, 0);
    await checkPublicScanPage();
    console.log('扫码进度、失败提示、刷新后重新核对及首页定时刷新均通过');
}

async function checkPublicScanPage() {
    const authUrl = 'https://mobile.12306.cn/otsmobile/h5/otsbussiness/downloadapp/downloadapp.html?loginUUID=pub-uuid';
    let startResult = {ok: true, json: async () => ({qr_ready: false, qr_auth_url: null})};
    const html = fs.readFileSync(path.join(staticDir, 'auth.html'), 'utf8');
    assert.doesNotMatch(html, /pending_approval|等待管理员批准/);
    assert.doesNotMatch(html, /x-init="init\(\)"/); // Alpine 会自动调用 init，避免并发补发两份会话。
    assert.match(html, />打开 12306 授权<\/a>/);
    assert.doesNotMatch(html, /打开 12306 授权（实验）/);
    assert.match(html, /复制授权链接/);
    let statusReply = {status: 'scanning', qr_ready: true, qr_auth_url: authUrl};
    const authRedirects = [];
    const publicPage2 = vm.createContext({
        window: { location: { pathname: '/auth.html', search: '', replace: u => authRedirects.push(u) } },
        fetch: async url => url === '/api/auth/scan-start' ? startResult
            : {ok: true, json: async () => statusReply},
        setInterval() { return 1; },
        clearInterval() {},
        setTimeout() { return 2; },
        clearTimeout() {},
    });
    vm.runInContext(html.match(/<script>\s*([\s\S]*?)<\/script>/)[1], publicPage2);
    const page = publicPage2.authPage();
    await page.startScan();
    assert.equal(page.qrLoaded, false);
    assert.equal(page.qrAuthUrl, '');
    await page.pollOnce();
    assert.equal(page.qrLoaded, true);
    assert.equal(page.qrAuthUrl, authUrl);

    // 降级复制展开只读框
    await page.copyQrAuthUrl();
    assert.equal(page.qrAuthFallbackVisible, true);

    // 终态立即隐藏授权链接并清降级框
    statusReply = {status: 'error', message: '本服务为单用户模式，仅限已绑定的本人 12306 账号登录'};
    await page.pollOnce();
    assert.equal(page.status, 'error');
    assert.equal(page.qrAuthUrl, '');
    assert.equal(page.qrAuthFallbackVisible, false);
    assert.match(page.errorMsg, /单用户模式/);
    assert.equal(page.pollTimer, null);

    // 收到 401 + X-Auth-Required: gate 时跳 /gate?next=%2Fauth.html
    startResult = {
        ok: false,
        status: 401,
        headers: { get: name => name === 'X-Auth-Required' ? 'gate' : null },
        json: async () => ({detail: '需要访问口令验证'}),
    };
    await page.startScan();
    assert.equal(authRedirects.at(-1), '/gate?next=%2Fauth.html');

    startResult = {ok: false, status: 429, json: async () => ({detail: '启动扫码过于频繁，请稍后再试'})};
    await page.startScan();
    assert.equal(page.status, 'error');
    assert.match(page.errorMsg, /过于频繁/);

    await checkGatePageNextSanitization();
}

async function checkGatePageNextSanitization() {
    const pySrc = fs.readFileSync(path.join(__dirname, '../app/access_gate.py'), 'utf8');
    const htmlMatch = pySrc.match(/_GATE_HTML = r"""([\s\S]*?)"""/);
    assert.ok(htmlMatch, '未找到 _GATE_HTML');
    const scriptMatch = htmlMatch[1].match(/<script>\s*([\s\S]*?)<\/script>/);
    assert.ok(scriptMatch, '未找到 /gate 内联脚本');
    const script = scriptMatch[1];

    async function runGateStatusRedirect(search) {
        let redirectedTo = null;
        const noopEl = {
            value: '',
            type: 'password',
            hidden: true,
            textContent: '',
            disabled: false,
            readOnly: false,
            addEventListener() {},
            setAttribute() {},
            focus() {},
            select() {},
        };
        const ctx = vm.createContext({
            URL,
            URLSearchParams,
            document: { getElementById: () => ({ ...noopEl }) },
            window: {
                location: {
                    origin: 'https://train.example.com:8443',
                    search,
                    replace(u) { redirectedTo = u; },
                },
            },
            fetch: async () => ({ ok: true, json: async () => ({ enabled: true, authenticated: true }) }),
            setInterval() { return 1; },
            clearInterval() {},
        });
        vm.runInContext(script, ctx);
        await new Promise(resolve => setImmediate(resolve));
        return redirectedTo;
    }

    for (const badSearch of [
        '?next=%2F%09%2Fevil.com',
        '?next=%2F%0a%2Fevil.com',
        '?next=%2F%0d%2Fevil.com',
        '?next=%2F%2509%2Fevil.com',
        '?next=%2F%2Fevil.com',
        '?next=%2F%5Cevil.com',
        '?next=%2Fapi',
        '?next=%2Fapi%2Fstations',
        '?next=%2Fgate',
        '?next=%2Fdocs%2F',
        '?next=https%3A%2F%2Fevil.com',
    ]) {
        const target = await runGateStatusRedirect(badSearch);
        assert.equal(target, '/', `危险 next 应回落至 /: ${badSearch} -> ${target}`);
    }
    assert.equal(await runGateStatusRedirect('?next=%2Fauth.html'), '/auth.html');
    assert.equal(await runGateStatusRedirect('?next=%2Findex.html%3Ftab%3D1'), '/index.html?tab=1');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
