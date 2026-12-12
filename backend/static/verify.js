/* verify.html — extracted from an inline <script> so the page can run under a
   CSP without 'unsafe-inline'. The click handler is attached here rather than
   via an onclick attribute, because CSP blocks inline event handlers too. */
(function () {
    function copyHash() {
        const el = document.getElementById('hashText');
        if (!el) return;
        const text = el.innerText.trim();
        navigator.clipboard.writeText(text).then(function () {
            alert('SHA-256 хеш скопирован в буфер обмена!');
        });
    }

    function bind() {
        const btn = document.getElementById('copy-hash-btn');
        if (btn) btn.addEventListener('click', copyHash);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', bind);
    } else {
        bind();
    }
})();
