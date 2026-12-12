/* apply the saved theme before the page paints (no flash) */
try{const t=localStorage.getItem("ld.theme");if(t==="light"||t==="dark")document.documentElement.dataset.theme=t}catch(e){}
