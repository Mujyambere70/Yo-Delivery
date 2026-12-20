// Flood only the connected outer background. Pale detail inside the subject survives.
function isolateSubject(canvas) {
    const {width:w, height:h} = canvas;
    const ctx = canvas.getContext('2d');
    const pixels = ctx.getImageData(0,0,w,h), data = pixels.data;
    const queue = new Int32Array(w*h), seen = new Uint8Array(w*h);
    let next=0, end=0;
    const corners = [0,w-1,w*(h-1),w*h-1].map(i => data.slice(i*4,i*4+3));
    function visit(i) {
        if (seen[i]) return;
        seen[i] = 1;
        const j = i*4;
        if (data[j+3] < 40 || corners.some(rgb => Math.max(...rgb.map((v,k) => Math.abs(v-data[j+k]))) < 36)) {
            queue[end++] = i;
            data.fill(255,j,j+4);
        }
    }
    for (let x=0;x<w;x++) { visit(x); visit(w*(h-1)+x); }
    for (let y=0;y<h;y++) { visit(y*w); visit(y*w+w-1); }
    while (next < end) {
        const i = queue[next++];
        if (i%w) visit(i-1);
        if (i%w<w-1) visit(i+1);
        if (i>=w) visit(i-w);
        if (i<w*(h-1)) visit(i+w);
    }
    let left=w, top=h, right=0, bottom=0;
    for (let i=0;i<w*h;i++) {
        const j=i*4;
        if (Math.min(data[j],data[j+1],data[j+2])>248) continue;
        const x=i%w,y=Math.floor(i/w);
        left=Math.min(left,x); right=Math.max(right,x);
        top=Math.min(top,y); bottom=Math.max(bottom,y);
    }
    if (right<=left || bottom<=top) throw Error();
    ctx.putImageData(pixels,0,0);
    const target=document.createElement('canvas');
    target.width=target.height=1000;
    const out=target.getContext('2d'), sw=right-left+1, sh=bottom-top+1, s=900/Math.max(sw,sh);
    out.fillStyle='#FFFFFF';
    out.fillRect(0,0,1000,1000);
    out.drawImage(canvas,left,top,sw,sh,(1000-sw*s)/2,(1000-sh*s)/2,sw*s,sh*s);
    return target;
}
const photos=document.getElementById('images');
document.getElementById('fix').onclick = async function () {
    if (!photos.files.length) return photos.click();
    this.disabled=true;
    const result=document.getElementById('photo-status');
    result.textContent='…';
    try {
        const transfer=new DataTransfer();
        for (const file of [...photos.files].slice(0,3)) {
            const target=isolateSubject(await photoCanvas(file));
            const blob=await new Promise(resolve=>target.toBlob(resolve,'image/jpeg',.94));
            if (!blob) throw Error();
            transfer.items.add(new File([blob],'studio.jpg',{type:blob.type}));
        }
        photos.files=transfer.files;
        photos.dispatchEvent(new Event('change'));
        result.textContent='1000 × 1000 px';
    } catch { result.textContent='⚠'; }
    finally { this.disabled=false; }
};
document.getElementById('spell').onclick = async function () {
    const fields=[this.form.elements.namedItem('name'),this.form.elements.about];
    const out=document.getElementById('corrections');
    out.textContent='…';
    try {
        const response=await fetch('/seller/products/check',{method:'POST',
            body:new URLSearchParams({text:fields.map(el=>el.value).join(' '),csrf_token:this.form.elements.csrf_token.value})});
        const suggestions=await response.json();
        out.replaceChildren();
        for (const [word,fix] of Object.entries(suggestions)) {
            const button=document.createElement('button');
            button.type='button';
            button.className='chip';
            button.textContent=word+' → '+fix;
            button.onclick=()=>{
                for (const field of fields) field.value=field.value.replace(/\p{L}+/gu, token=>token.toLowerCase()===word?fix:token);
                button.remove();
            };
            out.append(button);
        }
        if (!out.childElementCount) out.textContent='✓';
    } catch { out.textContent='⚠'; }
};
