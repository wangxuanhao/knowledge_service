// 认证脚本先于工作台启动，以便会话未确认时屏蔽受保护的页面，并为后续请求附加认证。
/* ============================================================================
   auth.js —— 前端认证：令牌管理 / fetch 自动鉴权 / 独立登录页跳转 / 按角色显隐
   ----------------------------------------------------------------------------
   设计要点：
   1. 令牌存 localStorage（kg_token），并补丁 window.fetch：同源 /api/ 请求
      自动带上 Authorization: Bearer，业务代码（app.js 的 api() 等）无需改动；
   2. 启动门控：主页脚本先等 window.__authReady。auth.js 在确认登录成功后才
      resolve 它；**无令牌或令牌失效时整页跳到独立登录页 /login**，不用浮层；
   3. 任何请求返回 401（且本来带了令牌）时清空令牌并跳登录页（掉线统一处理）；
   4. 三档角色对应的 body 类：
        is-superadmin 仅超级管理员；
        is-admin      超级管理员或管理员（能写入，CSS 据此显示 .admin-only）；
        is-viewer     只读用户。
      真正拦截在后端中间件，前端隐藏只是体验。
   5. 服务端没启用鉴权（测试桩 / KG_AUTH_DISABLED=1，policy.auth_enabled 为假）
      时直接放行，不跳登录页。
   ============================================================================ */
(function () {
    'use strict';

    var TOKEN_KEY = 'kg_token';

    // ── 令牌存取 ────────────────────────────────────────────────────────────
    function getToken() { try { return localStorage.getItem(TOKEN_KEY) || ''; } catch (e) { return ''; } }
    function setToken(t) { try { localStorage.setItem(TOKEN_KEY, t); } catch (e) {} }
    function clearToken() { verifiedSessionToken = ''; verifiedSessionOwner = ''; window.WorkspaceContext?.clear(); try { localStorage.removeItem(TOKEN_KEY); } catch (e) {} }

    var currentUser = null;
    var verifiedSessionToken = '', verifiedSessionOwner = '';
    // 服务端是否真的启用鉴权：null=还不知道，true=启用（要先登录），false=没启用。
    // Only an explicit false policy permits the auth-disabled development service.
    var authEnforced = null;
    var policyProbe = null;

    // ── 跳独立登录页 ──────────────────────────────────────────────────────────
    // 带上当前路径作为 next，登录后回到他本来要去的页面。
    function goLogin() {
        var here = encodeURIComponent(window.location.pathname + window.location.search);
        window.location.replace('/login?next=' + here);
    }

    // ── 补丁全局 fetch：自动注入鉴权头 + 集中处理 401 ────────────────────────
    var nativeFetch = window.fetch.bind(window);
    function originalFetch(input, init) {
        var url = typeof input === 'string' ? input : (input && input.url) || '';
        var debug = false;
        try { debug = window.sessionStorage.getItem('kg_debug_requests') === '1'; } catch (e) {}
        if (!debug || !isApiRequest(url)) return nativeFetch(input, init);

        var started = window.performance.now();
        var path = new URL(url, window.location.href).pathname;
        var match = /^\/api\/projects\/([\w.:-]{1,128})(?:\/|$)/.exec(path);
        var fields = {
            '方法': init?.method || input?.method || 'GET',
            '项目ID': match ? match[1] : '-'
        };
        return nativeFetch(input, init).then(function (response) {
            var log = response.ok ? console.debug : console.warn;
            log.call(console, '[知识工作台] 收到接口响应头', {
                ...fields, '状态码': response.status,
                '请求ID': response.headers?.get('X-Request-ID') || '-',
                '耗时（毫秒）': Math.round(window.performance.now() - started)
            });
            return response;
        }, function (error) {
            console.warn(error?.name === 'AbortError'
                ? '[知识工作台] 接口请求已取消' : '[知识工作台] 接口请求失败', {
                ...fields, '耗时（毫秒）': Math.round(window.performance.now() - started)
            });
            throw error;
        });
    }
    var conversationReauthRequired = false;
    function isApiRequest(url) {
        // 既认相对路径（'/api/...'），也认同源绝对地址（'http://host/api/...'）。
        if (!url) return false;
        if (url.indexOf('/api/') === 0) return true;
        try {
            var parsed = new URL(url, window.location.href);
            return parsed.origin === window.location.origin
                && parsed.pathname.indexOf('/api/') === 0;
        } catch (e) { return false; }
    }
    window.fetch = function (input, init) {
        var url = typeof input === 'string' ? input : (input && input.url) || '';
        var isApi = isApiRequest(url);
        var token = getToken();
        // 登录接口本身不带令牌（否则会被当成"掉线"误处理）。
        if (token && isApi && url.indexOf('/api/auth/login') === -1) {
            init = init || {};
            var headers = new Headers(init.headers || (typeof input !== 'string' ? input.headers : undefined));
            if (!headers.has('Authorization')) headers.set('Authorization', 'Bearer ' + token);
            init.headers = headers;
        }
        return originalFetch(input, init).then(function (response) {
            // 401 统一处理：令牌失效 / 过期 / 被改口令 / 被停用 → 清登录态并跳登录页。
            // 只在"本来带着令牌"时才算掉线，避免未登录首屏的杂散 401 触发跳转循环。
            if (response.status === 401 && isApi && getToken()) {
                clearToken();
                goLogin();
            }
            return response;
        });
    };

    // Only personal QA history can keep a draft on this page after expiry. It still
    // sends the normal bearer token and receives the normal server authorization.
    async function fetchConversation(input, init) {
        var url = typeof input === 'string' ? input : (input && input.url) || '';
        var parsed = new URL(url, window.location.href);
        if (parsed.origin !== window.location.origin || !/^\/api\/projects\/[^/]+\/qa\/conversations(?:\/[^/]+)?$/.test(parsed.pathname)) {
            throw new Error('此接口仅用于个人问答会话');
        }
        var token = getToken(), owner = currentUser && String(currentUser.id), abortSignal = init && init.signal;
        var needsAuth = authEnforced !== false;
        function assertSameSession() {
            if (abortSignal && abortSignal.aborted) throw abortSignal.reason || new DOMException('请求已取消', 'AbortError');
            if (needsAuth && (getToken() !== token || !currentUser || String(currentUser.id) !== owner)) {
                throw Object.assign(new Error('登录状态已变化，请使用原账号重新登录后重试，本页未保存内容已保留'), {status: 401});
            }
        }
        if (needsAuth && (!token || !owner)) throw Object.assign(new Error('登录已失效，请在新标签页重新登录原账号后重试'), {status: 401});
        if (needsAuth && (conversationReauthRequired || token !== verifiedSessionToken || owner !== verifiedSessionOwner)) {
            var identity = await originalFetch('/api/auth/me', {headers: {Authorization: 'Bearer ' + token}, signal: abortSignal});
            var data = await identity.json().catch(function () { return {}; });
            assertSameSession();
            if (!identity.ok || String(data.user && data.user.id) !== owner) {
                throw Object.assign(new Error('请使用原账号重新登录后重试，本页未保存内容已保留'), {status: 401});
            }
            verifiedSessionToken = token; verifiedSessionOwner = owner;
            conversationReauthRequired = false;
        }
        init = Object.assign({}, init);
        var headers = new Headers(init.headers || (typeof input !== 'string' ? input.headers : undefined));
        if (token) headers.set('Authorization', 'Bearer ' + token);
        init.headers = headers;
        var response = await originalFetch(input, init);
        if (abortSignal && abortSignal.aborted) throw abortSignal.reason || new DOMException('请求已取消', 'AbortError');
        if (response.status === 401) {
            conversationReauthRequired = true;
            // Do not clear the workspace or navigate: that would destroy memory drafts.
            // A late response must not remove a newer login from another browser tab.
            if (getToken() === token) { try { localStorage.removeItem(TOKEN_KEY); } catch (e) {} }
            return response;
        }
        assertSameSession();
        // Headers can arrive before a large history body. Fence the consumed JSON
        // as well, so an intervening account switch cannot activate stale history.
        if (needsAuth && response.ok && response.status !== 204) {
            var readJson = response.json.bind(response);
            response.json = async function () {
                var body = await readJson(); assertSameSession(); return body;
            };
        }
        return response;
    }

    // ── 角色与界面 ────────────────────────────────────────────────────────────
    // A confirmed auth-disabled test service permits business writes without a user identity.
    function canWrite(user) { return authEnforced === false || (!!user && (user.role === 'admin' || user.role === 'superadmin')); }

    function applyRole(user) {
        currentUser = user;
        var writer = canWrite(user);
        var isSuper = !!user && user.role === 'superadmin';
        // is-admin 表示"能写入"（超管也算）；is-superadmin 单独标出最高权限。
        document.body.classList.toggle('is-admin', writer);
        document.body.classList.toggle('is-superadmin', isSuper);
        document.body.classList.toggle('is-viewer', !writer);
        renderSession(user);
    }

    function roleBadge(role) {
        if (role === 'superadmin') return { cls: 'is-superadmin', text: '超级管理员' };
        if (role === 'admin') return { cls: 'is-admin', text: '管理员' };
        return { cls: 'is-viewer', text: '只读用户' };
    }

    // 侧栏底部的用户状态栏：默认只露「头像 + 用户名 + 角色徽章」一条，
    // 点击才展开下面的操作（改口令 / 退出登录），不把操作按钮平铺在导航里。
    // 「用户与权限」不在下拉里 —— 它作为侧栏「系统层 · 管理」里的菜单项，点进去是页面式。
    function renderSession(user) {
        var box = document.getElementById('session');
        if (!box) { return; }
        if (!user) { box.hidden = true; return; }
        var badge = roleBadge(user.role);
        var name = user.display_name || user.username;
        var initial = (name || '').trim().charAt(0) || '?';
        box.hidden = false;
        box.classList.remove('open');
        box.innerHTML =
            // 状态栏触发器：整条可点，展开/收起操作菜单。
            '<button type="button" class="session-who" id="session-toggle" ' +
            'aria-haspopup="true" aria-expanded="false" title="账号操作">' +
            '  <span class="session-avatar" aria-hidden="true">' + escapeHtml(initial) + '</span>' +
            '  <span class="session-meta">' +
            '    <span class="session-name" title="' + escapeHtml(user.username) + '">' + escapeHtml(name) + '</span>' +
            '    <span class="session-role ' + badge.cls + '">' + badge.text + '</span>' +
            '  </span>' +
            '  <span class="session-caret" aria-hidden="true"></span>' +
            '</button>' +
            // 下拉菜单：只读提示 + 两个动作。默认收起，点击状态栏才展开。
            '<div class="session-menu" id="session-menu">' +
            // 只读账号要有一句"我不能做什么"：只藏按钮，用户会以为功能坏了。
            '<p class="session-hint">只读账号：能检索、问答、看脑图；写入入口已隐藏，'
            + '要写入请联系管理员调整你的角色。</p>' +
            // id 不能用 auth-password/auth-username（避免与其它表单重名，历史上踩过）。
            '<button type="button" class="session-item" id="auth-open-password">改口令</button>' +
            '<button type="button" class="session-item session-logout" id="auth-logout">退出登录</button>' +
            '</div>';

        var toggle = document.getElementById('session-toggle');
        var menu = document.getElementById('session-menu');
        function setOpen(open) {
            box.classList.toggle('open', open);
            toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
        }
        function toggleMenu() { setOpen(!box.classList.contains('open')); }
        // 点击状态栏整条切换；支持键盘（Enter / 空格）操作。
        toggle.addEventListener('click', function (e) { e.stopPropagation(); toggleMenu(); });
        toggle.addEventListener('keydown', function (e) {
            if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggleMenu(); }
        });
        // 点任一菜单项后收起（改口令会再打开它自己的浮窗）。
        menu.addEventListener('click', function (e) {
            if (e.target && e.target.classList && e.target.classList.contains('session-item')) setOpen(false);
        });

        document.getElementById('auth-logout').addEventListener('click', logout);
        document.getElementById('auth-open-password').addEventListener('click', function () {
            if (window.UserAdmin && window.UserAdmin.openPasswordChange) {
                window.UserAdmin.openPasswordChange();
            } else {
                notice('改口令界面没加载成功（user-admin.js 未加载），请刷新重试。', 'error');
            }
        });
    }

    // 侧栏外的点击 / 按 Esc 都收起已展开的状态栏菜单（只注册一次）。
    function setupSessionDismiss() {
        document.addEventListener('click', function (e) {
            if (e.target && e.target.closest && e.target.closest('.session-box')) return;
            var open = document.querySelectorAll('.session-box.open');
            for (var i = 0; i < open.length; i++) open[i].classList.remove('open');
        });
        document.addEventListener('keydown', function (e) {
            if (e.key !== 'Escape') return;
            var open = document.querySelectorAll('.session-box.open');
            for (var i = 0; i < open.length; i++) open[i].classList.remove('open');
        });
    }

    // 页面内轻提示：复用 app.js 的 noticeCard，独立加载时降级为控制台一句。
    function notice(text, tone) {
        if (typeof window.noticeCard === 'function') { window.noticeCard(text, { tone: tone }); return; }
        if (window.console) console.warn(text);
    }

    function escapeHtml(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
        });
    }

    function logout() {
        clearToken();
        currentUser = null;
        // 退出后直接去登录页（整页跳转，不残留上一个身份的界面状态）。
        goLogin();
    }

    // ── __authReady：控制 app.js 启动时机 ─────────────────────────────────────
    var readyResolve = null;
    function prepareReady() {
        window.__authReady = new Promise(function (resolve) { readyResolve = resolve; });
    }
    function resolveReady() {
        document.documentElement?.classList.remove('auth-pending');
        if (readyResolve) readyResolve(); readyResolve = null;
    }
    prepareReady();

    // Business modules share the authorization gate, including an unresolved policy.
    function whenReady() {
        return window.__authReady;
    }

    // ── 给其它模块用的最小接口（user-admin.js 依赖它读身份、写回新会话）─────────
    window.Auth = {
        fetchConversation: fetchConversation,
        whenReady: whenReady,
        scopeCacheOwner: function () {
            var token = getToken();
            return function () { return getToken() === token; };
        },
        user: function () { return currentUser; },
        isAdmin: function () { return canWrite(currentUser); },
        isSuperAdmin: function () { return !!currentUser && currentUser.role === 'superadmin'; },
        logout: logout,
        // 改完口令后换上新令牌：否则手上的令牌因口令指纹变化立刻失效，变成"改完就掉线"。
        adoptSession: function (data) {
            if (!data || !data.access_token) return;
            setToken(data.access_token);
            applyRole(data.user);
            verifiedSessionToken = data.access_token; verifiedSessionOwner = currentUser && String(currentUser.id);
            conversationReauthRequired = false;
        },
        notice: notice
    };

    // 公开策略只读进程配置，不等待健康诊断中的数据库或向量探测。读不到保持"未知"。
    function loadAuthPolicy() {
        if (policyProbe) return policyProbe;          // 幂等：只探一次
        policyProbe = originalFetch('/api/auth/policy').then(function (resp) { return resp.ok ? resp.json() : {}; })
            .then(function (data) {
                if (typeof data.auth_enabled === 'boolean') authEnforced = data.auth_enabled;
            }).catch(function () {});
        return policyProbe;
    }

    // ── 启动：先探策略，再决定放行还是校验登录 ────────────────────────────────
    function bootstrap() {
        loadAuthPolicy().then(function () {
            // 服务端明确没启用鉴权：按"完全放开"渲染，与接入认证前一致。
            if (authEnforced === false) { domReady.then(releaseWithoutAuth); return; }
            checkSession();
        });
    }

    // 服务端没启用鉴权：写入口都显示，不摆会话区（没有登录用户），直接放行业务。
    function releaseWithoutAuth() {
        document.body.classList.add('is-admin');
        var box = document.getElementById('session');
        if (box) box.hidden = true;
        resolveReady();
    }

    // 校验登录态：无令牌跳登录页；有令牌回查 /me，通过才放行，否则跳登录页。
    function checkSession() {
        var token = getToken();
        if (!token) { goLogin(); return; }
        originalFetch('/api/auth/me', { headers: { Authorization: 'Bearer ' + token } })
            .then(function (resp) {
                return resp.json().catch(function () { return {}; })
                    .then(function (d) { return { ok: resp.ok, d: d }; });
            })
            .then(function (r) {
                if (r.ok && r.d.user) {
                    domReady.then(function () {
                        if (getToken() !== token) { checkSession(); return; }
                        applyRole(r.d.user); verifiedSessionToken = token; verifiedSessionOwner = String(r.d.user.id);
                        resolveReady();
                    });
                } else {
                    clearToken();
                    goLogin();
                }
            })
            .catch(function () { clearToken(); goLogin(); });
    }

    var domResolve;
    var domReady = new Promise(function (resolve) { domResolve = resolve; });
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', function () {
            setupSessionDismiss();
            domResolve();
        });
    } else {
        setupSessionDismiss();
        domResolve();
    }
    // Begin policy/session I/O before vendor scripts and DOM construction finish.
    bootstrap();
})();
