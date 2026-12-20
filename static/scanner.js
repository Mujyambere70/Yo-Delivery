// File capture works without a persistent camera stream. Only the decoded code leaves this control.
for (const panel of document.querySelectorAll('[data-scan]')) {
    const [image, code] = panel.querySelectorAll('input');
    const status = panel.querySelector('output');
    const explain = name => panel.querySelector('[data-' + name + ']').textContent;
    const forms = document.querySelectorAll('form[action$="/pickup"],form[action$="/handover"],form[action$="/deliver"]');
    function reset() {
        status.textContent = '';
        forms.forEach(form => form.querySelector('[name=scanned]')?.remove());
    }
    async function apply() {
        reset();
        const value = code.value.trim();
        status.textContent = explain('error');
        if (!value || value.length > 80) return;
        if (panel.dataset.scan) {
            if (value !== panel.dataset.scan) return;
            for (const form of forms) {
                const field = document.createElement('input');
                Object.assign(field, {type: 'hidden', name: 'scanned', value});
                form.append(field);
            }
        } else {
            document.getElementById('sku').value = value;
            const response = await fetch('/seller/products/check', {method:'POST',
                body:new URLSearchParams({sku:value, csrf_token:panel.closest('form').elements.csrf_token.value})});
            if (!response.ok) return;
            const item = await response.json();
            if (value !== code.value.trim() || !item.name) return;
            document.getElementById('name').value ||= item.name;
            document.getElementById('category').value ||= item.category;
        }
        status.textContent = explain('ok');
    }
    code.oninput = reset;
    panel.querySelector('button').onclick = () => apply().catch(() => status.textContent = explain('error'));
    image.onchange = async () => {
        reset();
        code.value = '';
        const file = image.files[0];
        if (!file) return;
        const url = URL.createObjectURL(file);
        try {
            const img = new Image();
            img.src = url;
            await img.decode();
            if ('BarcodeDetector' in window) {
                try { code.value = (await new BarcodeDetector().detect(img))[0]?.rawValue || ''; }
                catch { /* Older devices expose only a subset of formats. */ }
            }
            if (!code.value) {
                if (!window.ZXingBrowser) await new Promise((resolve, reject) => {
                    const el = document.createElement('script');
                    Object.assign(el, {src:'/static/vendor/zxing-browser.min.js', onload:resolve, onerror:reject});
                    document.head.append(el);
                });
                code.value = (await new ZXingBrowser.BrowserMultiFormatReader().decodeFromImageElement(img)).getText();
            }
            await apply();
        } catch { status.textContent = explain('error'); }
        finally { URL.revokeObjectURL(url); image.value = ''; }
    };
}
