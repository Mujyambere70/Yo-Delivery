(() => {
let loading;
const readers = new Map();

// Never send an image to a decoder service. Load the local fallback only once.
async function readCode(source, qrOnly = false) {
    if (window.BarcodeDetector) {
        try {
            const detector = new BarcodeDetector(qrOnly ? {formats: ['qr_code']} : {});
            const code = (await detector.detect(source))[0]?.rawValue;
            if (code) return code;
        } catch { /* Format support varies by device. */ }
    }
    if (!window.ZXingBrowser) {
        loading ||= new Promise((resolve, reject) => {
            const script = document.createElement('script');
            Object.assign(script, {src: '/static/vendor/zxing-browser.min.js', onload: resolve,
                onerror: () => { loading = null; reject(new Error('Decoder unavailable')); }});
            document.head.append(script);
        });
        await loading;
    }
    if (!readers.has(qrOnly)) {
        const Reader = qrOnly ? ZXingBrowser.BrowserQRCodeReader : ZXingBrowser.BrowserMultiFormatReader;
        readers.set(qrOnly, new Reader());
    }
    const reader = readers.get(qrOnly);
    try {
        const result = source instanceof HTMLCanvasElement
            ? reader.decodeFromCanvas(source) : await reader.decodeFromImageElement(source);
        return result.getText();
    } catch { return ''; }
}

const scan = document.getElementById('scanForm');
if (scan && navigator.mediaDevices?.getUserMedia) {
    const button = document.getElementById('camBtn');
    const video = document.getElementById('camVideo');
    const error = document.getElementById('noCam');
    const canvas = document.createElement('canvas');
    const context = canvas.getContext('2d', {willReadFrequently: true});
    let session = 0;
    function stop() {
        session++;
        video.srcObject?.getTracks().forEach(track => track.stop());
        video.srcObject = null;
        video.hidden = true;
        canvas.width = 0;
        button.setAttribute('aria-pressed', 'false');
    }
    button.hidden = false;
    button.setAttribute('aria-pressed', 'false');
    button.onclick = async () => {
        if (button.getAttribute('aria-pressed') === 'true') return stop();
        const current = ++session;
        button.setAttribute('aria-pressed', 'true');
        error.hidden = true;
        try {
            const stream = await navigator.mediaDevices.getUserMedia({video: {facingMode: 'environment'}});
            if (current !== session) return stream.getTracks().forEach(track => track.stop());
            video.srcObject = stream;
            video.hidden = false;
            await video.play();
            while (current === session) {
                canvas.width = Math.min(800, video.videoWidth);
                canvas.height = Math.round(video.videoHeight * canvas.width / video.videoWidth);
                context.drawImage(video, 0, 0, canvas.width, canvas.height);
                const code = await readCode(canvas, true);
                if (current !== session) return;
                if (code) {
                    stop();
                    scan.elements.token.value = code;
                    scan.requestSubmit();
                    return;
                }
                await new Promise(resolve => setTimeout(resolve, 400));
            }
        } catch {
            if (current === session) { stop(); error.hidden = false; }
        }
    };
    scan.addEventListener('submit', stop);
    document.addEventListener('visibilitychange', () => { if (document.hidden) stop(); });
    window.addEventListener('pagehide', stop);
}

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
            code.value = await readCode(img);
            await apply();
        } catch { status.textContent = explain('error'); }
        finally { URL.revokeObjectURL(url); image.value = ''; }
    };
}
})();
