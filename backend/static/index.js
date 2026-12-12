        // `defer` runs this after the document is parsed, so the body and its
        // data attributes exist here.
        const TRANS = JSON.parse(document.body.dataset.trans);
        let currentUser = null;
        let isLoginMode = true;
        let PAYMENT_ADDRESSES = {
            TRON: "TJ8c14Nj9j7xAB4dbGeiX9h8unkKHxuWwb",
            ETH: "0x71C7656EC7ab88b098defB751B7401B5f6d8976F",
            
        };


        // ── XSS-safe rendering helper ─────────────────────────────────────
        // Use for ANY value that comes from the API, a user or a third party.
        function esc(v) {
            if (v === null || v === undefined) return '';
            return String(v)
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;')
                .replace(/"/g, '&quot;')
                .replace(/'/g, '&#39;');
        }

        // Check auth on load
        async function initAuth() {
            const token = localStorage.getItem('token');
            if(token) {
                try {
                    const res = await fetch('/auth/me', {
                        headers: { 'Authorization': `Bearer ${token}` }
                    });
                    if(res.ok) {
                        currentUser = await res.json();
                        updateAuthUI();
                    } else {
                        // Keep silent on auth fail to not annoy user
                        // logout(); 
                    }
                } catch(e) {
                    // logout();
                }
            }
        }
        
        // --- Custom Dropdown Logic ---
        function toggleChainMenu(e) {
            e.stopPropagation();
            const menu = document.getElementById('chain-menu');
            const arrow = document.getElementById('chain-arrow');
            menu.classList.toggle('hidden');
            if(!menu.classList.contains('hidden')) {
                arrow.style.transform = 'rotate(180deg)';
            } else {
                arrow.style.transform = 'rotate(0deg)';
            }
        }

        function selectChain(value, label, iconHtml) {
            const ICONS = {
                "ETH": "https://raw.githubusercontent.com/spothq/cryptocurrency-icons/master/svg/color/eth.svg",
                "TRON": "https://raw.githubusercontent.com/spothq/cryptocurrency-icons/master/svg/color/trx.svg",
                "BTC": "https://raw.githubusercontent.com/spothq/cryptocurrency-icons/master/svg/color/btc.svg",
                "BSC": "https://raw.githubusercontent.com/spothq/cryptocurrency-icons/master/svg/color/bnb.svg",
                "TON": "/static/icons/ton.png",
                "SOL": "/static/icons/sol.png",
                "POLYGON": "https://raw.githubusercontent.com/spothq/cryptocurrency-icons/master/svg/color/matic.svg",
                "AVAX": "https://raw.githubusercontent.com/spothq/cryptocurrency-icons/master/svg/color/avax.svg"
            };
            // Update hidden input
            document.getElementById('chain').value = value;
            
            // Update Display
            const display = document.getElementById('selected-chain-display');
            if (display) {
                display.innerHTML = `
                <div class="w-6 h-6 rounded-full bg-white/10 p-1 flex items-center justify-center shadow-sm group-hover:scale-110 transition-transform" id="chain-icon-container">
                    <img src="${ICONS[value] || ICONS['ETH']}" class="w-full h-full object-contain rounded-full" alt="${value}">
                </div>
                <span class="text-sm tracking-wide">${label}</span>
            `;
            }

            document.querySelectorAll('#mobile-chain-chips .chain-btn').forEach(btn => {
                const on = btn.dataset.chain === value;
                btn.classList.toggle('bg-slate-800', on);
                btn.classList.toggle('text-white', on);
                btn.classList.toggle('shadow-sm', on);
                btn.classList.toggle('text-slate-400', !on);
                btn.classList.toggle('active', on);
            });
            
            // Close menu
            const menu = document.getElementById('chain-menu');
            const arrow = document.getElementById('chain-arrow');
            if (menu) menu.classList.add('hidden');
            if (arrow) arrow.style.transform = 'rotate(0deg)';
        }

        function setDemoWallet() {
            document.getElementById('address').value = '0x53b6936513e738f44fb50d2b9476730c0ab3bfc1';
            selectChain('ETH', 'Ethereum');
        }

        function openTopUp() {
            if (!currentUser) {
                toggleAuthModal();
                return;
            }
            const modal = document.getElementById('pay-modal');
            modal.classList.remove('hidden');
            modal.classList.add('flex');
            fetchDepositAddress();
        }

        function closeTopUp() {
            const modal = document.getElementById('pay-modal');
            modal.classList.add('hidden');
            modal.classList.remove('flex');
        }

        function enterCheckingMode() {
            const hero = document.getElementById('search-hero');
            const landing = document.getElementById('landing-extra');
            if (hero) hero.classList.add('hidden');
            if (landing) landing.classList.add('hidden');
            document.getElementById('loader').classList.remove('hidden');
            document.getElementById('result').classList.add('hidden');
            document.getElementById('download-section').classList.add('hidden');
        }

        function resetCheckView() {
            const hero = document.getElementById('search-hero');
            const landing = document.getElementById('landing-extra');
            if (hero) hero.classList.remove('hidden');
            if (landing) landing.classList.remove('hidden');
            document.getElementById('loader').classList.add('hidden');
            document.getElementById('result').classList.add('hidden');
            document.getElementById('download-section').classList.add('hidden');
            window.scrollTo({ top: 0, behavior: 'smooth' });
        }

        function goHomeNav() { resetCheckView(); }

        function openHistoryNav() {
            if (!currentUser) { toggleAuthModal(); return; }
            Promise.resolve(toggleProfileModal()).then(() => {
                const el = document.getElementById('history-checks-body');
                if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
            });
        }

        function openProfileNav() {
            if (!currentUser) { toggleAuthModal(); return; }
            toggleProfileModal();
        }

        // Do not overwrite chain menu icons — static HTML already has correct assets.

        // Close dropdown when clicking outside
        document.addEventListener('click', function(e) {
            const menu = document.getElementById('chain-menu');
            const selector = document.getElementById('chain-selector');
            const arrow = document.getElementById('chain-arrow');
            
            if (selector && !selector.contains(e.target) && menu && !menu.classList.contains('hidden')) {
                menu.classList.add('hidden');
                if(arrow) arrow.style.transform = 'rotate(0deg)';
            }
        });
        // -----------------------------

        function updateAuthUI() {
            const btn = document.getElementById('auth-btn');
            const text = document.getElementById('auth-text');
            const pill = document.getElementById('header-balance-pill');
            const bal = document.getElementById('header-balance');
            if(currentUser) {
                text.innerText = (currentUser.email || 'User').split('@')[0];
                // Declarative, not btn.onclick: property-assigned handlers are
                // inline handlers as far as CSP is concerned and get blocked.
                btn.dataset.action = 'toggle-profile-modal';
                if (pill) {
                    pill.classList.remove('hidden');
                    pill.classList.add('flex');
                }
                if (bal) bal.innerText = `$${Number(currentUser.balance || 0).toFixed(2)}`;
            } else {
                text.innerText = TRANS.auth_signin;
                btn.dataset.action = 'toggle-auth-modal';
                if (pill) {
                    pill.classList.add('hidden');
                    pill.classList.remove('flex');
                }
            }
        }

        async function toggleProfileModal() {
            const modal = document.getElementById('profile-modal');
            const isHidden = modal.classList.contains('hidden');
            
            if (isHidden) {
                // Open
                modal.classList.remove('hidden');
                document.getElementById('profile-email').innerText = currentUser.email;
                document.getElementById('profile-balance').innerText = `$${currentUser.balance.toFixed(2)}`;
                
                // Referral Info
                if(currentUser.referral_code) {
                    const refLink = `${window.location.origin}?ref=${currentUser.referral_code}`;
                    document.getElementById('profile-ref-code').innerText = refLink;
                    document.getElementById('profile-ref-count').innerText = currentUser.referral_count || 0;
                    document.getElementById('profile-ref-earnings').innerText = `$${(currentUser.referral_earnings || 0).toFixed(2)}`;
                }

                await loadHistory();
                await loadMonitors();
            } else {
                // Close
                modal.classList.add('hidden');
            }
        }

        async function loadMonitors() {
            const token = localStorage.getItem('token');
            const el = document.getElementById('monitors-list');
            if (!token || !el) return;
            try {
                const res = await fetch('/auth/monitors', { headers: { 'Authorization': `Bearer ${token}` } });
                if (!res.ok) return;
                const data = await res.json();
                const list = data.monitors || [];
                if (!list.length) {
                    el.innerHTML = 'No monitors yet — check a wallet and tap Monitor.';
                    return;
                }
                el.innerHTML = list.map(m => {
                    const name = m.label ? esc(m.label) : esc((m.address || '').slice(0, 8) + '…');
                    const lvl = esc(m.last_level || '—');
                    const sc = esc(m.last_score != null ? m.last_score : '—');
                    return `<div class="flex items-center justify-between gap-2 py-2 border-b border-slate-800 last:border-0">
                        <div class="min-w-0">
                            <div class="text-white font-medium truncate">${name} <span class="text-slate-500 text-xs">${esc(m.chain)}</span></div>
                            <div class="text-[10px] font-mono text-slate-500 truncate">${esc(m.address)}</div>
                        </div>
                        <div class="flex items-center gap-2 shrink-0">
                            <span class="text-xs font-bold text-cyan-300">${lvl} ${sc}</span>
                            <button data-action="remove-monitor" data-monitor-id="${Number(m.id)}" class="text-slate-500 hover:text-red-400 text-xs">✕</button>
                        </div>
                    </div>`;
                }).join('');
            } catch (e) {}
        }

        async function removeMonitor(id) {
            const token = localStorage.getItem('token');
            if (!token) return;
            await fetch('/auth/monitors/' + id, { method: 'DELETE', headers: { 'Authorization': `Bearer ${token}` } });
            await loadMonitors();
        }

        async function monitorCurrent() {
            const token = localStorage.getItem('token');
            if (!token) { toggleAuthModal(); return; }
            if (!lastCheckData) return alert('Run a check first');
            const label = prompt('Label for address book (optional)', '') || '';
            try {
                const res = await fetch('/auth/monitors', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` },
                    body: JSON.stringify({
                        address: lastCheckData.address || document.getElementById('address').value,
                        chain: lastCheckData.chain || document.getElementById('chain').value,
                        label: label.trim() || null,
                    })
                });
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || 'Failed');
                const m = data.monitor || {};
                alert(`Monitoring ${m.label || m.address}\n${m.last_level || ''} ${m.last_score != null ? m.last_score : ''}\nAlerts via Telegram if you logged in with TG.`);
            } catch (e) {
                alert(e.message || 'Monitor failed');
            }
        }

        async function loadHistory() {
            const token = localStorage.getItem('token');
            if(!token) return;

            try {
                const res = await fetch('/auth/history', {
                    headers: { 'Authorization': `Bearer ${token}` }
                });
                if(res.ok) {
                    const data = await res.json();
                    renderHistory(data);
                }
            } catch(e) {
                console.error("Failed to load history", e);
            }
        }

        function renderHistory(data) {
            // Render Payments
            const payBody = document.getElementById('history-payments-body');
            payBody.innerHTML = "";
            if(data.payments && data.payments.length > 0) {
                data.payments.forEach(p => {
                    const date = new Date(p.created_at).toLocaleDateString();
                    const statusClass = p.status === 'completed' ? 'text-green-400' : 'text-yellow-400';
                    const row = `
                        <tr>
                            <td class="p-3 text-slate-400">${esc(date)}</td>
                            <td class="p-3 font-mono text-white">$${esc(Number(p.amount || 0).toFixed(2))}</td>
                            <td class="p-3 ${statusClass} font-bold text-[10px] uppercase">${esc(p.status)}</td>
                        </tr>
                    `;
                    payBody.innerHTML += row;
                });
            } else {
                payBody.innerHTML = `<tr><td colspan="3" class="p-4 text-center text-slate-500 italic">${TRANS.no_history}</td></tr>`;
            }

            // Render Checks
            const checkBody = document.getElementById('history-checks-body');
            checkBody.innerHTML = "";
            if(data.checks && data.checks.length > 0) {
                data.checks.forEach(c => {
                    const date = new Date(c.created_at).toLocaleDateString();
                    let riskColor = "text-green-400";
                    if(c.risk_score > 75) riskColor = "text-red-400";
                    else if(c.risk_score > 40) riskColor = "text-yellow-400";

                    // Address travels as a data attribute now, escaped for HTML
                    // (the browser decodes entities back into dataset values).
                    const row = `
                        <tr class="hover:bg-slate-800/30 transition cursor-pointer" data-action="load-past-check" data-chain="${esc(c.chain || '')}" data-address="${esc(c.address)}">
                            <td class="p-3 text-slate-400">${esc(date)}</td>
                            <td class="p-3 font-mono text-cyan-400 text-[10px] break-all">
                                <span class="text-slate-500 mr-1">[${esc(c.chain)}]</span> ${esc(c.address)}
                            </td>
                            <td class="p-3 ${riskColor} font-bold">${esc(c.risk_score)}</td>
                        </tr>
                    `;
                    checkBody.innerHTML += row;
                });
            } else {
                checkBody.innerHTML = `<tr><td colspan="3" class="p-4 text-center text-slate-500 italic">${TRANS.no_history}</td></tr>`;
            }
        }
        
        function loadPastCheck(chain, address) {
            document.getElementById('profile-modal').classList.add('hidden');
            document.getElementById('chain').value = chain;
            document.getElementById('address').value = address;
            checkWallet();
        }

        function toggleAuthModal() {
            const modal = document.getElementById('auth-modal');
            modal.classList.toggle('hidden');
            document.getElementById('auth-error').classList.add('hidden');
        }

        // Opens the auth modal in login mode. Was called twice (PDF and dispute
        // for anonymous users) but never defined, so both paths threw a
        // ReferenceError instead of prompting for login.
        function openAuthModal() {
            const modal = document.getElementById('auth-modal');
            if (!modal) return;
            modal.classList.remove('hidden');
            modal.classList.add('flex');
            if (!isLoginMode) toggleAuthMode();
        }

        function toggleAuthMode() {
            isLoginMode = !isLoginMode;
            const title = document.getElementById('auth-title');
            const subtitle = document.getElementById('auth-subtitle');
            const switchText = document.getElementById('auth-switch-text');
            const switchBtn = document.getElementById('auth-switch-btn');
            const submitBtn = document.getElementById('auth-submit-btn');
            const refDiv = document.getElementById('auth-ref-div');

            if (isLoginMode) {
                title.innerText = TRANS.auth_signin;
                subtitle.innerText = TRANS.auth_subtitle;
                switchText.innerText = TRANS.auth_new_user;
                switchBtn.innerText = TRANS.auth_create;
                submitBtn.innerText = TRANS.auth_continue;
                refDiv.classList.add('hidden');
            } else {
                title.innerText = TRANS.auth_create;
                subtitle.innerText = TRANS.auth_create_sub;
                switchText.innerText = TRANS.auth_has_account;
                switchBtn.innerText = TRANS.auth_signin;
                submitBtn.innerText = TRANS.auth_join_free;
                refDiv.classList.remove('hidden');
            }
        }

        async function handleAuth(e) {
            e.preventDefault();
            const email = document.getElementById('email').value.trim().toLowerCase();
            const password = document.getElementById('password').value;
            const referralCode = document.getElementById('referral-code').value;
            
            const endpoint = isLoginMode ? '/auth/token' : '/auth/register';
            const errorDiv = document.getElementById('auth-error');
            
            let body = { email, password };
            if (!isLoginMode && referralCode) {
                body.referral_code = referralCode;
            }

            try {
                const res = await fetch(endpoint, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body)
                });
                
                const text = await res.text();
                let data;
                try {
                    data = JSON.parse(text);
                } catch (e) {
                    throw new Error("Server Error: " + (text.substring(0, 100) || "Unknown error"));
                }
                
                if (!res.ok) {
                    const detail = data.detail;
                    const msg = typeof detail === 'string' ? detail
                        : (Array.isArray(detail) ? detail.map(d => d.msg || d).join('; ') : (detail && JSON.stringify(detail)) || "Authentication failed");
                    throw new Error(msg);
                }
                
                localStorage.setItem('token', data.access_token);
                toggleAuthModal();
                await initAuth();
                
            } catch(err) {
                errorDiv.innerText = err.message;
                errorDiv.classList.remove('hidden');
            }
        }

        function copyRefLink() {
            const code = document.getElementById('profile-ref-code').innerText;
            navigator.clipboard.writeText(code);
            alert("Link copied!");
        }

        // Auto-fill referral code from URL
        const urlParams = new URLSearchParams(window.location.search);
        const refCode = urlParams.get('ref');
        if(refCode) {
            // If user not logged in, maybe show register modal automatically?
            // For now just store it or pre-fill if modal opens
            setTimeout(() => {
                const refInput = document.getElementById('referral-code');
                if(refInput) refInput.value = refCode;
                
                if(!currentUser) {
                    toggleAuthModal();
                    toggleAuthMode(); // Switch to register
                }
            }, 500);
        }

        function logout() {
            localStorage.removeItem('token');
            currentUser = null;
            document.getElementById('profile-modal').classList.add('hidden');
            // Force reload to clear state and fix freeze
            window.location.reload();
        }

        async function fetchDepositAddress() {
            const token = localStorage.getItem('token');
            const chain = document.getElementById('pay-chain').value;
            const product = document.getElementById('pay-product').value;
            const addrEl = document.getElementById('pay-address');
            const hint = document.getElementById('pay-pool-hint');
            if (!token) {
                updatePayAddress();
                return;
            }
            addrEl.innerText = '…';
            try {
                const res = await fetch('/payments/create', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` },
                    body: JSON.stringify({ product, method: 'crypto_usdt', chain })
                });
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || 'Could not assign deposit address');
                const inst = data.instructions || {};
                addrEl.innerText = inst.address || '—';
                const slot = inst.pool_slot ? `slot ${inst.pool_slot}` : 'pool';
                hint.innerText = `Assigned ${slot} · sender screened before credit · daily pre-sweep check`;
            } catch (e) {
                updatePayAddress();
                hint.innerText = (e.message || 'Pool unavailable') + ' — fallback address';
            }
        }

        function updatePayAddress() {
            const chain = document.getElementById('pay-chain').value;
            const addrEl = document.getElementById('pay-address');
            addrEl.innerText = PAYMENT_ADDRESSES[chain] || PAYMENT_ADDRESSES.ETH || '—';
        }

        function copyPayAddress() {
            const addr = document.getElementById('pay-address').innerText;
            navigator.clipboard.writeText(addr);
            alert("Address copied!");
        }

        let lastCheckData = null;
        let paymentCatalog = null;

        function onPayMethodChange() {
            const method = document.getElementById('pay-method').value;
            const cryptoFields = document.getElementById('crypto-pay-fields');
            const hint = document.getElementById('pay-method-hint');
            if (method === 'crypto_usdt') {
                cryptoFields.classList.remove('hidden');
                hint.innerText = 'Send USDT, then paste tx hash.';
            } else {
                cryptoFields.classList.add('hidden');
                hint.innerText = 'This method is wired in API (/payments) but not live yet — use USDT for now.';
            }
        }

        async function handlePayment() {
            const token = localStorage.getItem('token');
            if(!token) return;
            const method = document.getElementById('pay-method').value;
            const product = document.getElementById('pay-product').value;
            if (method !== 'crypto_usdt') {
                alert('СБП / карта / Stars скоро. Сейчас доступен USDT. API уже готов к подключению.');
                return;
            }
            const chain = document.getElementById('pay-chain').value;
            const txHashInput = document.getElementById('pay-hash');
            const txHash = txHashInput.value.trim();
            if(!txHash) return alert(TRANS.pay_hash_label);
            try {
                const res = await fetch('/payments/confirm', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'Authorization': `Bearer ${token}`
                    },
                    body: JSON.stringify({ method, product, chain, tx_hash: txHash })
                });
                const data = await res.json();
                if(!res.ok) throw new Error(data.detail || 'Payment failed');
                if (currentUser) {
                    currentUser.balance = data.new_balance;
                    currentUser.check_credits = data.check_credits;
                }
                updateAuthUI();
                document.getElementById('pay-modal').classList.add('hidden');
                document.getElementById('pay-modal').classList.remove('flex');
                closeTopUp();
                alert(`${TRANS.pay_success} balance $${Number(data.new_balance||0).toFixed(2)} · credits ${data.check_credits||0}`);
                txHashInput.value = '';
            } catch(e) {
                alert(e.message || TRANS.pay_failed);
            }
        }

        async function loadPaymentConfig() {
            try {
                const res = await fetch('/payments/methods');
                const legacy = await fetch('/auth/payment/config');
                if (legacy.ok) {
                    const data = await legacy.json();
                    if (data.addresses) PAYMENT_ADDRESSES = data.addresses;
                    updatePayAddress();
                }
                if (res.ok) paymentCatalog = await res.json();
            } catch (e) {}
        }

        function autoDetectChain() {
            const el = document.getElementById('address');
            const q = (el.value || '').trim();
            if (q.length < 8) return;

            const labels = {
                ETH: 'Ethereum',
                BSC: 'BNB Smart Chain',
                TON: 'The Open Network',
                SOL: 'Solana',
                TRON: 'Tron',
                BTC: 'Bitcoin'
            };

            let detected = null;
            if (/^T[1-9A-HJ-NP-za-km-z]{33}$/.test(q)) {
                detected = 'TRON';
            } else if (/^0x[0-9a-fA-F]{40}$/.test(q)) {
                detected = (selectedChain === 'BSC') ? 'BSC' : 'ETH';
            } else if (/^(EQ|UQ|kQ|0Q)[0-9a-zA-Z_-]{46}$/.test(q)) {
                detected = 'TON';
            } else if (/^[1-9A-HJ-NP-za-km-z]{32,44}$/.test(q) && !q.startsWith('T') && !q.startsWith('1') && !q.startsWith('3')) {
                detected = 'SOL';
            } else if (/^(1|3|bc1)[a-zA-HJ-NP-Z0-9]{25,62}$/.test(q)) {
                detected = 'BTC';
            }

            if (detected) {
                if (detected !== selectedChain) {
                    selectChain(detected, labels[detected] || detected);
                }
                return;
            }

            // Fallback: query /detect endpoint asynchronously
            fetch('/detect?q=' + encodeURIComponent(q))
                .then(res => res.ok ? res.json() : null)
                .then(d => {
                    const chain = d && d.chain;
                    if ((d.kind === 'address' || d.kind === 'txid') && chain && chain !== selectedChain) {
                        selectChain(chain, labels[chain] || chain);
                    }
                })
                .catch(() => {});
        }

        function shareCurrentResult() {
            const token = lastCheckData && lastCheckData.share_token;
            if (!token) { alert('Share link unavailable for this result'); return; }
            shareResult(token);
        }
        function disputeCurrent() {
            if (!lastCheckData) return;
            disputeResult(lastCheckData.address, lastCheckData.chain, lastCheckData.check_id);
        }

        // Initialize. Every call here touches the DOM, and this file is loaded
        // with `defer` — which runs before DOMContentLoaded but after parsing,
        // so the nodes exist. Wrapped so a failure in one branch cannot stop
        // the event wiring at the bottom of the file from being installed.
        function boot() {
            try { initAuth(); } catch (e) { console.error('initAuth failed', e); }
            try { loadPaymentConfig(); } catch (e) { console.error('loadPaymentConfig failed', e); }
        }
        boot();

        let _checkAbort = null;
        let _checkSeq = 0;

        async function checkWallet() {
            const chain = document.getElementById('chain').value;
            const address = document.getElementById('address').value;
            
            if(!address) return alert(TRANS.placeholder_error);

            if (_checkAbort) {
                try { _checkAbort.abort(); } catch (e) {}
            }
            _checkAbort = new AbortController();
            const seq = ++_checkSeq;
            const signal = _checkAbort.signal;

            enterCheckingMode();
            const ctaEl = document.getElementById('signup-cta');
            if (ctaEl) ctaEl.classList.add('hidden');

            try {
                let res;
                let usedFreeCheck = false;

                if (currentUser) {
                    // ── Logged-in user: use paid endpoint ──
                    if (currentUser.balance < 1.00) {
                        openTopUp();
                        document.getElementById('loader').classList.add('hidden');
                        const hero = document.getElementById('search-hero');
                        if (hero) hero.classList.remove('hidden');
                        return;
                    }
                    const token = localStorage.getItem('token');
                    res = await fetch(`/check?chain=${chain}&address=${address}`, {
                        headers: { 'Authorization': `Bearer ${token}` },
                        signal,
                    });
                } else {
                    // ── Anonymous user: use free endpoint ──
                    res = await fetch(`/check-free?chain=${chain}&address=${address}`, { signal });
                    usedFreeCheck = true;
                }

                if (seq !== _checkSeq) return;

                if (res.status === 429) {
                    // Free limit reached → show signup prompt
                    document.getElementById('loader').classList.add('hidden');
                    const hero = document.getElementById('search-hero');
                    if (hero) hero.classList.remove('hidden');
                    showFreeLimitModal();
                    return;
                }
                
                if (res.status === 401) {
                    toggleAuthModal();
                    document.getElementById('loader').classList.add('hidden');
                    const hero = document.getElementById('search-hero');
                    if (hero) hero.classList.remove('hidden');
                    return;
                }
                
                if (!res.ok) {
                    const text = await res.text();
                    let errorData = {};
                    try { errorData = JSON.parse(text); } catch(e) {}
                    throw new Error(errorData.detail || TRANS.server_error);
                }
                
                const data = await res.json();
                if (seq !== _checkSeq) return;
                
                if (data.chain_data && data.chain_data.error) {
                    throw new Error(data.chain_data.error);
                }
                
                // ── Update UI with results (server risk_level is source of truth) ──
                lastCheckData = data;
                const score = data.risk_score;
                const level = (data.risk_level || 'SAFE').toUpperCase();
                document.getElementById('score-val').innerText = score;

                const levelColors = { SAFE:'#10b981', CAUTION:'#eab308', WARNING:'#f59e0b', CRITICAL:'#ef4444' };
                const color = levelColors[level] || '#10b981';

                const circle = document.getElementById('score-circle');
                const circ = 390; // 2π·62
                circle.style.strokeDasharray = String(circ);
                circle.style.strokeDashoffset = circ - (circ * score) / 100;
                circle.style.stroke = color;

                const pill = document.getElementById('score-level-pill');
                if (pill) { pill.innerText = level; pill.style.backgroundColor = color; pill.className = 'text-xs font-bold px-2 py-1 rounded mt-1 text-white'; }

                // Level in verdict; numeric score only in the circle (no SAFE — 0/100 duplicate)
                const badge = document.getElementById('verdict-badge');
                badge.innerText = level;
                badge.style.color = color;

                const verdict = data.verdict || {};
                document.getElementById('verdict-summary').innerText = (verdict.why || []).slice(0,3).join(' · ') || (data.disclaimer || '');
                document.getElementById('verdict-action').innerText = verdict.what_to_do || 'Ознакомьтесь с факторами риска ниже перед переводом.';

                // CEX profile — always rewrite so a previous check cannot linger
                const cex = verdict.cex_profile || {};
                const cexBlock = document.getElementById('cex-safety-block');
                if (cexBlock) {
                    const cColor = cex.color || color;
                    cexBlock.style.borderColor = cColor + '40';
                    const cBadge = document.getElementById('cex-badge-pill');
                    if (cBadge) {
                        cBadge.style.backgroundColor = cColor + '18';
                        cBadge.style.color = cColor;
                        cBadge.style.borderColor = cColor + '40';
                    }
                    const cBadgeText = document.getElementById('cex-badge-text');
                    if (cBadgeText) cBadgeText.innerText = cex.badge || level;
                    const cHead = document.getElementById('cex-headline-text');
                    if (cHead) {
                        cHead.innerText = cex.headline || '';
                        cHead.style.color = cColor;
                    }
                    const cAdv = document.getElementById('cex-advice-text');
                    if (cAdv) cAdv.innerText = verdict.what_to_do || '';

                    ['crit-sanctions','crit-tether','crit-assets','crit-attribution','crit-mixer','crit-dust'].forEach(id => {
                        const el = document.getElementById(id);
                        if (el) { el.innerText = '—'; el.className = 'text-xs font-semibold text-slate-400'; }
                    });

                    (cex.criteria || []).forEach(c => {
                        let el = null;
                        if (c.name.includes("Санкцион")) el = document.getElementById('crit-sanctions');
                        else if (c.name.includes("Tether")) el = document.getElementById('crit-tether');
                        else if (c.name.includes("Валидность") || c.name.includes("Fake")) el = document.getElementById('crit-assets');
                        else if (c.name.includes("атрибуци") || c.name.includes("Прозрачность")) el = document.getElementById('crit-attribution');
                        else if (c.name.includes("миксер")) el = document.getElementById('crit-mixer');
                        else if (c.name.includes("пыл") || c.name.includes("Dusting")) el = document.getElementById('crit-dust');

                        if (el) {
                            el.innerText = (c.passed ? "✓ " : "✕ ") + c.note;
                            el.className = `text-xs font-semibold ${c.passed ? 'text-emerald-400' : 'text-red-400 font-bold'}`;
                        }
                    });
                }

                const meta = data.scoring_meta || {};
                const exp = Number(meta.exposure_pct_in_90d || 0);
                const expBlock = document.getElementById('exposure-block');
                if (exp > 0 || (meta.dust_filtered || 0) > 0) {
                    expBlock.classList.remove('hidden');
                    document.getElementById('exposure-bar').style.width = Math.min(100, exp) + '%';
                    document.getElementById('exposure-label').innerText = `${exp}% inbound risk exposure` + (meta.dust_filtered ? ` · dust ignored: ${meta.dust_filtered}` : '');
                } else {
                    expBlock.classList.add('hidden');
                }
                const versions = data.list_versions || {};
                document.getElementById('data-stamp').innerText = Object.keys(versions).length
                    ? ('Data: ' + Object.entries(versions).map(([k,v]) => `${k} ${v}`).join(' · '))
                    : (data.disclaimer || '');

                // Asset overview — total + USDT + native (BTC: single balance)
                const cd = data.chain_data || {};
                const chainType = (data.chain || cd.type || document.getElementById('chain').value || '').toUpperCase();
                const nativeSym = cd.balance_native_symbol
                    || (chainType === 'TRON' ? 'TRX' : chainType === 'BTC' ? 'BTC' : chainType === 'BSC' ? 'BNB' : chainType === 'TON' ? 'TON' : chainType === 'SOL' ? 'SOL' : chainType === 'ETH' || chainType === 'EVM' ? 'ETH' : 'Coin');
                const nativeBal = Number(cd.balance || 0);
                const usdtBal = (cd.balance_usdt !== undefined && cd.balance_usdt !== null) ? Number(cd.balance_usdt) : null;
                const fmtN = (n, d) => Number(n).toLocaleString('en-US', {minimumFractionDigits: d, maximumFractionDigits: d});

                const nativeLabel = document.getElementById('native-label');
                const totalRow = document.getElementById('balance-total-row');
                const usdtRow = document.getElementById('usdt-row');
                const nativeRow = document.getElementById('native-row');

                if (chainType === 'BTC') {
                    if (totalRow) totalRow.classList.add('hidden');
                    if (usdtRow) usdtRow.classList.add('hidden');
                    if (nativeLabel) nativeLabel.innerText = TRANS.balance || 'Balance';
                    document.getElementById('balance-val').innerText = cd.balance_display || `${fmtN(nativeBal, 8)} BTC`;
                } else {
                    if (totalRow) totalRow.classList.remove('hidden');
                    if (nativeLabel) nativeLabel.innerText = nativeSym;
                    document.getElementById('balance-val').innerText = cd.balance_display || `${fmtN(nativeBal, 4)} ${nativeSym}`;
                    if (usdtBal !== null) {
                        usdtRow.classList.remove('hidden');
                        document.getElementById('usdt-val').innerText = fmtN(usdtBal, 2);
                        const parts = [];
                        if (usdtBal > 0) parts.push(`${fmtN(usdtBal, 2)} USDT`);
                        if (nativeBal > 0) parts.push(`${fmtN(nativeBal, nativeSym === 'TRX' ? 2 : 4)} ${nativeSym}`);
                        document.getElementById('balance-total-val').innerText = parts.length ? parts.join(' + ') : `0 USDT + 0 ${nativeSym}`;
                    } else {
                        usdtRow.classList.add('hidden');
                        document.getElementById('balance-total-val').innerText = cd.balance_display || `${fmtN(nativeBal, 4)} ${nativeSym}`;
                    }
                }

                document.getElementById('tx-count').innerText = cd.tx_count || "0";
                const txNote = document.getElementById('tx-count-note');
                if (txNote) txNote.innerText = cd.tx_count_note || (cd.tx_count ? (TRANS.tx_count_sample || '') : '');
                const balNote = document.getElementById('balance-note');
                if (balNote) {
                    const bits = [];
                    if (cd.trc10_assets) bits.push(`${cd.trc10_assets} TRC-10`);
                    if (cd.other_trc20_contracts) bits.push(`${cd.other_trc20_contracts} non-USDT TRC-20`);
                    if (bits.length) {
                        const zeroMoney = nativeBal === 0 && (!usdtBal || usdtBal === 0);
                        balNote.textContent = zeroMoney
                            ? `${bits.join(' · ')} — spam/airdrop tokens only (not counted as balance)`
                            : bits.join(' · ');
                        balNote.classList.remove('hidden');
                    } else {
                        balNote.textContent = '';
                        balNote.classList.add('hidden');
                    }
                }

                if(data.sanctions.is_sanctioned) {
                    const s = document.getElementById('sanction-status');
                    s.innerText = TRANS.sanctioned;
                    s.className = "text-red-400 text-xs px-2 py-1 bg-red-400/10 rounded border border-red-400/20";
                } else {
                    const s = document.getElementById('sanction-status');
                    s.innerText = TRANS.clean;
                    s.className = "text-green-400 text-xs px-2 py-1 bg-green-400/10 rounded border border-green-400/20";
                }

                // Risk Factors
                const riskList = document.getElementById('risk-list');
                riskList.innerHTML = "";
                const factorsDiv = document.getElementById('risk-factors');
                
                if(data.risk_factors && data.risk_factors.length > 0) {
                    factorsDiv.classList.remove('hidden');
                    data.risk_factors.forEach(f => {
                        const li = document.createElement('li');
                        let borderColor = "border-red-500/10";
                        let bgColor = "bg-red-500/5";
                        let textColor = "text-red-400";
                        
                        if (f.level === "MEDIUM") {
                            borderColor = "border-orange-500/10";
                            bgColor = "bg-orange-500/5";
                            textColor = "text-orange-400";
                        } else if (f.level === "LOW" || f.level === "INFO") {
                            borderColor = "border-blue-500/10";
                            bgColor = "bg-blue-500/5";
                            textColor = "text-blue-400";
                        }

                        li.className = `flex flex-col ${bgColor} p-4 rounded border ${borderColor} mb-3`;
                        
                        const srcLine = [f.source, f.source_date, f.confidence ? (f.confidence + ' confidence') : null, f.signal_type].filter(Boolean).map(esc).join(' · ');
                        li.innerHTML = `
                            <div class="flex items-center mb-2 flex-wrap gap-2">
                                <span class="font-bold ${textColor} text-sm px-2 py-0.5 rounded bg-black/20 border border-white/5">[${esc(f.level)}]</span> 
                                <span class="text-slate-200 font-semibold">${esc(f.desc)}</span>
                            </div>
                            <div class="text-xs text-slate-400 mb-1">${esc(f.details)}</div>
                            <div class="text-xs text-slate-500">${esc(f.implication)}</div>
                            ${srcLine ? `<div class="text-[10px] text-slate-500 mt-2 uppercase tracking-wide">${srcLine}</div>` : ''}
                        `;
                        riskList.appendChild(li);
                    });
                } else {
                    factorsDiv.classList.add('hidden');
                }

                // Graph
                renderGraph(data.graph_data);

                // Transactions Table
                const tbody = document.getElementById('txTableBody');
                tbody.innerHTML = '';
                if (data.chain_data.tx_list && data.chain_data.tx_list.length > 0) {
                    data.chain_data.tx_list.forEach(tx => {
                        const date = tx.timestamp ? new Date(tx.timestamp * 1000).toLocaleDateString() : 'N/A';
                        const rawUrl = String(tx.explorer_url || '');
                        const safeUrl = /^https?:\/\//i.test(rawUrl) ? esc(rawUrl) : '#';
                        const hash = String(tx.hash || '');
                        const row = `
                            <tr class="border-b border-slate-800 hover:bg-slate-800/50 transition">
                                <td class="p-3 font-mono text-xs text-cyan-400"><a href="${safeUrl}" rel="noopener noreferrer" target="_blank">${esc(hash.substring(0, 10))}...</a></td>
                                <td class="p-3 font-mono text-xs">${esc(String(tx.from || '').substring(0, 8))}...</td>
                                <td class="p-3 font-mono text-xs">${esc(String(tx.to || '').substring(0, 8))}...</td>
                                <td class="p-3 font-bold">${esc(tx.value)}</td>
                                <td class="p-3 text-xs text-slate-500">${esc(date)}</td>
                            </tr>
                        `;
                        tbody.innerHTML += row;
                    });
                } else {
                    tbody.innerHTML = '<tr><td colspan="5" class="p-4 text-center text-slate-500">' + TRANS.no_tx_found + '</td></tr>';
                }

                document.getElementById('loader').classList.add('hidden');
                document.getElementById('result').classList.remove('hidden');
                document.getElementById('download-section').classList.remove('hidden');

                // ── Show registration CTA for anonymous users ──
                if (usedFreeCheck && !currentUser) {
                    showSignupCTA(data.free_checks_remaining);
                }

            } catch(e) {
                if (e && e.name === 'AbortError') return;
                const loader = document.getElementById('loader');
                if (loader) loader.classList.add('hidden');
                const hero = document.getElementById('search-hero');
                if (hero) hero.classList.remove('hidden');
                const landing = document.getElementById('landing-extra');
                if (landing) landing.classList.remove('hidden');
                alert(e.message || TRANS.server_error);
            }
        }

        // ── Signup CTA after free check results ──
        function showSignupCTA(remaining) {
            let cta = document.getElementById('signup-cta');
            if (!cta) {
                cta = document.createElement('div');
                cta.id = 'signup-cta';
                document.getElementById('result').after(cta);
            }
            const remainText = remaining > 0
                ? `У вас осталось <span class="text-cyan-400 font-bold">${remaining}</span> бесплатных проверок сегодня`
                : `Вы использовали все бесплатные проверки`;
            cta.className = 'max-w-4xl mx-auto mt-8 animate-fade-in-up';
            cta.innerHTML = `
                <div class="relative glass-card rounded-2xl p-8 border border-cyan-500/30 overflow-hidden">
                    <div class="absolute top-0 left-0 w-full h-1 bg-gradient-to-r from-cyan-500 via-purple-500 to-indigo-500"></div>
                    <div class="flex flex-col md:flex-row items-center gap-6">
                        <div class="flex-shrink-0 w-16 h-16 rounded-full bg-gradient-to-br from-cyan-500/20 to-indigo-500/20 flex items-center justify-center border border-cyan-500/30">
                            <svg class="w-8 h-8 text-cyan-400" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 15v2m-6 4h12a2 2 0 002-2v-6a2 2 0 00-2-2H6a2 2 0 00-2 2v6a2 2 0 002 2zm10-10V7a4 4 0 00-8 0v4h8z"></path></svg>
                        </div>
                        <div class="flex-grow text-center md:text-left">
                            <h3 class="text-xl font-bold text-white mb-1">Зарегистрируйтесь — получите $1 на первую проверку</h3>
                            <p class="text-slate-400 text-sm">${remainText}. Создайте аккаунт и получите <span class="text-cyan-400 font-bold">$1 бонус</span> + PDF-отчёты, история проверок и реферальная программа.</p>
                        </div>
                        <button data-action="open-auth-signup" 
                            class="flex-shrink-0 px-8 py-3 bg-gradient-to-r from-cyan-500 to-indigo-500 rounded-xl text-white font-bold text-lg shadow-lg shadow-cyan-500/30 hover:shadow-cyan-500/50 transition transform hover:scale-[1.02] active:scale-[0.98] whitespace-nowrap">
                            Создать аккаунт
                        </button>
                    </div>
                </div>
            `;
            cta.classList.remove('hidden');
        }

        // ── Free limit modal ──
        function showFreeLimitModal() {
            let modal = document.getElementById('free-limit-modal');
            if (!modal) {
                modal = document.createElement('div');
                modal.id = 'free-limit-modal';
                document.body.appendChild(modal);
            }
            modal.className = 'fixed inset-0 z-[100] flex items-center justify-center bg-black/80 backdrop-blur-sm animate-fade-in p-4';
            modal.innerHTML = `
                <div class="glass-card p-8 rounded-2xl w-full max-w-md relative border border-cyan-500/30 shadow-2xl text-center">
                    <button data-action="close-free-limit" class="absolute top-4 right-4 text-slate-500 hover:text-white transition-colors">
                        <svg class="w-6 h-6" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M6 18L18 6M6 6l12 12"></path></svg>
                    </button>
                    
                    <div class="w-20 h-20 bg-gradient-to-br from-cyan-500/20 to-indigo-500/20 rounded-full flex items-center justify-center mx-auto mb-6 border border-cyan-500/30">
                        <svg class="w-10 h-10 text-cyan-400" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 12l2 2 4-4m5.618-4.016A11.955 11.955 0 0112 2.944a11.955 11.955 0 01-8.618 3.04A12.02 12.02 0 003 9c0 5.591 3.824 10.29 9 11.622 5.176-1.332 9-6.03 9-11.622 0-1.042-.133-2.052-.382-3.016z"></path></svg>
                    </div>
                    
                    <h2 class="text-2xl font-bold text-white mb-2">Пробные проверки на сегодня закончились</h2>
                    <p class="text-slate-400 text-sm mb-6">Зарегистрируйтесь — <span class="text-cyan-400 font-bold">$1 бонус</span> на первую проверку и полный доступ к платформе</p>
                    
                    <div class="space-y-3 text-left mb-6">
                        <div class="flex items-center gap-3 text-sm text-slate-300">
                            <svg class="w-5 h-5 text-green-400 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7"></path></svg>
                            <span>$1 бонус при регистрации · дальше $1 / проверка</span>
                        </div>
                        <div class="flex items-center gap-3 text-sm text-slate-300">
                            <svg class="w-5 h-5 text-green-400 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7"></path></svg>
                            <span>PDF-отчёты для комплаенса</span>
                        </div>
                        <div class="flex items-center gap-3 text-sm text-slate-300">
                            <svg class="w-5 h-5 text-green-400 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7"></path></svg>
                            <span>История всех проверок</span>
                        </div>
                        <div class="flex items-center gap-3 text-sm text-slate-300">
                            <svg class="w-5 h-5 text-green-400 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7"></path></svg>
                            <span>Реферальная программа — 10% с приглашённых</span>
                        </div>
                    </div>
                    
                    <button data-action="close-free-limit-signup" 
                        class="w-full py-4 bg-gradient-to-r from-cyan-500 to-indigo-500 rounded-xl text-white font-bold text-lg shadow-lg shadow-cyan-500/30 hover:shadow-cyan-500/50 transition transform hover:scale-[1.02] active:scale-[0.98]">
                        Создать аккаунт бесплатно
                    </button>
                    
                    <p class="text-slate-500 text-xs mt-4">
                        Уже есть аккаунт? 
                        <button data-action="close-free-limit-auth" class="text-cyan-400 hover:text-cyan-300">Войти</button>
                    </p>
                </div>
            `;
            modal.classList.remove('hidden');
        }

        let _graphSelectedAddr = '';

        function hideGraphNodePanel() {
            const panel = document.getElementById('graph-node-panel');
            if (panel) {
                panel.classList.remove('is-open', 'is-sanctioned', 'is-floating');
                panel.style.left = '';
                panel.style.top = '';
            }
            _graphSelectedAddr = '';
        }

        function showGraphNodeDetail(d, renderedPos) {
            if (!d) return;
            const addr = d.full_label || d.id || '';
            if (!addr || addr === '_empty') return;
            _graphSelectedAddr = addr;
            const panel = document.getElementById('graph-node-panel');
            const stage = document.getElementById('graph-stage');
            const roleEl = document.getElementById('graph-node-role');
            const addrEl = document.getElementById('graph-node-addr');
            const extraEl = document.getElementById('graph-node-extra');
            const copyBtn = document.getElementById('graph-copy-btn');
            if (!panel || !addrEl) return;

            const role = d.is_you
                ? (TRANS.graph_you_node || 'Checked wallet')
                : (TRANS.graph_counterparty || 'Counterparty');
            if (roleEl) roleEl.textContent = role + (d.type ? ` · ${d.type}` : '');
            addrEl.textContent = addr;
            addrEl.title = addr;
            const bits = [];
            if (d.entity) bits.push(d.entity);
            if (d.source) bits.push(d.source);
            if (d.is_sanctioned) bits.push('SANCTIONED');
            if (extraEl) extraEl.textContent = bits.join(' · ');
            panel.classList.toggle('is-sanctioned', !!d.is_sanctioned);
            panel.classList.add('is-open');
            if (copyBtn) {
                copyBtn.classList.remove('copied');
                copyBtn.title = TRANS.graph_copy || 'Copy';
            }

            // Float near the tapped node inside the graph (no page scroll needed)
            if (renderedPos && stage) {
                panel.classList.add('is-floating');
                requestAnimationFrame(() => {
                    const pw = panel.offsetWidth || 280;
                    const ph = panel.offsetHeight || 70;
                    let left = renderedPos.x - pw / 2;
                    let top = renderedPos.y + 18;
                    left = Math.max(8, Math.min(left, stage.clientWidth - pw - 8));
                    if (top + ph > stage.clientHeight - 8) top = renderedPos.y - ph - 14;
                    top = Math.max(8, Math.min(top, stage.clientHeight - ph - 8));
                    panel.style.left = left + 'px';
                    panel.style.top = top + 'px';
                });
            } else {
                panel.classList.remove('is-floating');
                panel.style.left = '';
                panel.style.top = '';
            }
        }

        function copyGraphNodeAddress() {
            if (!_graphSelectedAddr) return;
            navigator.clipboard.writeText(_graphSelectedAddr).catch(() => {});
            const copyBtn = document.getElementById('graph-copy-btn');
            if (copyBtn) {
                copyBtn.classList.add('copied');
                copyBtn.title = TRANS.graph_copied || 'Copied';
                setTimeout(() => {
                    copyBtn.classList.remove('copied');
                    copyBtn.title = TRANS.graph_copy || 'Copy';
                }, 1600);
            }
            const metaEl = document.getElementById('graph-meta');
            if (metaEl) metaEl.innerText = `${TRANS.graph_copied || 'Copied'}: ${_graphSelectedAddr}`;
        }

        function renderGraph(elements) {
            const container = document.getElementById('cy');
            const metaEl = document.getElementById('graph-meta');
            const statusEl = document.getElementById('graph-chip-status');
            const alertEl = document.getElementById('graph-chip-alert');
            const stepEl = document.getElementById('graph-chip-step');
            const skipBtn = document.getElementById('graph-skip-btn');
            if (!container) return;

            if (window._graphRevealTimer) {
                clearTimeout(window._graphRevealTimer);
                window._graphRevealTimer = null;
            }
            hideGraphNodePanel();
            if (window._cyGraph) {
                try { window._cyGraph.destroy(); } catch (e) {}
                window._cyGraph = null;
            }

            const nodes = ((elements && elements.nodes) || []).map(n => ({
                data: { ...(n.data || n) }
            }));
            const edges = ((elements && elements.edges) || []).map(e => ({
                data: { ...(e.data || e) }
            }));
            const meta = (elements && elements.meta) || {};
            const reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
            const sanctionedCount = (meta.sanctioned_nodes || 0) || nodes.filter(n => n.data && n.data.is_sanctioned).length;

            if (metaEl) {
                const bits = [];
                if (meta.counterparties != null) bits.push(`${meta.counterparties} ${TRANS.graph_counterparties || 'counterparties'}`);
                if (meta.flows != null) bits.push(`${meta.flows} ${TRANS.graph_flows || 'flows'}`);
                if (meta.sample_in != null) bits.push(`${TRANS.graph_in_vol || 'in≈'}${meta.sample_in}`);
                if (meta.sample_out != null) bits.push(`${TRANS.graph_out_vol || 'out≈'}${meta.sample_out}`);
                if (meta.truncated) {
                    const topTpl = TRANS.graph_top_of || 'top {n} of {total}';
                    bits.push(topTpl.replace('{n}', meta.counterparties).replace('{total}', meta.total_counterparties_in_sample));
                }
                if (sanctionedCount) {
                    bits.push((TRANS.graph_sanctioned_n || '{n} sanctioned').replace('{n}', sanctionedCount));
                }
                metaEl.innerText = bits.join(' · ') || (TRANS.graph_hover || 'Tap a node to copy the full address');
            }
            if (alertEl) {
                if (sanctionedCount > 0) {
                    alertEl.textContent = (TRANS.graph_sanctioned_n || '{n} sanctioned').replace('{n}', sanctionedCount);
                    alertEl.classList.add('is-alert');
                    alertEl.classList.remove('hidden');
                } else {
                    alertEl.classList.add('hidden');
                    alertEl.classList.remove('is-alert');
                }
            }

            const style = [
                {
                    selector: 'node',
                    style: {
                        'background-color': 'data(color)',
                        'background-opacity': 0.78,
                        'label': 'data(label)',
                        'color': '#f1f5f9',
                        'font-size': 11,
                        'font-weight': 600,
                        'text-valign': 'bottom',
                        'text-margin-y': 10,
                        'text-outline-width': 3,
                        'text-outline-color': '#070b14',
                        'text-outline-opacity': 0.85,
                        'width': 'mapData(size, 30, 80, 40, 96)',
                        'height': 'mapData(size, 30, 80, 40, 96)',
                        'border-width': 2.5,
                        'border-color': 'rgba(255,255,255,0.55)',
                        'border-opacity': 0.85,
                        'overlay-padding': 8,
                        'underlay-color': 'data(color)',
                        'underlay-padding': 10,
                        'underlay-opacity': 0.22,
                        'underlay-shape': 'ellipse',
                        'transition-property': 'opacity, width, height, underlay-opacity',
                        'transition-duration': '280ms',
                        'opacity': 1,
                    }
                },
                {
                    selector: 'node[?is_you]',
                    style: {
                        'background-color': '#67e8f9',
                        'background-opacity': 0.82,
                        'border-width': 3,
                        'border-color': 'rgba(255,255,255,0.75)',
                        'color': '#a5f3fc',
                        'font-size': 12,
                        'z-index': 10,
                        'underlay-color': '#22d3ee',
                        'underlay-padding': 14,
                        'underlay-opacity': 0.4,
                    }
                },
                {
                    selector: 'node[?is_sanctioned]',
                    style: {
                        'background-color': '#ff1f1f',
                        'background-opacity': 0.9,
                        'border-width': 3,
                        'border-color': '#fecaca',
                        'color': '#fee2e2',
                        'z-index': 9,
                        'underlay-color': '#ff0000',
                        'underlay-padding': 16,
                        'underlay-opacity': 0.55,
                    }
                },
                {
                    selector: 'node[?is_you][?is_sanctioned]',
                    style: {
                        'background-color': '#ff1f1f',
                        'background-opacity': 0.92,
                        'border-width': 4,
                        'border-color': '#67e8f9',
                        'color': '#fecaca',
                        'z-index': 11,
                        'underlay-color': '#ff0000',
                        'underlay-padding': 18,
                        'underlay-opacity': 0.6,
                    }
                },
                {
                    selector: 'node.dim',
                    style: { 'opacity': 0.12, 'underlay-opacity': 0 }
                },
                {
                    selector: 'node.hidden-reveal',
                    style: { 'opacity': 0, 'width': 1, 'height': 1, 'underlay-opacity': 0 }
                },
                {
                    selector: 'edge',
                    style: {
                        'width': 2.4,
                        'line-color': 'data(color)',
                        'target-arrow-color': 'data(color)',
                        'target-arrow-shape': 'triangle',
                        'arrow-scale': 0.95,
                        'curve-style': 'bezier',
                        'opacity': 0.8,
                        'label': 'data(label)',
                        'color': '#94a3b8',
                        'font-size': 8,
                        'text-rotation': 'autorotate',
                        'text-background-opacity': 0.85,
                        'text-background-color': '#070b14',
                        'text-background-padding': 2,
                        'transition-property': 'opacity, width',
                        'transition-duration': '240ms',
                    }
                },
                {
                    selector: 'edge[?hot]',
                    style: {
                        'width': 3.4,
                        'line-color': '#ff2d2d',
                        'target-arrow-color': '#ff2d2d',
                        'opacity': 1,
                    }
                },
                {
                    selector: 'edge.dim',
                    style: { 'opacity': 0.08 }
                },
                {
                    selector: 'edge.hidden-reveal',
                    style: { 'opacity': 0 }
                },
            ];

            window._cyGraph = cytoscape({
                container,
                elements: { nodes, edges },
                style,
                layout: {
                    name: 'cose',
                    animate: false,
                    padding: 48,
                    nodeRepulsion: 18000,
                    idealEdgeLength: 130,
                    gravity: 0.75,
                },
                wheelSensitivity: 0.25,
            });

            const cy = window._cyGraph;
            requestAnimationFrame(() => {
                try { cy.resize(); cy.fit(undefined, 40); } catch (e) {}
            });
            cy.on('tap', 'node', (evt) => {
                showGraphNodeDetail(evt.target.data(), evt.target.renderedPosition());
            });
            cy.on('tap', (evt) => {
                if (evt.target === cy) hideGraphNodePanel();
            });
            cy.on('pan zoom', () => hideGraphNodePanel());

            function setStatus(text, live) {
                if (!statusEl) return;
                statusEl.textContent = text;
                statusEl.classList.toggle('is-live', !!live);
            }
            function setStep(text) {
                if (stepEl) stepEl.textContent = text || '';
            }

            function finishReveal() {
                cy.elements().removeClass('hidden-reveal dim');
                setStatus(TRANS.graph_mapped || 'mapped', true);
                setStep(sanctionedCount
                    ? (TRANS.graph_sanctioned_links || '{n} sanctioned links').replace('{n}', sanctionedCount)
                    : (TRANS.graph_network_mapped || 'network mapped'));
                if (skipBtn) skipBtn.classList.add('hidden');
                window._graphRevealSkip = null;
            }

            if (reduceMotion || nodes.length <= 1) {
                finishReveal();
                return;
            }

            const target = cy.nodes().filter(n => !!n.data('is_you'));
            const sanctioned = cy.nodes().filter(n => !!n.data('is_sanctioned') && !n.data('is_you'));
            const others = cy.nodes().filter(n => !n.data('is_you') && !n.data('is_sanctioned') && n.id() !== '_empty');
            const allEdges = cy.edges();

            cy.elements().addClass('hidden-reveal');
            target.removeClass('hidden-reveal');

            let cancelled = false;
            let stepIdx = 0;
            const queue = [];

            queue.push(() => {
                setStatus(TRANS.graph_scanning || 'scanning', true);
                setStep(TRANS.graph_step_target || '1/4 · target wallet');
                target.removeClass('hidden-reveal');
            });
            queue.push(() => {
                setStep(TRANS.graph_step_cps || '2/4 · counterparties');
                others.removeClass('hidden-reveal');
            });
            queue.push(() => {
                setStep(TRANS.graph_step_flows || '3/4 · flows');
                allEdges.removeClass('hidden-reveal');
            });
            queue.push(() => {
                setStep(sanctioned.length
                    ? (TRANS.graph_step_hit || '4/4 · sanctions hit')
                    : (TRANS.graph_step_done || '4/4 · complete'));
                sanctioned.removeClass('hidden-reveal');
                if (sanctioned.length) {
                    cy.elements().addClass('dim');
                    sanctioned.removeClass('dim');
                    target.removeClass('dim');
                    sanctioned.connectedEdges().removeClass('dim');
                    setTimeout(() => {
                        if (!cancelled) cy.elements().removeClass('dim');
                    }, 900);
                }
            });
            queue.push(() => finishReveal());

            function runNext() {
                if (cancelled) return;
                if (stepIdx >= queue.length) return;
                queue[stepIdx++]();
                if (stepIdx < queue.length) {
                    window._graphRevealTimer = setTimeout(runNext, stepIdx === queue.length - 1 ? 700 : 520);
                }
            }

            window._graphRevealSkip = () => {
                cancelled = true;
                if (window._graphRevealTimer) {
                    clearTimeout(window._graphRevealTimer);
                    window._graphRevealTimer = null;
                }
                finishReveal();
            };
            if (skipBtn) {
                skipBtn.classList.remove('hidden');
                skipBtn.textContent = TRANS.graph_skip || 'Skip';
                skipBtn.dataset.action = 'graph-reveal-skip';
            }

            setStatus(TRANS.graph_scanning || 'scanning', true);
            runNext();
        }

        async function downloadPDF() {
            const address = document.getElementById('address').value;
            const chain = document.getElementById('chain').value;
            const token = localStorage.getItem('token');
            if (!token) { openAuthModal(); return; }
            // Language arrives via the body's data-lang attribute: the page
            // must contain no inline script, so it cannot be interpolated here.
            const pageLang = document.body.dataset.lang || document.documentElement.lang || 'en';
            const res = await fetch(`/report?address=${encodeURIComponent(address)}&chain=${encodeURIComponent(chain)}&lang=${encodeURIComponent(pageLang)}`, {
                headers: { 'Authorization': `Bearer ${token}` }
            });
            if (!res.ok) { alert('PDF requires login and balance'); return; }
            const blob = await res.blob();
            const url = URL.createObjectURL(blob);
            window.open(url, '_blank');
        }

        // Language Dropdown Logic (elements exist: defer runs after parsing)
        const langBtn = document.getElementById('lang-btn');
        const langMenu = document.getElementById('lang-menu');
        
        if (langBtn && langMenu) {
            langBtn.addEventListener('click', (e) => {
                e.stopPropagation();
                langMenu.classList.toggle('hidden');
            });
            
            document.addEventListener('click', (e) => {
                if (!langBtn.contains(e.target) && !langMenu.contains(e.target)) {
                    langMenu.classList.add('hidden');
                }
            });
        }
    
        async function disputeResult(address, chain, checkId) {
            const token = localStorage.getItem('token');
            if (!token) { openAuthModal(); return; }
            const message = prompt('Describe why the result looks wrong:') || '';
            if (!message) return;
            await fetch('/auth/dispute', {
                method: 'POST',
                headers: { 'Authorization': `Bearer ${token}`, 'Content-Type': 'application/json' },
                body: JSON.stringify({ address, chain, check_id: checkId || null, message })
            });
            alert('Dispute submitted. We will review.');
        }
        function shareResult(token) {
            if (!token) return;
            const url = `${location.origin}/share/${token}`;
            navigator.clipboard.writeText(url);
            alert('Share link copied (7 day TTL)');
        }

        // ── Declarative event wiring (CSP: no inline handlers) ──────────────
        // The markup carries data-action attributes instead of onclick/onchange,
        // and rows rendered through innerHTML carry them too. One delegated
        // listener covers nodes that do not exist yet.
        (function wireDeclarativeEvents() {
            const actions = {
                'open-topup': () => openTopUp(),
                'close-topup': () => closeTopUp(),
                'toggle-auth-modal': () => toggleAuthModal(),
                'toggle-auth-mode': () => toggleAuthMode(),
                'open-auth-signup': () => { toggleAuthModal(); document.getElementById('auth-switch-btn').click(); },
                'toggle-profile-modal': () => toggleProfileModal(),
                'profile-to-topup': () => { document.getElementById('profile-modal').classList.add('hidden'); openTopUp(); },
                'toggle-chain-menu': (el, ev) => toggleChainMenu(ev),
                // selectChain renders both the icon (from ICONS[value]) and the
                // human label, which used to be passed inline. It is carried in
                // data-chain-label so the dropdown never renders "undefined".
                'select-chain': (el) => selectChain(el.dataset.chain, el.dataset.chainLabel),
                'set-demo-wallet': () => setDemoWallet(),
                'check-wallet': () => checkWallet(),
                'paste-address': () => pasteAddressIntoField(),
                'auto-detect-chain': () => autoDetectChain(),
                'auto-detect-chain-paste': () => setTimeout(autoDetectChain, 0),
                'share-result': () => shareCurrentResult(),
                'monitor-current': () => monitorCurrent(),
                'download-pdf': () => downloadPDF(),
                'dispute-current': () => disputeCurrent(),
                'graph-copy-address': (el, ev) => { ev.stopPropagation(); copyGraphNodeAddress(); },
                'reset-check-view': () => resetCheckView(),
                'nav-home': () => goHomeNav(),
                'nav-history': () => openHistoryNav(),
                'nav-profile': () => openProfileNav(),
                'fetch-deposit-address': () => fetchDepositAddress(),
                'pay-method-change': () => onPayMethodChange(),
                'copy-pay-address': () => copyPayAddress(),
                'handle-payment': () => handlePayment(),
                'copy-ref-link': () => copyRefLink(),
                'logout': () => logout(),
                'close-free-limit': (el) => el.closest('#free-limit-modal').classList.add('hidden'),
                'close-free-limit-auth': (el) => { el.closest('#free-limit-modal').classList.add('hidden'); toggleAuthModal(); },
                'close-free-limit-signup': (el) => {
                    el.closest('#free-limit-modal').classList.add('hidden');
                    toggleAuthModal();
                    setTimeout(() => { if (isLoginMode) toggleAuthMode(); }, 100);
                },
                'load-past-check': (el) => loadPastCheck(el.dataset.chain, el.dataset.address),
                'remove-monitor': (el) => removeMonitor(Number(el.dataset.monitorId)),
                'graph-reveal-skip': () => { if (window._graphRevealSkip) window._graphRevealSkip(); }
            };

            document.addEventListener('click', (ev) => {
                const el = ev.target.closest && ev.target.closest('[data-action]');
                if (!el) return;
                const fn = actions[el.dataset.action];
                if (fn) fn(el, ev);
            });
            document.addEventListener('change', (ev) => {
                const el = ev.target.closest && ev.target.closest('[data-action]');
                if (!el) return;
                if (el.tagName !== 'SELECT' && el.tagName !== 'INPUT') return;
                const fn = actions[el.dataset.action];
                if (fn) fn(el, ev);
            });
            document.addEventListener('input', (ev) => {
                const el = ev.target.closest && ev.target.closest('[data-action]');
                if (el && el.dataset.action === 'auto-detect-chain') autoDetectChain();
            });
            document.addEventListener('keypress', (ev) => {
                const el = ev.target.closest && ev.target.closest('[data-enter-action]');
                if (el && ev.key === 'Enter' && el.dataset.enterAction === 'check-wallet') checkWallet();
            });
            document.addEventListener('submit', (ev) => {
                const el = ev.target.closest && ev.target.closest('[data-submit-action]');
                if (el && el.dataset.submitAction === 'auth') handleAuth(ev);
            });
        })();

        function pasteAddressIntoField() {
            navigator.clipboard.readText().then((t) => {
                const field = document.getElementById('address');
                if (field) field.value = t;
                autoDetectChain();
            });
        }
