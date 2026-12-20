// A flat surface and a nearly perpendicular view are required for a single scale.
const measure = document.getElementById('measure');
let ready;
function vision() {
    return ready ||= new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = '/static/vendor/vision/opencv.js';
        script.onerror = reject;
        script.onload = () => {
            if (!window.cv) reject(Error());
            else if (cv.Mat) resolve();
            else cv.onRuntimeInitialized = () => resolve();
        };
        document.head.append(script);
    });
}

async function photoCanvas(file) {
    if (!file || file.size > 20000000) throw Error();
    const image = await createImageBitmap(file);
    try {
        const canvas = document.createElement('canvas');
        const ratio = Math.min(1, 1500 / Math.max(image.width, image.height));
        canvas.width = image.width * ratio;
        canvas.height = image.height * ratio;
        canvas.getContext('2d').drawImage(image, 0, 0, canvas.width, canvas.height);
        return canvas;
    } finally { image.close(); }
}

function rectangles(canvas) {
    const allocated = [];
    function own(obj) { allocated.push(obj); return obj; }
    try {
        const src = own(cv.imread(canvas)), gray = own(new cv.Mat());
        const contours = own(new cv.MatVector()), hierarchy = own(new cv.Mat());
        cv.cvtColor(src, gray, cv.COLOR_RGBA2GRAY);
        cv.GaussianBlur(gray, gray, new cv.Size(5,5), 0);
        cv.Canny(gray, gray, 40, 120);
        cv.findContours(gray, contours, hierarchy, cv.RETR_EXTERNAL, cv.CHAIN_APPROX_SIMPLE);
        const boxes = [];
        for (let i=0; i<contours.size(); i++) {
            const contour = contours.get(i);
            try {
                const area = cv.contourArea(contour);
                if (area < src.rows * src.cols * .01) continue;
                const shape = own(new cv.Mat());
                cv.approxPolyDP(contour, shape, .025 * cv.arcLength(contour, true), true);
                if (shape.rows !== 4 || !cv.isContourConvex(shape)) continue;
                const {width, height} = cv.minAreaRect(shape).size;
                if (area < .86 * width * height) continue;
                const long = Math.max(width,height), short = Math.min(width,height);
                boxes.push({long,short,area,error:Math.abs(long/short - 297/210)});
            } finally { contour.delete(); }
        }
        return boxes;
    } finally { for (const obj of allocated.reverse()) obj.delete(); }
}

measure.querySelector('input').onchange = async event => {
    const output = measure.querySelector('output');
    output.textContent = '…';
    try {
        await vision();
        const boxes = rectangles(await photoCanvas(event.target.files[0]));
        const paper = boxes.sort((a,b) => a.error-b.error).shift();
        const box = boxes.sort((a,b) => b.area-a.area)[0];
        if (!paper || paper.error > .09 || !box || box.error < .04) throw Error();
        const scale = (paper.long / 297 + paper.short / 210) / 2;
        const length = Math.ceil(box.long / scale / 10), width = Math.ceil(box.short / scale / 10);
        if (!length || !width || length > 120) throw Error();
        document.querySelector('[name=length_cm],[name=length]').value = length;
        document.querySelector('[name=width_cm],[name=width]').value = width;
        document.querySelector("[name=width_cm],[name=width]").dispatchEvent(new Event("input",{bubbles:true}));
        const tier = length <= 30 ? 0 : length <= 60 ? 1 : 2;
        output.textContent = '≈ ' + length + ' × ' + width + ' cm · ' + measure.querySelectorAll('[data-tier]')[tier].textContent;
    } catch { output.textContent = measure.querySelector('[data-error]').textContent; }
    finally { event.target.value = ''; }
};
