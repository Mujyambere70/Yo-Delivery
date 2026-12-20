for (const form of document.querySelectorAll('form.game')) {
    const button=form.querySelector('button'), input=form.elements.guess;
    const alertBox=form.querySelector('[role=alert]');
    let timer;
    form.onsubmit=async event=>{
        event.preventDefault();
        button.disabled=true;
        alertBox.hidden=true;
        try {
            const response=await fetch(form.action,{method:'POST',body:new FormData(form)});
            if (!response.ok) throw Error();
            const state=await response.json();
            form.elements.version.value=state.version;
            form.querySelector('output').textContent=[state.prompt,...state.turns].join('   ');
            clearInterval(timer);
            if (state.result) {
                button.hidden=true;
                input.parentElement.hidden=true;
                form.querySelector('[data-'+state.result+']').hidden=false;
                return;
            }
            if (state.remaining !== null) {
                const end=Date.now()+state.remaining*1000;
                const tick=()=> {
                    const remaining=Math.max(0,Math.ceil((end-Date.now())/1000));
                    form.querySelector('[data-timer]').textContent=remaining+' s';
                    if (!remaining) clearInterval(timer);
                };
                timer=setInterval(tick,250);
                tick();
            }
            button.textContent=form.querySelector('[data-next]').textContent;
            input.parentElement.hidden=false;
            input.value='';
            input.focus();
        } catch { alertBox.hidden=false; }
        finally { button.disabled=false; }
    };
}
